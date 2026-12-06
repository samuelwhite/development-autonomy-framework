"""Use synthetic seals and native records with the real local HTTPS merge gate."""

import base64
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import homeci_disposable_job as native  # noqa: E402
import homeci_disposable_relay as relay  # noqa: E402
import repository_merge_gate as gate  # noqa: E402
from collect_homeci_merge_receipt import collect  # noqa: E402
from disposable_git_server import running_server  # noqa: E402
from homeci_disposable_relay_client import relay_request  # noqa: E402
from live_repository_merge import Journal, Routes, Task, execute, raw_hash  # noqa: E402
from rehearse_homeci_merge_receipt import TEST_FILE, install_policy  # noqa: E402
from rehearse_repository_merge_gate import Fixture, crypto, openssl_path, sign  # noqa: E402

from daf.contract import Refused, canonical, digest  # noqa: E402


class LostReply(BaseException):
    """Simulate a stopped operator process after one request was accepted."""


class FixtureRoutes(Routes):
    def __init__(self, task, service, git_server, fixture, *, lost=False):
        self.task, self.service, self.git_server, self.fixture = task, service, git_server, fixture
        self.lost = lost
        self.dispatch_count = 0
        secret = task.root / "publisher-secret"
        secret.write_text(git_server.secrets["publisher"], encoding="ascii")
        routes = task.root / "routes.json"
        routes.write_text(
            canonical(
                {
                    "commands": dict.fromkeys(
                        Routes.OPERATIONS | {"recover_export"}, [sys.executable]
                    ),
                    "https_url": git_server.url,
                    "tls_ca": str(fixture.cert),
                    "publisher_secret": str(secret),
                    "readback_missing_path": relay.MISSING_EXPORT,
                }
            ),
            encoding="utf-8",
        )
        super().__init__(routes, task.root)

    def command(self, name):
        action, role = {
            "dispatch": ("run", "dispatch"),
            "readback": ("read-original", "readback"),
            "recover_export": ("recover-original", "readback"),
        }[name]
        request = relay_request(self.task, action)
        try:
            if name == "dispatch":
                self.dispatch_count += 1
            response = self.service.handle(role, request)
        except (Refused, OSError) as error:
            if self.lost and name == "dispatch":
                raise LostReply from error
            reason = relay.refusal(error)
            if reason == "homeci_original_missing":
                reason = f"{relay.MISSING_EXPORT}: No such file or directory"
            return subprocess.CompletedProcess(
                [name], relay.status(relay.refusal(error)), b"", reason.encode()
            )
        return subprocess.CompletedProcess([name], 0, canonical(response).encode(), b"")

    def collect(self):
        task, f = self.task, self.fixture
        mirror = task.root / "collector.git"
        native.read_checkout(task.bundle, f.policy, task.proposal, mirror)
        _, files = collect(
            mirror,
            f.state,
            task.proposal,
            task.approval,
            json.loads((task.root / "observation.json").read_bytes()),
            TEST_FILE.read_bytes(),
            f.producer_public,
            lambda message: sign(f.producer, message, f.root),
            now=gate.clock(),
        )
        task.receipt.mkdir()
        for name, content in files.items():
            (task.receipt / name).write_bytes(content)

    def admit(self):
        task = self.task
        return self.git_server.admit(
            task.proposal,
            task.approval,
            task.receipt,
            self.fixture.producer_public,
            homeci_readback=json.loads((task.root / "observation.json").read_bytes()),
        )


@pytest.fixture
def qualification(tmp_path, monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setenv("PATH", str(openssl_path().parent) + os.pathsep + os.environ["PATH"])
        # The fixture uses Windows files. The production entry point requires Linux custody.
        monkeypatch.setattr(native, "sync_directory", lambda _path: None)
        monkeypatch.setattr(relay, "sync_directory", lambda _path: None)
        monkeypatch.setattr(os, "fchmod", lambda _fd, _mode: None, raising=False)
    fixture = Fixture(tmp_path)
    fixture.repo = fixture.repo.rename(fixture.repo.with_name("disposable-documentation.git"))
    observer = install_policy(fixture, TEST_FILE.read_bytes())
    (fixture.state / "scripts").mkdir()
    shutil.copyfile(TEST_FILE, fixture.state / native.TRUSTED_TEST)
    manifest = {
        "workflow": native.WORKFLOW,
        "source_sha256": {native.TRUSTED_TEST: raw_hash(TEST_FILE.read_bytes())},
    }
    fixture.policy.update(
        runner=native.RUNNER,
        homeci_workflow=native.WORKFLOW,
        workflow_revision=native.definition_revision(manifest),
    )
    fixture.policy_file.write_text(canonical(fixture.policy), encoding="utf-8")
    (fixture.state / "definition.json").write_text(canonical(manifest), encoding="utf-8")
    (fixture.state / "observer.pem").write_bytes(crypto("pkey", "-in", observer, "-pubout"))
    (fixture.state / "collector.pem").write_bytes(fixture.producer_public)
    store = fixture.root / "relay"
    store.mkdir()
    monkeypatch.setattr(
        relay, "local_signer", lambda key, message: sign(key, message, fixture.root)
    )
    monkeypatch.setattr(
        native,
        "capacity",
        lambda enabled: nullcontext() if enabled else pytest.fail("lock bypassed"),
    )
    starts = []

    def run_test(unit, code, document):
        starts.append(unit)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", code.decode()],
            input=document,
            capture_output=True,
            timeout=15,
            check=False,
        )

    test_once = native.test_once
    monkeypatch.setattr(native, "test_once", lambda *args: test_once(*args, execute=run_test))
    return fixture, store, observer, starts


def make_task(f, server, name, read_key):
    proposal = f.candidate(server, name)
    approval = f.approve(proposal)
    directory = f.root / name
    directory.mkdir()
    bundle = directory / "candidate.bundle"
    f.git("update-ref", gate.MAIN, proposal["base"])
    f.git("update-ref", proposal["candidate_ref"], proposal["candidate"])
    f.git("bundle", "create", str(bundle), gate.MAIN, proposal["candidate_ref"])
    (directory / "approval.json").write_bytes(canonical(approval).encode())
    (directory / "collector.pem").write_bytes(f.producer_public)
    (directory / "relay-read-key").write_text(read_key, encoding="ascii")
    packet = {
        "runner": native.RUNNER,
        "maximum_runs": 1,
        "reruns": 0,
        "scope": approval["statement"]["scope"],
        "policy": f.policy,
        "definition": {
            "definition_revision": f.policy["workflow_revision"],
            "bundle_sha256": raw_hash(bundle.read_bytes()),
        },
    }
    (directory / "approval-packet.json").write_bytes(canonical(packet).encode())
    return Task(directory, digest(packet))


def test_reusable_relay_recovers_and_lands_two_sealed_tasks(qualification, monkeypatch):
    f, store, observer, starts = qualification
    service = relay.Relay(f.state, store, observer, inspect=relay.inspect_checkout)
    with running_server(f.repo, f.state, f.cert, f.tls_key) as server:
        first = make_task(f, server, "first-change", "a" * 64)
        with monkeypatch.context() as patch:

            def unexported(*_):
                raise OSError("simulated interruption before export")

            patch.setattr(service, "export", unexported)
            routes = FixtureRoutes(first, service, server, f, lost=True)
            assert (
                service.handle("dispatch", relay_request(first, "validate"))["state"] == "validated"
            )
            assert not list(store.iterdir())
            with pytest.raises(LostReply):
                execute(first, routes, wait_seconds=0)
            assert routes.dispatch_count == 1 and f.main() == first.scope["base"]
        seal = first.identity["approval_sha256"]
        assert Journal(first.root).get("dispatch") is not None
        assert not (store / seal / "original.json").exists()
        restarted = relay.Relay(f.state, store, observer, inspect=relay.inspect_checkout)
        routes = FixtureRoutes(first, restarted, server, f)
        landed = execute(first, routes, wait_seconds=0)
        assert landed["state"] == "landed" and routes.dispatch_count == 0
        original = restarted.handle("readback", relay_request(first, "read-original"))
        identity = original["observation"]["statement"]
        signed = json.loads((first.receipt / "producer.json").read_bytes())["identity"]
        assert f.main() == signed["checkout_commit"] == identity["checkout_commit"]
        assert landed["run_id"] == identity["run_id"] and identity["run_attempt"] == 1
        with pytest.raises(Refused, match="homeci_run_already_reserved"):
            restarted.handle("dispatch", relay_request(first, "run"))

        f.base = f.main()
        second = make_task(f, server, "second-change", "b" * 64)
        misdirected = {**relay_request(first, "read-original"), "read_key": "b" * 64}
        with pytest.raises(Refused, match="homeci_relay_readback_denied"):
            restarted.handle("readback", misdirected)
        wrong_role = relay_request(second, "run")
        with pytest.raises(Refused, match="homeci_relay_action_refused"):
            restarted.handle("readback", wrong_role)
        routes = FixtureRoutes(second, restarted, server, f)
        verdict = execute(second, routes, wait_seconds=0)
        assert verdict["state"] == "landed" and routes.dispatch_count == 1
        assert f.main() == second.scope["candidate"]
        assert len(starts) == len(set(starts)) == len(list(store.iterdir())) == 2
        assert Journal(first.root).get("dispatch") != Journal(second.root).get("dispatch")


def test_scope_and_signature_refused_before_slot_allocation(qualification):
    f, store, observer, starts = qualification
    service = relay.Relay(f.state, store, observer, inspect=relay.inspect_checkout)
    with running_server(f.repo, f.state, f.cert, f.tls_key) as server:
        first = make_task(f, server, "first-change", "a" * 64)
        second = make_task(f, server, "second-change", "b" * 64)
        request = relay_request(first, "run")
        for field, value in {
            "repository": "another-repository",
            "target_ref": "refs/heads/other",
            "path": "docs/something-else.md",
            "trusted_test_sha256": "a" * 64,
        }.items():
            approval = request["approval"]
            statement = {**approval["statement"], "scope": {**first.scope, field: value}}
            signature = sign(
                f.approver, gate.APPROVAL_DOMAIN + canonical(statement).encode(), f.root
            )
            forged_scope = {
                **approval,
                "statement": statement,
                "signature": base64.b64encode(signature).decode(),
            }
            with pytest.raises(Refused, match="homeci_relay_scope_refused"):
                service.handle("dispatch", {**request, "approval": forged_scope})
        bad_approval = {**request["approval"], "signature": base64.b64encode(b"invalid").decode()}
        with pytest.raises(Refused, match="approval_invalid"):
            service.handle("dispatch", {**request, "approval": bad_approval})
        with pytest.raises(Refused, match="homeci_bundle_unavailable"):
            service.handle(
                "dispatch", {**request, "bundle": relay_request(second, "run")["bundle"]}
            )
        assert not starts and not list(store.iterdir()) and f.main() == first.scope["base"]


def test_capacity_refusal_is_retained_and_cannot_be_replayed(qualification, monkeypatch):
    f, store, observer, starts = qualification
    service = relay.Relay(f.state, store, observer, inspect=relay.inspect_checkout)
    with running_server(f.repo, f.state, f.cert, f.tls_key) as server:
        task = make_task(f, server, "capacity-change", "a" * 64)

        def busy(_enabled):
            raise Refused("homeci_capacity_busy")

        monkeypatch.setattr(native, "capacity", busy)
        assert (store / task.identity["approval_sha256"]).exists() is False
        with pytest.raises(Refused, match="homeci_capacity_busy"):
            service.handle("dispatch", relay_request(task, "run"))
        record = service.handle("readback", relay_request(task, "read-diagnostic"))
        assert record["exit_status"] == 75 and record["refusal"] == "homeci_capacity_busy"
        with pytest.raises(Refused, match="homeci_run_already_reserved"):
            service.handle("dispatch", relay_request(task, "run"))
        assert not starts and f.main() == task.scope["base"]


def test_wire_refuses_duplicate_fields():
    with pytest.raises(Refused, match="invalid_relay_request"):
        relay.read_request(io.BytesIO(b'{"action":"validate","action":"run"}'))
