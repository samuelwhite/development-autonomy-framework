"""Run the fixture rehearsal with separate Unix principals in a disposable Linux guest."""

import argparse
import grp
import json
import multiprocessing
import os
import platform
import pwd
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from disposable_git_server import git_environment, running_server  # noqa: E402
from rehearse_homeci_merge_receipt import TEST_FILE  # noqa: E402
from rehearse_homeci_merge_receipt import exercise as exercise_homeci
from rehearse_repository_merge_gate import Fixture, exercise  # noqa: E402

from daf.contract import Refused, canonical  # noqa: E402

IDS = {
    "git_service": 62031,
    "developer": 62032,
    "publisher": 62033,
    "collector": 62034,
    "runner": 62035,
}


def principal():
    return [os.geteuid(), os.getegid(), os.getgroups()]


def send(channel, message):
    channel.send_bytes(json.dumps(message).encode())


def receive(channel):
    return json.loads(channel.recv_bytes(65_536))


def service_worker(channel, repo, state, cert, key, home):
    uid = IDS["git_service"]
    os.environ["HOME"] = str(home)
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    with running_server(repo, state, cert, key) as server:
        send(channel, [server.url, server.secrets, principal()])
        while (request := receive(channel)) is not None:
            method, args = request
            if method == "auth_failures":
                send(channel, [True, server.denied_authentications])
                continue
            assert method == "admit"
            proposal, approval, receipt, producer, readback, now = args
            try:
                decision = server.admit(
                    proposal,
                    approval,
                    Path(receipt) if receipt else None,
                    producer.encode("ascii"),
                    homeci_readback=readback,
                    now=datetime.fromisoformat(now),
                )
                send(channel, [True, decision])
            except Refused as error:
                send(channel, [False, str(error)])


class Service:
    def __init__(self, channel):
        self.channel = channel
        self.url, self.secrets, self.identity = self.receive()

    def receive(self):
        if not self.channel.poll(45):
            raise RuntimeError("Disposable Git service did not reply")
        return receive(self.channel)

    def request(self, method, *args):
        send(self.channel, [method, args])
        accepted, result = self.receive()
        if not accepted:
            raise Refused(result)
        return result

    def admit(self, proposal, approval, receipt, producer, *, now, homeci_readback=None):
        return self.request(
            "admit",
            proposal,
            approval,
            str(receipt) if receipt else None,
            producer.decode("ascii"),
            homeci_readback,
            now.isoformat(),
        )

    @property
    def denied_authentications(self):
        return self.request("auth_failures")


FILESYSTEM_PROBE = """
import errno, json, os, sys

results = {"identity": [os.geteuid(), os.getegid(), os.getgroups()], "denied": {}}
for mode, label, path in json.loads(sys.argv[1]):
    try:
        if mode == "rename":
            os.rename(path, path + ".daf-probe")
            os.rename(path + ".daf-probe", path)
        else:
            flags = os.O_WRONLY if mode == "file" else os.O_WRONLY | os.O_CREAT | os.O_EXCL
            os.close(os.open(path, flags, 0o600))
            if mode == "create":
                os.unlink(path)
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EPERM):
            raise
        results["denied"][label] = errno.errorcode[error.errno]
    else:
        raise RuntimeError(f"Unexpected {mode} access to {label}")
print(json.dumps(results))
"""


def chown_tree(path, uid):
    for entry in [path, *path.rglob("*")]:
        os.chown(entry, uid, uid, follow_symlinks=False)


def collect_linux(fixture, mirror, proposal, approval, readback):
    service = fixture.homes["collector"]
    key = service / "collector.key"
    fixture.producer.replace(key)
    state = service / "state"
    state.mkdir()
    shutil.copyfile(fixture.policy_file, state / "policy.json")
    inbox = {
        "proposal": proposal,
        "approval": approval,
        "observation": readback,
    }
    for name, value in inbox.items():
        (service / name).write_text(canonical(value), encoding="utf-8")
    (service / "producer.pem").write_bytes(fixture.producer_public)
    output = service / "retained"
    chown_tree(service, IDS["collector"])
    chown_tree(mirror, IDS["collector"])
    job = fixture.client_run(
        "collector",
        sys.executable,
        "-B",
        str(TEST_FILE.with_name("collect_homeci_merge_receipt.py")),
        "--repository",
        str(mirror),
        "--state",
        str(state),
        "--proposal",
        str(service / "proposal"),
        "--approval",
        str(service / "approval"),
        "--observation",
        str(service / "observation"),
        "--trusted-test",
        str(TEST_FILE),
        "--producer-public-key",
        str(service / "producer.pem"),
        "--signing-key",
        str(key),
        "--output",
        str(output),
    )
    if job.returncode:
        raise RuntimeError(job.stderr)
    denials = {}
    for role in ("runner", "developer", "publisher", "git_service"):
        result = fixture.client_run(
            role,
            sys.executable,
            "-I",
            "-B",
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).open('rb').close()",
            str(key),
        )
        if result.returncode != 1 or "PermissionError" not in result.stderr:
            raise RuntimeError(f"Signing key was accessible or unchecked under {role}")
        denials[role] = "PermissionError"
    fixture.boundary["collector_key_read_denials"] = denials
    fixture.boundary["collector_uid"] = key.stat().st_uid
    retained = fixture.root / "operator-readback"
    shutil.copytree(output, retained)
    retained.chmod(0o755)
    for path in retained.iterdir():
        path.chmod(0o444)
    return retained, json.loads(job.stdout)["identity"]


class LinuxFixture(Fixture):
    def __init__(self, root):
        super().__init__(root)
        self.homes = {role: root / role for role in IDS}
        for role, directory in self.homes.items():
            directory.mkdir(mode=0o700)
            os.chown(directory, IDS[role], IDS[role])
        self.publisher_git = root / "publisher-client.git"
        super().git("init", "--bare", str(self.publisher_git))
        # The publisher's own repository reads the developer's candidate objects.
        # Neither client accesses the protected repository's object store directly.
        (self.publisher_git / "objects" / "info" / "alternates").write_text(
            str(self.work / ".git" / "objects") + "\n", encoding="ascii"
        )
        chown_tree(self.work, IDS["developer"])
        chown_tree(self.publisher_git, IDS["publisher"])
        self.repo.chmod(0o755)
        chown_tree(self.repo, IDS["git_service"])
        os.chown(self.state / "decisions", IDS["git_service"], IDS["git_service"])
        (self.state / "decisions").chmod(0o700)
        self.policy_file.chmod(0o444)
        os.chown(self.tls_key, IDS["git_service"], IDS["git_service"])
        self.tls_key.chmod(0o600)
        for private_key in (self.approver, self.producer):
            private_key.chmod(0o600)

    def client_run(self, role, *argv, env=None):
        uid = str(IDS[role])
        return subprocess.run(
            ["setpriv", "--reuid", uid, "--regid", uid, "--clear-groups", "--no-new-privs", *argv],
            env={**(env or git_environment()), "HOME": str(self.homes[role])},
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
        )

    def git(self, *args, env=None, check=True):
        if not hasattr(self, "publisher_git"):
            return super().git(*args, env=env, check=check)
        result = self.client_git("developer", *args, env=env or git_environment())
        if check and result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        return result

    def client_git(self, role, *args, env):
        checkout = self.work if role == "developer" else self.publisher_git
        return self.client_run(role, "git", "-C", str(checkout), *args, env=env)

    def probe_filesystem(self):
        hook = self.repo / "hooks" / "pre-receive"
        main = self.repo / "refs" / "heads" / "main"
        paths = {
            "main_ref": main,
            "bare_repository_config": self.repo / "config",
            "receive_hook": hook,
            "active_policy_and_trust_pins": self.policy_file,
            "server_tls_key": self.tls_key,
        }
        create = {
            "bare_repository": self.repo,
            "refs": main.parent,
            "hooks": hook.parent,
            "policy_and_trust_directory": self.state,
            "verified_decisions": self.state / "decisions",
        }
        checks = [("file", name, str(path)) for name, path in paths.items()]
        checks.extend(
            ("create", name, str(path / ".daf-write-probe")) for name, path in create.items()
        )
        checks.extend(
            ("rename", f"{name}_replacement", str(paths[name]))
            for name in ("receive_hook", "active_policy_and_trust_pins")
        )
        before = {name: path.read_bytes() for name, path in paths.items()}
        clients = {}
        for role in ("developer", "publisher"):
            response = self.client_run(
                role, sys.executable, "-I", "-B", "-c", FILESYSTEM_PROBE, json.dumps(checks)
            )
            if response.returncode:
                raise RuntimeError(response.stderr)
            results = json.loads(response.stdout)
            assert results["identity"] == [IDS[role], IDS[role], []]
            assert len(results["denied"]) == len(checks)
            clients[role] = results
        assert before == {name: path.read_bytes() for name, path in paths.items()}
        return clients

    @contextmanager
    def service(self, repo, state, cert, key):
        ctx = multiprocessing.get_context("fork")
        parent, child = ctx.Pipe()
        process = ctx.Process(
            target=service_worker,
            args=(child, repo, state, cert, key, self.homes["git_service"]),
        )
        process.start()
        child.close()
        try:
            service = Service(parent)
            uid = IDS["git_service"]
            assert service.identity == [uid, uid, []]
            self.boundary = {
                "git_service": service.identity,
                "clients": self.probe_filesystem(),
                "ownership": {
                    "bare_repository": repo.stat().st_uid,
                    "hook": (repo / "hooks" / "pre-receive").stat().st_uid,
                    "active_policy_and_trust_pins": self.policy_file.stat().st_uid,
                    "decisions": (state / "decisions").stat().st_uid,
                },
            }
            yield service
            send(parent, None)
            process.join(10)
            assert process.exitcode == 0, process.exitcode
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            parent.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-linux", required=True, action="store_true")
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--homeci-rehearsal", action="store_true")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0 or not __debug__:
        parser.error("Run as root on disposable Linux with Python asserts enabled")
    if set(IDS.values()) & (
        {account.pw_uid for account in pwd.getpwall()} | {group.gr_gid for group in grp.getgrall()}
    ):
        parser.error("Disposable principal IDs are already in use")
    os.umask(0o022)
    with TemporaryDirectory(prefix="daf-merge-gate-linux-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        fixture = LinuxFixture(root)
        if args.homeci_rehearsal:
            evidence = exercise_homeci(
                fixture, server_factory=fixture.service, collector=collect_linux
            )
        else:
            evidence = exercise(fixture, server_factory=fixture.service)
        evidence["linux"] = {
            "distribution": platform.freedesktop_os_release()["PRETTY_NAME"],
            "kernel": platform.release(),
            "git": subprocess.check_output(["git", "--version"], text=True).strip(),
            **fixture.boundary,
        }
    args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
