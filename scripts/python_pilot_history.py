"""Retain bounded Python pilot observations and export a Mission Control snapshot."""

import json
import sqlite3
from contextlib import closing

from document_pilot import write_snapshot

from daf.contract import digest, require
from daf.receipt_bridge import (
    append_observation,
    journal_directory,
    local_path,
    observation_history,
)

VISIBLE = 8
FIELDS = (
    "reason",
    "run_id",
    "run_attempt",
    "job_id",
    "runner",
    "run_conclusion",
    "pr_state",
    "merge_commit_sha",
    "merge_tree_matches_candidate",
)


def history_rows(database, approval):
    if not database.exists():
        return []
    with observation_history(database) as db:
        latest = db.execute(
            "SELECT rowid, hash, body FROM observations ORDER BY rowid DESC LIMIT ?", (VISIBLE - 1,)
        ).fetchall()
        first = db.execute(
            "SELECT rowid, hash, body FROM observations ORDER BY rowid LIMIT 1"
        ).fetchone()
    if first is not None and first[0] != latest[-1][0]:
        latest.append(first)
    rows = []
    for _rowid, fingerprint, body in reversed(latest):
        event = json.loads(body)
        require(
            digest(event) == fingerprint and event["approval_sha256"] == approval,
            "python_pilot_history_binding_changed",
        )
        rows.append(event)
    return rows


def retain(journal, task, binding, observe):
    directory = local_path(journal_directory(journal) / "python-pilot-history")
    directory.mkdir(exist_ok=True)
    directory = journal_directory(directory, "journal.sqlite", "export-lock.sqlite")
    database = directory / "journal.sqlite"
    approval = digest(binding)
    with closing(sqlite3.connect(directory / "export-lock.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        rows = history_rows(database, approval)
        result = observe()
        if result.get("task_sha256") != task["task_sha256"]:
            return result
        previous = rows[-1] if rows else None
        known_run = previous.get("known_run_id") if previous else None
        if known_run is not None and result.get("run_id") not in (None, known_run):
            result = {
                **{
                    key: value
                    for key, value in result.items()
                    if key not in (*FIELDS, "run_status", "run_id", "evidence_url", "artifacts")
                },
                "state": "blocked",
                "verification": "incomplete",
                "reason": "python_pilot_history_run_changed",
            }
        if result["state"] in {"accepted", "pending"}:
            known_run = result["run_id"]
        event = {"state": result["state"], **{key: result[key] for key in FIELDS if key in result}}
        if previous is None or previous["observation"] != event:
            append_observation(
                directory,
                {
                    "approval_sha256": approval,
                    "known_run_id": known_run,
                    "sequence": previous["sequence"] + 1 if previous else 1,
                    "observation": event,
                },
            )
            rows = history_rows(database, approval)
        history = [{"sequence": row["sequence"], **row["observation"]} for row in rows]
        request = task["request"]
        projection = {
            "schema_version": 1,
            "kind": "python-pilot",
            "repository": binding["repository"],
            "task": request["milestone_id"],
            "task_sha256": task["task_sha256"],
            "attempt": request["attempt_id"],
            "file": binding["candidate_path"],
            "candidate_sha": binding["candidate_sha"],
            "draft_pr": binding["candidate_pr"],
            "validator_repository": binding["forge_repository"],
            "workflow_revision": binding["forge_revision"],
            "workflow_id": binding["workflow_id"],
            "history": history,
        }
        target = directory / "python-pilot.json"
        write_snapshot(target, projection)
    return {**result, "history_file": str(target)}
