"""Run one separately approved Python pilot and retain its HomeCI evidence."""

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_evidence import obj  # noqa: E402
from homeci_candidate import check_main, gh_api, record_run, reservation  # noqa: E402
from observe_homeci_python import (  # noqa: E402
    candidate_identity,
    check_binding,
    find_dispatch,
    inspect_candidate,
    inspect_validator,
    observe,
)
from python_pilot_history import retain  # noqa: E402
from required_pr_checks import verify_required_pr_checks, wait_for_required_pr_checks  # noqa: E402

from daf.contract import Refused, digest, keys, require, sha  # noqa: E402
from daf.receipt_bridge import journal_directory, local_path, read_document  # noqa: E402
from daf.supervised_handoff import positive_id  # noqa: E402

RECHECK = {
    "reserved_run_not_observed",
    "reserved_run_missing_from_listing",
    "run_changed_during_observation",
    "github_request_unavailable",
    "github_request_failed",
}


def journal_for(value, approved_digest, binding):
    require(digest(value) == sha(approved_digest), "live_approval_digest_changed")
    approval = keys(value, {"schema_version", "binding_sha256", "journal"})
    require(
        type(approval["schema_version"]) is int
        and approval["schema_version"] == 1
        and approval["binding_sha256"] == digest(binding),
        "live_python_approval_binding_changed",
    )
    require(isinstance(approval["journal"], str), "absolute_pilot_journal_required")
    directory = Path(approval["journal"])
    require(directory.is_absolute(), "absolute_pilot_journal_required")
    return journal_directory(directory, "homeci.sqlite")


def dispatch_if_new(database, binding, api, deadline):
    try:
        reservation(database, binding, require_existing=True)
    except Refused as error:
        if str(error) != "dispatch_reservation_not_found":
            raise
    else:
        return None

    history = local_path(database.parent / "python-pilot-history")
    require(
        not (history / "journal.sqlite").exists() and not (history / "python-pilot.json").exists(),
        "dispatch_history_without_reservation",
    )
    root = f"/repos/{binding['repository']}"
    forge = f"/repos/{binding['forge_repository']}"
    workflow = f"{forge}/actions/workflows/{binding['workflow_id']}"
    identity = candidate_identity(api, root, binding)
    require(identity[2] is None, "candidate_draft_required")
    inspect_candidate(api, root, binding, identity)
    inspect_validator(api, forge, binding)
    active = obj(api(workflow))
    require(
        active.get("id") == binding["workflow_id"]
        and active.get("path") == binding["workflow_path"]
        and active.get("state") == "active",
        "wrong_validator_workflow",
    )
    wait_for_required_pr_checks(api, binding, deadline, clock=time.monotonic, sleep=time.sleep)
    require(find_dispatch(api, forge, binding) is None, "unreserved_dispatch_present")
    identity = candidate_identity(api, root, binding)
    require(identity[0] == 1 and identity[2] is None, "candidate_changed_before_reservation")
    check_main(api, forge, binding["forge_revision"], "validator_main_revision_changed")
    new, _ = reservation(database, binding, create=True, exclusive=True)
    if not new:
        return None

    # Commit the one dispatch intent before calling GitHub. Any ambiguity is read-only.
    verify_required_pr_checks(api, binding)
    require(
        candidate_identity(api, root, binding) == identity,
        "candidate_changed_before_dispatch",
    )
    check_main(api, forge, binding["forge_revision"], "validator_main_revision_changed")
    inputs = {
        "task_sha256": binding["task_sha256"],
        "candidate_pr": str(binding["candidate_pr"]),
        "baseline_sha": binding["baseline_sha"],
        "candidate_sha": binding["candidate_sha"],
        "expected_forge_sha": binding["forge_revision"],
    }
    if "approval_record_path" in binding:
        inputs["record_sha256"] = binding["policy_sha256"]
    try:
        run = positive_id(
            obj(
                api(
                    workflow + "/dispatches",
                    {"ref": "main", "inputs": inputs},
                )
            ).get("workflow_run_id")
        )
    except Refused:
        return "dispatch_outcome_unknown"
    record_run(database, binding, run)
    return None


def execute(
    bundle, value, approval, approval_sha256, allowed_validator, *, wait_seconds=900, api=gh_api
):
    require(type(wait_seconds) is int and 0 <= wait_seconds <= 1200, "invalid_wait_seconds")
    binding = check_binding(bundle, value, allowed_validator)
    journal = journal_for(approval, approval_sha256, binding)
    deadline = time.monotonic() + wait_seconds
    interruption = dispatch_if_new(journal / "homeci.sqlite", binding, api, deadline)
    if interruption:
        retain(
            journal,
            bundle,
            binding,
            lambda: {
                "task_sha256": binding["task_sha256"],
                "state": "blocked",
                "reason": interruption,
            },
        )

    def read():
        return observe(bundle, binding, allowed_validator, None, api, journal=journal)

    while True:
        result = retain(journal, bundle, binding, read)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (result["state"] != "pending" and result.get("reason") not in RECHECK):
            return result
        time.sleep(min(10, remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bundle", "binding", "approval"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--allow-validator", required=True)
    parser.add_argument("--wait-seconds", type=int, default=900)
    args = parser.parse_args(argv)
    try:
        result = execute(
            read_document(args.bundle),
            read_document(args.binding),
            read_document(args.approval),
            args.approval_sha256,
            args.allow_validator,
            wait_seconds=args.wait_seconds,
        )
    except Refused as error:
        result = {"state": "blocked", "verification": "incomplete", "reason": str(error)}
    except (OSError, ValueError, sqlite3.Error):
        result = {
            "state": "blocked",
            "verification": "incomplete",
            "reason": "pilot_approval_or_storage_unavailable",
        }
    print(json.dumps(result))
    return {"accepted": 0, "pending": 1, "blocked": 2}[result["state"]]


if __name__ == "__main__":
    raise SystemExit(main())
