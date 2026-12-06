"""Admit independently sealed disposable tasks through two fixed HomeCI routes."""

import argparse
import base64
import hmac
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent / "src")]

import homeci_disposable_job as native  # noqa: E402
import repository_merge_gate as gate  # noqa: E402
from collect_homeci_merge_receipt import local_signer, sync_directory  # noqa: E402
from homeci_merge_evidence import DOCUMENT, PROFILE, REPOSITORY  # noqa: E402
from victoria_receipt import byte_digest, trusted_producer  # noqa: E402

from daf.contract import Refused, canonical, digest, keys, require, sha  # noqa: E402
from daf.receipt_bridge import read_document  # noqa: E402
from daf.supervised_handoff import MAX_BYTES  # noqa: E402

ROLES = {
    "dispatch": {"validate", "run"},
    "readback": {"read-original", "recover-original", "read-diagnostic"},
}
MISSING_EXPORT = "/homeci-disposable-relay/original.json"
MAX_REQUEST = 4 * 1024 * 1024
PROPOSAL_FIELDS = ("base", "candidate", "candidate_ref", "proposed")
EXPECTED_FAILURES = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RecursionError,
    subprocess.SubprocessError,
)


def read_request(stream):
    raw = stream.read(MAX_REQUEST + 1)
    require(0 < len(raw) <= MAX_REQUEST, "homeci_relay_request_size")
    request = json.loads(raw)
    require(
        isinstance(request, dict) and raw == canonical(request).encode(), "invalid_relay_request"
    )
    return request


def inspect_checkout(request):
    """Run inside the same restricted systemd environment as the native test."""
    bundle = base64.b64decode(request["bundle"], validate=True)
    require(0 < len(bundle) <= MAX_BYTES, "homeci_relay_bundle_size")
    with TemporaryDirectory(prefix="daf-homeci-checkout-") as directory:
        scratch = Path(directory)
        path = scratch / "candidate.bundle"
        path.write_bytes(bundle)
        scope, document = native.read_checkout(
            path, request["policy"], request["proposal"], scratch / "candidate.git"
        )
    return {"scope": scope, "document": base64.b64encode(document).decode("ascii")}


def isolated_checkout(request):
    result = native.run_isolated(
        f"daf-checkout-{os.urandom(8).hex()}.service",
        ["/usr/bin/python3", "-I", "-B", str(Path(__file__).resolve()), "--inspect-checkout"],
        canonical(request).encode(),
    )
    if result.returncode:
        reason = result.stderr.strip().decode("ascii", errors="replace")
        if reason in {
            "base_moved",
            "candidate_moved",
            "fast_forward_required",
            "invalid_feature_ref",
            "one_document_change_required",
        }:
            raise Refused(reason)
        raise Refused("homeci_bundle_unavailable")
    require(len(result.stdout) <= MAX_REQUEST, "homeci_bundle_unavailable")
    return json.loads(result.stdout)


class Relay:
    """Use only host-owned policy, definition, keys and task storage."""

    def __init__(self, state, store, observer_key, *, inspect=isolated_checkout):
        self.store, self.observer_key, self.inspect = store, observer_key, inspect
        self.policy = gate.active_policy(state)
        require(
            (
                self.policy["profile"],
                self.policy["repository"],
                self.policy["target_ref"],
                self.policy["path"],
                self.policy["runner"],
            )
            == (PROFILE, REPOSITORY, gate.MAIN, DOCUMENT, native.RUNNER),
            "invalid_merge_policy",
        )
        self.test = native.definition(state, read_document(state / "definition.json"), self.policy)
        self.observer = native.read_bytes(state / "observer.pem")
        self.producer = native.read_bytes(state / "collector.pem")

    def approved(self, envelope):
        scope = envelope["statement"]["scope"]
        expected = {
            "repository": REPOSITORY,
            "target_ref": gate.MAIN,
            "path": DOCUMENT,
            "policy_sha256": digest(self.policy),
            "trusted_test_sha256": self.policy["trusted_test_sha256"],
        }
        require(
            isinstance(scope, dict)
            and all(scope.get(name) == value for name, value in expected.items()),
            "homeci_relay_scope_refused",
        )
        effective = gate.approval_window(
            envelope, scope, self.policy["approver_key_sha256"], gate.clock()
        )
        observer = trusted_producer(
            self.observer, self.policy["observation_key_sha256"], effective[3]
        )
        producer = trusted_producer(self.producer, self.policy["producer_key_sha256"], effective[3])
        require(observer != producer, "homeci_signers_not_independent")
        return scope, effective

    def submit(self, request):
        request = keys(request, {"action", "approval", "read_key", "bundle"})
        scope, effective = self.approved(request["approval"])
        token = byte_digest(bytes.fromhex(sha(request["read_key"])))
        slot = self.store / effective[2]
        require(not slot.exists(), "homeci_run_already_reserved")
        require(isinstance(request["bundle"], str), "invalid_relay_request")
        verified = self.inspect(
            {
                "bundle": request["bundle"],
                "policy": self.policy,
                "proposal": {name: scope[name] for name in PROPOSAL_FIELDS},
            }
        )
        document = base64.b64decode(verified["document"], validate=True)
        require(
            verified["scope"] == scope and byte_digest(document) == scope["candidate_blob_sha256"],
            "homeci_checkout_mismatch",
        )
        if request["action"] == "validate":
            with native.capacity(True):
                require(not slot.exists(), "homeci_run_already_reserved")
                return {"state": "validated", "approval_sha256": effective[2]}
        self.reserve(slot, request["approval"], token)
        with self.record_launch(slot):
            with native.capacity(True):
                # Check the seal again at the launch boundary after checkout and reservation.
                scope, effective = self.approved(request["approval"])
                native.test_once(slot, scope, self.policy, effective, document, self.test)
            original = self.export(slot, scope, effective)
        return {"state": "export_ready", "run": original["observation"]["statement"]["run_id"]}

    def reserve(self, slot, approval, token):
        staging = Path(mkdtemp(prefix=".admission-", dir=self.store))
        try:
            native.write_record(staging / "binding.json", {"approval": approval, "token": token})
            try:
                # A committed slot is nonempty. Renaming cannot replace it, even in a race.
                staging.rename(slot)
            except OSError:
                require(not slot.exists(), "homeci_run_already_reserved")
                raise
            sync_directory(self.store)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def export(self, slot, scope, effective):
        return native.export_original(
            slot,
            slot / "original.json",
            scope,
            self.policy,
            effective,
            self.observer,
            self.producer,
            lambda message: local_signer(self.observer_key, message),
        )

    def readback(self, request):
        request = keys(request, {"action", "approval_sha256", "read_key"})
        slot = self.store / sha(request["approval_sha256"])
        token = byte_digest(bytes.fromhex(sha(request["read_key"])))
        if not slot.exists():
            raise Refused("homeci_original_missing")
        binding = read_document(slot / "binding.json")
        require(hmac.compare_digest(binding["token"], token), "homeci_relay_readback_denied")
        if request["action"] == "read-diagnostic":
            path = slot / "run-diagnostic.json"
            require(path.exists(), "homeci_launcher_diagnostic_missing")
            return read_document(path)
        original = slot / "original.json"
        if original.exists():
            return read_document(original)
        if request["action"] == "read-original":
            raise Refused("homeci_original_missing")
        require((slot / "attempt-1" / "run.json").exists(), "homeci_original_not_ready")
        scope, effective = self.approved(binding["approval"])
        require(effective[2] == slot.name, "homeci_relay_slot_mismatch")
        return self.export(slot, scope, effective)

    @staticmethod
    @contextmanager
    def record_launch(slot):
        try:
            yield
        except EXPECTED_FAILURES as error:
            retain_launch(slot, refusal(error))
            raise
        else:
            retain_launch(slot, None)

    def handle(self, role, request):
        require(request.get("action") in ROLES[role], "homeci_relay_action_refused")
        if role == "dispatch":
            return self.submit(request)
        return self.readback(request)


def refusal(error):
    reason = str(error) if isinstance(error, Refused) else ""
    if re.fullmatch(r"[a-z][a-z0-9_]{0,80}", reason):
        return reason
    return "homeci_relay_unavailable"


def status(reason):
    if reason == "homeci_capacity_busy":
        return 75
    return int(reason is not None)


def retain_launch(slot, reason):
    native.write_record(
        slot / "run-diagnostic.json",
        {
            "action": "run",
            "approval_sha256": slot.name,
            "completed_at": gate.stamp(gate.clock()),
            "exit_status": status(reason),
            "refusal": reason,
        },
    )


def error_reply(error):
    reason = refusal(error)
    detail = (
        f"{MISSING_EXPORT}: No such file or directory"
        if reason == "homeci_original_missing"
        else reason
    )
    print(detail, file=sys.stderr, flush=True)
    return status(reason)


def check_installation(state, store):
    for path in (state, *state.parents, *store.parents):
        info = path.stat()
        require(
            path.resolve(strict=True) == path.absolute()
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == 0
            and not info.st_mode & 0o022,
            "homeci_relay_state_untrusted",
        )
    for name in ("policy.json", "definition.json", "observer.pem", "collector.pem"):
        path = state / name
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "homeci_relay_state_untrusted",
        )
    native.check_custody(store)


def main():
    if sys.argv[1:] == ["--inspect-checkout"]:
        try:
            print(canonical(inspect_checkout(read_request(sys.stdin.buffer))))
            return 0
        except EXPECTED_FAILURES as error:
            return error_reply(error)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--observer-key", required=True, type=Path)
    args = parser.parse_args()
    if (
        sys.platform != "linux"
        or os.geteuid() != 0
        or socket.gethostname().split(".")[0] != native.RUNNER
    ):
        parser.error("Use the reviewed fixed relay on home-ci-01")
    try:
        check_installation(args.state, args.store)
        signal.alarm(15)
        request = read_request(sys.stdin.buffer)
        signal.alarm(0)
        relay = Relay(args.state, args.store, args.observer_key)
        print(canonical(relay.handle(args.role, request)), flush=True)
        return 0
    except EXPECTED_FAILURES as error:
        return error_reply(error)


if __name__ == "__main__":
    raise SystemExit(main())
