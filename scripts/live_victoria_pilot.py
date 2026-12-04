"""Operator entry point for an independently approved Victoria documentation pilot."""

import argparse
import base64
import json
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_evidence import complete, matches_repo, obj, run_identity, timestamp  # noqa: E402
from homeci_candidate import gh_api, record_run, reservation  # noqa: E402
from live_python_pilot import journal_for  # noqa: E402
from observe_homeci_python import candidate_identity, read_blob  # noqa: E402
from required_pr_checks import required_check_evidence, verify_required_pr_checks  # noqa: E402
from victoria_receipt import trusted_producer, verify_approval, verify_receipt  # noqa: E402

from daf.contract import Refused, canonical, keys, relative_path, require, sha  # noqa: E402
from daf.external_receipts import validate_repository  # noqa: E402
from daf.receipt_bridge import read_bytes, read_document  # noqa: E402
from daf.supervised_handoff import positive_id  # noqa: E402

SOURCES = {
    "trusted_check_sha256": "scripts/daf/victoria_docs_scope.py",
    "approval_verifier_sha256": "scripts/daf/victoria_docs_approval.py",
    "custody_policy_sha256": "scripts/daf/victoria_docs_custody.py",
}
SCOPE = set(SOURCES) | {
    "repository",
    "baseline",
    "candidate",
    "candidate_pr",
    "path",
    "baseline_blob_sha256",
    "candidate_blob_sha256",
    "workflow_revision",
    "workflow_path",
    "workflow_sha256",
    "workflow_id",
    "runner",
    "job_name",
}
APPROVAL_JOB = "approval"
PRODUCER_JOB = "victoria-docs-evidence"
STAGE_STEP = "Check approved document and stage observation"


def approved_binding(binding, repository, approver_pin, producer_pin):
    value = keys(
        binding,
        {
            "task_sha256",
            "scope",
            "signed_approval",
            "required_check_workflow_id",
            "approver_key_sha256",
            "producer_key_sha256",
        },
    )
    scope = keys(value["scope"], SCOPE)
    require(
        validate_repository(scope["repository"]) == validate_repository(repository)
        and scope["workflow_revision"] == sha(scope["baseline"], 40)
        and sha(scope["candidate"], 40) != scope["baseline"],
        "victoria_repository_or_revision_changed",
    )
    for field in (*SOURCES, "baseline_blob_sha256", "candidate_blob_sha256", "workflow_sha256"):
        sha(scope[field])
    for field in ("candidate_pr", "workflow_id"):
        positive_id(scope[field])
    positive_id(value["required_check_workflow_id"])
    require(
        re.fullmatch(r"docs/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md", relative_path(scope["path"]))
        and re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.ya?ml", scope["workflow_path"])
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", scope["runner"])
        and scope["job_name"] == PRODUCER_JOB,
        "unsupported_victoria_scope",
    )
    require(
        value["approver_key_sha256"] == sha(approver_pin)
        and value["producer_key_sha256"] == sha(producer_pin),
        "victoria_key_pin_changed",
    )
    return scope, verify_approval(
        value["signed_approval"], scope, value["task_sha256"], approver_pin
    )


def inspect_candidate(api, root, scope, check_workflow):
    repository, pr = scope["repository"], scope["candidate_pr"]
    base, head = scope["baseline"], scope["candidate"]
    binding = {
        "repository": repository,
        "candidate_pr": pr,
        "candidate_sha": head,
        "baseline_sha": base,
    }
    repo = obj(api(root))
    require(
        matches_repo(repo, repository) and repo.get("private") is True, "private_victoria_required"
    )
    branch = obj(api(root + "/branches/main"))
    require(
        branch.get("protected") is True and obj(branch.get("commit")).get("sha") == base,
        "pinned_protected_main_required",
    )
    identity = candidate_identity(api, root, binding)
    require(identity[0] == 1 and identity[2] is None, "victoria_draft_scope_changed")
    files = complete(api(f"{root}/pulls/{pr}/files?per_page=100"), 1)
    require(
        files[0].get("filename") == scope["path"]
        and files[0].get("status") == "modified"
        and "previous_filename" not in files[0],
        "victoria_candidate_path_changed",
    )
    commit = obj(api(f"{root}/git/commits/{head}"))
    parents = complete(commit.get("parents"), 1)
    require(
        commit.get("sha") == head and parents[0].get("sha") == base,
        "victoria_candidate_parent_changed",
    )
    workflow = obj(api(f"{root}/actions/workflows/{scope['workflow_id']}"))
    require(
        workflow.get("id") == scope["workflow_id"]
        and workflow.get("path") == scope["workflow_path"]
        and workflow.get("state") == "active",
        "wrong_victoria_workflow",
    )
    read_blob(api, root, scope["path"], base, scope["baseline_blob_sha256"])
    read_blob(api, root, scope["path"], head, scope["candidate_blob_sha256"])
    read_blob(api, root, scope["workflow_path"], base, scope["workflow_sha256"])
    for field, path in SOURCES.items():
        read_blob(api, root, path, base, scope[field])
    matched = verify_required_pr_checks(api, binding)
    evidence = required_check_evidence(binding, matched)
    require(
        [(check["name"], check["app_id"]) for check in evidence]
        == [("contract-acceptance", 15368)],
        "victoria_required_check_policy_changed",
    )
    check_run_id = positive_id(
        matched["contract-acceptance"]["checkSuite"]["workflowRun"]["databaseId"]
    )
    check_run = obj(api(f"{root}/actions/runs/{check_run_id}"))
    require(
        check_run.get("id") == check_run_id
        and check_run.get("workflow_id") == check_workflow
        and check_run.get("head_sha") == head
        and check_run.get("event") == "pull_request"
        and matches_repo(check_run.get("repository"), repository),
        "victoria_required_check_workflow_changed",
    )
    require(candidate_identity(api, root, binding) == identity, "victoria_candidate_changed")
    return evidence


def run_title(scope, seal):
    return f"Victoria docs PR {scope['candidate_pr']} at {scope['candidate']} approval {seal}"


def find_run(api, workflow, scope, seal, expected_run):
    page = obj(api(workflow + "/runs?event=workflow_dispatch&per_page=100"))
    related = [
        run
        for run in complete(page.get("workflow_runs"), page.get("total_count"))
        if (expected_run is not None and run.get("id") == expected_run)
        or (
            isinstance(run.get("display_title"), str)
            and run["display_title"].endswith(" approval " + seal)
        )
    ]
    require(len(related) <= 1, "duplicate_victoria_dispatch")
    if not related:
        return None
    (run,) = related
    require(
        run.get("display_title") == run_title(scope, seal)
        and run.get("workflow_id") == scope["workflow_id"]
        and positive_id(run.get("run_attempt")) == 1,
        "victoria_run_listing_binding_mismatch",
    )
    run_id = positive_id(run.get("id"))
    require(expected_run in (None, run_id), "victoria_reserved_run_mismatch")
    return run_id


def inspect_run(api, root, scope, seal, run_id, window):
    path = f"{root}/actions/runs/{run_id}"
    selection = {
        "run_id": run_id,
        "attempt": 1,
        "workflow_id": scope["workflow_id"],
        "workflow_path": scope["workflow_path"],
    }
    now = datetime.now(UTC)

    def identity(raw):
        run = obj(raw)
        status, conclusion, updated = run_identity(
            run, scope["repository"], selection, scope["workflow_revision"], now, historical=True
        )
        created = timestamp(run.get("created_at"))
        require(
            run.get("display_title") == run_title(scope, seal)
            and run.get("head_branch") == "main"
            and run.get("event") == "workflow_dispatch"
            and created <= updated
            and window[0] <= created < window[1],
            "victoria_github_run_binding_mismatch",
        )
        return status, conclusion, updated, created

    latest = identity(api(path))
    status, conclusion, _, created = latest
    original = path + "/attempts/1"
    attempt = identity(api(original))
    attempt_status, attempt_conclusion, _, attempt_created = attempt
    require(
        (attempt_status, attempt_conclusion, attempt_created) == (status, conclusion, created),
        "victoria_run_changed",
    )
    if status != "completed":
        return None
    require(conclusion == "success", "victoria_run_failed")
    page = obj(api(original + "/jobs?per_page=100"))
    jobs = complete(page.get("jobs"), page.get("total_count"))
    by_name = {job.get("name"): job for job in jobs}
    require(
        len(jobs) == 2 and set(by_name) == {APPROVAL_JOB, PRODUCER_JOB},
        "unexpected_victoria_workflow_jobs",
    )
    gate, producer = by_name[APPROVAL_JOB], by_name[PRODUCER_JOB]
    producer_id = positive_id(producer.get("id"))
    require(positive_id(gate.get("id")) != producer_id, "victoria_producing_job_mismatch")
    for job in (gate, producer):
        require(
            positive_id(job.get("run_id")) == run_id
            and positive_id(job.get("run_attempt")) == 1
            and job.get("head_sha") == scope["workflow_revision"]
            and job.get("status") == "completed"
            and job.get("conclusion") == "success"
            and isinstance(job.get("labels"), list),
            "victoria_producing_job_mismatch",
        )
    require(
        "ubuntu-24.04" in gate["labels"]
        and "self-hosted" not in gate["labels"]
        and producer.get("runner_name") == scope["runner"]
        and {"self-hosted", scope["runner"]}.issubset(producer["labels"]),
        "victoria_runner_mismatch",
    )
    require(isinstance(producer.get("steps"), list), "victoria_stage_step_unverified")
    steps = [obj(step) for step in producer["steps"]]
    require(
        [
            (step.get("status"), step.get("conclusion"))
            for step in steps
            if step.get("name") == STAGE_STEP
        ]
        == [("completed", "success")],
        "victoria_stage_step_unverified",
    )
    # The two endpoints can have distinct update times. Each must stay stable during readback.
    require(
        identity(api(path)) == latest and identity(api(original)) == attempt,
        "victoria_run_changed",
    )
    return producer_id


def execute(
    binding,
    approval,
    approval_sha256,
    repository,
    approver_pin,
    producer_pin,
    receipt_path,
    public_pem,
    *,
    send=False,
    api=gh_api,
):
    scope, window = approved_binding(binding, repository, approver_pin, producer_pin)
    database = journal_for(approval, approval_sha256, binding) / "homeci.sqlite"
    key = trusted_producer(public_pem, producer_pin, binding["signed_approval"]["public_key"])
    root = f"/repos/{scope['repository']}"
    workflow = f"{root}/actions/workflows/{scope['workflow_id']}"
    seal = binding["task_sha256"]
    evidence = inspect_candidate(api, root, scope, binding["required_check_workflow_id"])
    try:
        _, run_id = reservation(database, binding, require_existing=True, exclusive=True)
    except Refused as error:
        if str(error) != "dispatch_reservation_not_found" or not send:
            raise
        run_id = reserve_and_dispatch(
            api, root, workflow, database, binding, scope, window, evidence
        )

    matched = find_run(api, workflow, scope, seal, run_id)
    if matched is None:
        return {"state": "pending", "reason": "victoria_reserved_run_not_observed"}
    job = inspect_run(api, root, scope, seal, matched, window)
    if run_id is None:
        record_run(database, binding, matched)
    if job is None:
        return {"state": "pending", "run_id": matched, "run_attempt": 1}
    identity = {
        "schema_version": 1,
        "scope": scope,
        "approval_sha256": seal,
        "run_title": run_title(scope, seal),
        "run_id": matched,
        "run_attempt": 1,
        "result": "passed",
        "job_id": job,
    }
    archive = verify_receipt(receipt_path, identity, key)
    require(
        find_run(api, workflow, scope, seal, matched) == matched, "victoria_run_listing_changed"
    )
    require(inspect_run(api, root, scope, seal, matched, window) == job, "victoria_job_changed")
    return {
        "state": "accepted",
        "candidate_pr": scope["candidate_pr"],
        "candidate_sha": scope["candidate"],
        "run_id": matched,
        "run_attempt": 1,
        "job_id": job,
        "archive_sha256": archive,
        "required_checks": evidence,
    }


def reserve_and_dispatch(api, root, workflow, database, binding, scope, window, evidence):
    seal = binding["task_sha256"]
    require(window[0] <= datetime.now(UTC) < window[1], "victoria_approval_expired")
    require(find_run(api, workflow, scope, seal, None) is None, "unreserved_victoria_dispatch")
    new, run_id = reservation(database, binding, create=True, exclusive=True)
    if not new:
        return run_id
    require(
        inspect_candidate(api, root, scope, binding["required_check_workflow_id"]) == evidence,
        "victoria_protected_check_evidence_changed",
    )
    require(window[0] <= datetime.now(UTC) < window[1], "victoria_approval_expired")
    require(find_run(api, workflow, scope, seal, None) is None, "unreserved_victoria_dispatch")
    try:
        response = api(
            workflow + "/dispatches",
            {
                "ref": "main",
                "inputs": {
                    "baseline_sha": scope["baseline"],
                    "candidate_sha": scope["candidate"],
                    "candidate_pr": str(scope["candidate_pr"]),
                    "workflow_id": str(scope["workflow_id"]),
                    "approval_sha256": seal,
                    "signed_approval": base64.b64encode(
                        canonical(binding["signed_approval"]).encode()
                    ).decode(),
                },
            },
        )
        run_id = positive_id(obj(response).get("workflow_run_id"))
    except Refused:
        # GitHub may have accepted the request. From here on, read only.
        return None
    record_run(database, binding, run_id)
    return run_id


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binding", "approval", "receipt", "producer_public_key"):
        parser.add_argument(name, type=Path)
    for name in ("approval-sha256", "repository", "approver-key-sha256", "producer-key-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--dispatch", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = execute(
            read_document(args.binding),
            read_document(args.approval),
            args.approval_sha256,
            args.repository,
            args.approver_key_sha256,
            args.producer_key_sha256,
            args.receipt,
            read_bytes(args.producer_public_key),
            send=args.dispatch,
        )
    except Refused as error:
        result = {"state": "blocked", "reason": str(error)}
    except (OSError, ValueError, TypeError, sqlite3.Error):
        result = {"state": "blocked", "reason": "victoria_approval_evidence_or_storage_unavailable"}
    print(json.dumps(result))
    return {"accepted": 0, "pending": 1, "blocked": 2}[result["state"]]


if __name__ == "__main__":
    raise SystemExit(main())
