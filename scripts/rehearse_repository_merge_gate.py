"""End-to-end DAF merge gate rehearsal with a labelled offline HomeCI producer."""

import argparse
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import repository_merge_gate as gate  # noqa: E402
from disposable_git_server import credential, git_environment, running_server  # noqa: E402
from victoria_receipt import PRODUCER_DOMAIN, byte_digest  # noqa: E402

from daf.contract import Refused, canonical, digest  # noqa: E402

PATH = "docs/merge-gate.md"
BASELINE = b"# Disposable documentation\n"
TEST = b"""import sys
text = sys.stdin.buffer.read().decode("utf-8")
assert text.startswith("# Disposable documentation\\n")
assert "\\n## Verification\\n" in text
assert text.split("## Verification\\n", 1)[1].strip()
"""


def openssl_path():
    executable = shutil.which("openssl")
    if not executable and sys.platform == "win32":
        git_exec = Path(subprocess.check_output(["git", "--exec-path"], text=True).strip())
        executable = str(git_exec.parents[2] / "usr" / "bin" / "openssl.exe")
    if not executable or not Path(executable).is_file():
        raise RuntimeError("OpenSSL 3 is required for this rehearsal")
    return Path(executable).resolve()


def crypto(*args):
    return subprocess.check_output(["openssl", *map(str, args)], stderr=subprocess.PIPE, timeout=15)


def sign(private_key, message, root):
    # OpenSSL Ed25519 requires a seekable input.
    with TemporaryDirectory(dir=root) as directory:
        wire = Path(directory) / "message"
        wire.write_bytes(message)
        return crypto("pkeyutl", "-sign", "-rawin", "-inkey", private_key, "-in", wire)


class Fixture:
    def __init__(self, root):
        self.root = root
        self.repo, self.state, self.work = (
            root / name for name in ("sandbox.git", "state", "client")
        )
        self.state.mkdir()
        (self.state / "decisions").mkdir()
        self.work.mkdir()
        self.cert, self.tls_key = root / "transport.pem", root / "transport.key"
        self.approver, self.producer = root / "approver.key", root / "producer.key"
        self.git("init", "--bare", str(self.repo))
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "DAF disposable fixture")
        self.git("config", "user.email", "disposable@example.invalid")
        (self.work / PATH).parent.mkdir()
        (self.work / PATH).write_bytes(BASELINE)
        self.git("add", PATH)
        self.git("commit", "-m", "Seed disposable documentation")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        # Initial seeding precedes installation of the authenticated serving boundary.
        self.git("push", str(self.repo), "HEAD:refs/heads/main")
        for key in (self.approver, self.producer):
            crypto("genpkey", "-algorithm", "Ed25519", "-out", key)
        crypto(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-noenc",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            self.tls_key,
            "-out",
            self.cert,
        )
        self.approver_raw = crypto("pkey", "-in", self.approver, "-pubout", "-outform", "DER")[-32:]
        self.producer_public = crypto("pkey", "-in", self.producer, "-pubout")
        self.policy = {
            "schema_version": 1,
            "profile": "disposable-homeci-fixture",
            "repository": "disposable-documentation",
            "target_ref": gate.MAIN,
            "path": PATH,
            "runner": "synthetic-homeci",
            "trusted_test_sha256": byte_digest(TEST),
            "approver_key_sha256": byte_digest(self.approver_raw),
            "producer_key_sha256": byte_digest(self.producer_public),
        }
        self.policy_file = self.state / "policy.json"
        self.policy_file.write_text(canonical(self.policy), encoding="utf-8")
        self.next_run = 0
        self.now = gate.clock()

    def git(self, *args, env=None, check=True):
        result = subprocess.run(
            ["git", "-C", str(self.work), *args],
            env=env or git_environment(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if check and result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        return result

    def main(self):
        return gate.ref(self.repo, gate.MAIN)

    def client_git(self, role, *args, env):
        return self.git(*args, env=env, check=False)

    def push(self, server, role, spec, *args, claimed_role=None, headers=()):
        git_env = git_environment()
        auth = credential(claimed_role or role, server.secrets[role])
        config = [("http.extraHeader", "Authorization: " + auth)]
        config += [("http.extraHeader", h) for h in headers]
        config.append(("http.sslCAInfo", str(self.cert)))
        if sys.platform == "win32":
            config.append(("http.sslBackend", "openssl"))
        git_env["GIT_CONFIG_COUNT"] = str(len(config))
        for index, (name, value) in enumerate(config):
            git_env[f"GIT_CONFIG_KEY_{index}"] = name
            git_env[f"GIT_CONFIG_VALUE_{index}"] = value
        return self.client_git(role, "push", *args, server.url, spec, env=git_env)

    def candidate(self, server, name, *, feature=None):
        self.git("switch", "-c", name, self.base)
        (self.work / PATH).write_bytes(
            BASELINE + f"\n## Verification\n\nFixture {name}.\n".encode()
        )
        self.git("add", PATH)
        self.git("commit", "-m", "Document " + name)
        head = self.git("rev-parse", "HEAD").stdout.strip()
        target = f"refs/heads/feature/{feature or name}"
        result = self.push(server, "developer", f"{head}:{target}", "--force")
        assert result.returncode == 0, result.stderr
        assert gate.ref(self.repo, target) == head
        return dict(candidate_ref=target, base=self.base, candidate=head, proposed=head)

    def approve(self, proposal, *, age=timedelta(), lifetime=timedelta(hours=2)):
        scope = gate.build_scope(self.repo, self.policy, **proposal)
        issued = self.now - age - timedelta(seconds=1)
        statement = {
            "schema_version": 1,
            "purpose": gate.APPROVAL_PURPOSE,
            "scope": scope,
            "issued_at": gate.stamp(issued),
            "expires_at": gate.stamp(issued + lifetime),
        }
        signature = sign(
            self.approver, gate.APPROVAL_DOMAIN + canonical(statement).encode(), self.root
        )
        return {
            "statement": statement,
            "signature": base64.b64encode(signature).decode(),
            "public_key": base64.b64encode(self.approver_raw).decode(),
        }

    def test(self, data):
        assert self.policy["trusted_test_sha256"] == byte_digest(TEST)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", TEST.decode()],
            input=data,
            capture_output=True,
            timeout=5,
            check=False,
        ).returncode

    def receipt(self, approval, *, age=timedelta()):
        statement = approval["statement"]
        scope = statement["scope"]
        assert self.test(gate.document_bytes(self.repo, scope["candidate"], PATH)) == 0
        self.next_run += 1
        identity = {
            "schema_version": 1,
            "kind": "synthetic-homeci-merge-test",
            "scope": scope,
            "approval_sha256": digest(statement),
            "runner": self.policy["runner"],
            "result": "passed",
            "run_id": self.next_run,
            "run_attempt": 1,
            "job_id": self.next_run + 100,
            "completed_at": gate.stamp(self.now - age),
        }
        checkout = canonical(
            {name: value for name, value in identity.items() if name != "job_id"}
        ).encode()
        memory = io.BytesIO()
        with zipfile.ZipFile(memory, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(zipfile.ZipInfo("checkout.json"), checkout)
        content = memory.getvalue()
        claim = canonical(
            {
                "schema_version": 1,
                "identity": identity,
                "checkout_sha256": byte_digest(checkout),
                "archive_sha256": byte_digest(content),
            }
        ).encode()
        folder = self.root / f"synthetic-run-{self.next_run}"
        folder.mkdir()
        (folder / "producer.json").write_bytes(claim)
        (folder / "producer.sig").write_bytes(
            sign(self.producer, PRODUCER_DOMAIN + claim, self.root)
        )
        (folder / "checkout.zip").write_bytes(content)
        return folder


def expect_refusal(callback, reason):
    try:
        callback()
    except Refused as error:
        assert str(error) == reason, str(error)
        return {"state": "refused", "reason": reason, "next_action": gate.NEXT[reason]}
    raise AssertionError("unexpected eligibility")


def exercise(fixture, *, server_factory=running_server):
    f = fixture
    assert f.test(gate.document_bytes(f.repo, f.base, PATH)) != 0
    results = {}
    with server_factory(f.repo, f.state, f.cert, f.tls_key) as server:

        def push(role, oid, *args, **kwargs):
            return f.push(server, role, f"{oid}:{gate.MAIN}", *args, **kwargs)

        def blocked_push(name, result, message, main):
            assert result.returncode and message in result.stderr, (name, result.stderr)
            assert f.main() == main
            results[name] = {"state": "refused_by_git", "main": main, "diagnostic": message}

        one = f.candidate(server, "first-approved")
        two = f.candidate(server, "competing-approved")
        missing = f.candidate(server, "missing-approval")
        wrong = f.candidate(server, "wrong-receipt")
        mutable = f.candidate(server, "reviewed-before-drift", feature="mutable")
        # Feature updates used real developer AUTH through the same server.
        results["developer_feature_push"] = {"state": "accepted", "ref": one["candidate_ref"]}
        base = f.base
        blocked_push(
            "developer_direct", push("developer", one["candidate"]), "main_requires_publisher", base
        )
        blocked_push(
            "spoofed_role_headers",
            push(
                "developer",
                one["candidate"],
                headers=("X-DAF-Server-Role: publisher", "Remote-User: publisher"),
            ),
            "main_requires_publisher",
            base,
        )
        denied = server.denied_authentications
        wrong_role = push("developer", one["candidate"], claimed_role="publisher")
        assert wrong_role.returncode and server.denied_authentications > denied
        assert f.main() == base
        results["claimed_publisher_username"] = {"state": "refused_http_401", "main": base}
        blocked_push("developer_deletion", push("developer", ""), "main_deletion_refused", base)

        def approve(proposal, approval, receipt):
            return server.admit(proposal, approval, receipt, f.producer_public, now=f.now)

        first_approval, second_approval, wrong_approval, mutable_approval = map(
            f.approve, (one, two, wrong, mutable)
        )
        first_receipt = f.receipt(first_approval)
        second_receipt = f.receipt(second_approval)
        results["missing_approval"] = expect_refusal(
            lambda: approve(missing, None, first_receipt), "approval_missing"
        )
        blocked_push(
            "publisher_without_approval",
            push("publisher", missing["candidate"]),
            "merge_decision_missing",
            base,
        )
        results["wrong_commit_receipt"] = expect_refusal(
            lambda: approve(wrong, wrong_approval, first_receipt), "evidence_invalid_or_changed"
        )
        blocked_push(
            "publisher_with_wrong_receipt",
            push("publisher", wrong["candidate"]),
            "merge_decision_missing",
            base,
        )
        results["missing_receipt"] = expect_refusal(
            lambda: approve(wrong, wrong_approval, None), "evidence_missing"
        )
        expired = f.approve(wrong, age=timedelta(hours=2), lifetime=timedelta(hours=1))
        results["expired_approval"] = expect_refusal(
            lambda: approve(wrong, expired, first_receipt), "approval_not_current"
        )
        stale_approval = f.approve(wrong, age=timedelta(hours=2), lifetime=timedelta(hours=4))
        stale_receipt = f.receipt(stale_approval, age=timedelta(hours=2))
        results["stale_evidence"] = expect_refusal(
            lambda: approve(wrong, stale_approval, stale_receipt), "evidence_not_current"
        )
        corrupt = f.receipt(wrong_approval)
        archive_file = corrupt / "checkout.zip"
        archive_file.write_bytes(archive_file.read_bytes() + b"changed")
        results["altered_archive"] = expect_refusal(
            lambda: approve(wrong, wrong_approval, corrupt), "evidence_invalid_or_changed"
        )
        altered = {**wrong_approval, "signature": base64.b64encode(b"x" * 64).decode()}
        results["invalid_approval"] = expect_refusal(
            lambda: approve(wrong, altered, first_receipt), "approval_invalid"
        )
        approve(mutable, mutable_approval, f.receipt(mutable_approval))
        replacement = f.candidate(server, "replacement", feature="mutable")
        results["changed_candidate_reverification"] = expect_refusal(
            lambda: approve(replacement, mutable_approval, first_receipt), "approval_changed"
        )
        blocked_push(
            "moved_candidate_ref", push("publisher", mutable["candidate"]), "candidate_moved", base
        )

        decisions = {
            record["scope"]["proposed"]: record
            for record in (
                approve(one, first_approval, first_receipt),
                approve(two, second_approval, second_receipt),
            )
        }
        results["expired_server_decision"] = expect_refusal(
            lambda: gate.check_update(
                f.repo,
                f.state,
                "publisher",
                [(base, one["candidate"], gate.MAIN)],
                now=f.now + timedelta(hours=2),
            ),
            "merge_decision_expired",
        )
        rotated = {**f.policy, "trusted_test_sha256": "0" * 64}
        f.policy_file.write_text(canonical(rotated), encoding="utf-8")
        try:
            blocked_push(
                "changed_active_policy", push("publisher", one["candidate"]), "policy_changed", base
            )
        finally:
            f.policy_file.write_text(canonical(f.policy), encoding="utf-8")
        # Two verified publishers compete on the same approved base through actual Git.
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = {oid: pool.submit(push, "publisher", oid, "--force") for oid in decisions}
            outcomes = {oid: attempt.result() for oid, attempt in attempts.items()}
        (winner,) = [oid for oid, outcome in outcomes.items() if not outcome.returncode]
        (loser,) = [oid for oid, outcome in outcomes.items() if outcome.returncode]
        blocked_push("moved_base", outcomes[loser], "base_moved", winner)
        loser_proposal = one if one["candidate"] == loser else two
        results["moved_base_reverification"] = expect_refusal(
            lambda: approve(loser_proposal, first_approval, first_receipt), "base_moved"
        )
        blocked_push(
            "developer_force_push",
            push("developer", base, "--force"),
            "main_requires_publisher",
            winner,
        )
        blocked_push("publisher_delete", push("publisher", ""), "main_deletion_refused", winner)
        assert (
            f.main()
            == decisions[winner]["scope"]["candidate"]
            == decisions[winner]["scope"]["proposed"]
        )
        results["landed"] = {
            "main": f.main(),
            "tested_commit": winner,
            "base": base,
            "refused_competing_commit": loser,
            "decision": decisions[winner],
        }
    return {
        "fixture": "offline HomeCI test and transient Ed25519 fixture signers",
        "transport": "authenticated Git smart HTTPS over loopback",
        "policy_sha256": digest(f.policy),
        "baseline_test": "failed as expected",
        "cases": results,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    previous = os.environ["PATH"]
    os.environ["PATH"] = str(openssl_path().parent) + os.pathsep + previous
    try:
        with TemporaryDirectory(prefix="daf-merge-gate-") as scratch:
            evidence = exercise(Fixture(Path(scratch).resolve()))
    finally:
        os.environ["PATH"] = previous
    output = json.dumps(evidence, indent=2) + "\n"
    if args.evidence:
        args.evidence.write_text(output, encoding="utf-8")
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
