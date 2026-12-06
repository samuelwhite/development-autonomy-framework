"""Repository-independent admission and receive hook for a disposable Git server."""

import base64
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent / "src")]

from github_evidence import timestamp  # noqa: E402
from homeci_merge_evidence import (  # noqa: E402
    POLICY_FIELDS,
    PROFILE,
    RECEIPT_DOMAIN,
    qualification_policy,
    verify_observation,
)
from victoria_receipt import (  # noqa: E402
    ED25519_DER,
    byte_digest,
    trusted_producer,
    verify_receipt,
    verify_signature,
)

from daf.contract import Refused, canonical, digest, keys, require, sha  # noqa: E402
from daf.receipt_bridge import read_document  # noqa: E402
from daf.supervised_handoff import positive_id  # noqa: E402

MAIN = "refs/heads/main"
ZERO = "0" * 40
FEATURE = re.compile(r"refs/heads/feature/[a-z0-9][a-z0-9_-]{0,63}")
APPROVAL_DOMAIN = b"daf-repository-merge-approval-v1\0"
APPROVAL_PURPOSE = "one-disposable-fast-forward"
MAX_FILE = 65536
FRESH_TEST = timedelta(hours=1)
NEXT = {
    "approval_missing": "Obtain an independent signature for this exact proposal.",
    "approval_invalid": "Replace the approval with a valid signature from the pinned approver.",
    "approval_changed": "Obtain a new approval for the current proposal and policy.",
    "approval_not_current": "Obtain a new approval within its validity window.",
    "evidence_missing": "Collect a signed passing result for the exact approved commit.",
    "evidence_invalid_or_changed": "Collect fresh evidence for this exact proposal and approval.",
    "evidence_not_current": "Run the pinned test again for the exact approved commit.",
    "homeci_observation_missing": "Supply the independently signed original HomeCI run readback.",
    "homeci_observation_invalid": "Read back the exact approved run, original attempt and job.",
    "base_moved": "Read current main and verify a new proposal against it.",
    "candidate_moved": "Read the candidate ref and verify its current commit.",
    "policy_changed": "Verify and approve the proposal under the active policy.",
    "main_requires_publisher": "Use the authenticated publisher after DAF verifies the proposal.",
    "merge_decision_missing": "Verify approval and evidence before the publisher advances main.",
    "merge_decision_expired": "Obtain a fresh DAF decision for this update.",
    "main_deletion_refused": "Keep the protected main ref.",
    "fast_forward_required": "Propose the tested single commit directly on current main.",
    "one_document_change_required": "Limit the proposal to one regular Markdown file modification.",
}


def clock():
    return datetime.now(UTC).replace(microsecond=0)


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def git(repo, *args):
    result = subprocess.run(
        ["git", "--no-replace-objects", "--git-dir", str(repo), *args],
        capture_output=True,
        check=False,
        timeout=15,
    )
    require(result.returncode == 0, "git_evidence_unavailable")
    return result.stdout


def ref(repo, name):
    try:
        return sha(git(repo, "show-ref", "--verify", "--hash", name).decode().strip(), 40)
    except Refused:
        raise Refused("git_ref_unavailable") from None


def active_policy(state):
    document = read_document(state / "policy.json")
    require(isinstance(document, dict), "invalid_merge_policy")
    homeci = document.get("profile") == PROFILE
    value = keys(
        document,
        {
            "schema_version",
            "profile",
            "repository",
            "target_ref",
            "path",
            "runner",
            "trusted_test_sha256",
            "approver_key_sha256",
            "producer_key_sha256",
        }
        | (POLICY_FIELDS if homeci else set()),
    )
    require(
        type(value["schema_version"]) is int
        and value["schema_version"] == 1
        and (value["profile"] == "disposable-homeci-fixture" or homeci)
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value["repository"])
        and value["target_ref"] == MAIN
        and re.fullmatch(r"docs/[a-z0-9_-]+\.md", value["path"])
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value["runner"]),
        "invalid_merge_policy",
    )
    for name in ("trusted_test_sha256", "approver_key_sha256", "producer_key_sha256"):
        sha(value[name])
    if homeci:
        require(qualification_policy(value), "invalid_merge_policy")
        sha(value["workflow_revision"], 40)
        sha(value["observation_key_sha256"])
    return value


def document_bytes(repo, commit, path):
    tree = git(repo, "ls-tree", "-z", commit, "--", path)
    line = re.fullmatch(
        rb"100644 blob ([a-f0-9]{40})\t" + re.escape(path.encode()) + rb"\x00", tree
    )
    require(line is not None, "one_document_change_required")
    oid = line[1].decode()
    size = int(git(repo, "cat-file", "-s", oid))
    require(0 < size <= MAX_FILE, "one_document_change_required")
    return git(repo, "cat-file", "blob", oid)


def build_scope(repo, policy, *, candidate_ref, base, candidate, proposed):
    sha(base, 40)
    sha(candidate, 40)
    require(candidate == sha(proposed, 40) and proposed != base, "fast_forward_required")
    require(FEATURE.fullmatch(candidate_ref), "invalid_feature_ref")
    require(ref(repo, MAIN) == base, "base_moved")
    require(ref(repo, candidate_ref) == candidate, "candidate_moved")
    ancestry = git(repo, "rev-list", "--parents", "-n", "1", candidate).decode().split()
    require(ancestry == [candidate, base], "fast_forward_required")
    path = policy["path"]
    expected = b"M\0" + path.encode() + b"\0"
    actual = git(
        repo,
        "diff-tree",
        "--no-commit-id",
        "--name-status",
        "--no-renames",
        "-r",
        "-z",
        base,
        candidate,
    )
    require(actual == expected, "one_document_change_required")
    before, after = (document_bytes(repo, commit, path) for commit in (base, candidate))
    return {
        "repository": policy["repository"],
        "target_ref": MAIN,
        "base": base,
        "candidate_ref": candidate_ref,
        "candidate": candidate,
        "proposed": proposed,
        "path": path,
        "base_blob_sha256": byte_digest(before),
        "candidate_blob_sha256": byte_digest(after),
        "policy_sha256": digest(policy),
        "trusted_test_sha256": policy["trusted_test_sha256"],
    }


def approval_window(value, scope, pin, now):
    require(value is not None, "approval_missing")
    try:
        envelope = keys(value, {"statement", "signature", "public_key"})
        statement = keys(
            envelope["statement"], {"schema_version", "purpose", "scope", "issued_at", "expires_at"}
        )
        public = base64.b64decode(envelope["public_key"], validate=True)
        require(
            type(statement["schema_version"]) is int
            and statement["schema_version"] == 1
            and statement["purpose"] == APPROVAL_PURPOSE
            and byte_digest(public) == pin,
            "approval_invalid",
        )
        verify_signature(
            ED25519_DER + public,
            base64.b64decode(envelope["signature"], validate=True),
            APPROVAL_DOMAIN + canonical(statement).encode(),
        )
        start, end = timestamp(statement["issued_at"]), timestamp(statement["expires_at"])
    except (TypeError, ValueError) as error:
        raise Refused("approval_invalid") from error
    require(canonical(statement["scope"]) == canonical(scope), "approval_changed")
    require(start <= now < end <= start + timedelta(hours=24), "approval_not_current")
    return start, end, digest(statement), envelope["public_key"]


def trusted_test_evidence(directory, scope, policy, approval, producer_pem, now):
    require(directory is not None, "evidence_missing")
    start, end, seal, approver_public = approval
    try:
        claim = read_document(directory / "producer.json")
        identity = claim["identity"]
        completed = timestamp(identity["completed_at"])
        expected = {
            "schema_version": 1,
            "kind": "synthetic-homeci-merge-test",
            "scope": scope,
            "approval_sha256": seal,
            "runner": policy["runner"],
            "result": "passed",
            "run_id": positive_id(identity["run_id"]),
            "run_attempt": 1,
            "job_id": positive_id(identity["job_id"]),
            "completed_at": stamp(completed),
        }
        key = trusted_producer(producer_pem, policy["producer_key_sha256"], approver_public)
        archive = verify_receipt(directory, expected, key)
    except FileNotFoundError:
        raise Refused("evidence_missing") from None
    except (KeyError, TypeError, ValueError) as error:
        if str(error) == "victoria_receipt_missing":
            raise Refused("evidence_missing") from None
        raise Refused("evidence_invalid_or_changed") from error
    require(start <= completed <= now and completed >= now - FRESH_TEST, "evidence_not_current")
    return archive, min(end, completed + FRESH_TEST)


def homeci_test_evidence(directory, scope, policy, approval, producer_pem, readback, now):
    require(readback is not None, "homeci_observation_missing")
    try:
        expected, key, completed = verify_observation(
            readback, scope, policy, approval, producer_pem
        )
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise Refused("homeci_observation_invalid") from error
    start, end, _, _ = approval
    require(start <= completed <= now and completed >= now - FRESH_TEST, "evidence_not_current")
    require(directory is not None, "evidence_missing")
    try:
        archive = verify_receipt(directory, expected, key, domain=RECEIPT_DOMAIN)
    except (KeyError, TypeError, ValueError) as error:
        reason = (
            "evidence_missing"
            if str(error) == "victoria_receipt_missing"
            else ("evidence_invalid_or_changed")
        )
        raise Refused(reason) from error
    return (
        archive,
        min(end, completed + FRESH_TEST),
        {
            "observation_sha256": digest(readback),
            **{name: expected[name] for name in ("run_id", "run_attempt", "job_id")},
        },
    )


def verify_proposal(
    repo, state, proposal, approval, receipt, producer_pem, *, homeci_readback=None, now=None
):
    now = now or clock()
    policy = active_policy(state)
    scope = build_scope(repo, policy, **proposal)
    effective = approval_window(approval, scope, policy["approver_key_sha256"], now)
    homeci = {}
    if policy["profile"] == PROFILE:
        archive, expiry, evidence = homeci_test_evidence(
            receipt, scope, policy, effective, producer_pem, homeci_readback, now
        )
        homeci = {"homeci_evidence": evidence}
    else:
        require(homeci_readback is None, "invalid_merge_policy")
        archive, expiry = trusted_test_evidence(
            receipt, scope, policy, effective, producer_pem, now
        )
    return {
        "schema_version": 1,
        "scope": scope,
        "approval_sha256": effective[2],
        "receipt_archive_sha256": archive,
        "expires_at": stamp(expiry),
        **homeci,
    }


def retain_decision(state, decision):
    folder = state / "decisions"
    destination = folder / (sha(decision["scope"]["proposed"], 40) + ".json")
    temp = None
    try:
        with NamedTemporaryFile("w", dir=folder, encoding="utf-8", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(canonical(decision))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def check_update(repo, state, role, updates, *, now=None):
    if all(FEATURE.fullmatch(target) for _, _, target in updates):
        return
    require(len(updates) == 1 and updates[0][2] == MAIN, "unsupported_ref_update")
    old, new, _ = updates[0]
    require(new != ZERO, "main_deletion_refused")
    require(role == "publisher", "main_requires_publisher")
    sha(new, 40)
    try:
        raw = read_document(state / "decisions" / f"{new}.json")
        require(isinstance(raw, dict), "merge_decision_changed")
        homeci = "homeci_evidence" in raw
        decision = keys(
            raw,
            {"schema_version", "scope", "approval_sha256", "receipt_archive_sha256", "expires_at"}
            | ({"homeci_evidence"} if homeci else set()),
        )
    except FileNotFoundError:
        raise Refused("merge_decision_missing") from None
    require(
        type(decision["schema_version"]) is int and decision["schema_version"] == 1,
        "merge_decision_changed",
    )
    sha(decision["approval_sha256"])
    sha(decision["receipt_archive_sha256"])
    scope = decision["scope"]
    policy = active_policy(state)
    require(digest(policy) == scope["policy_sha256"], "policy_changed")
    require(homeci == (policy["profile"] == PROFILE), "merge_decision_changed")
    if homeci:
        evidence = keys(
            decision["homeci_evidence"], {"observation_sha256", "run_id", "run_attempt", "job_id"}
        )
        sha(evidence["observation_sha256"])
        positive_id(evidence["run_id"])
        positive_id(evidence["job_id"])
        require(positive_id(evidence["run_attempt"]) == 1, "merge_decision_changed")
    require(old == scope["base"], "base_moved")
    current = build_scope(
        repo,
        policy,
        candidate_ref=scope["candidate_ref"],
        base=old,
        candidate=new,
        proposed=new,
    )
    require(canonical(current) == canonical(scope), "merge_decision_changed")
    require((now or clock()) < timestamp(decision["expires_at"]), "merge_decision_expired")


def main():
    """Git must invoke this hook through the disposable authenticated server."""
    try:
        role = os.environ.get("DAF_MERGE_SERVER_ROLE")
        require(role in {"developer", "publisher"}, "server_identity_required")
        rows = sys.stdin.buffer.read(8193)
        require(0 < len(rows) <= 8192, "unsupported_ref_update")
        updates = []
        for row in rows.decode("ascii").splitlines():
            old, new, target = row.split()
            updates.append((sha(old, 40), sha(new, 40), target))
        check_update(
            Path(os.environ["DAF_MERGE_SERVER_REPO"]),
            Path(os.environ["DAF_MERGE_SERVER_STATE"]),
            role,
            updates,
        )
        return 0
    except Refused as error:
        print(
            f"DAF: {error}. {NEXT.get(str(error), 'Review the proposed ref update.')}",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print(
            "DAF: merge_gate_unavailable. Inspect server-side admission evidence.", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
