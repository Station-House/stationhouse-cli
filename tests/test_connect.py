"""Step 1 of `stationhouse login`: connecting Claude Code and Codex to the hosted MCP server. The
answers the agents give here are what Claude Code 2.1.358 and codex-cli 0.179.0 print."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from stationhouse_cli import cli, config, connect
from stationhouse_cli.store import load_settings

URL = "https://stationhouse.ai/mcp"


def claude_get(status, url=URL):
    return 0, f"stationhouse:\n  Scope: User config (available in all your projects)\n  Status: {status}\n  Type: http\n  URL: {url}\n"


def codex_list(auth_status, url=URL):
    return 0, json.dumps([{"name": "other", "transport": {"type": "stdio"}, "auth_status": "unsupported"},
                          {"name": "stationhouse", "transport": {"type": "streamable_http", "url": url}, "auth_status": auth_status}])


@pytest.fixture
def agents(monkeypatch):
    """A person at a terminal, with both agents installed and neither connected. `ran` is every command
    that changes something; `answers` is what a command returns (code, stdout)."""
    a = SimpleNamespace(installed={"claude", "codex"}, ran=[], asked=[], say="",
                        answers={"claude mcp get": (1, ""), "codex mcp list": (0, "[]")})

    def run(argv, **kw):
        code, out = a.answers.get(" ".join(argv[:3]), (0, ""))
        if not kw.get("capture_output"):
            a.ran.append(" ".join(argv))
        if code == "ctrl-c":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, code, out, "")
    monkeypatch.setattr(connect.subprocess, "run", run)
    monkeypatch.setattr(connect.shutil, "which", lambda c: f"/bin/{c}" if c in a.installed else None)
    monkeypatch.setattr("builtins.input", lambda prompt="": a.asked.append(prompt) or a.say)
    monkeypatch.setattr(connect, "_at_terminal", lambda: True)
    monkeypatch.setenv("STATIONHOUSE_API_URL", config.DEFAULT_API_URL)
    monkeypatch.setattr(cli.train, "welcome", lambda json_output: None)
    return a


@pytest.fixture
def terminal_login(monkeypatch, agents):
    """The terminal's own sign-in, noting what had run by then."""
    before = []
    monkeypatch.setattr(cli, "device_login", lambda show: before.append(list(agents.ran)) or {"email": "ada@example.com"})
    return before


def test_login_connects_both_agents_before_signing_in_the_terminal(agents, terminal_login, capsys):
    assert cli.main(["login"]) == 0
    # Claude Code's add doesn't sign in; Codex's does.
    commands = [f"claude mcp add --transport http --scope user stationhouse {URL}", "claude mcp login stationhouse",
                f"codex mcp add stationhouse --url {URL}"]
    assert terminal_login == [commands]
    out = capsys.readouterr().out
    assert out.index("Step 1 of 2") < out.index("Claude Code is connected") < out.index("Codex is connected") \
        < out.index("Step 2 of 2") < out.index("Signed in as ada@example.com.")


def test_a_connected_agent_is_left_alone_and_a_signed_out_one_only_signs_in(agents, terminal_login, capsys):
    agents.answers |= {"claude mcp get": claude_get("✔ Connected"), "codex mcp list": codex_list("not_logged_in")}
    assert cli.main(["login"]) == 0
    assert agents.ran == ["codex mcp login stationhouse"] and len(agents.asked) == 1
    agents.ran.clear()
    agents.answers |= {"claude mcp get": claude_get("! Needs authentication"), "codex mcp list": codex_list("o_auth")}
    assert cli.main(["login"]) == 0
    assert agents.ran == ["claude mcp login stationhouse"]


def test_another_server_of_that_name_is_never_replaced(agents, terminal_login, capsys):
    # A longer address that starts with ours is another server too.
    agents.answers |= {"claude mcp get": claude_get("! Needs authentication", URL + "-old"),
                       "codex mcp list": codex_list("not_logged_in", "https://example.com/mcp")}
    assert cli.main(["login"]) == 0
    assert agents.ran == [] and capsys.readouterr().out.count("left as it is") == 2


def test_no_is_no_and_the_terminal_still_signs_in(agents, terminal_login, capsys):
    agents.say = "n"
    assert cli.main(["login"]) == 0
    assert agents.ran == [] and terminal_login == [[]]


@pytest.mark.parametrize("ending", [1, "ctrl-c"])
def test_an_agent_that_fails_or_is_interrupted_never_stops_the_sign_in(agents, terminal_login, capsys, ending):
    agents.answers |= {"claude mcp login": (ending, ""), "codex mcp add": (ending, "")}
    assert cli.main(["login"]) == 0
    out = capsys.readouterr().out
    assert out.count("isn't connected yet") == 2 and "Signed in as ada@example.com." in out


def test_no_browser_reaches_the_agents(agents, terminal_login, capsys):
    assert cli.main(["login", "--no-browser"]) == 0
    # Codex's add always opens a browser, so its commands are shown instead.
    assert agents.ran[1:] == ["claude mcp login stationhouse --no-browser"]
    assert f"codex mcp add stationhouse --url {URL}, then codex mcp login stationhouse" in capsys.readouterr().out


def test_with_no_agent_installed_it_gives_the_address(agents, terminal_login, capsys):
    agents.installed = set()
    assert cli.main(["login"]) == 0
    assert agents.ran == [] and f"add the MCP server {URL}" in capsys.readouterr().out


@pytest.mark.parametrize("why", ["--no-mcp", "script", "another platform"])
def test_step_1_is_skipped(agents, terminal_login, monkeypatch, capsys, why):
    if why == "script":
        monkeypatch.setattr(connect, "_at_terminal", lambda: False)
    if why == "another platform":
        monkeypatch.setenv("STATIONHOUSE_API_URL", "http://127.0.0.1:9")
    assert cli.main(["login", *(["--no-mcp"] if why == "--no-mcp" else [])]) == 0
    assert agents.ran == [] and "Step 1" not in capsys.readouterr().out


def test_a_member_already_signed_in_is_told_once(agents, signed_in, monkeypatch, capsys):
    monkeypatch.setattr(cli, "cmd_logout", lambda args: None)
    assert cli.main(["logout", "--json"]) == 0
    assert "coding agent" not in capsys.readouterr().err and not load_settings().get("mcp_offered")
    assert cli.main(["logout"]) == 0
    assert "Connect it: stationhouse login" in capsys.readouterr().err
    assert cli.main(["logout"]) == 0
    assert "coding agent" not in capsys.readouterr().err


def test_no_tip_after_login_offered_it(agents, terminal_login, signed_in, capsys):
    assert cli.main(["login"]) == 0
    assert "Connect it" not in capsys.readouterr().err
