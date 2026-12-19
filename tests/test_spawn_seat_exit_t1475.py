"""T1475: a fresh LiteTUI seat that refuses its launch is reported with its own words, at once.

The seat's terminal closes with its process, so the error it prints is gone before anyone can read
it. The spawn used to wait 90 s for a registration that could not come and then print
"Runtime evidence unavailable: FileNotFoundError". Every bridge answer here is fake: no shell, no
seat, no engine.
"""
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from liteharness import cli, owned_launch

AID = "11111111-1111-4111-8111-111111111111"
SESSION = "pty-new"
REFUSAL = "--model-path for Basalt requires --start-server"


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A bridge whose new session opens; `seat` decides what the launched program then does."""
    data = tmp_path / "data"
    data.mkdir()
    state = {"sessions": [], "launches": [], "seat": lambda launch: None, "visible": True}
    monkeypatch.setenv("LITEHARNESS_AGENT_ID", "caller-1")
    monkeypatch.setenv("LITETUI_DATA_ROOT", str(data))
    monkeypatch.setattr(cli.config, "get_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "OWNED_RUNTIME_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(cli, "SEAT_GONE_SECONDS", 0.3)

    def bridge(method, path, body=None, **kwargs):
        if path == "/harness/spawn/resolve":
            return {"ok": True, "agentId": AID, "request": {
                "shell": "litetui.exe", "args": [], "env": {}, "harnessAgentId": AID}}
        if path.startswith("/context?"):
            panes = [{"id": "pane-new", "leafCount": 8, "leaves": [{"sessionIds": [SESSION]}]}]
            return {"activePanes": panes if state["launches"] and state["visible"] else []}
        if path == "/pty/create":
            state["launches"].append(body)
            state["sessions"] = [{"id": SESSION, "pid": 1, "harnessAgentId": AID}]
            state["seat"](body)
            return {"session_id": SESSION, "pid": 1}
        if path == "/pty/list":
            return {"sessions": list(state["sessions"])}
        raise AssertionError((method, path))

    monkeypatch.setattr(cli, "_bridge_request", bridge)
    return state


def spawn(**kw):
    started = time.monotonic()
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli="litetui", split_mode=True, name="Seat", tier="builder", cwd=str(Path.cwd()),
                      backend="basalt", model="fixture", thinking_level="high", **kw)
    assert exc.value.code == 2
    return time.monotonic() - started


def refuse(state):
    def seat(launch):
        target = Path(launch["env"]["LITETUI_LAUNCH_REFUSAL_FILE"])
        target.parent.mkdir(exist_ok=True)
        target.write_text(REFUSAL, encoding="utf-8")
        state["sessions"] = []
    return seat


@pytest.mark.parametrize("visible", [True, False])
def test_a_refused_launch_reports_the_seats_own_error_at_once(world, capsys, visible):
    """visible=False is the same exit seen while still waiting for the pane to appear."""
    world["seat"], world["visible"] = refuse(world), visible
    took = spawn()
    out = capsys.readouterr().out
    assert REFUSAL in out
    assert "FileNotFoundError" not in out and "orphans" not in out
    assert took < 5, f"waited {took:.1f}s for a seat that had already exited"


def test_an_exit_without_a_reason_is_named_as_an_exit(world, capsys):
    world["seat"] = lambda launch: world.update(sessions=[])
    took = spawn()
    out = capsys.readouterr().out
    assert "exited before it registered" in out and SESSION in out
    assert "FileNotFoundError" not in out
    assert took < 5, f"waited {took:.1f}s for a seat that had already exited"


def test_CONTROL_a_slow_live_seat_is_still_waited_for(world, capsys, monkeypatch):
    monkeypatch.setattr(cli, "OWNED_RUNTIME_WAIT_SECONDS", 1.5)
    assert spawn() >= 1.5
    out = capsys.readouterr().out
    assert "has not registered" in out and "exited" not in out


def test_an_unreadable_session_list_is_not_an_exit(world, monkeypatch):
    monkeypatch.setattr(cli, "_bridge_request", lambda *a, **k: {"ok": False, "error": "down"})
    assert cli._native_session_gone(SESSION) is False


def test_a_refusal_left_by_an_earlier_launch_is_cleared(world, capsys, monkeypatch):
    monkeypatch.setattr(cli, "OWNED_RUNTIME_WAIT_SECONDS", 0.5)
    stale = owned_launch.refusal_file(AID)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("an older problem", encoding="utf-8")
    spawn()
    assert "an older problem" not in capsys.readouterr().out
    assert world["launches"][0]["env"]["LITETUI_LAUNCH_REFUSAL_FILE"] == str(stale)


@pytest.mark.parametrize("backend", ["ninfer", "strata", "xolotl", "basalt"])
@pytest.mark.parametrize("mode", [{}, {"server_mode": "connect"}])
def test_model_path_without_a_server_start_is_refused_before_anything_opens(world, capsys, backend, mode):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli="litetui", split_mode=True, name="Seat", tier="builder", cwd=str(Path.cwd()),
                      backend=backend, model="fixture", thinking_level="high", model_path="C:/m/x.pack", **mode)
    assert exc.value.code == 2 and not world["launches"]
    out = capsys.readouterr().out
    assert "--start-server" in out and "--model <name>" in out and "Nothing was spawned" in out


@pytest.mark.parametrize("start", [{"start_server": True}, {"server_mode": "start"}])
def test_CONTROL_model_path_with_a_server_start_launches(world, start):
    world["seat"] = refuse(world)
    spawn(model_path="C:/m/x.pack", **start)
    assert "--model-path" in world["launches"][0]["args"]
