"""Run one approved documentation test and export a signed native HomeCI run record."""

import argparse
import base64
import hashlib
import os
import re
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent / "src")]

import repository_merge_gate as gate  # noqa: E402
from collect_homeci_merge_receipt import local_signer, sync_directory  # noqa: E402
from disposable_git_server import git_environment  # noqa: E402
from homeci_merge_evidence import (  # noqa: E402
    KIND,
    OBSERVATION_DOMAIN,
    PROFILE,
    expected_observation,
    verify_observation,
)
from victoria_receipt import byte_digest, trusted_producer  # noqa: E402

from daf.contract import Refused, canonical, keys, require  # noqa: E402
from daf.receipt_bridge import read_bytes, read_document  # noqa: E402

WORKFLOW = "daf-disposable-docs-v1"
RUNNER = "home-ci-01"
TRUSTED_TEST = "scripts/check_merge_gate_document.py"
CAPACITY_LOCK = Path("/run/homeci-capacity/job.lock")


def definition_revision(manifest):
    content = canonical(manifest).encode()
    return hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()  # noqa: S324


def definition(root, manifest, policy):
    manifest = keys(manifest, {"workflow", "source_sha256"})
    sources = manifest["source_sha256"]
    require(
        manifest["workflow"] == WORKFLOW
        and policy["homeci_workflow"] == WORKFLOW
        and definition_revision(manifest) == policy["workflow_revision"]
        and isinstance(sources, dict)
        and TRUSTED_TEST in sources,
        "homeci_definition_changed",
    )
    for relative, expected in sources.items():
        path = root / relative
        require(
            path.resolve().is_relative_to(root) and not path.is_symlink(),
            "homeci_definition_changed",
        )
        require(byte_digest(read_bytes(path)) == expected, "homeci_definition_changed")
    test = read_bytes(root / TRUSTED_TEST)
    require(byte_digest(test) == policy["trusted_test_sha256"], "trusted_test_changed")
    return test


def run_isolated(unit, arguments, payload):
    properties = {
        "DynamicUser": "yes",
        "PrivateNetwork": "yes",
        "PrivateTmp": "yes",
        "PrivateDevices": "yes",
        "ProtectHome": "yes",
        "ProtectSystem": "strict",
        "NoNewPrivileges": "yes",
        "CapabilityBoundingSet": "",
        "RestrictAddressFamilies": "AF_UNIX",
        "WorkingDirectory": "/tmp",  # noqa: S108 - the service has its own PrivateTmp
        "RuntimeMaxSec": "15s",
        "MemoryMax": "128M",
        "TasksMax": "16",
    }
    return subprocess.run(
        [
            "/usr/bin/systemd-run",
            "--system",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--unit",
            unit,
            *(f"--property={name}={value}" for name, value in properties.items()),
            "--",
            *arguments,
        ],
        input=payload,
        capture_output=True,
        timeout=35,
        check=False,
    )


def run_step(unit, trusted_test, document):
    return run_isolated(
        unit, ["/usr/bin/python3", "-I", "-B", "-c", trusted_test.decode()], document
    )


def write_record(path, document, mode=0o600):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(canonical(document).encode())
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        # A second reader or recovery process cannot replace an existing record.
        os.link(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def test_once(root, scope, policy, effective, document, trusted_test, *, execute=run_step):
    slot = root / "attempt-1"
    seal = effective[2]
    run_id = int(seal[:15], 16) + 1
    job_id = int(seal[15:30], 16) + 1
    unit = f"daf-merge-{run_id}.service"
    assignment = {
        "run_id": run_id,
        "run_attempt": 1,
        "job_id": job_id,
        "unit": unit,
        "scope": scope,
        "approval_sha256": seal,
    }
    try:
        slot.mkdir(mode=0o700)
    except FileExistsError:
        raise Refused("homeci_run_already_reserved") from None
    sync_directory(root)
    write_record(slot / "reservation.json", assignment)
    result = execute(unit, trusted_test, document)
    completed = gate.clock()
    identity = {
        "schema_version": 1,
        "kind": KIND,
        **{
            name: assignment[name]
            for name in ("run_id", "run_attempt", "job_id", "scope", "approval_sha256")
        },
        "workflow": WORKFLOW,
        "workflow_revision": policy["workflow_revision"],
        "runner": RUNNER,
        "result": "passed" if result.returncode == 0 else "failed",
        "checkout_commit": scope["proposed"],
        "checkout_blob_sha256": byte_digest(document),
        "completed_at": gate.stamp(completed),
    }
    write_record(
        slot / "run.json",
        {
            "identity": identity,
            "unit": unit,
            "checkout_kind": "exact Git object read from a verified bundle",
            "test_exit": result.returncode,
            "stdout_sha256": byte_digest(result.stdout),
            "stderr_sha256": byte_digest(result.stderr),
        },
    )


def signed_export(slot, scope, policy, effective, observer_pem, producer_pem, sign):
    assignment = read_document(slot / "reservation.json")
    record = read_document(slot / "run.json")
    identity = record["identity"]
    require(
        all(
            canonical(assignment[name]) == canonical(identity[name])
            for name in (
                "scope",
                "approval_sha256",
                "run_id",
                "run_attempt",
                "job_id",
            )
        )
        and assignment["unit"] == record["unit"]
        and record["test_exit"] == 0
        and identity["result"] == "passed"
        and identity["checkout_blob_sha256"] == scope["candidate_blob_sha256"],
        "homeci_original_run_not_passing",
    )
    _, completed = expected_observation(identity, scope, policy, effective)
    require(effective[0] <= completed < effective[1], "homeci_original_run_outside_approval")
    observation = {
        "public_key_pem": observer_pem.decode("ascii"),
        "statement": identity,
        "signature": base64.b64encode(
            sign(OBSERVATION_DOMAIN + canonical(identity).encode())
        ).decode("ascii"),
    }
    verify_observation(observation, scope, policy, effective, producer_pem)
    return {"observation": observation, "native_run": record}


def export_original(store, export, scope, policy, effective, observer, producer, sign):
    original = signed_export(
        store / "attempt-1", scope, policy, effective, observer, producer, sign
    )
    try:
        write_record(export, original, mode=0o444)
    except FileExistsError:
        require(read_bytes(export) == canonical(original).encode(), "homeci_export_changed")
    return original


def read_checkout(bundle, policy, proposal, repo):
    refs = (gate.MAIN, proposal["candidate_ref"])
    require(gate.FEATURE.fullmatch(refs[1]), "invalid_feature_ref")
    env = {**git_environment(), "HOME": str(repo)}
    for arguments in (
        ["init", "--bare", "--template=", str(repo)],
        [
            "--git-dir",
            str(repo),
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            str(bundle.resolve(strict=True)),
            *(f"{ref}:{ref}" for ref in refs),
        ],
    ):
        result = subprocess.run(
            ["git", *arguments], env=env, capture_output=True, timeout=15, check=False
        )
        require(result.returncode == 0, "homeci_bundle_unavailable")
    scope = gate.build_scope(repo, policy, **proposal)
    return scope, gate.document_bytes(repo, scope["proposed"], scope["path"])


def check_custody(root):
    properties = root.stat()
    require(
        root.absolute() == root.resolve(strict=True)
        and properties.st_uid == os.geteuid()
        and stat.S_IMODE(properties.st_mode) == 0o700,
        "homeci_run_store_not_private",
    )


def check_export_parent(export):
    parent = export.parent
    require(
        parent.resolve(strict=True) == parent.absolute()
        and parent.stat().st_uid == os.geteuid()
        and stat.S_IMODE(parent.stat().st_mode) == 0o755,
        "homeci_export_store_untrusted",
    )


@contextmanager
def capacity(enabled):
    if not enabled:
        yield
        return
    import fcntl
    import grp

    fd = os.open(CAPACITY_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and info.st_gid == grp.getgrnam("homeci-capacity").gr_gid
            and stat.S_IMODE(info.st_mode) == 0o660,
            "homeci_capacity_lock_untrusted",
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("homeci_capacity_busy") from None
        yield
    finally:
        os.close(fd)


def prepare_inputs(args):
    check_custody(args.store)
    check_export_parent(args.export)
    policy = gate.active_policy(args.state)
    require(policy["profile"] == PROFILE and policy["runner"] == RUNNER, "invalid_merge_policy")
    definition_root = Path(__file__).resolve().parents[1]
    if args.action == "validate":
        # A validation-only deployment may examine the preceding pinned native definition.
        definition_root = args.definition.resolve(strict=True).parent
    trusted_test = definition(definition_root, read_document(args.definition), policy)
    proposal = keys(
        read_document(args.proposal), {"base", "candidate", "candidate_ref", "proposed"}
    )
    with TemporaryDirectory(prefix="daf-homeci-git-") as temporary:
        scope, document = read_checkout(args.bundle, policy, proposal, Path(temporary))
    effective = gate.approval_window(
        read_document(args.approval), scope, policy["approver_key_sha256"], gate.clock()
    )
    observer_pem = read_bytes(args.observer_public_key)
    producer_pem = read_bytes(args.producer_public_key)
    observer = trusted_producer(observer_pem, policy["observation_key_sha256"], effective[3])
    producer = trusted_producer(producer_pem, policy["producer_key_sha256"], effective[3])
    require(observer != producer, "homeci_signers_not_independent")
    return policy, scope, document, effective, trusted_test, observer_pem, producer_pem


def execute(args):
    validation = args.action == "validate"
    with capacity(args.use_capacity_lock or validation):
        policy, scope, document, effective, trusted, observer, producer = prepare_inputs(args)
        if validation:
            require(not (args.store / "attempt-1").exists(), "homeci_run_already_reserved")
            require(not args.export.exists(), "homeci_original_export_already_present")
            return {
                "state": "validated",
                "candidate": scope["candidate"],
                "policy_sha256": scope["policy_sha256"],
                "approval_sha256": effective[2],
                "definition_revision": policy["workflow_revision"],
            }
        if args.action == "run":
            test_once(args.store, scope, policy, effective, document, trusted)
        export = export_original(
            args.store,
            args.export,
            scope,
            policy,
            effective,
            observer,
            producer,
            lambda message: local_signer(args.observer_key, message),
        )
        return {"state": "export_ready", "run": export["observation"]["statement"]["run_id"]}


def emit(args, diagnostic, *, stdout=None, stderr=None):
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        result = execute(args)
        status, reason = 0, None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        candidate = str(error) if isinstance(error, Refused) else ""
        reason = (
            candidate
            if re.fullmatch(r"[a-z][a-z0-9_]{0,80}", candidate)
            else "homeci_run_unavailable"
        )
        status = 75 if reason == "homeci_capacity_busy" else 1
        result = {"state": "refused"}
    account = os.environ.get("SUDO_USER", "")
    record = {
        "schema_version": 1,
        "action": args.action,
        "launcher_account": account if re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", account) else None,
        "effective_uid": os.geteuid(),
        "completed_at": gate.stamp(gate.clock()),
        "exit_status": status,
        "refusal": reason,
        **result,
    }
    if diagnostic:
        write_record(diagnostic, record, mode=0o444)
    if reason:
        print(reason, file=stderr, flush=True)
    else:
        print(canonical(result), file=stdout, flush=True)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "recover-export", "validate"))
    for name in (
        "bundle",
        "state",
        "proposal",
        "approval",
        "definition",
        "observer-key",
        "observer-public-key",
        "producer-public-key",
        "store",
        "export",
    ):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--use-capacity-lock", action="store_true")
    parser.add_argument("--record-diagnostics", action="store_true")
    parser.add_argument("--diagnostic-dir", type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0 or socket.gethostname().split(".")[0] != RUNNER:
        parser.error("Use the reviewed native launcher under guest admin on home-ci-01")
    try:
        diagnostic = None
        if args.action == "validate" or args.record_diagnostics:
            directory = args.diagnostic_dir or args.export.parent
            diagnostic = directory / f"{args.action}-diagnostic.json"
            check_export_parent(diagnostic)
            if diagnostic.exists():
                previous = read_document(diagnostic)
                if args.action == "validate":
                    print(canonical(previous), flush=True)
                    return previous["exit_status"]
                require(False, "homeci_launcher_diagnostic_exists")
        return emit(args, diagnostic)
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(
            str(error) if isinstance(error, Refused) else "homeci_run_unavailable", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
