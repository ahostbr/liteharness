"""One compaction, one copy: the plugin's backup stands down when the user's own hook makes it."""
import json
from pathlib import Path

import pytest

from liteharness import hooks


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / "t.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    return tmp_path


def run(home):
    hooks.compact_backup({"transcript_path": str(home / "t.jsonl"), "session_id": "12345678-x", "trigger": "manual"})
    return list((home / ".claude" / "compact-backups").glob("*.jsonl"))


def settings(home, command):
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreCompact": [{"hooks": [{"type": "command", "command": command}]}]}}), encoding="utf-8")


def test_copies_when_the_user_has_no_hook_of_his_own(home):
    assert len(run(home)) == 1


def test_stands_down_when_the_user_has_one(home):
    settings(home, "uv run ~/.claude/hooks/compact_backup.py")
    assert run(home) == []


def test_another_precompact_hook_does_not_stop_it(home):
    settings(home, "python something_else.py")
    assert len(run(home)) == 1


def test_unreadable_settings_never_cost_a_backup(home):
    (home / ".claude" / "settings.json").write_text("{broken", encoding="utf-8")
    assert len(run(home)) == 1
