"""Verify the control-plane observation used by the disposable HomeCI collector and gate."""

import base64
import re

from github_evidence import timestamp
from victoria_receipt import trusted_producer, verify_signature

from daf.contract import canonical, keys, require
from daf.supervised_handoff import positive_id

PROFILE = "disposable-homeci-qualification"
REPOSITORY = "disposable-documentation"
DOCUMENT = "docs/merge-gate.md"
KIND = "homeci-merge-test"
OBSERVATION_DOMAIN = b"daf-homeci-merge-observation-v1\0"
RECEIPT_DOMAIN = b"daf-homeci-merge-producer-v1\0"
POLICY_FIELDS = {"homeci_workflow", "workflow_revision", "observation_key_sha256"}


def qualification_policy(value):
    return (
        value["repository"] == REPOSITORY
        and value["path"] == DOCUMENT
        and isinstance(value["homeci_workflow"], str)
        and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value["homeci_workflow"])
    )


def verify_observation(value, scope, policy, approval, producer_pem):
    """Return the expected receipt identity from a separately authenticated run readback."""
    envelope = keys(value, {"statement", "signature", "public_key_pem"})
    statement = envelope["statement"]
    approver = approval[3]
    observer = trusted_producer(
        envelope["public_key_pem"].encode("ascii"), policy["observation_key_sha256"], approver
    )
    producer = trusted_producer(producer_pem, policy["producer_key_sha256"], approver)
    require(observer != producer, "homeci_signers_not_independent")
    verify_signature(
        observer,
        base64.b64decode(envelope["signature"], validate=True),
        OBSERVATION_DOMAIN + canonical(statement).encode(),
    )
    expected, completed = expected_observation(statement, scope, policy, approval)
    return expected, producer, completed


def expected_observation(statement, scope, policy, approval):
    completed = timestamp(statement["completed_at"])
    expected = {
        "schema_version": 1,
        "kind": KIND,
        "scope": scope,
        "approval_sha256": approval[2],
        "workflow": policy["homeci_workflow"],
        "workflow_revision": policy["workflow_revision"],
        "runner": policy["runner"],
        "result": "passed",
        "checkout_commit": scope["proposed"],
        "checkout_blob_sha256": scope["candidate_blob_sha256"],
        "run_id": positive_id(statement["run_id"]),
        "run_attempt": 1,
        "job_id": positive_id(statement["job_id"]),
        "completed_at": completed.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    require(canonical(statement) == canonical(expected), "homeci_observation_mismatch")
    return expected, completed
