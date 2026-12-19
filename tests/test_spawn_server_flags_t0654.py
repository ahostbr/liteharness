"""T0654: command plumbing only; no process, server, model or real bridge."""
import subprocess

import pytest

from liteharness import cli


@pytest.fixture(autouse=True)
def no_launch(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("test attempted a real launch or bridge call")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(cli, "_bridge_request", forbidden)
    monkeypatch.setattr(cli, "_place_split", forbidden)
    monkeypatch.setattr(cli.config, "get_root", lambda: tmp_path)


@pytest.mark.parametrize("route", ["--split", "--pty"])
@pytest.mark.parametrize("options", [
    [],
    ["--start-server"],
    ["--server-mode", "start", "--model-path", r"C:\Models With Spaces\artifact.json"],
    ["--start-server", "--model-path", r"D:\Models With Spaces\artifact.json"],
    ["--start-server", "--model-path", "E:/models/../Models With Spaces/artifact.json"],
])
def test_fresh_ninfer_built_command(monkeypatch, tmp_path, route, options):
    launches = []

    def capture(launch):
        launches.append(launch)
        return {"error": "grid_full"}  # stop at the mocked launch boundary

    def bridge(method, path, body):
        if (method, path) == ("POST", "/harness/spawn/resolve"):
            assert body["backend"] == "ninfer"
            return {"ok": True, "agentId": "11111111-1111-4111-8111-111111111111",
                    "liteTuiDataRoot": str(tmp_path), "request": {
                        "shell": "litetui", "args": [], "env": {},
                        "harnessAgentId": "11111111-1111-4111-8111-111111111111"}}
        assert (method, path) == ("POST", "/pty/create")
        return capture(body)

    monkeypatch.setattr(cli, "_bridge_request", bridge)
    monkeypatch.setattr(cli, "_place_split", lambda *a, **kw: capture(kw["launch"]))
    kwargs = cli._parse_spawn_args([
        "--cli", "litetui", route, "--name", "ServerFlagSeat", "--tier", "builder",
        "--cwd", str(tmp_path), "--spawned-by", "test-caller", "--backend", "ninfer",
        "--model", "fixture-model", "--thinking-level", "high", *options,
    ])
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(**kwargs)
    assert exc.value.code == 2  # mocked launch refusal, never an actual child
    assert len(launches) == 1
    assert launches[0]["shell"] == "litetui"
    args = launches[0]["args"]
    assert args[args.index("--backend") + 1] == "ninfer"
    assert args.count("--start-server") == options.count("--start-server")
    assert args.count("--model-path") == options.count("--model-path")
    if "--model-path" in options:
        assert args[args.index("--model-path") + 1] == options[options.index("--model-path") + 1]


@pytest.mark.parametrize("spawn_cli", ["claude", "codex"])
@pytest.mark.parametrize("option", [{"start_server": True}, {"model_path": "C:/models/artifact.json"}])
def test_server_flags_refuse_other_clis(capsys, spawn_cli, option):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli=spawn_cli, **option)
    assert exc.value.code == 2
    text = capsys.readouterr().out
    assert "--start-server / --model-path require a fresh --cli litetui spawn" in text
    assert "Nothing was spawned" in text


@pytest.mark.parametrize("model_path", [
    r"F:\models\artifact.json", "f:/models/artifact.json", "F:artifact.json",
    r"\\?\F:\models\artifact.json", r"\\.\f:\models\artifact.json",
])
def test_storage_drive_refused_before_resolution(capsys, model_path):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli="litetui", backend="ninfer", start_server=True,
                      model_path=model_path)
    assert exc.value.code == 2
    text = capsys.readouterr().out
    assert "--model-path" in text and "F: is storage, never a load source" in text
    assert "Nothing was spawned" in text


@pytest.mark.parametrize("resume", [{"resume_agent_id": "Seat"}, {"resume_convo_id": "convo"}])
@pytest.mark.parametrize("option", [{"start_server": True}, {"model_path": "C:/models/artifact.json"}])
def test_server_flags_do_not_silently_disappear_on_resume(capsys, resume, option):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli="litetui", **resume, **option)
    assert exc.value.code == 2
    assert "require a fresh --cli litetui spawn" in capsys.readouterr().out


@pytest.mark.parametrize("route", ["--split", "--pty"])
def test_connect_mode_and_base_url_are_forwarded(monkeypatch, tmp_path, route):
    """A seat pointed at an already-running llama-server must not fall back to auto (which starts the router)."""
    launches = []

    def capture(launch):
        launches.append(launch)
        return {"error": "grid_full"}

    def bridge(method, path, body):
        if (method, path) == ("POST", "/harness/spawn/resolve"):
            return {"ok": True, "agentId": "11111111-1111-4111-8111-111111111111",
                    "liteTuiDataRoot": str(tmp_path), "request": {
                        "shell": "litetui", "args": [], "env": {},
                        "harnessAgentId": "11111111-1111-4111-8111-111111111111"}}
        assert (method, path) == ("POST", "/pty/create")
        return capture(body)

    monkeypatch.setattr(cli, "_bridge_request", bridge)
    monkeypatch.setattr(cli, "_place_split", lambda *a, **kw: capture(kw["launch"]))
    kwargs = cli._parse_spawn_args([
        "--cli", "litetui", route, "--name", "ConnectSeat", "--tier", "builder",
        "--cwd", str(tmp_path), "--spawned-by", "test-caller", "--backend", "llamacpp",
        "--model", "fixture-model", "--thinking-level", "high",
        "--server-mode", "connect", "--base-url", "http://127.0.0.1:8181",
    ])
    with pytest.raises(SystemExit):
        cli.cmd_spawn(**kwargs)
    args = launches[0]["args"]
    assert args[args.index("--server-mode") + 1] == "connect"
    assert args[args.index("--base-url") + 1] == "http://127.0.0.1:8181"
    assert "--start-server" not in args


@pytest.mark.parametrize("option", [{"server_mode": "connect"}, {"base_url": "http://127.0.0.1:8181"}])
def test_connect_flags_refuse_other_clis_and_resume(capsys, option):
    for extra in ({"spawn_cli": "claude"}, {"spawn_cli": "litetui", "resume_agent_id": "Seat"}):
        with pytest.raises(SystemExit) as exc:
            cli.cmd_spawn(**extra, **option)
        assert exc.value.code == 2
        assert "--server-mode / --base-url require a fresh --cli litetui spawn" in capsys.readouterr().out


@pytest.mark.parametrize("option,needle", [
    ({"server_mode": "sometimes"}, "must be auto, connect or start"),
    ({"server_mode": "connect", "start_server": True}, "conflicts with --server-mode connect"),
])
def test_bad_server_mode_refused_before_resolution(capsys, option, needle):
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spawn(spawn_cli="litetui", backend="llamacpp", **option)
    assert exc.value.code == 2
    text = capsys.readouterr().out
    assert needle in text and "Nothing was spawned" in text


def test_help_documents_fresh_server_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        cli._parse_spawn_args(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "--start-server" in text
    assert "--model-path VALUE" in text
    assert "F: is storage" in text
    backend_help = next(line for line in text.splitlines() if line.strip().startswith("--backend "))
    assert "fresh" in backend_help and "resume" in backend_help
