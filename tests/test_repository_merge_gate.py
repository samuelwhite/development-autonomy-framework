"""Disposable HTTPS merge-gate integration regressions."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import repository_merge_gate as gate  # noqa: E402
from collect_homeci_merge_receipt import collect  # noqa: E402
from disposable_git_server import git_environment, running_server  # noqa: E402
from rehearse_homeci_merge_receipt import (  # noqa: E402
    TEST_FILE,
    install_policy,
    observation_identity,
    sign_observation,
)
from rehearse_homeci_merge_receipt import (
    exercise as exercise_homeci,
)
from rehearse_repository_merge_gate import Fixture, exercise, openssl_path  # noqa: E402

from daf.contract import Refused  # noqa: E402


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(openssl_path().parent) + os.pathsep + os.environ["PATH"])
    return Fixture(tmp_path.resolve())


def test_real_authenticated_git_and_independent_signed_gate(fixture):
    report = exercise(fixture)
    cases = report["cases"]
    assert report["transport"] == "authenticated Git smart HTTPS over loopback"
    assert report["fixture"].startswith("offline HomeCI")
    assert cases["developer_feature_push"]["state"] == "accepted"
    assert cases["developer_direct"]["diagnostic"] == "main_requires_publisher"
    assert cases["claimed_publisher_username"]["state"] == "refused_http_401"
    assert cases["wrong_commit_receipt"]["reason"] == "evidence_invalid_or_changed"
    assert cases["changed_active_policy"]["diagnostic"] == "policy_changed"
    landed = cases["landed"]
    assert landed["base"] != landed["main"] == landed["tested_commit"]
    assert landed["refused_competing_commit"] != landed["main"]
    assert cases["moved_base"]["main"] == landed["main"] == fixture.main()


def test_scope_checks_reject_additional_paths_and_a_different_proposed_commit(fixture):
    f = fixture
    with running_server(f.repo, f.state, f.cert, f.tls_key) as server:
        proposal = f.candidate(server, "single-doc")
        with pytest.raises(Refused, match="fast_forward_required"):
            gate.build_scope(f.repo, f.policy, **{**proposal, "proposed": f.base})
        (f.work / "extra.txt").write_text("disallowed", encoding="utf-8")
        f.git("add", "extra.txt")
        f.git("commit", "--amend", "--no-edit")
        changed = f.git("rev-parse", "HEAD").stdout.strip()
        assert (
            f.push(
                server, "developer", f"{changed}:{proposal['candidate_ref']}", "--force"
            ).returncode
            == 0
        )
        with pytest.raises(Refused, match="one_document_change_required"):
            gate.build_scope(
                f.repo, f.policy, **{**proposal, "candidate": changed, "proposed": changed}
            )
        assert f.main() == f.base


def test_hook_refuses_untrusted_invocation_with_no_server_identity():
    env = git_environment()
    env.pop("DAF_MERGE_SERVER_ROLE", None)
    result = subprocess.run(
        [sys.executable, "-I", "-B", gate.__file__],
        env=env,
        input=f"{gate.ZERO} {gate.ZERO} {gate.MAIN}\n",
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "server_identity_required" in result.stderr


def test_homeci_qualification_rejects_foreign_receipts_before_exact_https_merge(fixture):
    result = exercise_homeci(fixture)
    landed = result["main_after"]
    assert result["main_before"] != landed
    assert result["receipt_identity"]["checkout_commit"] == landed
    assert result["receipt_identity"]["scope"]["candidate"] == landed
    assert result["decision"]["scope"]["proposed"] == landed
    assert result["cases"]["legacy_fixture"]["state"] == "refused"
    assert result["cases"]["wrong_attempt"]["state"] == "refused"
    assert result["cases"]["wrong_commit"]["state"] == "refused"
    assert result["cases"]["wrong_approval"]["state"] == "refused"


def test_collector_requires_independent_pass_before_using_signer(fixture):
    f = fixture
    trusted_test = b"raise SystemExit(1)"
    observer = install_policy(f, trusted_test)
    with running_server(f.repo, f.state, f.cert, f.tls_key) as server:
        proposal = f.candidate(server, "collector-rejects-false-success")
        approval = f.approve(proposal)
        statement = observation_identity(f, approval)
        readback = sign_observation(f, observer, statement)

        def signer(_message):
            pytest.fail("Collector touched the signing key for refused evidence")

        def collect_test(observed, test):
            return collect(
                f.repo,
                f.state,
                proposal,
                approval,
                observed,
                test,
                f.producer_public,
                signer,
                now=f.now,
            )

        with pytest.raises(Refused, match="homeci_independent_test_failed"):
            collect_test(readback, trusted_test)
        with pytest.raises(Refused, match="trusted_test_changed"):
            collect_test(readback, TEST_FILE.read_bytes())
        wrong_checkout = sign_observation(f, observer, {**statement, "checkout_commit": f.base})
        with pytest.raises(Refused, match="homeci_observation_mismatch"):
            collect_test(wrong_checkout, trusted_test)
        assert f.main() == f.base
