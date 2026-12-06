"""Loopback HTTPS transport for the disposable Git repository."""

import base64
import hmac
import os
import secrets
import ssl
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit

from repository_merge_gate import retain_decision, verify_proposal

MAX_REQUEST = 1_048_576

HOOK = b"""#!/bin/sh
exec "$DAF_GATE_PYTHON" -I -B "$DAF_GATE_SCRIPT"
"""


def git_environment():
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def credential(role, secret):
    token = base64.b64encode(f"{role}:{secret}".encode()).decode()
    return f"Basic {token}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, status, body=b"", *, content_type="text/plain", challenge=False):
        self.send_response(status)
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="disposable-daf-git"')
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.git_request()

    def do_POST(self):
        self.git_request()

    def git_request(self):
        service = self.server
        authorization = self.headers.get("Authorization", "")
        role = next(
            (
                name
                for name, expected in service.roles.items()
                if hmac.compare_digest(authorization.encode(), expected.encode())
            ),
            None,
        )
        if role is None:
            service.denied_authentications += 1
            self.respond(401, challenge=True)
            return
        path = urlsplit(self.path)
        prefix = "/" + service.repo.name
        if self.command == "GET":
            accepted = path.path == prefix + "/info/refs" and path.query in (
                "service=git-receive-pack",
                "service=git-upload-pack",
            )
            body = b""
        else:
            accepted = not path.query and path.path in (
                prefix + "/git-receive-pack",
                prefix + "/git-upload-pack",
            )
            size = self.headers.get("Content-Length", "")
            if (
                self.headers.get("Transfer-Encoding")
                or not size.isdecimal()
                or int(size) > MAX_REQUEST
            ):
                self.respond(400)
                return
            body = self.rfile.read(int(size))
        if not accepted:
            self.respond(404)
            return
        # Only server-owned inputs reach receive-pack. Inbound headers supply no role or path.
        env = git_environment()
        env.update(
            GIT_PROJECT_ROOT=str(service.repo.parent),
            GIT_HTTP_EXPORT_ALL="1",
            REQUEST_METHOD=self.command,
            PATH_INFO=path.path,
            QUERY_STRING=path.query,
            CONTENT_TYPE=self.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            REMOTE_USER=role,
            DAF_MERGE_SERVER_ROLE=role,
            DAF_MERGE_SERVER_REPO=str(service.repo),
            DAF_MERGE_SERVER_STATE=str(service.state),
            DAF_GATE_PYTHON=sys.executable.replace(chr(92), "/"),
            DAF_GATE_SCRIPT=Path(__file__).with_name("repository_merge_gate.py").as_posix(),
        )
        transaction = self.command == "POST" and path.path.endswith("/git-receive-pack")
        lock = service.updates if transaction else nullcontext()
        try:
            with lock:
                backend = subprocess.run(
                    ["git", "http-backend"],
                    env=env,
                    input=body,
                    capture_output=True,
                    timeout=25,
                    check=False,
                )
            headers, separator, payload = backend.stdout.partition(b"\r\n\r\n")
            if not separator:
                headers, separator, payload = backend.stdout.partition(b"\n\n")
            if not separator or backend.returncode:
                self.respond(500)
                return
            cgi = dict(line.decode("ascii").split(": ", 1) for line in headers.splitlines())
            self.respond(
                int(cgi.get("Status", "200").split()[0]),
                payload,
                content_type=cgi.get("Content-Type", "application/octet-stream"),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            self.respond(500)


class GitServer(ThreadingHTTPServer):
    def __init__(self, repo, state, cert, key):
        super().__init__(("127.0.0.1", 0), Handler)
        self.repo, self.state = repo, state
        self.secrets = {role: secrets.token_urlsafe(32) for role in ("developer", "publisher")}
        self.roles = {role: credential(role, grant) for role, grant in self.secrets.items()}
        self.denied_authentications = 0
        self.updates = Lock()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server_port}/{repo.name}"

    def admit(self, *args, **kwargs):
        # No network route exposes this operation.
        with self.updates:
            decision = verify_proposal(self.repo, self.state, *args, **kwargs)
            retain_decision(self.state, decision)
            return decision


@contextmanager
def running_server(repo, state, cert, key):
    (repo / "hooks" / "pre-receive").write_bytes(HOOK)
    (repo / "hooks" / "pre-receive").chmod(0o700)
    with GitServer(repo, state, cert, key) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)
