"""Synthetic GitHub responses and temporary signing keys, independent of Victoria."""

import base64
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import live_victoria_pilot as pilot  # noqa: E402
from victoria_receipt import (  # noqa: E402
    APPROVAL_DOMAIN,
    PRODUCER_DOMAIN,
    byte_digest,
    verify_approval,
)

from daf.contract import Refused, canonical, digest  # noqa: E402

REPO = "example-org/docs-fixture"
ROOT = f"/repos/{REPO}"
BASE, HEAD = "a" * 40, "b" * 40
PR, WORKFLOW, CHECK_WORKFLOW = 1001, 2001, 2002
RUN, CHECK_RUN, CHECK_JOB, JOB = 3001, 3002, 4001, 4002
WORKFLOW_ROOT = f"{ROOT}/actions/workflows/{WORKFLOW}"
RUN_PATH = f"{ROOT}/actions/runs/{RUN}"
ATTEMPT = RUN_PATH + "/attempts/1"


def openssl(*command):
    return subprocess.check_output(["openssl", *command], stderr=subprocess.PIPE)


@pytest.fixture
def signing_keys(tmp_path, monkeypatch):
    if shutil.which("openssl") is None and os.name == "nt":
        git_exec = Path(subprocess.check_output(["git", "--exec-path"], text=True).strip())
        tools = git_exec.parents[2] / "usr" / "bin"
        monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    assert shutil.which("openssl"), "OpenSSL 3 is required for the Ed25519 integration test"
    approver, producer = tmp_path / "approver.key", tmp_path / "producer.key"
    for key in (approver, producer):
        openssl("genpkey", "-algorithm", "ED25519", "-out", str(key))
    approver_raw = openssl("pkey", "-in", str(approver), "-pubout", "-outform", "DER")[-32:]
    producer_pem = openssl("pkey", "-in", str(producer), "-pubout")
    return approver, approver_raw, producer, producer_pem


def sign(key, message):
    source = key.with_suffix(".message")
    source.write_bytes(message)
    return openssl("pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", str(source))


def stamp(now):
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


class Fixture:
    def __init__(self, tmp_path, signing_keys):
        self.folder = tmp_path / "receipt"
        self.folder.mkdir()
        self.journal = tmp_path / "homeci.sqlite"
        approver, approver_raw, self.producer, self.producer_pem = signing_keys
        self.approver_pin = byte_digest(approver_raw)
        self.producer_pin = byte_digest(self.producer_pem)
        now = datetime.now(UTC).replace(microsecond=0)
        self.scope = {
            "repository": REPO,
            "baseline": BASE,
            "candidate": HEAD,
            "candidate_pr": PR,
            "path": "docs/synthetic-pilot.md",
            "workflow_revision": BASE,
            "workflow_id": WORKFLOW,
            "workflow_path": ".github/workflows/synthetic-validator.yml",
            "runner": "synthetic-homeci",
            "job_name": pilot.PRODUCER_JOB,
        }
        document = self.scope["path"]
        self.responses = {}
        for field, path, ref, raw in (
            ("baseline_blob_sha256", document, BASE, b"before"),
            ("candidate_blob_sha256", document, HEAD, b"approved one-file change"),
            ("workflow_sha256", self.scope["workflow_path"], BASE, b"synthetic workflow"),
            *((field, path, BASE, field.encode()) for field, path in pilot.SOURCES.items()),
        ):
            self.scope[field] = byte_digest(raw)
            self.responses[f"{ROOT}/contents/{path}?ref={ref}"] = {
                "type": "file",
                "path": path,
                "encoding": "base64",
                "content": base64.b64encode(raw).decode(),
            }
        statement = {
            "schema_version": 1,
            "purpose": "one-victoria-documentation-dispatch",
            "scope": self.scope,
            "issued_at": stamp(now - timedelta(minutes=5)),
            "expires_at": stamp(now + timedelta(hours=1)),
        }
        envelope = {
            "public_key": base64.b64encode(approver_raw).decode(),
            "statement": statement,
            "signature": base64.b64encode(
                sign(approver, APPROVAL_DOMAIN + canonical(statement).encode())
            ).decode(),
        }
        self.binding = {
            "task_sha256": digest(statement),
            "scope": self.scope,
            "signed_approval": envelope,
            "required_check_workflow_id": CHECK_WORKFLOW,
            "approver_key_sha256": self.approver_pin,
            "producer_key_sha256": self.producer_pin,
        }
        repo = {"full_name": REPO, "private": True}
        title = pilot.run_title(self.scope, self.binding["task_sha256"])
        self.run = {
            "id": RUN,
            "run_attempt": 1,
            "workflow_id": WORKFLOW,
            "path": self.scope["workflow_path"],
            "head_sha": BASE,
            "head_branch": "main",
            "event": "workflow_dispatch",
            "display_title": title,
            "repository": repo,
            "head_repository": repo,
            "status": "completed",
            "conclusion": "success",
            "created_at": stamp(now),
            "updated_at": stamp(now),
        }
        self.identity = {
            "schema_version": 1,
            "scope": self.scope,
            "approval_sha256": self.binding["task_sha256"],
            "run_title": title,
            "run_id": RUN,
            "run_attempt": 1,
            "result": "passed",
            "job_id": JOB,
        }
        job = {
            "run_id": RUN,
            "run_attempt": 1,
            "head_sha": BASE,
            "status": "completed",
            "conclusion": "success",
        }
        self.responses.update(
            {
                ROOT: repo,
                ROOT + "/branches/main": {"protected": True, "commit": {"sha": BASE}},
                ROOT + "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": BASE}},
                ROOT + f"/pulls/{PR}": {
                    "number": PR,
                    "state": "open",
                    "draft": True,
                    "changed_files": 1,
                    "base": {"repo": repo, "sha": BASE, "ref": "main"},
                    "head": {"repo": repo, "sha": HEAD, "ref": "candidate"},
                    "updated_at": stamp(now),
                },
                ROOT + f"/pulls/{PR}/files?per_page=100": [
                    {"filename": document, "status": "modified"}
                ],
                ROOT + f"/git/commits/{HEAD}": {"sha": HEAD, "parents": [{"sha": BASE}]},
                ROOT + "/rules/branches/main?per_page=100": [],
                ROOT + "/branches/main/protection/required_status_checks": {
                    "contexts": ["contract-acceptance"],
                    "checks": [{"context": "contract-acceptance", "app_id": 15368}],
                },
                ROOT + f"/actions/runs/{CHECK_RUN}": {
                    "id": CHECK_RUN,
                    "workflow_id": CHECK_WORKFLOW,
                    "head_sha": HEAD,
                    "event": "pull_request",
                    "repository": repo,
                },
                WORKFLOW_ROOT: {
                    "id": WORKFLOW,
                    "path": self.scope["workflow_path"],
                    "state": "active",
                },
                RUN_PATH: deepcopy(self.run),
                ATTEMPT: deepcopy(self.run),
                ATTEMPT + "/jobs?per_page=100": {
                    "total_count": 2,
                    "jobs": [
                        {**job, "name": "approval", "id": JOB - 1, "labels": ["ubuntu-24.04"]},
                        {
                            **job,
                            "name": pilot.PRODUCER_JOB,
                            "id": JOB,
                            "runner_name": self.scope["runner"],
                            "labels": ["self-hosted", self.scope["runner"]],
                            "steps": [
                                {
                                    "name": pilot.STAGE_STEP,
                                    "status": "completed",
                                    "conclusion": "success",
                                }
                            ],
                        },
                    ],
                },
            }
        )
        self.check = {
            "__typename": "CheckRun",
            "name": "contract-acceptance",
            "isRequired": True,
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "databaseId": CHECK_JOB,
            "completedAt": stamp(now),
            "detailsUrl": (f"https://github.com/{REPO}/actions/runs/{CHECK_RUN}/job/{CHECK_JOB}"),
            "checkSuite": {
                "app": {"databaseId": 15368},
                "commit": {"oid": HEAD},
                "workflowRun": {"databaseId": CHECK_RUN, "event": "pull_request"},
            },
        }
        self.posts = []
        self.listing = []
        self.lost = True

    def api(self, path, payload=None):
        if path == "/graphql":
            assert payload["variables"]["number"] == PR
            contexts = {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [self.check]}
            pr = {
                "number": PR,
                "state": "OPEN",
                "isDraft": True,
                "headRefOid": HEAD,
                "baseRefOid": BASE,
                "baseRefName": "main",
                "commits": {
                    "nodes": [
                        {"commit": {"oid": HEAD, "statusCheckRollup": {"contexts": contexts}}}
                    ]
                },
            }
            return {"data": {"repository": {"nameWithOwner": REPO, "pullRequest": pr}}}
        if path == WORKFLOW_ROOT + "/dispatches":
            assert self.row() == (self.binding["task_sha256"], digest(self.binding), None)
            inputs = payload["inputs"]
            assert payload["ref"] == "main"
            assert inputs["candidate_pr"] == str(PR) and inputs["candidate_sha"] == HEAD
            assert inputs["approval_sha256"] == self.binding["task_sha256"]
            assert (
                json.loads(base64.b64decode(inputs["signed_approval"]))
                == self.binding["signed_approval"]
            )
            self.posts.append(payload)
            if self.lost:
                raise Refused("synthetic_lost_reply")
            return {"workflow_run_id": RUN}
        assert payload is None
        if path == WORKFLOW_ROOT + "/runs?event=workflow_dispatch&per_page=100":
            return {"total_count": len(self.listing), "workflow_runs": self.listing}
        if path not in self.responses:
            raise Refused("synthetic_github_unavailable")
        return deepcopy(self.responses[path])

    def receipt(self, **changes):
        identity = {**self.identity, **changes}
        checkout = canonical({k: v for k, v in identity.items() if k != "job_id"}).encode()
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as zipped:
            zipped.writestr("checkout.json", checkout)
        archive = data.getvalue()
        claim = canonical(
            {
                "schema_version": 1,
                "identity": identity,
                "checkout_sha256": byte_digest(checkout),
                "archive_sha256": byte_digest(archive),
            }
        ).encode()
        (self.folder / "checkout.zip").write_bytes(archive)
        (self.folder / "producer.json").write_bytes(claim)
        (self.folder / "producer.sig").write_bytes(sign(self.producer, PRODUCER_DOMAIN + claim))

    def invoke(self, *, send=False, bad_seal=False):
        approval = {
            "schema_version": 1,
            "binding_sha256": digest(self.binding),
            "journal": str(self.journal.parent),
        }
        return pilot.execute(
            self.binding,
            approval,
            "1" * 64 if bad_seal else digest(approval),
            REPO,
            self.approver_pin,
            self.producer_pin,
            self.folder,
            self.producer_pem,
            send=send,
            api=self.api,
        )

    def row(self):
        with sqlite3.connect(self.journal) as db:
            return db.execute("SELECT task, approval, run FROM attempts").fetchone()


@pytest.fixture
def github(tmp_path, signing_keys):
    return Fixture(tmp_path, signing_keys)


def test_signed_scope_requires_exact_json_types(signing_keys):
    approver, raw_key, _, _ = signing_keys
    now = datetime.now(UTC)
    statement = {
        "schema_version": 1,
        "purpose": "one-victoria-documentation-dispatch",
        "scope": {"candidate_pr": True},
        "issued_at": stamp(now),
        "expires_at": stamp(now + timedelta(hours=1)),
    }
    envelope = {
        "statement": statement,
        "public_key": base64.b64encode(raw_key).decode(),
        "signature": base64.b64encode(
            sign(approver, APPROVAL_DOMAIN + canonical(statement).encode())
        ).decode(),
    }
    with pytest.raises(Refused, match="victoria_signed_approval_scope_mismatch"):
        verify_approval(envelope, {"candidate_pr": 1}, digest(statement), byte_digest(raw_key))


def test_read_only_without_reservation(github):
    with pytest.raises(Refused, match="dispatch_reservation_not_found"):
        github.invoke()
    assert not github.journal.exists()
    assert not github.posts


def test_lost_reply_recovers_exact_receipt_and_never_resends(github):
    pending = {"state": "pending", "reason": "victoria_reserved_run_not_observed"}
    assert github.invoke(send=True) == pending
    assert github.row()[-1] is None
    assert github.invoke(send=True) == pending
    github.listing = [github.run]
    github.receipt()
    verdict = github.invoke()
    assert (verdict["state"], verdict["run_id"], verdict["run_attempt"], verdict["job_id"]) == (
        "accepted",
        RUN,
        1,
        JOB,
    )
    assert github.row()[-1] == RUN
    journal_bytes = github.journal.read_bytes()
    assert github.invoke(send=True) == verdict
    assert github.journal.read_bytes() == journal_bytes
    assert len(github.posts) == 1


def test_stable_run_and_attempt_may_report_different_update_times(github):
    github.invoke(send=True)
    github.listing = [github.run]
    attempt = github.responses[ATTEMPT]
    attempt["updated_at"] = stamp(pilot.timestamp(attempt["updated_at"]) + timedelta(seconds=1))
    github.receipt()

    verdict = github.invoke()
    assert (verdict["state"], verdict["run_id"], verdict["run_attempt"], verdict["job_id"]) == (
        "accepted",
        RUN,
        1,
        JOB,
    )
    assert len(github.posts) == 1


@pytest.mark.parametrize("endpoint", [RUN_PATH, ATTEMPT])
def test_updated_run_or_attempt_during_job_read_is_refused(github, endpoint):
    changed = github.responses[endpoint]

    def get(path):
        response = github.api(path)
        if path == ATTEMPT + "/jobs?per_page=100":
            updated = pilot.timestamp(changed["updated_at"]) + timedelta(seconds=1)
            changed["updated_at"] = stamp(updated)
        return response

    window = pilot.verify_approval(
        github.binding["signed_approval"],
        github.scope,
        github.binding["task_sha256"],
        github.approver_pin,
    )
    with pytest.raises(Refused, match="^victoria_run_changed$"):
        pilot.inspect_run(get, ROOT, github.scope, github.binding["task_sha256"], RUN, window)


def test_dispatch_response_pins_original_even_when_listing_is_delayed(github):
    github.lost = False
    assert github.invoke(send=True)["state"] == "pending"
    assert github.row()[-1] == RUN
    github.listing = [{**github.run, "id": RUN + 1}]
    with pytest.raises(Refused, match="victoria_reserved_run_mismatch"):
        github.invoke(send=True)
    assert len(github.posts) == 1


@pytest.mark.parametrize("field", ["run_id", "run_attempt", "job_id"])
def test_valid_signature_for_different_receipt_identity_is_refused(github, field):
    github.invoke(send=True)
    github.listing = [github.run]
    github.receipt(**{field: github.identity[field] + 1})
    with pytest.raises(Refused, match="victoria_producer_identity_mismatch"):
        github.invoke(send=True)
    assert len(github.posts) == 1


def test_missing_receipt_and_invalid_signature_are_refused(github):
    github.invoke(send=True)
    github.listing = [github.run]
    with pytest.raises(Refused, match="victoria_receipt_missing"):
        github.invoke()
    github.receipt()
    (github.folder / "producer.sig").write_bytes(b"0" * 64)
    with pytest.raises(Refused, match="invalid_victoria_signature"):
        github.invoke()


def test_successful_github_run_and_job_with_different_candidate_are_refused(github):
    github.invoke(send=True)
    github.listing = [github.run]
    title = pilot.run_title({**github.scope, "candidate": "c" * 40}, github.binding["task_sha256"])
    github.responses[RUN_PATH]["display_title"] = title
    github.responses[ATTEMPT]["display_title"] = title
    github.receipt()
    with pytest.raises(Refused, match="victoria_github_run_binding_mismatch"):
        github.invoke(send=True)
    assert len(github.posts) == 1


@pytest.mark.parametrize("duplicate", [False, True])
def test_rerun_and_duplicate_dispatch_stay_blocked(github, duplicate):
    github.invoke(send=True)
    other = {**github.run, "id": RUN + 1} if duplicate else {**github.run, "run_attempt": 2}
    github.listing = [github.run, other] if duplicate else [other]
    github.receipt()
    reason = "duplicate_victoria_dispatch" if duplicate else "victoria_run_listing_binding_mismatch"
    with pytest.raises(Refused, match=reason):
        github.invoke(send=True)
    assert len(github.posts) == 1


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("missing_signature", "invalid_contract_fields"),
        ("bad_signature", "invalid_victoria_signature"),
        ("bad_seal", "live_approval_digest_changed"),
        ("unavailable_policy", "required_pr_check_policy_unavailable"),
        ("manual_only", "required_pr_check_source_mismatch"),
        ("wrong_check_workflow", "victoria_required_check_workflow_changed"),
        ("changed_head", "wrong_pr_revision"),
    ],
)
def test_no_reservation_until_approval_and_protected_checks_bind(github, mode, reason):
    if mode == "missing_signature":
        del github.binding["signed_approval"]["signature"]
    if mode == "bad_signature":
        github.binding["signed_approval"]["signature"] = base64.b64encode(b"0" * 64).decode()
    if mode == "unavailable_policy":
        del github.responses[ROOT + "/branches/main/protection/required_status_checks"]
    if mode == "manual_only":
        github.check["checkSuite"]["workflowRun"]["event"] = "workflow_dispatch"
    if mode == "wrong_check_workflow":
        github.responses[ROOT + f"/actions/runs/{CHECK_RUN}"]["workflow_id"] += 1
    if mode == "changed_head":
        github.responses[ROOT + f"/pulls/{PR}"]["head"]["sha"] = "c" * 40
    with pytest.raises(Refused, match=reason):
        github.invoke(send=True, bad_seal=mode == "bad_seal")
    assert not github.journal.exists()
    assert not github.posts
