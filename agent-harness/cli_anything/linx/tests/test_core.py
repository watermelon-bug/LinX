"""单元测试：RPC 层与 CLI 形状（不启 daemon）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from cli_anything.linx.core import rpc


def test_session_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(rpc, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(rpc, "SESSION_FILE", str(tmp_path / "session.json"))
    rpc.write_session({"port": 1234, "pid": 1})
    assert rpc.read_session() == {"port": 1234, "pid": 1}


def test_broken_session_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(rpc, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(rpc, "SESSION_FILE", str(tmp_path / "session.json"))
    (tmp_path / "session.json").write_text("{not json", encoding="utf-8")
    assert rpc.read_session() is None


def test_call_without_daemon_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(rpc, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(rpc, "SESSION_FILE", str(tmp_path / "session.json"))
    with pytest.raises(rpc.RpcError) as exc:
        rpc.call("ping", timeout=0.2)
    assert "daemon" in str(exc.value)


def test_clear_session_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(rpc, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(rpc, "SESSION_FILE", str(tmp_path / "session.json"))
    rpc.clear_session()
    rpc.clear_session()


def _cli(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "cli_anything.linx.linx_cli", *args],
        capture_output=True, text=True, timeout=timeout,
    )


def test_cli_help_lists_daemon_and_cursor():
    out = _cli("--help")
    assert out.returncode == 0, out.stderr
    assert "daemon" in out.stdout and "cursor" in out.stdout


def test_unknown_command_fails():
    out = _cli("not-a-command")
    assert out.returncode != 0
