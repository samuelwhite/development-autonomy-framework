"""Rehearse restart and compare-and-swap on real HTTPS using offline HomeCI fixtures."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import homeci_disposable_job as native  # noqa: E402
import repository_merge_gate as gate  # noqa: E402
from disposable_git_server import running_server  # noqa: E402
from live_repository_merge import Journal, Routes, Task, execute, raw_hash  # noqa: E402
from rehearse_homeci_merge_receipt import (  # noqa: E402
    TEST_FILE,
    collect_offline,
    install_policy,
    observation_identity,
    sign_observation,
)
from rehearse_repository_merge_gate import Fixture, expect_refusal, openssl_path  # noqa: E402

from daf.contract import canonical, digest, require  # noqa: E402


class Interrupted(BaseException):
    """Simulate the operator process disappearing before it can consume a reply."""


class RehearsalRoutes(Routes):
    def __init__(self, server, fixture, root, proposal, approval, observer, competitor=None):
        secret = root / "publisher-secret"
        secret.write_text(server.secrets["publisher"], encoding="ascii")
        routes = root / "routes.json"
        routes.write_text(
            canonical(
                {
                    "commands": dict.fromkeys(Routes.OPERATIONS, [sys.executable]),
                    "https_url": server.url,
                    "tls_ca": str(fixture.cert),
                    "publisher_secret": str(secret),
                    "readback_missing_path": "/disposable/fixture/original.json",
                }
            ),
            encoding="utf-8",
        )
        super().__init__(routes, root)
        identity = observation_identity(fixture, approval)
        seal = identity["approval_sha256"]
        identity["run_id"] = int(seal[:15], 16) + 1
        identity["job_id"] = int(seal[15:30], 16) + 1
        self.record = {
            "observation": sign_observation(fixture, observer, identity),
            "native_run": {
                "identity": identity,
                "test_exit": 0,
                "unit": f"daf-merge-{identity['run_id']}.service",
            },
        }
        self.server, self.fixture = server, fixture
        self.proposal, self.approval, self.competitor = proposal, approval, competitor
        self.dispatched = self.pushed = self.collected = 0

    def observe(self):
        path = self.root / "fixture-export.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    def dispatch(self):
        self.dispatched += 1
        with (self.root / "fixture-native-result.json").open("xb") as result:
            result.write(canonical(self.record).encode())
        if self.competitor is None:
            raise Interrupted("simulated lost dispatch reply")
        self.recover_export()

    def recover_export(self):
        original = self.root / "fixture-native-result.json"
        exported = self.root / "fixture-export.json"
        if not exported.exists() and original.exists():
            exported.write_bytes(original.read_bytes())

    def collect(self):
        self.collected += 1
        mirror = self.root / "fixture-collector.git"
        native.read_checkout(
            self.root / "candidate.bundle",
            self.fixture.policy,
            self.proposal,
            mirror,
        )
        receipt, _ = collect_offline(
            self.fixture, mirror, self.proposal, self.approval, self.record["observation"]
        )
        shutil.copytree(receipt, self.root / "receipt")

    def admit(self):
        return self.server.admit(
            self.proposal,
            self.approval,
            self.root / "receipt",
            self.fixture.producer_public,
            homeci_readback=self.record["observation"],
        )

    def publish(self, repo, base, candidate):
        self.pushed += 1
        if self.competitor:
            # Represent a competing administrator-authorized transaction at the ref-update boundary.
            gate.git(self.fixture.repo, "update-ref", gate.MAIN, self.competitor, base)
        super().publish(repo, base, candidate)
        raise Interrupted("simulated lost publish reply")


def rehearse(fixture, *, moved=False, server_factory=running_server, exact=None):
    f = fixture
    # The production route identity is fixed. The keys and run evidence here are synthetic.
    observer = install_policy(f, TEST_FILE.read_bytes())
    f.policy.update(runner=native.RUNNER, homeci_workflow=native.WORKFLOW)
    if exact is not None:
        policy = json.loads((exact / "approval-packet.json").read_bytes())["policy"]
        require(
            policy["trusted_test_sha256"] == f.policy["trusted_test_sha256"],
            "reviewed test differs",
        )
        f.policy["workflow_revision"] = policy["workflow_revision"]
    f.policy_file.write_text(canonical(f.policy), encoding="utf-8")
    if exact is None:
        f.repo = f.repo.rename(f.repo.with_name("disposable-documentation.git"))
    else:
        proposal = json.loads((exact / "proposal.json").read_bytes())
        f.repo = f.repo.with_name("disposable-documentation.git")
        native.read_checkout(exact / "candidate.bundle", f.policy, proposal, f.repo)
        (f.repo / "hooks").mkdir()
    task_dir = f.root / "operator"
    task_dir.mkdir()
    with server_factory(f.repo, f.state, f.cert, f.tls_key) as server:
        if exact is None:
            proposal = f.candidate(server, "operator-doc")
        competitor = f.candidate(server, "competing-doc")["candidate"] if moved else None
        approval = f.approve(proposal)
        scope = approval["statement"]["scope"]
        bundle = task_dir / "candidate.bundle"
        if exact is None:
            f.git("update-ref", proposal["candidate_ref"], proposal["candidate"])
            f.git("bundle", "create", str(bundle), gate.MAIN, proposal["candidate_ref"])
        else:
            shutil.copyfile(exact / "candidate.bundle", bundle)
        (task_dir / "approval.json").write_bytes(canonical(approval).encode())
        (task_dir / "collector.pem").write_bytes(f.producer_public)
        packet = {
            "runner": f.policy["runner"],
            "maximum_runs": 1,
            "reruns": 0,
            "scope": scope,
            "policy": f.policy,
            "definition": {
                "bundle_sha256": raw_hash(bundle.read_bytes()),
                "definition_revision": f.policy["workflow_revision"],
            },
        }
        (task_dir / "approval-packet.json").write_bytes(canonical(packet).encode())
        routes = RehearsalRoutes(server, f, task_dir, proposal, approval, observer, competitor)

        def invoke():
            # Every invocation reloads the seal and opens the durable journal afresh.
            return execute(Task(task_dir, digest(packet)), routes, wait_seconds=0)

        def interrupted(wanted):
            try:
                invoke()
            except Interrupted as error:
                require(str(error) == wanted, "unexpected interruption")
                return
            raise RuntimeError("interruption did not occur")

        if moved:
            refusal = expect_refusal(invoke, "base_moved")
            require(f.main() == competitor, "competing commit was replaced")
            expect_refusal(invoke, "base_moved")
            verdict = refusal
        else:
            interrupted("simulated lost dispatch reply")
            require(f.main() == scope["base"], "published before the receipt")
            interrupted("simulated lost publish reply")
            require(f.main() == scope["proposed"], "HTTPS publication did not occur")
            verdict = invoke()
            require(
                verdict["state"] == "landed",
                "restarted operator did not recognize the original publication",
            )
            require(
                verdict["run_id"] == routes.record["observation"]["statement"]["run_id"],
                "run changed",
            )
            if sys.platform == "linux":
                process = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(Path(__file__).with_name("live_repository_merge.py")),
                        "run",
                        "--private",
                        str(task_dir),
                        "--packet-sha256",
                        digest(packet),
                        "--wait-seconds",
                        "0",
                    ],
                    capture_output=True,
                    check=False,
                    timeout=45,
                )
                require(
                    process.returncode == 0 and json.loads(process.stdout) == verdict,
                    "fresh operator process did not recover the published result",
                )
        require(
            (routes.dispatched, routes.collected, routes.pushed) == (1, 1, 1),
            "side effect repeated",
        )
        journal = Journal(task_dir)
        return {
            "evidence": "offline HomeCI fixture with authenticated Git HTTPS",
            "dispatches": routes.dispatched,
            "collections": routes.collected,
            "pushes": routes.pushed,
            "main": f.main(),
            "candidate": scope["proposed"],
            "competing_main": competitor,
            "reserved": journal.get("dispatch"),
            "publication": journal.get("publication"),
            "native": routes.record["observation"]["statement"],
            "verdict": verdict,
            "separate_cli_process_verified": sys.platform == "linux" and not moved,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--exact-task", type=Path)
    args = parser.parse_args()
    os.environ["PATH"] = str(openssl_path().parent) + os.pathsep + os.environ["PATH"]
    with TemporaryDirectory(prefix="daf-merge-recovery-") as temporary:
        root = Path(temporary)
        results = {}
        for name, moved in (("lost_responses", False), ("moved_base", True)):
            case = root / name
            case.mkdir()
            results[name] = rehearse(
                Fixture(case), moved=moved, exact=args.exact_task if not moved else None
            )
    args.evidence.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
