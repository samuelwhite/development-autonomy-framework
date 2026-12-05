"""Read the signed Victoria approval and the private producer receipt wire format."""

import base64
import hashlib
import io
import json
import subprocess
import zipfile
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from github_evidence import timestamp

from daf.contract import Refused, canonical, digest, keys, require, sha
from daf.receipt_bridge import read_bytes

APPROVAL_DOMAIN = b"victoria-daf-independent-approval-v1\0"
PRODUCER_DOMAIN = b"victoria-homeci-producer-v1\0"
ED25519_DER = bytes.fromhex("302a300506032b6570032100")
MAX_RECEIPT = 262_144


def byte_digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_signature(key, signature, message):
    require(
        len(key) == len(ED25519_DER) + 32 and key.startswith(ED25519_DER) and len(signature) == 64,
        "invalid_victoria_signature_format",
    )
    with TemporaryDirectory(prefix="daf-victoria-signature-") as directory:
        root = Path(directory)
        for name, data in (("key", key), ("signature", signature), ("statement", message)):
            (root / name).write_bytes(data)
        try:
            result = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-keyform",
                    "DER",
                    "-rawin",
                    "-inkey",
                    str(root / "key"),
                    "-sigfile",
                    str(root / "signature"),
                    "-in",
                    str(root / "statement"),
                ],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise Refused("victoria_signature_verifier_unavailable") from None
    require(result.returncode == 0, "invalid_victoria_signature")


def verify_approval(envelope, scope, seal, approver_pin):
    require(isinstance(envelope, dict), "independent_approval_required")
    approved = keys(envelope, {"statement", "signature", "public_key"})
    raw_key = base64.b64decode(approved["public_key"], validate=True)
    require(byte_digest(raw_key) == sha(approver_pin), "untrusted_victoria_approver")
    statement = keys(
        approved["statement"], {"schema_version", "purpose", "scope", "issued_at", "expires_at"}
    )
    require(
        type(statement["schema_version"]) is int
        and statement["schema_version"] == 1
        and statement["purpose"] == "one-victoria-documentation-dispatch"
        and canonical(statement["scope"]) == canonical(scope)
        and digest(statement) == sha(seal),
        "victoria_signed_approval_scope_mismatch",
    )
    verify_signature(
        ED25519_DER + raw_key,
        base64.b64decode(approved["signature"], validate=True),
        APPROVAL_DOMAIN + canonical(statement).encode(),
    )
    issued, expires = timestamp(statement["issued_at"]), timestamp(statement["expires_at"])
    require(issued < expires <= issued + timedelta(hours=24), "invalid_victoria_approval_window")
    return issued, expires


def trusted_producer(public_pem, producer_pin, approver_public_key):
    require(byte_digest(public_pem) == sha(producer_pin), "untrusted_victoria_producer")
    lines = public_pem.splitlines()
    require(
        len(lines) == 3
        and lines[0] == b"-----BEGIN PUBLIC KEY-----"
        and lines[2] == b"-----END PUBLIC KEY-----",
        "invalid_victoria_producer_key",
    )
    key = base64.b64decode(lines[1], validate=True)
    require(
        len(key) == len(ED25519_DER) + 32 and key.startswith(ED25519_DER),
        "invalid_victoria_producer_key",
    )
    require(
        key != ED25519_DER + base64.b64decode(approver_public_key, validate=True),
        "victoria_signers_not_independent",
    )
    return key


def verify_receipt(directory, expected, key, *, domain=PRODUCER_DOMAIN):
    try:
        raw_claim = read_bytes(directory / "producer.json")
        signature = read_bytes(directory / "producer.sig")
        archive = read_bytes(directory / "checkout.zip")
    except FileNotFoundError:
        raise Refused("victoria_receipt_missing") from None
    require(max(len(raw_claim), len(archive)) <= MAX_RECEIPT, "victoria_receipt_too_large")
    verify_signature(key, signature, domain + raw_claim)
    claim = keys(
        json.loads(raw_claim), {"schema_version", "identity", "checkout_sha256", "archive_sha256"}
    )
    require(
        type(claim["schema_version"]) is int
        and claim["schema_version"] == 1
        and canonical(claim).encode() == raw_claim
        and claim["identity"] == expected
        and canonical(claim["identity"]) == canonical(expected),
        "victoria_producer_identity_mismatch",
    )
    archive_digest = byte_digest(archive)
    require(archive_digest == claim["archive_sha256"], "victoria_archive_digest_mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            entries = zipped.infolist()
            require(
                len(entries) == 1
                and entries[0].filename == "checkout.json"
                and 0 < entries[0].file_size <= MAX_RECEIPT,
                "invalid_victoria_checkout_archive",
            )
            checkout = zipped.read(entries[0])
    except (OSError, RuntimeError, zipfile.BadZipFile):
        raise Refused("invalid_victoria_checkout_archive") from None
    expected_checkout = {name: value for name, value in expected.items() if name != "job_id"}
    require(
        byte_digest(checkout) == claim["checkout_sha256"]
        and checkout == canonical(expected_checkout).encode(),
        "victoria_checkout_identity_mismatch",
    )
    return archive_digest
