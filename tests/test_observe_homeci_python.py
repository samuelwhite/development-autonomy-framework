import base64
import hashlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from daf.contract import Refused, digest
from daf.supervised_handoff import prepare_task

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import live_python_pilot as live  # noqa: E402
import observe_homeci_python as observer  # noqa: E402
import prepare_python_pilot as packet_generator  # noqa: E402
import publish_python_draft as publisher  # noqa: E402
import required_pr_checks as checks  # noqa: E402

DAF = "example/daf"
FORGE = "example/private-validation"
BASE, HEAD, VALIDATOR, MERGE, TREE = (c * 40 for c in "abcde")
DAF_ROOT = f"/repos/{DAF}"
FORGE_ROOT = f"/repos/{FORGE}"
PR = f"{DAF_ROOT}/pulls/7"
RUN = f"{FORGE_ROOT}/actions/runs/100"
ATTEMPT = RUN + "/attempts/1"
JOBS = ATTEMPT + "/jobs?per_page=100"
ARTIFACTS = RUN + "/artifacts?per_page=100"
LISTING = f"{FORGE_ROOT}/actions/runs?head_sha={VALIDATOR}&event=workflow_dispatch&per_page=100"
MAIN = DAF_ROOT + "/git/ref/heads/main"
RULES = DAF_ROOT + "/rules/branches/main?per_page=100"
PROTECTION = DAF_ROOT + "/branches/main/protection/required_status_checks"
CONTEXT = "offline (ubuntu-latest, 3.12)"


@pytest.fixture
def evidence():
    return make_evidence()


def make_evidence(*, candidate=HEAD, pr=7, run_id=100, shared=False):
    responses = {}

    def blob(root, revision, path, data):
        responses[f"{root}/contents/{path}?ref={revision}"] = {
            "type": "file",
            "path": path,
            "encoding": "base64",
            "content": base64.b64encode(data).decode(),
        }
        return hashlib.sha256(data).hexdigest()

    policy = {
        "baseline_sha": BASE,
        "candidate_sha": candidate,
        "permitted_path": observer.CANDIDATE_PATH,
        "candidate_file_sha256": blob(
            DAF_ROOT, candidate, observer.CANDIDATE_PATH, f"# {pr}\n".encode()
        ),
        "trusted_test_path": f"tests/daf_python_contracts/pilot_{pr}.py"
        if shared
        else observer.TEST,
        "runner": "home-ci-01",
    }
    policy["trusted_test_sha256"] = blob(
        FORGE_ROOT, VALIDATOR, policy["trusted_test_path"], f"# trusted fixture {pr}\n".encode()
    )
    record = f"{observer.RECORD_DIRECTORY}/{pr}.json" if shared else observer.POLICY
    if shared:
        policy.update(schema_version=1, candidate_pr=pr)
    binding = {
        "intent": "Validate the bounded guidance change.",
        "repository": DAF,
        "candidate_pr": pr,
        "baseline_sha": BASE,
        "candidate_sha": candidate,
        "candidate_path": observer.CANDIDATE_PATH,
        "candidate_blob_sha256": policy["candidate_file_sha256"],
        "forge_repository": FORGE,
        "forge_revision": VALIDATOR,
        "workflow_id": 42,
        "workflow_path": observer.WORKFLOW,
        "workflow_sha256": blob(
            FORGE_ROOT, VALIDATOR, observer.WORKFLOW, b"on: workflow_dispatch\n"
        ),
        "policy_sha256": blob(FORGE_ROOT, VALIDATOR, record, json.dumps(policy).encode()),
        "trusted_test_sha256": policy["trusted_test_sha256"],
        "runner": policy["runner"],
        "max_dispatches": 1,
        "max_reruns": 0,
    }
    if shared:
        binding.update(approval_record_path=record, trusted_test_path=policy["trusted_test_path"])
    bundle = prepare_task(
        {
            "schema_version": 1,
            "plan_sha256": digest(binding),
            "milestone_id": "shared-python-approvals" if shared else "m1",
            "attempt_id": "attempt-1" if not shared else f"pilot-{pr}-1",
            "repository": DAF,
            "baseline_sha": BASE,
            "instruction": binding["intent"],
            "allowed_paths": [observer.CANDIDATE_PATH],
            "required_checks": [
                {
                    "name": observer.JOB,
                    "validator_id": FORGE,
                    "source": "github_actions",
                    "workflow_path": observer.WORKFLOW,
                    "workflow_sha256": binding["workflow_sha256"],
                    "artifact_name": None,
                }
            ],
        }
    )
    binding["task_sha256"] = bundle["task_sha256"]
    forge = {"full_name": FORGE, "private": True}
    repo = {"full_name": DAF}
    pull = f"{DAF_ROOT}/pulls/{pr}"
    run_path = f"{FORGE_ROOT}/actions/runs/{run_id}"
    attempt = run_path + "/attempts/1"
    listing = shared_listing() if shared else LISTING
    run = {
        "id": run_id,
        "run_attempt": 1,
        "workflow_id": 42,
        "path": observer.WORKFLOW,
        "head_sha": VALIDATOR,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "display_title": observer.dispatch_title(binding),
        "repository": forge,
        "head_repository": forge,
        "status": "completed",
        "conclusion": "success",
        "updated_at": "2025-01-01T00:00:00Z",
    }
    responses.update(
        {
            pull: {
                "number": pr,
                "state": "closed",
                "merged": True,
                "merge_commit_sha": MERGE,
                "updated_at": "2025-01-01T00:00:03Z",
                "changed_files": 1,
                "base": {"ref": "main", "sha": BASE, "repo": repo},
                "head": {"sha": candidate, "repo": repo},
            },
            pull + "/files?per_page=100": [
                {"filename": observer.CANDIDATE_PATH, "status": "modified"}
            ],
            f"{DAF_ROOT}/git/commits/{candidate}": {
                "sha": candidate,
                "tree": {"sha": TREE},
                "parents": [{"sha": BASE}],
            },
            f"{DAF_ROOT}/git/commits/{MERGE}": {"sha": MERGE, "tree": {"sha": TREE}},
            MAIN: {"ref": "refs/heads/main", "object": {"sha": BASE}},
            FORGE_ROOT: forge,
            run_path: run,
            attempt: {**run, "updated_at": "2025-01-01T00:00:01Z"},
            listing: {"total_count": 1, "workflow_runs": [deepcopy(run)]},
            attempt + "/jobs?per_page=100": {
                "total_count": 1,
                "jobs": [
                    {
                        "id": run_id + 100,
                        "run_id": run_id,
                        "run_attempt": 1,
                        "head_sha": VALIDATOR,
                        "name": observer.JOB,
                        "status": "completed",
                        "conclusion": "success",
                        "runner_name": "home-ci-01",
                        "labels": ["self-hosted"],
                        "steps": [
                            {"name": name, "status": "completed", "conclusion": "success"}
                            for name in observer.REQUIRED_STEPS
                        ],
                    }
                ],
            },
            run_path + "/artifacts?per_page=100": {"total_count": 0, "artifacts": []},
        }
    )
    if shared:
        jobs = responses[attempt + "/jobs?per_page=100"]
        jobs["jobs"].insert(
            0,
            {
                **jobs["jobs"][0],
                "id": run_id + 200,
                "name": observer.APPROVAL_JOB,
                "labels": ["ubuntu-24.04"],
                "runner_name": "hosted",
                "steps": [
                    {"name": observer.APPROVAL_STEP, "status": "completed", "conclusion": "success"}
                ],
            },
        )
        jobs["total_count"] = 2
    return bundle, binding, responses


def shared_listing():
    return f"{FORGE_ROOT}/actions/workflows/42/runs?event=workflow_dispatch&per_page=100"


def test_cli_reobserves_original_attempt_after_merge(tmp_path, evidence, monkeypatch, capsys):
    bundle, binding, responses = evidence
    paths = [tmp_path / "task.json", tmp_path / "binding.json"]
    for path, data in zip(paths, (bundle, binding), strict=True):
        path.write_text(json.dumps(data), encoding="utf-8")
    requests = []

    def get(path):
        requests.append(path)
        assert path != MAIN
        return responses[path]

    monkeypatch.setattr(observer, "gh_api", get)
    args = [*(str(path) for path in paths), "--allow-validator", FORGE, "--run-id", "100"]
    assert observer.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["state"], result["run_id"], result["run_attempt"], result["job_id"]) == (
        "accepted",
        100,
        1,
        200,
    )
    assert result["merge_tree_matches_candidate"] is True
    assert result["execution_authority"] is False
    assert result["independent_producer_provenance"] is False
    assert observer.main(args) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert requests.count(ATTEMPT) == 4
    assert sorted(p.name for p in tmp_path.iterdir()) == ["binding.json", "task.json"]


def test_refuses_binding_drift_before_any_request(evidence):
    bundle, binding, _ = evidence
    binding["trusted_test_sha256"] = "0" * 64

    def unexpected(path):
        pytest.fail(f"Unexpected GET {path}")

    result = observer.observe(bundle, binding, FORGE, 100, unexpected)
    assert result["state"] == "blocked"
    assert result["reason"] == "python_pilot_binding_mismatch"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("rerun", "unexpected_additional_run_attempt"),
        ("duplicate", "run_listing_does_not_match_single_attempt"),
        ("partial", "partial_or_malformed_listing"),
        ("wrong_attempt", "wrong_workflow_job"),
        ("wrong_runner", "wrong_workflow_job"),
        ("missing_step", "required_verification_step_missing_or_unsuccessful"),
        ("failure", "workflow_failure"),
        ("changed_workflow", "evidence_blob_digest_mismatch"),
    ],
)
def test_refuses_invalid_or_failed_evidence(evidence, case, reason):
    bundle, binding, responses = evidence
    job = responses[JOBS]["jobs"][0]
    if case == "rerun":
        responses[RUN]["run_attempt"] = 2
    elif case == "duplicate":
        responses[LISTING]["workflow_runs"].append({**responses[RUN], "id": 101})
        responses[LISTING]["total_count"] = 2
    elif case == "partial":
        responses[LISTING]["total_count"] = 2
    elif case == "wrong_attempt":
        job["run_attempt"] = 2
    elif case == "wrong_runner":
        job["runner_name"] = "unexpected-runner"
    elif case == "missing_step":
        job["steps"].pop()
    elif case == "failure":
        responses[RUN]["conclusion"] = responses[ATTEMPT]["conclusion"] = "failure"
    elif case == "changed_workflow":
        url = f"{FORGE_ROOT}/contents/{observer.WORKFLOW}?ref={VALIDATOR}"
        responses[url]["content"] = base64.b64encode(b"changed\n").decode()
    result = observer.observe(bundle, binding, FORGE, 100, responses.__getitem__)
    assert result["state"] == "blocked"
    assert result["reason"] == reason


def test_draft_main_drift_before_acceptance(evidence):
    bundle, binding, responses = evidence
    responses[PR].update(state="open", merged=False, draft=True)

    def get(path):
        if path == ARTIFACTS:
            responses[MAIN]["object"]["sha"] = MERGE
        return responses[path]

    result = observer.observe(bundle, binding, FORGE, 100, get)
    assert result["state"] == "blocked"
    assert result["reason"] == "candidate_main_revision_changed"


def test_pending_run_has_no_job_receipt(evidence):
    bundle, binding, responses = evidence
    for endpoint in (RUN, ATTEMPT):
        responses[endpoint].update(status="queued", conclusion=None)
    del responses[JOBS]
    result = observer.observe(bundle, binding, FORGE, 100, responses.__getitem__)
    assert result["state"] == "pending"
    assert "job_id" not in result


def test_reports_different_merge_tree_separately(evidence):
    bundle, binding, responses = evidence
    responses[f"{DAF_ROOT}/git/commits/{MERGE}"]["tree"]["sha"] = "f" * 40
    result = observer.observe(bundle, binding, FORGE, 100, responses.__getitem__)
    assert result["state"] == "accepted"
    assert result["merge_tree_matches_candidate"] is False


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("recorded", None),
        ("different_binding", "attempt_approval_changed"),
        ("missing", "dispatch_reservation_not_found"),
        ("unreserved", "dispatch_reservation_not_found"),
        ("lost", None),
        ("not_yet_visible", "reserved_run_not_observed"),
        ("duplicate", "run_listing_does_not_match_single_attempt"),
        ("duplicate_during_verification", "run_listing_does_not_match_single_attempt"),
        ("wrong_title", "run_listing_does_not_match_single_attempt"),
        ("rerun", "unexpected_additional_run_attempt"),
        ("partial", "partial_or_malformed_listing"),
    ],
)
def test_cli_reads_original_reservation_without_writing(
    tmp_path, evidence, monkeypatch, capsys, case, reason
):
    bundle, binding, responses = evidence
    inputs = [tmp_path / "task.json", tmp_path / "binding.json"]
    for path, data in zip(inputs, (bundle, binding), strict=True):
        path.write_text(json.dumps(data), encoding="utf-8")
    database = tmp_path / "homeci.sqlite"
    if case != "missing":
        observer.reservation(database, binding, create=True)
        with closing(sqlite3.connect(database)) as db, db:
            if case == "recorded":
                db.execute("UPDATE attempts SET run=100")
            if case == "different_binding":
                db.execute("UPDATE attempts SET approval=?", ("0" * 64,))
            if case == "unreserved":
                db.execute("DELETE FROM attempts")
    before = database.read_bytes() if database.exists() else None
    listing = responses[LISTING]
    if case == "not_yet_visible":
        listing.update(workflow_runs=[], total_count=0)
    elif case == "duplicate":
        listing["workflow_runs"].append({**responses[RUN], "id": 101})
        listing["total_count"] = 2
    elif case == "wrong_title":
        listing["workflow_runs"][0]["display_title"] += " other candidate"
    elif case == "rerun":
        listing["workflow_runs"][0]["run_attempt"] = 2
    elif case == "partial":
        listing["total_count"] = 2
    requests = []

    def get(path):
        requests.append(path)
        if case == "duplicate_during_verification" and path == ARTIFACTS:
            listing["workflow_runs"].append({**responses[RUN], "id": 101})
            listing["total_count"] = 2
        return responses[path]

    monkeypatch.setattr(observer, "gh_api", get)
    args = [*(str(path) for path in inputs), "--allow-validator", FORGE, "--journal", str(tmp_path)]
    assert observer.main(args) == (0 if reason is None else 2)
    result = json.loads(capsys.readouterr().out)
    if reason is None:
        assert (result["state"], result["run_id"], result["run_attempt"], result["job_id"]) == (
            "accepted",
            100,
            1,
            200,
        )
        assert observer.main(args) == 0
        assert result == json.loads(capsys.readouterr().out)
        assert requests.count(LISTING) == (2 if case == "recorded" else 4)
    else:
        assert result["reason"] == reason
        assert result["verification"] == "incomplete"
    if case in {"missing", "unreserved", "different_binding"}:
        assert requests == []
    if case in {"not_yet_visible", "duplicate", "wrong_title", "rerun", "partial"}:
        assert ATTEMPT not in requests
    assert (database.read_bytes() if database.exists() else None) == before


def test_history_retains_initial_refusal_and_original_run(tmp_path, evidence, monkeypatch, capsys):
    bundle, binding, responses = evidence
    task_file, binding_file = tmp_path / "task.json", tmp_path / "binding.json"
    task_file.write_text(json.dumps(bundle), encoding="utf-8")
    binding_file.write_text(json.dumps(binding), encoding="utf-8")
    database = tmp_path / "homeci.sqlite"
    assert observer.reservation(database, binding, create=True) == (True, None)
    before = database.read_bytes()
    listing = responses[LISTING]
    original = listing["workflow_runs"]
    args = [
        str(task_file),
        str(binding_file),
        "--allow-validator",
        FORGE,
        "--journal",
        str(tmp_path),
    ]
    monkeypatch.setattr(observer, "gh_api", responses.__getitem__)

    def invoke(expected):
        assert observer.main([*args, "--retain-history"]) == expected
        result = json.loads(capsys.readouterr().out)
        assert database.read_bytes() == before
        return result

    listing.update(workflow_runs=[], total_count=0)
    assert observer.main(args) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "reserved_run_not_observed"
    assert not (tmp_path / "python-pilot-history").exists()
    result = invoke(2)
    snapshot = Path(result["history_file"])
    first = {
        "sequence": 1,
        "state": "blocked",
        "reason": "reserved_run_not_observed",
        "pr_state": "merged",
        "merge_commit_sha": MERGE,
        "merge_tree_matches_candidate": True,
    }
    assert json.loads(snapshot.read_bytes())["history"] == [first]

    listing.update(workflow_runs=original, total_count=1)
    accepted = invoke(0)
    latest = json.loads(snapshot.read_bytes())
    assert latest["candidate_sha"] == HEAD and latest["task_sha256"] == bundle["task_sha256"]
    assert latest["history"][0] == first
    assert (accepted["run_id"], accepted["run_attempt"], accepted["job_id"]) == (100, 1, 200)
    assert latest["history"][1]["state"] == "accepted"
    saved = snapshot.read_bytes()
    assert invoke(0) == accepted
    assert snapshot.read_bytes() == saved

    listing.update(workflow_runs=[], total_count=0)
    assert invoke(2)["reason"] == "reserved_run_not_observed"
    history = json.loads(snapshot.read_bytes())["history"]
    assert [event["state"] for event in history] == ["blocked", "accepted", "blocked"]
    assert [event["sequence"] for event in history] == [1, 2, 3]

    replacement = {**responses[RUN], "id": 101}
    listing.update(workflow_runs=[replacement], total_count=1)
    replacement_uri = FORGE_ROOT + "/actions/runs/101"
    responses.update(
        {
            replacement_uri: replacement,
            replacement_uri + "/attempts/1": replacement,
            replacement_uri + "/attempts/1/jobs?per_page=100": {
                "total_count": 1,
                "jobs": [{**responses[JOBS]["jobs"][0], "run_id": 101}],
            },
            replacement_uri + "/artifacts?per_page=100": responses[ARTIFACTS],
        }
    )
    assert invoke(2)["reason"] == "python_pilot_history_run_changed"
    assert json.loads(snapshot.read_bytes())["history"][-1].get("run_id") is None


@pytest.fixture
def live_pilot(tmp_path, evidence):
    return make_live_pilot(tmp_path, evidence)


def make_live_pilot(tmp_path, evidence):
    bundle, binding, responses = evidence
    pr = binding["candidate_pr"]
    responses[f"{DAF_ROOT}/pulls/{pr}"].update(
        state="open", merged=False, draft=True, title=binding["intent"]
    )
    forge_main = FORGE_ROOT + "/git/ref/heads/main"
    responses[forge_main] = {"ref": "refs/heads/main", "object": {"sha": VALIDATOR}}
    workflow = FORGE_ROOT + "/actions/workflows/42"
    responses[workflow] = {"id": 42, "path": observer.WORKFLOW, "state": "active"}
    responses[FORGE_ROOT + "/actions/workflows/daf-python-candidate.yml"] = responses[workflow]
    responses[RULES] = []
    responses[PROTECTION] = {
        "contexts": [CONTEXT],
        "checks": [{"context": CONTEXT, "app_id": 15368}],
    }
    head = binding["candidate_sha"]
    nodes = [
        {
            "__typename": "CheckRun",
            "name": CONTEXT,
            "isRequired": True,
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "completedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "databaseId": 501,
            "detailsUrl": f"https://github.com/{DAF}/actions/runs/500/job/501",
            "checkSuite": {
                "app": {"databaseId": 15368},
                "commit": {"oid": head},
                "workflowRun": {"event": "pull_request", "databaseId": 500},
            },
        }
    ]
    contexts = {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": nodes}
    github_pr = {
        "number": pr,
        "state": "OPEN",
        "isDraft": True,
        "headRefOid": head,
        "baseRefOid": BASE,
        "baseRefName": "main",
        "commits": {
            "nodes": [{"commit": {"oid": head, "statusCheckRollup": {"contexts": contexts}}}]
        },
    }
    responses["/graphql"] = {
        "data": {"repository": {"nameWithOwner": DAF, "pullRequest": github_pr}}
    }
    approval = {"schema_version": 1, "binding_sha256": digest(binding), "journal": str(tmp_path)}
    database = tmp_path / "homeci.sqlite"
    posts = []
    dispatch = {"visible": False, "lost": False, "earlier": []}
    shared = "approval_record_path" in binding
    listing = shared_listing() if shared else LISTING
    run_id = responses[listing]["workflow_runs"][0]["id"]

    def api(path, data=None):
        if path == "/graphql":
            assert data == {
                "query": checks.PR_CHECKS,
                "variables": {"owner": "example", "repo": "daf", "number": pr},
            }
            return responses[path]
        if data is not None:
            assert path == workflow + "/dispatches"
            assert live.reservation(database, binding, require_existing=True) == (False, None)
            assert data == {
                "ref": "main",
                "inputs": {
                    "task_sha256": bundle["task_sha256"],
                    "candidate_pr": str(pr),
                    "baseline_sha": BASE,
                    "candidate_sha": binding["candidate_sha"],
                    "expected_forge_sha": VALIDATOR,
                    **({"record_sha256": binding["policy_sha256"]} if shared else {}),
                },
            }
            posts.append(data)
            if dispatch["lost"]:
                raise Refused("github_request_unavailable")
            dispatch["visible"] = True
            return {"workflow_run_id": run_id}
        if path == listing:
            records = responses[path]["workflow_runs"] if dispatch["visible"] else []
            runs = records + dispatch["earlier"]
            return {"total_count": len(runs), "workflow_runs": runs}
        return responses[path]

    def run(*, wait_seconds=0):
        return live.execute(
            bundle, binding, approval, digest(approval), FORGE, wait_seconds=wait_seconds, api=api
        )

    return SimpleNamespace(
        bundle=bundle,
        binding=binding,
        responses=responses,
        approval=approval,
        database=database,
        dispatch=dispatch,
        posts=posts,
        github_pr=github_pr,
        contexts=contexts,
        api=api,
        run=run,
    )


def test_approved_pilot_keeps_draft_and_uses_one_dispatch(live_pilot):
    first = live_pilot.run()
    restarted = live_pilot.run()
    assert first == restarted
    assert first["verification"] == "passed" and first["pr_state"] == "draft"
    assert (first["run_id"], first["run_attempt"], first["job_id"]) == (100, 1, 200)
    assert live.reservation(live_pilot.database, live_pilot.binding) == (False, 100)
    history = json.loads(Path(first["history_file"]).read_text(encoding="utf-8"))["history"]
    assert [event["state"] for event in history] == ["accepted"]
    assert len(live_pilot.posts) == 1


def test_live_pilot_waits_for_attached_checks_before_reserving(live_pilot, monkeypatch):
    pilot = live_pilot
    check = pilot.contexts["nodes"][0]
    pilot.contexts.update(nodes=[], totalCount=0)
    now = 0

    def advance(seconds):
        nonlocal now
        assert seconds == 10 and not pilot.posts and not pilot.database.exists()
        now += seconds
        if now == 10:
            check.update(status="IN_PROGRESS", conclusion=None)
            pilot.contexts.update(nodes=[check], totalCount=1)
        else:
            assert now == 20
            check.update(status="COMPLETED", conclusion="SUCCESS")

    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    assert pilot.run(wait_seconds=20)["state"] == "accepted"
    assert now == 20 and len(pilot.posts) == 1
    pilot.run()
    assert len(pilot.posts) == 1


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("absent", "required_pr_checks_missing"),
        ("manual", "required_pr_check_source_mismatch"),
        ("updated_head", "required_pr_checks_pr_changed"),
        ("failed", "required_pr_check_failed"),
        ("stale_suite", "required_pr_check_source_mismatch"),
        ("wrong_app", "required_pr_check_source_mismatch"),
        ("partial", "partial_or_malformed_listing"),
        ("unavailable_policy", "required_pr_check_policy_unavailable"),
    ],
)
def test_required_pr_check_refusal_leaves_no_reservation(live_pilot, case, reason):
    pilot = live_pilot
    check = pilot.contexts["nodes"][0]
    if case == "absent":
        pilot.contexts.update(nodes=[], totalCount=0)
    elif case == "manual":
        check["checkSuite"]["workflowRun"]["event"] = "workflow_dispatch"
    elif case == "updated_head":
        pilot.github_pr["headRefOid"] = MERGE
    elif case == "failed":
        check["conclusion"] = "FAILURE"
    elif case == "stale_suite":
        check["checkSuite"]["commit"]["oid"] = MERGE
    elif case == "wrong_app":
        check["checkSuite"]["app"]["databaseId"] = 12
    elif case == "partial":
        pilot.contexts["pageInfo"]["hasNextPage"] = True

    def api(path, data=None):
        if case == "unavailable_policy" and path == PROTECTION:
            raise Refused("github_request_failed")
        return pilot.api(path, data)

    with pytest.raises(Refused, match=f"^{reason}$"):
        live.execute(
            pilot.bundle,
            pilot.binding,
            pilot.approval,
            digest(pilot.approval),
            FORGE,
            wait_seconds=0,
            api=api,
        )
    assert not pilot.posts and not pilot.database.exists()


def test_publisher_reuses_exact_draft_and_reports_missing_pr_checks(live_pilot, tmp_path, capsys):
    pilot = live_pilot
    branch = "codex/candidate"
    pull = pilot.responses[PR]
    pull.update(number=7)
    pull["head"]["ref"] = branch
    body = tmp_path / "body.md"
    body.write_text("Exact reviewed candidate.", encoding="utf-8")
    drafts = []
    ready = pilot.contexts["nodes"]
    pilot.contexts.update(nodes=[], totalCount=0)

    def api(path, data=None):
        if path == f"{DAF_ROOT}/git/ref/heads/{branch}":
            return {"ref": f"refs/heads/{branch}", "object": {"sha": HEAD}}
        if path.startswith(f"{DAF_ROOT}/pulls?"):
            return drafts
        if path == f"{DAF_ROOT}/pulls":
            assert data["draft"] is True and data["head"] == branch and data["base"] == "main"
            drafts.append(pull)
            return pull
        return pilot.api(path, data)

    args = [
        "--repository",
        DAF,
        "--branch",
        branch,
        "--head",
        HEAD,
        "--baseline",
        BASE,
        "--title",
        "Candidate",
        "--body-file",
        str(body),
        "--wait-seconds",
        "0",
    ]
    for _ in range(2):
        assert publisher.main(args, api=api) == 2
        result = json.loads(capsys.readouterr().out)
        assert (result["candidate_pr"], result["reason"]) == (7, "required_pr_checks_missing")
    pilot.contexts.update(nodes=ready, totalCount=1)
    assert publisher.main(args, api=api) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "draft_checks_passed"
    assert result["intent"] == pilot.binding["intent"]
    assert result["required_checks"] == [
        {
            "name": CONTEXT,
            "app_id": 15368,
            "url": ready[0]["detailsUrl"],
            "completed_at": ready[0]["completedAt"],
        }
    ]
    assert len(drafts) == 1 and not pilot.posts and not pilot.database.exists()


@pytest.fixture
def packet_inputs(tmp_path):
    output = tmp_path / "packet"
    pilot = make_live_pilot(output / "live-journal", make_evidence(shared=True))
    publication = {
        "state": "draft_checks_passed",
        **{
            name: pilot.binding[name]
            for name in (
                "repository",
                "candidate_pr",
                "baseline_sha",
                "candidate_sha",
                "intent",
            )
        },
        "required_checks": [
            {
                "name": CONTEXT,
                "app_id": 15368,
                "url": f"https://github.com/{DAF}/actions/runs/500/job/501",
                "completed_at": pilot.contexts["nodes"][0]["completedAt"],
            }
        ],
    }
    return pilot, publication, output


def test_generated_packet_requires_approval_and_feeds_operator(packet_inputs, monkeypatch, capsys):
    pilot, publication, output = packet_inputs
    proposal = packet_generator.generate(publication, FORGE, VALIDATOR, output, api=pilot.api)
    files = {path.name: path.read_bytes() for path in output.glob("*.json")}
    assert len(files) == 4
    assert proposal == packet_generator.generate(
        publication, FORGE, VALIDATOR, output, api=pilot.api
    )
    assert files == {path.name: path.read_bytes() for path in output.glob("*.json")}
    assert json.loads(files["binding.json"]) == pilot.binding
    assert json.loads(files["task.json"]) == pilot.bundle
    assert proposal["approval_sha256"] == digest(json.loads(files["approval.json"]))
    assert proposal["publication"] == publication
    assert proposal["state"] == "approval_required"
    assert not pilot.posts and not any(pilot.database.parent.iterdir())
    monkeypatch.setattr(live, "execute", partial(live.execute, api=pilot.api))
    args = [*proposal["argv"][2:], "--wait-seconds", "0"]
    assert live.main(args) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_digest"
    assert not pilot.posts and not pilot.database.exists()
    args[args.index(packet_generator.APPROVED_DIGEST)] = proposal["approval_sha256"]
    job = pilot.contexts["nodes"][0]
    job["checkSuite"]["workflowRun"]["event"] = "workflow_dispatch"
    assert live.main(args) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "required_pr_check_source_mismatch"
    assert not pilot.posts and not pilot.database.exists()
    job["checkSuite"]["workflowRun"]["event"] = "pull_request"
    assert live.main(args) == 0
    assert json.loads(capsys.readouterr().out)["run_attempt"] == 1
    assert live.main(args) == 0
    assert len(pilot.posts) == 1


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("head", "wrong_pr_revision"),
        ("baseline", "candidate_main_revision_changed"),
        ("check_age", "required_pr_check_stale"),
        ("check_changed", "published_pr_check_evidence_changed"),
        ("manual", "required_pr_check_source_mismatch"),
        ("record", "python_policy_binding_mismatch"),
    ],
)
def test_packet_refuses_changed_evidence(packet_inputs, fault, reason):
    pilot, publication, output = packet_inputs
    if fault == "head":
        pilot.responses[PR]["head"]["sha"] = MERGE
    elif fault == "baseline":
        pilot.responses[MAIN]["object"]["sha"] = MERGE
    elif fault == "check_age":
        pilot.contexts["nodes"][0]["completedAt"] = (
            datetime.now(UTC) - timedelta(days=8)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif fault == "check_changed":
        publication["required_checks"][0]["completed_at"] = "2026-01-01T00:00:00Z"
    elif fault == "manual":
        pilot.contexts["nodes"][0]["checkSuite"]["workflowRun"]["event"] = "workflow_dispatch"
    elif fault == "record":
        path = pilot.binding["approval_record_path"]
        blob = pilot.responses[f"{FORGE_ROOT}/contents/{path}?ref={VALIDATOR}"]
        policy = json.loads(base64.b64decode(blob["content"]))
        policy["candidate_sha"] = MERGE
        blob["content"] = base64.b64encode(json.dumps(policy).encode()).decode()
    with pytest.raises(Refused, match=f"^{reason}$"):
        packet_generator.generate(publication, FORGE, VALIDATOR, output, api=pilot.api)
    assert not pilot.posts and not output.exists()


def test_packet_refuses_a_conflicting_journal(packet_inputs):
    pilot, publication, output = packet_inputs
    packet_generator.generate(publication, FORGE, VALIDATOR, output, api=pilot.api)
    conflicting = {**pilot.binding, "task_sha256": "e" * 64}
    live.reservation(pilot.database, conflicting, create=True)
    journal = pilot.database.read_bytes()
    with pytest.raises(Refused, match="^conflicting_pilot_journal$"):
        packet_generator.generate(publication, FORGE, VALIDATOR, output, api=pilot.api)
    assert pilot.database.read_bytes() == journal and not pilot.posts


@pytest.mark.parametrize("restart", [False, True])
def test_live_pilot_observes_lost_response_without_dispatch_retry(live_pilot, monkeypatch, restart):
    live_pilot.dispatch["lost"] = True
    if restart:
        first = live_pilot.run()
        assert first["reason"] == "reserved_run_not_observed"
        journal_bytes = live_pilot.database.read_bytes()
        live_pilot.dispatch["visible"] = True
        recovered = live_pilot.run()
        assert live_pilot.database.read_bytes() == journal_bytes
    else:
        times = iter((0, 0, 10))

        def make_run_visible(seconds):
            assert seconds == 10
            live_pilot.dispatch["visible"] = True

        monkeypatch.setattr(
            live, "time", SimpleNamespace(monotonic=lambda: next(times), sleep=make_run_visible)
        )
        recovered = live_pilot.run(wait_seconds=10)
    assert (recovered["state"], recovered["run_id"], recovered["job_id"]) == ("accepted", 100, 200)
    history = json.loads(Path(recovered["history_file"]).read_text(encoding="utf-8"))["history"]
    assert [(item["state"], item.get("reason")) for item in history] == [
        ("blocked", "dispatch_outcome_unknown"),
        ("blocked", "reserved_run_not_observed"),
        ("accepted", None),
    ]
    assert live.reservation(live_pilot.database, live_pilot.binding) == (False, None)
    assert len(live_pilot.posts) == 1


@pytest.mark.parametrize("listing_recovers", [True, False])
def test_live_pilot_rechecks_temporarily_unlisted_run(tmp_path, monkeypatch, listing_recovers):
    pilot = make_live_pilot(tmp_path, make_evidence(shared=True))
    for endpoint in (RUN, ATTEMPT):
        pilot.responses[endpoint].update(status="queued", conclusion=None)
    now = 0

    def api(path, data=None):
        if path == shared_listing() and pilot.posts and (not listing_recovers or now == 0):
            assert live.reservation(pilot.database, pilot.binding) == (False, 100)
            return {"total_count": 0, "workflow_runs": []}
        return pilot.api(path, data)

    def advance(seconds):
        nonlocal now
        assert seconds == 10 and now == 0
        now += seconds
        for endpoint in (RUN, ATTEMPT):
            pilot.responses[endpoint].update(status="completed", conclusion="success")

    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    result = live.execute(
        pilot.bundle,
        pilot.binding,
        pilot.approval,
        digest(pilot.approval),
        FORGE,
        wait_seconds=10,
        api=api,
    )

    assert now == 10
    assert len(pilot.posts) == 1
    assert live.reservation(pilot.database, pilot.binding) == (False, 100)
    history = json.loads(Path(result["history_file"]).read_bytes())["history"]
    assert history[0]["state"] == "blocked"
    assert history[0]["reason"] == "reserved_run_missing_from_listing"
    assert all((event["run_id"], event["run_attempt"]) == (100, 1) for event in history)
    if listing_recovers:
        assert [event["state"] for event in history] == ["blocked", "accepted"]
        assert (result["state"], result["job_id"], result["pr_state"]) == ("accepted", 200, "draft")
    else:
        assert result["state"] == "blocked"
        assert result["reason"] == "reserved_run_missing_from_listing"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("conflict", "run_listing_does_not_match_single_attempt"),
        ("wrong_title", "run_listing_does_not_match_single_attempt"),
        ("wrong_workflow", "run_listing_does_not_match_single_attempt"),
        ("duplicate", "run_listing_does_not_match_single_attempt"),
        ("rerun", "unexpected_additional_run_attempt"),
        ("partial", "partial_or_malformed_listing"),
    ],
)
def test_live_pilot_does_not_retry_disputed_listing(tmp_path, monkeypatch, case, reason):
    pilot = make_live_pilot(tmp_path, make_evidence(shared=True))

    def api(path, data=None):
        response = pilot.api(path, data)
        if path != shared_listing() or not pilot.posts:
            return response
        original = response["workflow_runs"][0]
        if case == "conflict":
            return {"workflow_runs": [{**original, "id": 101}], "total_count": 1}
        if case == "wrong_title":
            return {"workflow_runs": [{**original, "display_title": "Other run"}], "total_count": 1}
        if case == "wrong_workflow":
            return {"workflow_runs": [{**original, "workflow_id": 43}], "total_count": 1}
        if case == "duplicate":
            return {"workflow_runs": [original, {**original, "id": 101}], "total_count": 2}
        if case == "rerun":
            return {"workflow_runs": [{**original, "run_attempt": 2}], "total_count": 1}
        return {"workflow_runs": [], "total_count": 1}

    def unexpected_retry(_seconds):
        pytest.fail("Disputed evidence must block without retrying")

    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: 0, sleep=unexpected_retry))
    result = live.execute(
        pilot.bundle,
        pilot.binding,
        pilot.approval,
        digest(pilot.approval),
        FORGE,
        wait_seconds=10,
        api=api,
    )
    assert (result["state"], result["reason"]) == ("blocked", reason)
    assert len(pilot.posts) == 1


@pytest.mark.parametrize(
    "case", ["digest", "binding", "known_run", "old_history", "old_reservation"]
)
def test_live_pilot_refuses_before_any_dispatch(live_pilot, tmp_path, case):
    pilot = live_pilot
    approval_sha = digest(pilot.approval)
    reason = {
        "digest": "live_approval_digest_changed",
        "binding": "live_python_approval_binding_changed",
        "known_run": "unreserved_dispatch_present",
        "old_history": "dispatch_history_without_reservation",
        "old_reservation": "dispatch_journal_in_use",
    }[case]
    if case == "digest":
        pilot.approval["journal"] = str(tmp_path / "other")
    elif case == "binding":
        pilot.approval["binding_sha256"] = "0" * 64
        approval_sha = digest(pilot.approval)
    elif case == "known_run":
        pilot.dispatch["visible"] = True
    elif case == "old_history":
        directory = tmp_path / "python-pilot-history"
        directory.mkdir()
        (directory / "python-pilot.json").write_text("{}", encoding="utf-8")
    elif case == "old_reservation":
        live.reservation(pilot.database, {**pilot.binding, "task_sha256": "0" * 64}, create=True)

    def api(path, data=None):
        assert case not in {"digest", "binding", "old_history"}
        return pilot.api(path, data)

    with pytest.raises(Refused, match=f"^{reason}$"):
        live.execute(
            pilot.bundle,
            pilot.binding,
            pilot.approval,
            approval_sha,
            FORGE,
            wait_seconds=0,
            api=api,
        )
    assert pilot.posts == []
    if case != "old_reservation":
        assert not pilot.database.exists()


def test_live_pilot_does_not_send_if_forge_moves_after_reservation(live_pilot):
    pilot = live_pilot
    forge_main = FORGE_ROOT + "/git/ref/heads/main"

    def api(path, data=None):
        if path == forge_main and pilot.database.exists():
            return {"ref": "refs/heads/main", "object": {"sha": MERGE}}
        return pilot.api(path, data)

    with pytest.raises(Refused, match="^validator_main_revision_changed$"):
        live.execute(
            pilot.bundle,
            pilot.binding,
            pilot.approval,
            digest(pilot.approval),
            FORGE,
            wait_seconds=0,
            api=api,
        )
    assert pilot.run()["reason"] == "reserved_run_not_observed"
    assert pilot.posts == []


def test_candidate_drift_after_green_pr_checks_blocks_before_reservation(live_pilot):
    pilot = live_pilot

    def api(path, data=None):
        response = pilot.api(path, data)
        if path == "/graphql":
            pilot.responses[PR]["head"]["sha"] = MERGE
        return response

    with pytest.raises(Refused, match="^wrong_pr_revision$"):
        live.execute(
            pilot.bundle,
            pilot.binding,
            pilot.approval,
            digest(pilot.approval),
            FORGE,
            wait_seconds=0,
            api=api,
        )
    assert not pilot.posts and not pilot.database.exists()
    assert live.reservation(pilot.database, pilot.binding) == (False, None)


def test_two_approved_operators_can_only_start_one_dispatch(live_pilot):
    pilot = live_pilot
    ready = Barrier(2, timeout=10)

    def api(path, data=None):
        result = pilot.api(path, data)
        if path == LISTING:
            ready.wait()
        return result

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(live.dispatch_if_new, pilot.database, pilot.binding, api, 0)
            for _ in range(2)
        ]
        assert [future.result(timeout=15) for future in futures] == [None, None]
    assert len(pilot.posts) == 1
    assert live.reservation(pilot.database, pilot.binding) == (False, 100)


def test_two_approved_drafts_share_one_workflow_and_recover_original_attempt(tmp_path):
    paths = [tmp_path / name for name in ("first", "second")]
    for path in paths:
        path.mkdir()
    first = make_live_pilot(paths[0], make_evidence(shared=True))
    second = make_live_pilot(
        paths[1], make_evidence(shared=True, candidate="f" * 40, pr=8, run_id=101)
    )
    assert first.binding["policy_sha256"] != second.binding["policy_sha256"]
    for field in ("forge_revision", "workflow_id", "workflow_sha256", "baseline_sha"):
        assert first.binding[field] == second.binding[field]
    accepted = first.run()
    assert accepted["verification"] == "passed" and accepted["pr_state"] == "draft"
    assert first.run() == accepted and len(first.posts) == 1
    second.dispatch.update(lost=True, earlier=first.responses[shared_listing()]["workflow_runs"])
    assert second.run()["reason"] == "reserved_run_not_observed"
    reservation_bytes = second.database.read_bytes()
    second.dispatch["visible"] = True
    recovered = second.run()
    assert (
        recovered["verification"],
        recovered["pr_state"],
        recovered["run_id"],
        recovered["job_id"],
    ) == (
        "passed",
        "draft",
        101,
        201,
    )
    assert second.database.read_bytes() == reservation_bytes and len(second.posts) == 1
    history = json.loads(Path(recovered["history_file"]).read_bytes())["history"]
    assert [(item["state"], item.get("reason")) for item in history] == [
        ("blocked", "dispatch_outcome_unknown"),
        ("blocked", "reserved_run_not_observed"),
        ("accepted", None),
    ]


@pytest.mark.parametrize("fault", ["missing", "mismatch", "other_task", "other_revision"])
def test_shared_records_refuse_before_reserving_or_dispatching(tmp_path, fault):
    evidence = make_evidence(shared=True)
    bundle, binding, responses = evidence
    record = f"{FORGE_ROOT}/contents/{binding['approval_record_path']}?ref={VALIDATOR}"
    if fault == "mismatch":
        wrong = json.loads(base64.b64decode(responses[record]["content"]))
        wrong["candidate_pr"] = 8
        raw = json.dumps(wrong).encode()
        responses[record]["content"] = base64.b64encode(raw).decode()
        binding["policy_sha256"] = hashlib.sha256(raw).hexdigest()
        request = {
            **bundle["request"],
            "plan_sha256": digest({k: v for k, v in binding.items() if k != "task_sha256"}),
        }
        bundle = prepare_task(request)
        binding["task_sha256"] = bundle["task_sha256"]
    pilot = make_live_pilot(tmp_path, (bundle, binding, responses))
    if fault == "missing":
        responses[record] = {"message": "Not Found"}
    if fault in {"other_task", "other_revision"}:
        existing = deepcopy(responses[shared_listing()]["workflow_runs"][0])
        if fault == "other_task":
            existing["display_title"] = existing["display_title"].replace(
                bundle["task_sha256"], "f" * 64
            )
        else:
            existing["head_sha"] = "f" * 40
        pilot.dispatch["earlier"] = [existing]
    reason = {
        "missing": "wrong_evidence_file",
        "mismatch": "python_policy_binding_mismatch",
        "other_task": "run_listing_does_not_match_single_attempt",
        "other_revision": "run_listing_does_not_match_single_attempt",
    }[fault]
    with pytest.raises(Refused, match=f"^{reason}$"):
        pilot.run()
    assert pilot.posts == [] and not pilot.database.exists()
