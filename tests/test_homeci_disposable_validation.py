"""Check the validation-only boundary and durable diagnostic ordering."""

import io
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import homeci_disposable_job as native  # noqa: E402
from live_repository_merge import Routes  # noqa: E402

from daf.contract import Refused  # noqa: E402


def test_validate_uses_the_launch_gates_without_reservation_or_export(tmp_path, monkeypatch):
    calls = []

    @contextmanager
    def capacity(enabled):
        calls.append(("capacity", enabled))
        yield

    def inputs(args):
        calls.append(("prepare_inputs", args.action))
        return (
            {"workflow_revision": "a" * 40},
            {"candidate": "b" * 40, "policy_sha256": "c" * 64},
            b"document",
            (None, None, "d" * 64),
            b"test",
            b"observer",
            b"producer",
        )

    def forbidden(*args, **kwargs):
        pytest.fail("validation attempted a native reservation, test, export or signature")

    monkeypatch.setattr(native, "capacity", capacity)
    monkeypatch.setattr(native, "prepare_inputs", inputs)
    for name in ("test_once", "signed_export", "local_signer"):
        monkeypatch.setattr(native, name, forbidden)
    args = SimpleNamespace(
        action="validate",
        use_capacity_lock=False,
        store=tmp_path,
        export=tmp_path / "original.json",
    )
    assert native.execute(args)["state"] == "validated"
    assert calls == [("capacity", True), ("prepare_inputs", "validate")]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("error", "expected", "status"),
    [
        (Refused("homeci_capacity_busy"), "homeci_capacity_busy", 75),
        (Refused("private detail from /srv/example"), "homeci_run_unavailable", 1),
    ],
)
def test_exit_and_sanitised_refusal_are_saved_before_ssh_reply(
    tmp_path, monkeypatch, error, expected, status
):
    def fail(_args):
        raise error

    persisted = {}

    def record(path, body, *, mode):
        assert mode == 0o444
        path.write_text(native.canonical(body), encoding="utf-8")
        persisted.update(body)

    class Interrupted(io.StringIO):
        def write(self, value):
            assert persisted["exit_status"] == status
            assert persisted["refusal"] == expected
            raise BrokenPipeError

    monkeypatch.setattr(native, "execute", fail)
    monkeypatch.setattr(native, "write_record", record)
    monkeypatch.setattr(native.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv("SUDO_USER", "homeci-daf2-exec")
    path = tmp_path / "validate-diagnostic.json"
    with pytest.raises(BrokenPipeError):
        native.emit(SimpleNamespace(action="validate"), path, stderr=Interrupted())
    assert native.read_document(path) == persisted
    assert persisted["launcher_account"] == "homeci-daf2-exec"


def test_dispatch_reports_a_confirmed_capacity_refusal(monkeypatch):
    route = Routes.__new__(Routes)
    monkeypatch.setattr(route, "command", lambda name: subprocess.CompletedProcess([name], 75))
    with pytest.raises(Refused, match="^homeci_capacity_busy$"):
        route.dispatch()
