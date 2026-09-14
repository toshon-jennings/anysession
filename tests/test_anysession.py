import base64
import json

import pytest

import sys
import types
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import anysession.__main__ as am  # noqa: E402


def _entry(**over):
    base = {
        "tool": "claude",
        "id": "abc123",
        "cwd": "/tmp/proj",
        "title": "fix the flaky test",
        "ts": 1726000000,
        "resumable": True,
        "resume_argv": ["claude", "--resume", "abc123"],
    }
    base.update(over)
    return base


def test_module_imports_and_has_policy():
    assert am.RESUME_POLICY["claude"] == ("--resume", am.RESUME_POLICY["claude"][1])
    assert set(am.RESUME_POLICY) == {"claude", "cmd", "codex", "opencode", "hermes", "agy"}


def test_encode_decode_roundtrip():
    row = am.format_row(_entry())
    blob = row.split("\t")[4]
    data = json.loads(base64.urlsafe_b64decode(blob.encode()))
    assert data["tool"] == "claude"
    assert data["resume_argv"] == ["claude", "--resume", "abc123"]


def test_filter_finds_content():
    entries = [_entry(), _entry(tool="codex", id="c9", title="unrelated")]
    am.write_cache(entries)
    hits = am.filter_entries("flaky")
    assert len(hits) == 1
    assert hits[0]["id"] == "abc123"


def test_resume_rejects_unknown_tool(capsys):
    with pytest.raises(SystemExit):
        am.resume(_entry(tool="evil", resume_argv=["evil", "--flag", "x"]))


def test_resume_rejects_bad_id(capsys):
    for bad in ["a b", "--resume", "x;rm", "$(boom)", "a" * 200, ""]:
        with pytest.raises(SystemExit):
            am.resume(_entry(resume_argv=["claude", "--resume", bad]))


def test_resume_rejects_malformed_argv(capsys):
    with pytest.raises(SystemExit):
        am.resume(_entry(resume_argv=["claude", "--resume", "ok", "--extra"]))
    with pytest.raises(SystemExit):
        am.resume(_entry(resume_argv=["notclaude", "--resume", "ok"]))
    with pytest.raises(SystemExit):
        am.resume(_entry(resume_argv=["claude", "--dark", "ok"]))


def test_resume_execs_expected_argv(monkeypatch):
    called = {}

    def fake_which(name):
        called["exe"] = name
        return f"/usr/local/bin/{name}"

    def fake_execvp(exe, argv):
        called["argv"] = argv

    monkeypatch.setattr(am.shutil, "which", fake_which)
    monkeypatch.setattr(am.os, "execvp", fake_execvp)
    am.resume(_entry())
    assert called["argv"] == ["/usr/local/bin/claude", "--resume", "abc123"]


def test_resume_rejects_missing_binary(monkeypatch, capsys):
    monkeypatch.setattr(am.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        am.resume(_entry())


def test_version_flag(capsys):
    # --version should not raise even without dist metadata
    sys.argv = ["anysession", "--version"]
    am.main()
    out = capsys.readouterr().out
    assert "anysession" in out
