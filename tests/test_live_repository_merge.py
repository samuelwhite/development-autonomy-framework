"""Regress the operator journal and ref protections through real loopback Git HTTPS."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from rehearse_live_repository_merge import rehearse  # noqa: E402
from rehearse_repository_merge_gate import Fixture, openssl_path  # noqa: E402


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
