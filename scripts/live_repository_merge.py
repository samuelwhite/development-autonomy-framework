"""Drive one sealed disposable documentation merge with durable, read-only recovery."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent / "src")]

import homeci_disposable_job as native  # noqa: E402
import repository_merge_gate as gate  # noqa: E402
from disposable_git_server import credential, git_environment  # noqa: E402
from github_evidence import timestamp  # noqa: E402
from homeci_merge_evidence import PROFILE, verify_observation  # noqa: E402

from daf.contract import Refused, canonical, digest, keys, require, sha  # noqa: E402
from daf.receipt_bridge import (  # noqa: E402
    journal_directory,
    local_path,
    read_bytes,
    read_document,
)


def raw_hash(data):
    return hashlib.sha256(data).hexdigest()


def materialize_observation(path, data):
    if path.exists():
        require(read_bytes(path) == data, "retained_observation_changed")
        return
    write_atomic(path, data)


def write_atomic(path, data, *, mode=None):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            if mode is not None and os.name == "posix":
                os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Journal:
    """Reserve before sending, using the same committed SQLite intent as the pilot operator."""

    def __init__(self, directory):
        self.path = journal_directory(directory, "merge.sqlite") / "merge.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS steps (name TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )

    def get(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body FROM steps WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def record(self, name, value):
        body = canonical(value)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            created = db.execute(
                "INSERT INTO steps VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (name, body)
            ).rowcount
            row = db.execute("SELECT body FROM steps WHERE name = ?", (name,)).fetchone()
            require(row == (body,), "merge_journal_conflict")
        return bool(created)


class Task:
    def __init__(self, directory, packet_sha256):
        self.root = local_path(directory)
        require(
            not self.root.is_relative_to(Path(__file__).resolve().parents[1]),
            "private_task_directory_must_be_outside_the_reviewed_checkout",
        )
        self.packet_path = self.root / "approval-packet.json"
        require(
            raw_hash(read_bytes(self.packet_path)) == sha(packet_sha256), "merge_packet_changed"
        )
        packet = read_document(self.packet_path)
        require(
            packet["maximum_runs"] == 1
            and type(packet["maximum_runs"]) is int
            and packet["reruns"] == 0
            and type(packet["reruns"]) is int,
            "one_run_packet_required",
        )
        self.scope, self.policy = packet["scope"], packet["policy"]
        self.proposal = {
            name: self.scope[name] for name in ("base", "candidate", "candidate_ref", "proposed")
        }
        require(
            self.policy["profile"] == PROFILE
            and self.policy["homeci_workflow"] == native.WORKFLOW
            and self.policy["runner"] == packet["runner"] == native.RUNNER
            and self.policy["workflow_revision"] == packet["definition"]["definition_revision"]
            and self.scope["policy_sha256"] == digest(self.policy),
            "merge_packet_policy_changed",
        )
        self.bundle = self.root / "candidate.bundle"
        require(
            raw_hash(read_bytes(self.bundle)) == sha(packet["definition"]["bundle_sha256"]),
            "merge_bundle_changed",
        )
        self.approval = read_document(self.root / "approval.json")
        self.producer = read_bytes(self.root / "collector.pem")
        require(
            raw_hash(self.producer) == self.policy["producer_key_sha256"], "merge_producer_changed"
        )
        self.receipt = self.root / "receipt"
        self.identity = {
            "packet_sha256": packet_sha256,
            "approval_sha256": digest(self.approval["statement"]),
        }

    def verify_inputs(self, scratch):
        state, repo = scratch / "state", scratch / "candidate.git"
        state.mkdir()
        (state / "policy.json").write_bytes(canonical(self.policy).encode())
        policy = gate.active_policy(state)
        scope, _ = native.read_checkout(self.bundle, policy, self.proposal, repo)
        require(scope == self.scope, "merge_packet_scope_changed")
        return repo, state

    def approval_at(self, when):
        return gate.approval_window(
            self.approval, self.scope, self.policy["approver_key_sha256"], when
        )

    def observation(self, record, when):
        record = keys(record, {"observation", "native_run"})
        readback = record["observation"]
        approval = self.approval_at(when)
        identity, _, _ = verify_observation(
            readback, self.scope, self.policy, approval, self.producer
        )
        seal = approval[2]
        # Independently corroborate the native launcher's deterministic reservation IDs.
        run, job = int(seal[:15], 16) + 1, int(seal[15:30], 16) + 1
        raw = record["native_run"]
        require(
            (identity["run_id"], identity["job_id"], identity["run_attempt"]) == (run, job, 1)
            and raw["unit"] == f"daf-merge-{run}.service"
            and type(raw["test_exit"]) is int
            and raw["test_exit"] == 0
            and canonical(raw["identity"]) == canonical(identity),
            "native_reservation_mismatch",
        )
        return readback


class Routes:
    """Private, operator-installed fixed commands and an authenticated loopback Git endpoint."""

    OPERATIONS = {"dispatch", "readback", "collect", "admit"}

    def __init__(self, path, root):
        self.root = root
        raw = read_bytes(path)
        self.binding = raw_hash(raw)
        value = keys(
            read_document(path),
            {"commands", "readback_missing_path", "https_url", "tls_ca", "publisher_secret"},
        )
        commands = value["commands"]
        route_names = self.OPERATIONS | (
            {"recover_export"} if "recover_export" in commands else set()
        )
        self.commands = keys(commands, route_names)
        for command in self.commands.values():
            require(
                isinstance(command, list)
                and bool(command)
                and all(isinstance(item, str) and item for item in command)
                and Path(command[0]).is_absolute(),
                "fixed_executable_argv_required",
            )
        self.url = value["https_url"]
        url = urlsplit(self.url)
        require(
            url.scheme == "https"
            and url.hostname == "127.0.0.1"
            and url.netloc == f"127.0.0.1:{url.port}"
            and url.port
            and url.path == "/disposable-documentation.git"
            and not (url.query or url.fragment),
            "approved_loopback_https_repository_required",
        )
        self.ca = local_path(Path(value["tls_ca"]))
        self.secret = local_path(Path(value["publisher_secret"]))
        self.missing_path = value["readback_missing_path"]
        require(
            isinstance(self.missing_path, str) and self.missing_path.startswith("/"),
            "invalid_readback_path",
        )

    def command(self, name):
        try:
            return subprocess.run(
                self.commands[name],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=90,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Refused(name + "_reply_unavailable") from error

    def observe(self):
        reply = self.command("readback")
        absent = (f"{self.missing_path}: No such file or directory").encode()
        if reply.returncode == 1 and not reply.stdout and absent in reply.stderr:
            return None
        require(reply.returncode == 0, "homeci_readback_unavailable")
        require(len(reply.stdout) <= 262_144, "homeci_readback_too_large")
        return json.loads(reply.stdout)

    def dispatch(self):
        result = self.command("dispatch")
        require(result.returncode != 75, "homeci_capacity_busy")
        require(result.returncode == 0, "dispatch_reply_unavailable")

    def recover_export(self):
        # The optional route is the existing fixed recover-export command. It cannot start a job.
        if "recover_export" in self.commands:
            try:
                self.command("recover_export")
            except Refused:
                pass

    def collect(self):
        require(self.command("collect").returncode == 0, "collector_unavailable")

    def admit(self):
        result = self.command("admit")
        require(result.returncode == 0, "server_admission_unavailable")
        return json.loads(result.stdout)

    def git(self, *arguments):
        token = read_bytes(self.secret).decode("ascii").strip()
        require(token and not any(ch.isspace() for ch in token), "invalid_publisher_credential")
        env = git_environment()
        config = [
            ("http.extraHeader", "Authorization: " + credential("publisher", token)),
            ("http.sslCAInfo", str(self.ca)),
            ("http.sslVerify", "true"),
            ("http.followRedirects", "false"),
            ("http.proxy", ""),
        ]
        if sys.platform == "win32":
            config.append(("http.sslBackend", "openssl"))
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for index, (name, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = name, value
        try:
            return subprocess.run(
                ["git", *arguments],
                env=env,
                cwd=self.root,
                capture_output=True,
                timeout=30,
                check=False,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Refused("https_reply_unavailable") from error

    def main_ref(self):
        result = self.git("ls-remote", "--exit-code", self.url, gate.MAIN)
        require(result.returncode == 0, "main_readback_unavailable")
        fields = result.stdout.strip().split("\t")
        require(len(fields) == 2 and fields[1] == gate.MAIN, "main_readback_ambiguous")
        return sha(fields[0], 40)

    def publish(self, repo, base, candidate):
        result = self.git(
            "--git-dir",
            str(repo),
            "push",
            f"--force-with-lease={gate.MAIN}:{base}",
            self.url,
            f"{candidate}:{gate.MAIN}",
        )
        require(result.returncode == 0, "publish_reply_unavailable")


def accepted(task, journal, repo, state, *, when):
    retained = journal.get("observation")
    require(retained is not None, "original_homeci_run_required")
    readback = task.observation(retained, when)
    return gate.verify_proposal(
        repo,
        state,
        task.proposal,
        task.approval,
        task.receipt,
        task.producer,
        homeci_readback=readback,
        now=when,
    )


def landed(task, journal, repo, state):
    intent = journal.get("publication")
    require(intent is not None, "landed_commit_without_publication_intent")
    checked = accepted(task, journal, repo, state, when=timestamp(intent["verified_at"]))
    require(checked == intent["decision"], "retained_publication_decision_changed")
    journal.record("landed", {"main": task.scope["proposed"], "decision_sha256": digest(checked)})
    return {"state": "landed", "main": task.scope["proposed"], **checked["homeci_evidence"]}


def execute(task, routes, *, wait_seconds=30):
    require(type(wait_seconds) is int and 0 <= wait_seconds <= 120, "invalid_wait_seconds")
    with TemporaryDirectory(prefix="daf-merge-task-") as directory:
        repo, state = task.verify_inputs(Path(directory))
        journal = Journal(task.root)
        journal.record("binding", {**task.identity, "routes_sha256": routes.binding})
        base, candidate = task.scope["base"], task.scope["proposed"]
        current = routes.main_ref()
        if current == candidate:
            return landed(task, journal, repo, state)
        require(current == base, "base_moved")
        require(journal.get("landed") is None, "main_reverted_after_publication")
        task.approval_at(gate.clock())

        reserve = {"approval_sha256": task.identity["approval_sha256"], "candidate": candidate}
        if journal.get("dispatch") is None:
            require(routes.observe() is None, "unreserved_native_run_present")
            require(routes.main_ref() == base, "base_moved")
            if journal.record("dispatch", reserve):
                try:
                    routes.dispatch()
                except Refused as error:
                    journal.record("dispatch_interruption", reserve)
                    if str(error) == "homeci_capacity_busy":
                        raise
        require(journal.get("dispatch") == reserve, "dispatch_reservation_changed")
        observed = journal.get("observation")
        deadline = time.monotonic() + wait_seconds
        tried_recovery = False
        while observed is None:
            observed = routes.observe()
            if observed is not None:
                task.observation(observed, gate.clock())
                journal.record("observation", observed)
                break
            if not tried_recovery:
                routes.recover_export()
                tried_recovery = True
                continue
            if time.monotonic() >= deadline:
                return {"state": "pending", "reason": "original_homeci_run_not_yet_observed"}
            time.sleep(min(1, max(0, deadline - time.monotonic())))

        # Materialize only the verified signed statement for the separate collector and server.
        when = gate.clock()
        readback = task.observation(observed, when)
        observation_path = local_path(task.root / "observation.json")
        materialize_observation(observation_path, canonical(readback).encode())
        if not task.receipt.exists():
            routes.collect()
        verified_at = gate.clock()
        decision = accepted(task, journal, repo, state, when=verified_at)
        current = routes.main_ref()
        if current == candidate:
            return landed(task, journal, repo, state)
        require(current == base, "base_moved")
        require(routes.admit() == decision, "server_admission_decision_changed")
        existing = journal.get("publication")
        if existing is None:
            journal.record(
                "publication", {"verified_at": gate.stamp(verified_at), "decision": decision}
            )
        else:
            require(existing["decision"] == decision, "retained_publication_decision_changed")
        current = routes.main_ref()
        if current == candidate:
            return landed(task, journal, repo, state)
        require(current == base, "base_moved")
        try:
            routes.publish(repo, base, candidate)
        except Refused:
            journal.record("publication_interruption", reserve)
        current = routes.main_ref()
        if current == candidate:
            return landed(task, journal, repo, state)
        require(current == base, "base_moved")
        return {"state": "pending", "reason": "publication_not_yet_observed"}


def admit(task, repository, state):
    """Trusted server-side entry point. Never expose it over Git or to the publisher."""
    require(gate.active_policy(state) == task.policy, "policy_changed")
    observed = read_document(task.root / "observation.json")
    decision = gate.verify_proposal(
        repository,
        state,
        task.proposal,
        task.approval,
        task.receipt,
        task.producer,
        homeci_readback=observed,
    )
    gate.retain_decision(state, decision)
    return decision


def standing_relay_status(scope, verdict, *, publication=None):
    """Project the operator outcome without exporting the journal or receipt."""
    state = verdict["state"]
    evidence = verdict if state == "landed" else publication or {}
    run = {key: str(evidence[key]) for key in ("run_id", "job_id") if key in evidence}
    if "run_attempt" in evidence:
        run["run_attempt"] = evidence["run_attempt"]
    return {
        "schema_version": 1,
        "kind": "standing-relay",
        "repository": scope["repository"],
        "candidate_sha": scope["candidate"],
        "state": state,
        **({"reason": verdict["reason"]} if "reason" in verdict else {}),
        **({"main": verdict["main"]} if state == "landed" else {}),
        **run,
    }


def retain_standing_relay_status(path, task, verdict):
    path = local_path(path)
    if path.exists():
        previous = read_document(path)
        require(
            isinstance(previous, dict) and previous.get("kind") == "standing-relay",
            "standing_relay_status_path_occupied",
        )
    publication = None
    if verdict.get("reason") == "publication_not_yet_observed":
        publication = Journal(task.root).get("publication")["decision"]["homeci_evidence"]
    item = standing_relay_status(task.scope, verdict, publication=publication)
    write_atomic(path, canonical(item).encode(), mode=0o640)


OPERATOR_ERRORS = (OSError, ValueError, TypeError, KeyError, sqlite3.Error)


def refusal(error):
    return {
        "state": "refused",
        "reason": str(error) if isinstance(error, Refused) else "merge_operator_unavailable",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run, server = (actions.add_parser(name) for name in ("run", "admit"))
    for action in (run, server):
        action.add_argument("--private", required=True, type=Path)
        action.add_argument("--packet-sha256", required=True)
    run.add_argument("--wait-seconds", type=int, default=30)
    run.add_argument("--status-file", type=Path, help="write a read-only Mission Control outcome")
    for name in ("repository", "state"):
        server.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        require(sys.platform == "linux", "linux_operator_required")
        os.umask(0o077)
        task = Task(args.private, args.packet_sha256)
        if args.action == "run":
            # Local writers serialize collection and publication. Durable intents survive an exit.
            import fcntl

            with local_path(task.root / "operator.lock").open("a") as advisory:
                try:
                    fcntl.flock(advisory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise Refused("merge_operator_busy") from error
                try:
                    verdict = execute(
                        task,
                        Routes(task.root / "routes.json", task.root),
                        wait_seconds=args.wait_seconds,
                    )
                except OPERATOR_ERRORS as error:
                    verdict = refusal(error)
                if args.status_file:
                    try:
                        retain_standing_relay_status(args.status_file, task, verdict)
                    except OPERATOR_ERRORS:
                        print("Standing relay status file could not be written.", file=sys.stderr)
        else:
            verdict = admit(task, args.repository, args.state)
    except OPERATOR_ERRORS as error:
        verdict = refusal(error)
    print(canonical(verdict))
    return {"refused": 1, "pending": 2}.get(verdict.get("state"), 0)


if __name__ == "__main__":
    sys.exit(main())
