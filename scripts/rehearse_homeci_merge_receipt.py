"""Exercise the qualification profile with offline stand-ins for HomeCI control-plane evidence."""

import base64
import json
import shutil
from pathlib import Path

import repository_merge_gate as gate
from collect_homeci_merge_receipt import collect, receipt_wire
from disposable_git_server import running_server
from homeci_merge_evidence import KIND, OBSERVATION_DOMAIN, PROFILE, RECEIPT_DOMAIN
from rehearse_repository_merge_gate import crypto, expect_refusal, sign
from victoria_receipt import PRODUCER_DOMAIN, byte_digest

from daf.contract import canonical, digest

TEST_FILE = Path(__file__).with_name("check_merge_gate_document.py")


def sign_observation(fixture, key, statement):
    return {
        "statement": statement,
        "signature": base64.b64encode(
            sign(key, OBSERVATION_DOMAIN + canonical(statement).encode(), fixture.root)
        ).decode(),
        "public_key_pem": crypto("pkey", "-in", key, "-pubout").decode("ascii"),
    }


def write_receipt(fixture, name, identity, *, domain=RECEIPT_DOMAIN):
    claim, archive = receipt_wire(identity)
    path = fixture.root / name
    path.mkdir()
    (path / "producer.json").write_bytes(claim)
    (path / "producer.sig").write_bytes(sign(fixture.producer, domain + claim, fixture.root))
    (path / "checkout.zip").write_bytes(archive)
    return path


def collect_offline(fixture, mirror, proposal, approval, readback):
    identity, files = collect(
        mirror,
        fixture.state,
        proposal,
        approval,
        readback,
        TEST_FILE.read_bytes(),
        fixture.producer_public,
        lambda message: sign(fixture.producer, message, fixture.root),
        now=fixture.now,
    )
    folder = fixture.root / "collected"
    folder.mkdir()
    for name, value in files.items():
        (folder / name).write_bytes(value)
    return folder, identity


def install_policy(f, trusted_test):
    observer = f.root / "offline-observer.key"
    crypto("genpkey", "-algorithm", "Ed25519", "-out", observer)
    f.policy.update(
        profile=PROFILE,
        runner="offline-homeci-control-plane-fixture",
        homeci_workflow="offline-doc-qualification",
        workflow_revision="1" * 40,
        trusted_test_sha256=byte_digest(trusted_test),
        observation_key_sha256=byte_digest(crypto("pkey", "-in", observer, "-pubout")),
    )
    f.policy_file.write_text(canonical(f.policy), encoding="utf-8")
    return observer


def observation_identity(f, approval):
    scope = approval["statement"]["scope"]
    return {
        "schema_version": 1,
        "kind": KIND,
        "scope": scope,
        "approval_sha256": digest(approval["statement"]),
        "workflow": f.policy["homeci_workflow"],
        "workflow_revision": f.policy["workflow_revision"],
        "runner": f.policy["runner"],
        "result": "passed",
        "checkout_commit": scope["proposed"],
        "checkout_blob_sha256": scope["candidate_blob_sha256"],
        "run_id": 1201,
        "run_attempt": 1,
        "job_id": 1301,
        "completed_at": gate.stamp(f.now),
    }


def exercise(fixture, *, server_factory=running_server, collector=collect_offline):
    f = fixture
    observer = install_policy(f, TEST_FILE.read_bytes())
    cases = {}
    with server_factory(f.repo, f.state, f.cert, f.tls_key) as server:
        proposal = f.candidate(server, "homeci-qualification")
        alternate = f.candidate(server, "other-doc-commit")
        approval = f.approve(proposal)
        identity = observation_identity(f, approval)
        readback = sign_observation(f, observer, identity)
        mirror = f.root / "collector.git"
        shutil.copytree(f.repo, mirror, ignore=shutil.ignore_patterns("hooks"))
        fixture_receipt = write_receipt(
            f,
            "legacy-fixture",
            {**identity, "kind": "synthetic-homeci-merge-test"},
            domain=PRODUCER_DOMAIN,
        )
        wrong_domain = write_receipt(f, "legacy-domain", identity, domain=PRODUCER_DOMAIN)

        def admit(receipt, observation=readback):
            return server.admit(
                proposal,
                approval,
                receipt,
                f.producer_public,
                homeci_readback=observation,
                now=f.now,
            )

        cases["missing_observation"] = expect_refusal(
            lambda: admit(fixture_receipt, None), "homeci_observation_missing"
        )
        cases["legacy_fixture"] = expect_refusal(
            lambda: admit(fixture_receipt), "evidence_invalid_or_changed"
        )
        cases["legacy_signature_domain"] = expect_refusal(
            lambda: admit(wrong_domain), "evidence_invalid_or_changed"
        )
        other_scope = gate.build_scope(f.repo, f.policy, **alternate)
        for name, changed in (
            ("wrong_attempt", {"run_attempt": 2}),
            ("wrong_job", {"job_id": 1302}),
            ("wrong_run", {"run_id": 1202}),
            ("wrong_commit", {"scope": other_scope, "checkout_commit": other_scope["candidate"]}),
            ("wrong_approval", {"approval_sha256": "f" * 64}),
        ):
            wrong = write_receipt(f, name, {**identity, **changed})
            cases[name] = expect_refusal(
                lambda wrong=wrong: admit(wrong), "evidence_invalid_or_changed"
            )
            assert f.main() == f.base
        rerun = sign_observation(f, observer, {**identity, "run_attempt": 2})
        cases["rerun_observation"] = expect_refusal(
            lambda: admit(fixture_receipt, rerun), "homeci_observation_invalid"
        )
        main_change = f"{proposal['candidate']}:{gate.MAIN}"
        refused = f.push(server, "publisher", main_change)
        assert refused.returncode and "merge_decision_missing" in refused.stderr
        assert f.main() == f.base
        cases["publisher_before_evidence"] = "merge_decision_missing"

        receipt, observed = collector(f, mirror, proposal, approval, readback)
        assert canonical(observed) == canonical(identity)
        decision = admit(receipt)
        pushed = f.push(server, "publisher", main_change)
        assert pushed.returncode == 0, pushed.stderr
        receipt_identity = json.loads((receipt / "producer.json").read_bytes())["identity"]
        assert f.main() == identity["checkout_commit"] == receipt_identity["scope"]["proposed"]
        return {
            "source": "offline rehearsal with synthetic HomeCI control-plane and issuer keys",
            "main_before": f.base,
            "main_after": f.main(),
            "decision": decision,
            "receipt_identity": receipt_identity,
            "policy": dict(f.policy),
            "approval": approval,
            "observation": readback,
            "producer_public_pem": f.producer_public.decode("ascii"),
            "receipt_files_base64": {
                name: base64.b64encode((receipt / name).read_bytes()).decode("ascii")
                for name in ("producer.json", "producer.sig", "checkout.zip")
            },
            "cases": cases,
        }
