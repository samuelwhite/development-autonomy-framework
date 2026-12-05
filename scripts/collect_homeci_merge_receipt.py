"""Collect a HomeCI merge receipt from the signer account's independent Git copy."""

import argparse
import io
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import repository_merge_gate as gate  # noqa: E402
from homeci_merge_evidence import PROFILE, RECEIPT_DOMAIN, verify_observation  # noqa: E402
from victoria_receipt import byte_digest, verify_signature  # noqa: E402

from daf.contract import Refused, canonical, require  # noqa: E402
from daf.receipt_bridge import read_bytes, read_document  # noqa: E402


def receipt_wire(identity):
    checkout = canonical({name: value for name, value in identity.items() if name != "job_id"})
    checkout = checkout.encode()
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(zipfile.ZipInfo("checkout.json"), checkout)
    archive_bytes = memory.getvalue()
    claim = canonical(
        {
            "schema_version": 1,
            "identity": identity,
            "checkout_sha256": byte_digest(checkout),
            "archive_sha256": byte_digest(archive_bytes),
        }
    ).encode()
    return claim, archive_bytes


def collect(repo, state, proposal, approval, readback, trusted_test, producer_pem, sign, *, now):
    """Verify both upstream evidence and the local test before calling the signer."""
    policy = gate.active_policy(state)
    require(policy["profile"] == PROFILE, "homeci_qualification_policy_required")
    scope = gate.build_scope(repo, policy, **proposal)
    effective = gate.approval_window(approval, scope, policy["approver_key_sha256"], now)
    identity, producer, completed = verify_observation(
        readback, scope, policy, effective, producer_pem
    )
    require(effective[0] <= completed <= now <= completed + gate.FRESH_TEST, "evidence_not_current")
    require(byte_digest(trusted_test) == policy["trusted_test_sha256"], "trusted_test_changed")
    document = gate.document_bytes(repo, scope["candidate"], scope["path"])
    require(byte_digest(document) == identity["checkout_blob_sha256"], "homeci_checkout_mismatch")
    with TemporaryDirectory(prefix="daf-homeci-trusted-test-") as isolated:
        test = subprocess.run(
            [sys.executable, "-I", "-B", "-c", trusted_test.decode("utf-8")],
            cwd=isolated,
            input=document,
            capture_output=True,
            timeout=15,
            check=False,
        )
    require(test.returncode == 0, "homeci_independent_test_failed")
    require(gate.active_policy(state) == policy, "policy_changed")
    require(gate.build_scope(repo, policy, **proposal) == scope, "homeci_checkout_mismatch")
    claim, archive = receipt_wire(identity)
    message = RECEIPT_DOMAIN + claim
    signature = sign(message)
    verify_signature(producer, signature, message)
    return identity, {"producer.json": claim, "producer.sig": signature, "checkout.zip": archive}


def local_signer(path, message):
    """Load a collector-owned private key only after the independent gates pass."""
    path = path.absolute()
    require(path.resolve(strict=True) == path, "invalid_homeci_signer_path")
    owner = os.geteuid()
    parent = path.parent.stat()
    require(
        parent.st_uid == owner and stat.S_IMODE(parent.st_mode) == 0o700,
        "homeci_signer_directory_not_private",
    )
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as key:
        info = os.fstat(key.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == owner
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1
            and 0 < info.st_size <= 4096,
            "homeci_signing_key_not_private",
        )
        contents = key.read(4097)
    require(0 < len(contents) <= 4096, "invalid_homeci_signing_key")
    with TemporaryDirectory(prefix="daf-homeci-signature-") as temporary:
        root = Path(temporary)
        (root / "key").write_bytes(contents)
        (root / "message").write_bytes(message)
        return subprocess.check_output(
            [
                "openssl",
                "pkeyutl",
                "-sign",
                "-rawin",
                "-inkey",
                str(root / "key"),
                "-in",
                str(root / "message"),
            ],
            stderr=subprocess.PIPE,
            timeout=15,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "repository",
        "state",
        "proposal",
        "approval",
        "observation",
        "trusted-test",
        "producer-public-key",
        "signing-key",
        "output",
    ):
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() == 0:
        parser.error("Run on Linux as the dedicated unprivileged collector")
    try:
        parent = args.output.parent.stat()
        require(
            parent.st_uid == os.geteuid() and stat.S_IMODE(parent.st_mode) == 0o700,
            "homeci_receipt_store_not_private",
        )
        require(not args.output.exists(), "homeci_receipt_exists")
        identity, files = collect(
            args.repository,
            args.state,
            read_document(args.proposal),
            read_document(args.approval),
            read_document(args.observation),
            read_bytes(args.trusted_test),
            read_bytes(args.producer_public_key),
            lambda message: local_signer(args.signing_key, message),
            now=gate.clock(),
        )
        with TemporaryDirectory(prefix=".receipt-", dir=args.output.parent) as temporary:
            for name, content in files.items():
                fd = os.open(Path(temporary) / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            sync_directory(Path(temporary))
            os.rename(temporary, args.output)
            sync_directory(args.output.parent)
        print(canonical({"state": "signed", "identity": identity}))
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(
            str(error) if isinstance(error, Refused) else "homeci_collector_unavailable",
            file=sys.stderr,
        )
        return 1
    return 0


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
