"""Adapt the reusable SSH relay to the existing sealed merge operator routes."""

import argparse
import base64
import re
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent / "src")]

from homeci_disposable_relay import EXPECTED_FAILURES, ROLES, refusal  # noqa: E402
from live_repository_merge import Task  # noqa: E402

from daf.contract import canonical, require, sha  # noqa: E402
from daf.receipt_bridge import local_path, read_bytes  # noqa: E402


def relay_request(task, action):
    token = sha(read_bytes(task.root / "relay-read-key").decode("ascii").strip())
    request = {"action": action, "read_key": token}
    if action in ROLES["dispatch"]:
        return {
            **request,
            "approval": task.approval,
            "bundle": base64.b64encode(read_bytes(task.bundle)).decode("ascii"),
        }
    return {**request, "approval_sha256": task.identity["approval_sha256"]}


def request_over_ssh(config, host, request):
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", host), "invalid_relay_ssh_alias")
    return subprocess.run(
        [
            "ssh",
            "-F",
            str(local_path(config)),
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=10",
            host,
        ],
        input=canonical(request).encode(),
        capture_output=True,
        timeout=75,
        check=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=sorted(set.union(*ROLES.values())))
    parser.add_argument("--private", type=Path, required=True)
    parser.add_argument("--packet-sha256", required=True)
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--host", required=True)
    args = parser.parse_args()
    try:
        task = Task(args.private, args.packet_sha256)
        request = relay_request(task, args.action)
        result = request_over_ssh(args.ssh_config, args.host, request)
        sys.stdout.buffer.write(result.stdout)
        sys.stderr.buffer.write(result.stderr)
        return result.returncode
    except EXPECTED_FAILURES as error:
        print(refusal(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
