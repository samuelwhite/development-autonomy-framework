"""Generate a Python pilot proposal from a verified draft and an active Forge record."""

import argparse
import hashlib
import json
import shlex
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_evidence import obj  # noqa: E402
from homeci_candidate import check_main, gh_api, reservation  # noqa: E402
from observe_homeci_python import (  # noqa: E402
    CANDIDATE_PATH,
    JOB,
    RECORD_DIRECTORY,
    WORKFLOW,
    blob_bytes,
    candidate_identity,
    check_binding,
    inspect_candidate,
    inspect_validator,
)
from required_pr_checks import required_check_evidence, verify_required_pr_checks  # noqa: E402

from daf.contract import Refused, canonical, digest, keys, require, sha  # noqa: E402
from daf.external_receipts import validate_repository  # noqa: E402
from daf.receipt_bridge import (  # noqa: E402
    journal_directory,
    local_path,
    read_bytes,
    read_document,
)
from daf.supervised_handoff import positive_id, prepare_task  # noqa: E402

APPROVED_DIGEST = "APPROVED_SHA256"
PUBLICATION_FIELDS = {
    "state",
    "repository",
    "candidate_pr",
    "baseline_sha",
    "candidate_sha",
    "intent",
    "required_checks",
}


def build_documents(api, publication, validator, revision, target):
    published = keys(publication, PUBLICATION_FIELDS)
    require(published["state"] == "draft_checks_passed", "verified_draft_publication_required")
    source = validate_repository(published["repository"])
    validator = validate_repository(validator)
    revision = sha(revision, 40)
    require(source.lower() != validator.lower(), "validator_repository_not_allowed")
    number = positive_id(published["candidate_pr"])
    head, base = sha(published["candidate_sha"], 40), sha(published["baseline_sha"], 40)
    root, forge = f"/repos/{source}", f"/repos/{validator}"
    check_main(api, forge, revision, "validator_main_revision_changed")
    workflow = obj(api(f"{forge}/actions/workflows/{WORKFLOW.rsplit('/', 1)[1]}"))
    require(
        workflow.get("path") == WORKFLOW and workflow.get("state") == "active",
        "wrong_validator_workflow",
    )
    record_path = f"{RECORD_DIRECTORY}/{number}.json"
    record_bytes = blob_bytes(api, forge, record_path, revision)
    record = obj(json.loads(record_bytes))
    workflow_bytes = blob_bytes(api, forge, WORKFLOW, revision)
    binding = {
        "intent": published["intent"],
        "repository": source,
        "candidate_pr": number,
        "baseline_sha": base,
        "candidate_sha": head,
        "candidate_path": CANDIDATE_PATH,
        "candidate_blob_sha256": record.get("candidate_file_sha256"),
        "forge_repository": validator,
        "forge_revision": revision,
        "workflow_id": positive_id(workflow.get("id")),
        "workflow_path": WORKFLOW,
        "workflow_sha256": hashlib.sha256(workflow_bytes).hexdigest(),
        "policy_sha256": hashlib.sha256(record_bytes).hexdigest(),
        "trusted_test_sha256": record.get("trusted_test_sha256"),
        "approval_record_path": record_path,
        "trusted_test_path": record.get("trusted_test_path"),
        "runner": record.get("runner"),
        "max_dispatches": 1,
        "max_reruns": 0,
    }
    task = prepare_task(
        {
            "schema_version": 1,
            "plan_sha256": digest(binding),
            "milestone_id": "shared-python-approvals",
            "attempt_id": f"pilot-{number}-1",
            "repository": source,
            "baseline_sha": base,
            "instruction": binding["intent"],
            "allowed_paths": [CANDIDATE_PATH],
            "required_checks": [
                {
                    "name": JOB,
                    "validator_id": validator,
                    "source": "github_actions",
                    "workflow_path": WORKFLOW,
                    "workflow_sha256": binding["workflow_sha256"],
                    "artifact_name": None,
                }
            ],
        }
    )
    binding["task_sha256"] = task["task_sha256"]
    check_binding(task, binding, validator)
    identity = candidate_identity(api, root, binding)
    require(identity[2] is None, "candidate_draft_required")
    require(
        obj(api(f"{root}/pulls/{number}")).get("title") == binding["intent"],
        "published_pr_intent_changed",
    )
    inspect_candidate(api, root, binding, identity)
    inspect_validator(api, forge, binding)
    matched = verify_required_pr_checks(api, binding)
    require(
        required_check_evidence(binding, matched) == published["required_checks"],
        "published_pr_check_evidence_changed",
    )
    require(candidate_identity(api, root, binding) == identity, "candidate_changed_during_packet")
    check_main(api, forge, revision, "validator_main_revision_changed")
    approval = {
        "schema_version": 1,
        "binding_sha256": digest(binding),
        "journal": (target / "live-journal").as_posix(),
    }
    argv = [
        "python",
        Path(__file__).absolute().with_name("live_python_pilot.py").as_posix(),
        *((target / name).as_posix() for name in ("task.json", "binding.json", "approval.json")),
        "--approval-sha256",
        APPROVED_DIGEST,
        "--allow-validator",
        validator,
    ]
    packet = {
        "state": "approval_required",
        "publication": published,
        "first_binding": binding,
        "activation": revision,
        "workflow_id": binding["workflow_id"],
        "workflow_sha256": binding["workflow_sha256"],
        "approval_sha256": digest(approval),
        "journal": approval["journal"],
        "runner": binding["runner"],
        "dispatches": 1,
        "reruns": 0,
        "stop_at": "draft review",
        "command": shlex.join(argv),
        "argv": argv,
    }
    return {
        "task.json": task,
        "binding.json": binding,
        "approval.json": approval,
        "packet.json": packet,
    }


def verify_existing(target, content, binding):
    try:
        require(
            all(read_bytes(target / name) == data for name, data in content.items()),
            "conflicting_pilot_packet",
        )
    except OSError as error:
        raise Refused("conflicting_pilot_packet") from error
    journal = journal_directory(target / "live-journal", "homeci.sqlite")
    if any(journal.iterdir()):
        try:
            reservation(journal / "homeci.sqlite", binding, require_existing=True, exclusive=True)
        except (Refused, sqlite3.Error) as error:
            raise Refused("conflicting_pilot_journal") from error


def generate(publication, validator, revision, output, *, api=gh_api):
    target = local_path(output)
    documents = build_documents(api, publication, validator, revision, target)
    content = {name: (canonical(value) + "\n").encode() for name, value in documents.items()}
    if target.exists():
        verify_existing(target, content, documents["binding.json"])
    else:
        with TemporaryDirectory(dir=target.parent, prefix=".daf-packet-") as temporary:
            staged = Path(temporary) / "packet"
            staged.mkdir()
            (staged / "live-journal").mkdir()
            for name, data in content.items():
                (staged / name).write_bytes(data)
            try:
                staged.rename(target)
            except OSError:
                if not target.exists():
                    raise
                verify_existing(target, content, documents["binding.json"])
    return documents["packet.json"]


def main(argv=None, *, api=gh_api):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publication", type=Path, required=True)
    parser.add_argument("--allow-validator", required=True)
    parser.add_argument("--forge-revision", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        packet = generate(
            read_document(args.publication),
            args.allow_validator,
            args.forge_revision,
            args.output_dir,
            api=api,
        )
    except Refused as error:
        print(json.dumps({"state": "blocked", "reason": str(error)}))
        return 2
    except (OSError, ValueError, TypeError):
        print(json.dumps({"state": "blocked", "reason": "packet_input_or_storage_unavailable"}))
        return 2
    print(json.dumps(packet))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
