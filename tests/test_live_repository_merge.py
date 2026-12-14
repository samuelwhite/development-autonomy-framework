"""Exercise the relay outcome and the operator's durable journal and ref protections."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from live_repository_merge import Journal, retain_standing_relay_status  # noqa: E402
from rehearse_live_repository_merge import rehearse  # noqa: E402
from rehearse_repository_merge_gate import Fixture, openssl_path  # noqa: E402

from daf.contract import Refused  # noqa: E402


def test_records_verified_native_ids_without_exporting_the_journal(tmp_path):
    scope = {"repository": "example-mirror", "candidate": "ab" * 20, "private": "omit this"}
    task = SimpleNamespace(scope=scope, root=tmp_path)
    path = tmp_path / "standing-relay.json"
    evidence = {"run_id": 123456789012345678, "run_attempt": 1, "job_id": 987654321012345678}
    Journal(tmp_path).record(
        "publication",
        {
            "decision": {
                "homeci_evidence": {
                    **evidence,
                    "observation_sha256": "cd" * 32,
                }
            }
        },
    )
    retain_standing_relay_status(
        path,
        task,
        {"state": "pending", "reason": "publication_not_yet_observed"},
    )
    pending = json.loads(path.read_bytes())
    assert pending["run_id"] == str(evidence["run_id"])
    assert pending["job_id"] == str(evidence["job_id"])
    assert pending["run_attempt"] == 1
    assert "main" not in pending and "observation_sha256" not in pending
    retain_standing_relay_status(
        path,
        task,
        {"state": "landed", "main": scope["candidate"], **evidence},
    )
    assert json.loads(path.read_bytes()) == {
        "schema_version": 1,
        "kind": "standing-relay",
        "repository": "example-mirror",
        "candidate_sha": scope["candidate"],
        "state": "landed",
        "main": scope["candidate"],
        "run_id": str(evidence["run_id"]),
        "run_attempt": 1,
        "job_id": str(evidence["job_id"]),
    }
    retain_standing_relay_status(path, task, {"state": "refused", "reason": "base_moved"})
    refused = json.loads(path.read_bytes())
    assert refused["reason"] == "base_moved" and "run_id" not in refused and "main" not in refused
    occupied = tmp_path / "approval.json"
    occupied.write_text('{"approval":"keep"}', encoding="utf-8")
    with pytest.raises(Refused, match="standing_relay_status_path_occupied"):
        retain_standing_relay_status(occupied, task, {"state": "refused", "reason": "base_moved"})
    assert json.loads(occupied.read_bytes()) == {"approval": "keep"}


@pytest.fixture
def operator_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(openssl_path().parent) + os.pathsep + os.environ["PATH"])
    return Fixture(tmp_path)


def test_restart_uses_original_run_and_already_landed_ref(operator_fixture):
    result = rehearse(operator_fixture)
    assert result["dispatches"] == result["pushes"] == 1
    assert result["verdict"]["run_id"] == result["native"]["run_id"]
    assert result["verdict"]["main"] == result["candidate"] == result["main"]


def test_moved_base_blocks_at_publication_and_after_restart(operator_fixture):
    result = rehearse(operator_fixture, moved=True)
    assert result["dispatches"] == result["pushes"] == 1
    assert result["verdict"]["reason"] == "base_moved"
    assert result["main"] == result["competing_main"] != result["candidate"]
