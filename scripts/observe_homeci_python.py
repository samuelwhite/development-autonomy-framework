"""Read evidence for a reviewed one-file Python candidate via GitHub CLI."""

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_evidence import complete, matches_repo, obj, pr_identity, run_identity  # noqa: E402
from homeci_candidate import check_main, gh_api, reservation  # noqa: E402
from python_pilot_history import retain  # noqa: E402

from daf.contract import Refused, digest, keys, require, sha  # noqa: E402
from daf.external_receipts import validate_repository  # noqa: E402
from daf.receipt_bridge import journal_directory, read_document  # noqa: E402
from daf.supervised_handoff import positive_id, validate_bundle  # noqa: E402

WORKFLOW = ".github/workflows/daf-python-candidate.yml"
POLICY = "ops/homeci/daf_code_candidate.json"
TEST = "tests/daf_dispatch_identity_contract.py"
RECORD_DIRECTORY = "ops/homeci/daf-python-approvals"
REVIEWED_TEST = re.compile(r"tests/daf_python_contracts/[a-z][a-z0-9_]{0,63}\.py\Z")
APPROVAL_JOB = "DAF Python approval on GitHub"
APPROVAL_STEP = "Review the exact candidate approval"
CANDIDATE_PATH = "scripts/homeci_candidate.py"
JOB = "DAF one-file Python candidate on HomeCI"
REQUIRED_STEPS = (
    "Check dispatch inputs and runner identity",
    "Check out the approved Forge verifier and trusted test",
    "Check out the pinned DAF baseline",
    "Fetch the exact reviewed DAF object without checking it out",
    "Check exact scope and run the trusted dispatch identity test",
)
BINDING_FIELDS = {
    "intent",
    "repository",
    "candidate_pr",
    "baseline_sha",
    "candidate_sha",
    "candidate_path",
    "candidate_blob_sha256",
    "forge_repository",
    "forge_revision",
    "workflow_id",
    "workflow_path",
    "workflow_sha256",
    "policy_sha256",
    "trusted_test_sha256",
    "runner",
    "max_dispatches",
    "max_reruns",
    "task_sha256",
}


def check_binding(bundle, value, allowed_validator):
    task = validate_bundle(bundle)
    shared = isinstance(value, dict) and "approval_record_path" in value
    binding = keys(
        value, BINDING_FIELDS | ({"approval_record_path", "trusted_test_path"} if shared else set())
    )
    request = task["request"]
    repository = validate_repository(binding["repository"])
    validator = validate_repository(binding["forge_repository"])
    require(
        validator.lower() == validate_repository(allowed_validator).lower()
        and validator.lower() != repository.lower(),
        "validator_repository_not_allowed",
    )
    for field in ("baseline_sha", "candidate_sha", "forge_revision"):
        sha(binding[field], 40)
    for field in (
        "candidate_blob_sha256",
        "workflow_sha256",
        "policy_sha256",
        "trusted_test_sha256",
    ):
        sha(binding[field])
    positive_id(binding["candidate_pr"])
    positive_id(binding["workflow_id"])
    if shared:
        require(
            binding["approval_record_path"] == f"{RECORD_DIRECTORY}/{binding['candidate_pr']}.json"
            and isinstance(binding["trusted_test_path"], str)
            and REVIEWED_TEST.fullmatch(binding["trusted_test_path"]) is not None,
            "python_approval_record_path_mismatch",
        )
    require(
        request["plan_sha256"] == digest({k: v for k, v in binding.items() if k != "task_sha256"})
        and binding["task_sha256"] == task["task_sha256"]
        and request["repository"] == repository
        and request["baseline_sha"] == binding["baseline_sha"]
        and request["instruction"] == binding["intent"]
        and binding["candidate_path"] == CANDIDATE_PATH
        and request["allowed_paths"] == [CANDIDATE_PATH]
        and binding["workflow_path"] == WORKFLOW
        and binding["runner"] == "home-ci-01"
        and type(binding["max_dispatches"]) is int
        and binding["max_dispatches"] == 1
        and type(binding["max_reruns"]) is int
        and binding["max_reruns"] == 0,
        "python_pilot_binding_mismatch",
    )
    require(
        request["required_checks"]
        == [
            {
                "name": JOB,
                "validator_id": validator,
                "source": "github_actions",
                "workflow_path": WORKFLOW,
                "workflow_sha256": binding["workflow_sha256"],
                "artifact_name": None,
            }
        ],
        "task_workflow_requirement_mismatch",
    )
    return binding


def blob_bytes(get, root, path, revision):
    response = obj(get(f"{root}/contents/{path}?ref={revision}"))
    require(
        response.get("type") == "file"
        and response.get("path") == path
        and response.get("encoding") == "base64"
        and isinstance(response.get("content"), str),
        "wrong_evidence_file",
    )
    return base64.b64decode(response["content"].replace("\n", ""), validate=True)


def read_blob(get, root, path, revision, expected):
    raw = blob_bytes(get, root, path, revision)
    require(hashlib.sha256(raw).hexdigest() == expected, "evidence_blob_digest_mismatch")
    return raw


def candidate_identity(get, root, binding):
    pr = obj(get(f"{root}/pulls/{binding['candidate_pr']}"))
    count, stamp, state = pr_identity(
        pr,
        binding["repository"],
        binding["candidate_pr"],
        binding["candidate_sha"],
        binding["baseline_sha"],
    )
    require(pr["base"].get("ref") == "main", "wrong_candidate_base_branch")
    if state == "closed" and pr.get("merged") is True:
        return count, stamp, sha(pr.get("merge_commit_sha"), 40)
    require(state == "open" and pr.get("draft") is True, "candidate_draft_required")
    check_main(get, root, binding["baseline_sha"], "candidate_main_revision_changed")
    return count, stamp, None


def inspect_candidate(get, root, binding, identity):
    count, _, merge_sha = identity
    number = binding["candidate_pr"]
    head, baseline = binding["candidate_sha"], binding["baseline_sha"]
    path = f"{root}/pulls/{number}"
    require(type(count) is int and count == 1, "candidate_scope_mismatch")
    (file,) = complete(get(path + "/files?per_page=100"), count)
    require(
        file.get("filename") == CANDIDATE_PATH
        and file.get("status") == "modified"
        and "previous_filename" not in file,
        "candidate_scope_mismatch",
    )
    commit = obj(get(f"{root}/git/commits/{head}"))
    require(
        commit.get("sha") == head
        and [obj(parent).get("sha") for parent in commit.get("parents", [])] == [baseline],
        "candidate_parent_mismatch",
    )
    read_blob(get, root, CANDIDATE_PATH, head, binding["candidate_blob_sha256"])
    receipt = {"pr_state": "merged" if merge_sha else "draft", "candidate_pr": number}
    if merge_sha:
        merge = obj(get(f"{root}/git/commits/{merge_sha}"))
        require(merge.get("sha") == merge_sha, "wrong_merge_revision")
        receipt.update(
            merge_commit_sha=merge_sha,
            merge_tree_matches_candidate=(
                sha(obj(merge.get("tree")).get("sha"), 40)
                == sha(obj(commit.get("tree")).get("sha"), 40)
            ),
        )
    return receipt


def inspect_validator(get, root, binding):
    validator = obj(get(root))
    require(
        validator.get("private") is True and matches_repo(validator, binding["forge_repository"]),
        "private_validator_required",
    )
    head = binding["forge_revision"]
    read_blob(get, root, WORKFLOW, head, binding["workflow_sha256"])
    record = binding.get("approval_record_path")
    test = binding.get("trusted_test_path", TEST)
    policy = obj(json.loads(read_blob(get, root, record or POLICY, head, binding["policy_sha256"])))
    expected = {
        "baseline_sha": binding["baseline_sha"],
        "candidate_sha": binding["candidate_sha"],
        "permitted_path": CANDIDATE_PATH,
        "candidate_file_sha256": binding["candidate_blob_sha256"],
        "trusted_test_path": test,
        "trusted_test_sha256": binding["trusted_test_sha256"],
        "runner": binding["runner"],
    }
    if record:
        expected.update(schema_version=1, candidate_pr=binding["candidate_pr"])
    require(
        policy == expected
        and (
            not record
            or (type(policy["schema_version"]) is int and type(policy["candidate_pr"]) is int)
        ),
        "python_policy_binding_mismatch",
    )
    read_blob(get, root, test, head, binding["trusted_test_sha256"])


def dispatch_title(binding):
    title = (
        f"DAF code {binding['task_sha256']} "
        f"PR {binding['candidate_pr']} at {binding['candidate_sha']}"
    )
    if "approval_record_path" in binding:
        title += f" approval {binding['policy_sha256']}"
    return title


def find_dispatch(get, root, binding, *, expected_run_id=None):
    head = binding["forge_revision"]
    shared = "approval_record_path" in binding
    workflow = binding["workflow_id"]
    route = f"/actions/workflows/{workflow}/runs?" if shared else f"/actions/runs?head_sha={head}&"
    listing = obj(get(f"{root}{route}event=workflow_dispatch&per_page=100"))
    prefix = f"DAF code {binding['task_sha256']} "
    record = f" approval {binding['policy_sha256']}"
    related = [
        item
        for item in complete(listing.get("workflow_runs"), listing.get("total_count"))
        if (expected_run_id is not None and item.get("id") == expected_run_id)
        or (
            item.get("workflow_id") == workflow
            and isinstance(item.get("display_title"), str)
            and (
                item["display_title"].startswith(prefix)
                or (shared and item["display_title"].endswith(record))
            )
        )
    ]
    if not related:
        return None
    require(len(related) == 1, "run_listing_does_not_match_single_attempt")
    (dispatch,) = related
    require(
        dispatch.get("workflow_id") == workflow
        and dispatch.get("display_title") == dispatch_title(binding)
        and (not shared or dispatch.get("head_sha") == head),
        "run_listing_does_not_match_single_attempt",
    )
    require(positive_id(dispatch.get("run_attempt")) == 1, "unexpected_additional_run_attempt")
    return positive_id(dispatch.get("id"))


def inspect_run(get, root, binding, run_id, result):
    selection = {
        "workflow_path": WORKFLOW,
        "workflow_id": binding["workflow_id"],
        "run_id": run_id,
        "attempt": 1,
    }
    head = binding["forge_revision"]
    uri = f"{root}/actions/runs/{run_id}"
    attempt_uri = uri + "/attempts/1"
    title = dispatch_title(binding)

    def identity(run):
        observed = run_identity(
            run, binding["forge_repository"], selection, head, datetime.now(UTC), historical=True
        )
        require(
            run.get("display_title") == title
            and run.get("head_branch") == "main"
            and run.get("event") == "workflow_dispatch",
            "wrong_workflow_dispatch",
        )
        return observed

    attempt = identity(obj(get(attempt_uri)))
    status, conclusion, _ = attempt
    latest = obj(get(uri))
    require(positive_id(latest.get("run_attempt")) == 1, "unexpected_additional_run_attempt")
    run = identity(latest)
    require(run[:2] == attempt[:2], "run_changed_during_observation")
    result.update(run_attempt=1, run_status=status, run_conclusion=conclusion)
    if status != "completed":
        return

    response = obj(get(attempt_uri + "/jobs?per_page=100"))
    jobs = complete(response.get("jobs"), response.get("total_count"))
    if "approval_record_path" in binding:
        gates = [item for item in jobs if item.get("name") == APPROVAL_JOB]
        require(len(gates) == 1, "unexpected_workflow_jobs")
        (gate,) = gates
        require(
            gate.get("run_id") == run_id
            and gate.get("run_attempt") == 1
            and gate.get("head_sha") == head
            and gate.get("status") == "completed"
            and gate.get("conclusion") == "success"
            and isinstance(gate.get("labels"), list)
            and "ubuntu-24.04" in gate["labels"]
            and "self-hosted" not in gate["labels"]
            and isinstance(gate.get("steps"), list)
            and [
                step.get("conclusion")
                for step in complete(gate["steps"], len(gate["steps"]))
                if step.get("name") == APPROVAL_STEP and step.get("status") == "completed"
            ]
            == ["success"],
            "python_approval_gate_unverified",
        )
        jobs.remove(gate)
    require(len(jobs) == 1, "unexpected_workflow_jobs")
    (job,) = jobs
    require(
        job.get("run_id") == run_id
        and job.get("run_attempt") == 1
        and job.get("head_sha") == head
        and job.get("name") == JOB
        and job.get("runner_name") == binding["runner"]
        and isinstance(job.get("labels"), list)
        and "self-hosted" in job["labels"],
        "wrong_workflow_job",
    )
    result.update(job_id=positive_id(job.get("id")), runner=job["runner_name"])
    require(conclusion == "success", f"workflow_{conclusion}")
    require(
        job.get("status") == "completed" and job.get("conclusion") == "success", "job_unsuccessful"
    )
    steps = complete(
        job.get("steps"), len(job["steps"]) if isinstance(job.get("steps"), list) else -1
    )
    for name in REQUIRED_STEPS:
        checked = [step for step in steps if step.get("name") == name]
        require(
            len(checked) == 1
            and checked[0].get("status") == "completed"
            and checked[0].get("conclusion") == "success",
            "required_verification_step_missing_or_unsuccessful",
        )
    artifacts = obj(get(uri + "/artifacts?per_page=100"))
    require(
        complete(artifacts.get("artifacts"), artifacts.get("total_count")) == [],
        "unexpected_artifacts",
    )
    require(
        identity(obj(get(attempt_uri))) == attempt and identity(obj(get(uri))) == run,
        "run_changed_during_observation",
    )
    result["artifacts"] = 0


def observe(bundle, value, allowed_validator, run_id, get, *, journal=None):
    result = {
        "status": "github_api_observation",
        "execution_authority": False,
        "independent_producer_provenance": False,
        "verification": "incomplete",
        "state": "blocked",
    }
    try:
        binding = check_binding(bundle, value, allowed_validator)
        if journal is not None:
            database = journal_directory(journal, "homeci.sqlite") / "homeci.sqlite"
            _, run_id = reservation(database, binding, require_existing=True)
        recover = journal is not None and run_id is None
        if not recover:
            run_id = positive_id(run_id)
        result.update(
            task_sha256=binding["task_sha256"],
            candidate_sha=binding["candidate_sha"],
            baseline_sha=binding["baseline_sha"],
            validator_revision=binding["forge_revision"],
            workflow_id=binding["workflow_id"],
        )
        root = f"/repos/{binding['repository']}"
        candidate = candidate_identity(get, root, binding)
        result.update(inspect_candidate(get, root, binding, candidate))
        forge = f"/repos/{binding['forge_repository']}"
        inspect_validator(get, forge, binding)
        if recover:
            run_id = find_dispatch(get, forge, binding)
            require(run_id is not None, "reserved_run_not_observed")
        result.update(
            run_id=run_id,
            evidence_url=f"https://github.com/{binding['forge_repository']}/actions/runs/{run_id}/attempts/1",
        )
        inspect_run(get, forge, binding, run_id, result)
        listed_run = find_dispatch(get, forge, binding, expected_run_id=run_id)
        if journal is not None:
            require(listed_run is not None, "reserved_run_missing_from_listing")
        require(listed_run == run_id, "run_listing_does_not_match_single_attempt")
        require(
            candidate_identity(get, root, binding) == candidate,
            "candidate_changed_during_observation",
        )
        if result["run_status"] == "completed":
            result.update(state="accepted", verification="passed")
        else:
            result["state"] = "pending"
    except Refused as error:
        result["reason"] = str(error)
    except sqlite3.Error:
        result["reason"] = "reservation_journal_unavailable"
    except (KeyError, TypeError, ValueError, OSError):
        result["reason"] = "verification_input_unavailable"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("binding", type=Path)
    parser.add_argument("--allow-validator", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--run-id", type=int)
    selection.add_argument(
        "--journal", type=Path, help="Read the original run from the private journal"
    )
    parser.add_argument(
        "--retain-history", action="store_true", help="Retain a local Mission Control observation"
    )
    args = parser.parse_args(argv)
    if args.retain_history and args.journal is None:
        parser.error("--retain-history requires --journal")
    try:
        bundle, binding = read_document(args.bundle), read_document(args.binding)
        if args.retain_history:
            check_binding(bundle, binding, args.allow_validator)

        def read():
            return observe(
                bundle, binding, args.allow_validator, args.run_id, gh_api, journal=args.journal
            )

        result = retain(args.journal, bundle, binding, read) if args.retain_history else read()
    except sqlite3.Error:
        result = {
            "state": "blocked",
            "verification": "incomplete",
            "reason": "python_pilot_history_unavailable",
        }
    except Refused as error:
        result = {
            "state": "blocked",
            "verification": "incomplete",
            "reason": str(error) if args.retain_history else "invalid_verification_input",
        }
    except (ValueError, OSError, KeyError, TypeError):
        result = {
            "state": "blocked",
            "verification": "incomplete",
            "reason": "invalid_verification_input",
        }
    print(json.dumps(result))
    return {"accepted": 0, "pending": 1, "blocked": 2}[result["state"]]


if __name__ == "__main__":
    raise SystemExit(main())
