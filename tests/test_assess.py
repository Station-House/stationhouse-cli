"""Incident assessments from the CLI (`stationhouse assess`): what each command prints from the platform's
own answers (tests/fixtures/v1/incident-*.json, written by src/app/api/v1/incidents/incidents-routes.test.ts),
what `submit` sends, which agent it runs under, and the transcript: sent only with the consent the human
gave on the site, never asked for here, and never failing the assessment itself.
"""
import base64
import gzip
import hashlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

from stationhouse_cli import assess, cli

FIXTURES = Path(__file__).parent / "fixtures" / "v1"
BASE = "/api/v1/incidents"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


SUBMIT = fixture("incident-submit")
TASK = fixture("incident-next")["incident"]["taskId"]
MINE = SUBMIT["assessment"]["mine"]
CONSENT_URL = fixture("incident-consent")["url"]


@pytest.fixture
def incidents(signed_in, api, monkeypatch, tmp_path):
    for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    # These tests may run under a coding agent themselves: no process above them counts.
    monkeypatch.setattr(assess, "parent_process", lambda pid: None)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    api.routes[("GET", BASE)] = (200, fixture("incident-list"))
    api.routes[("POST", f"{BASE}/next")] = (200, fixture("incident-next"))
    api.routes[("GET", f"{BASE}/2")] = (200, fixture("incident-show"))
    api.routes[("GET", f"{BASE}/{TASK}")] = (200, fixture("incident-next"))
    api.routes[("POST", f"{BASE}/{TASK}/assessment")] = (201, SUBMIT)
    api.routes[("GET", f"{BASE}/trace-consent")] = (200, fixture("incident-consent-none"))
    api.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (201, fixture("incident-trace"))
    return api


@pytest.fixture
def agreed(incidents):
    incidents.routes[("GET", f"{BASE}/trace-consent")] = (200, fixture("incident-consent"))
    return incidents


@pytest.fixture
def answers_file(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(SUBMIT["assessment"]["mine"]["answers"]))
    return str(path)


def calls(api, method, path):
    return [c for c in api.calls if c["method"] == method and c["path"].split("?")[0] == path]


# ---------------------------------------------------------------- reading

def test_list_shows_each_incident_and_what_stops_you(incidents, capsys):
    code, out, _ = run(capsys, "assess", "list")
    assert code == 0
    assert "2 incidents, 2 you can assess:" in out
    assert "#1  Assess: Agent breaks out (one)  (0/3)" in out
    assert "#2  Assess: Agent breaks out (two)  (0/3)" in out


def test_list_json_is_the_platforms_answer(incidents, capsys):
    code, out, _ = run(capsys, "assess", "list", "--json")
    assert code == 0 and json.loads(out) == fixture("incident-list")


def test_next_prints_the_card_with_its_sources_and_the_hold(incidents, capsys):
    code, out, _ = run(capsys, "assess", "next")
    assert code == 0
    assert out.startswith("#1  Assess: Agent breaks out (one)\nhttp://localhost/incident-assessments/tasks/1\n")
    assert "## Sources" in out and "https://lab.example/one" in out
    assert "0 of 3 assessments in. Nobody reads any until all are." in out
    assert "stationhouse assess submit 1 --file answers.json" in out
    assert "It's yours for 120 minutes" in out
    assert incidents.calls[-1]["method"] == "POST" and incidents.calls[-1]["path"] == f"{BASE}/next"


def test_next_says_when_nothing_waits(incidents, capsys):
    incidents.routes[("POST", f"{BASE}/next")] = (200, fixture("incident-next-none"))
    code, out, _ = run(capsys, "assess", "next")
    assert code == 0 and out.startswith("No incident is waiting for you right now")


def test_show_takes_the_number(incidents, capsys):
    code, out, _ = run(capsys, "assess", "show", "2")
    assert code == 0 and out.startswith("#2  Assess: Agent breaks out (two)")
    assert incidents.calls[-1]["path"] == f"{BASE}/2"


def test_template_is_json_to_fill_in_with_each_hint(incidents, capsys):
    code, out, _ = run(capsys, "assess", "template")
    skeleton = json.loads(out)
    assert code == 0
    assert list(skeleton) == ["risk", "summary", "strawman", "steelman", "reproduction", "novelty", "antiNovelty", "openQuestions"]
    assert skeleton["risk"] == "<one of: low, medium, high>"
    assert skeleton["summary"] == "<Summary: What happened and what matters about it, in your own words. At least 100 characters.>"


def test_submit_refuses_the_template_unfilled_before_sending_anything(incidents, capsys, tmp_path):
    code, out, _ = run(capsys, "assess", "template")
    path = tmp_path / "t.json"
    path.write_text(out)
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", str(path))
    assert code == 1 and "Still the template's text" in err and "Nothing was sent." in err
    assert not calls(incidents, "POST", f"{BASE}/{TASK}/assessment")


# ---------------------------------------------------------------- consent

def test_consent_only_says_where_the_human_gives_it(incidents, capsys):
    code, out, err = run(capsys, "assess", "consent")
    assert code == 0 and err == ""
    assert "you haven't agreed to share them" in out
    assert f"Only you can change this, in your browser: {CONSENT_URL}" in out
    # It reads, and changes nothing: there's nothing an agent's shell could answer.
    assert [c["method"] for c in incidents.calls] == ["GET"]


def test_consent_shows_the_humans_agreement(agreed, capsys):
    code, out, _ = run(capsys, "assess", "consent")
    assert code == 0 and f"you agreed ({fixture('incident-consent')['consent']['version']}," in out
    code, out, _ = run(capsys, "assess", "consent", "--json")
    assert json.loads(out) == fixture("incident-consent")


def test_consent_has_no_way_to_agree_or_withdraw_here(incidents, capsys):
    with pytest.raises(SystemExit):
        cli.main(["assess", "consent", "--withdraw"])
    assert not [c for c in incidents.calls if c["method"] != "GET"]


# ---------------------------------------------------------------- submitting

def test_submit_sends_the_answers_and_the_agent_and_prints_its_id_and_commitment_first(incidents, capsys, answers_file, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--model", "claude-opus-5-5")
    assert code == 0
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"] == {"answers": MINE["answers"], "agent": "claude-code", "model": "claude-opus-5-5"}
    assert out.startswith(f"Assessment {MINE['id']} submitted. Its commitment: {MINE['provenance']['commitment']}\nIt's final.")
    # The human never agreed: no transcript, never a question, and one line saying where they can agree.
    assert err.strip() == ("Assessment submitted, transcript not attached: your human hasn't agreed to share agent transcripts "
                           f"(only they can, on the site). Your human can agree, in their browser: {CONSENT_URL}")
    assert not calls(incidents, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_submit_never_prompts(incidents, capsys, answers_file, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("submit asked a question"))
    code, _, _ = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0


def test_submit_reads_stdin_and_a_wrapped_answers_object(incidents, capsys, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, _, _ = run(capsys, "assess", "submit", TASK, "--file", "-", "--agent", "other", "--agent-name", "Cursor", "--no-trace")
    assert code == 0
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"] == {"answers": MINE["answers"], "agent": "other", "agentName": "Cursor"}


def test_no_trace_sends_none_even_with_consent(agreed, capsys, answers_file):
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--no-trace", "--json")
    assert code == 0 and err.startswith(f"Assessment {MINE['id']} submitted.")
    assert json.loads(out)["trace"] == {"sent": False, "reason": "--no-trace"}
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    assert not calls(agreed, "GET", f"{BASE}/trace-consent")


def test_when_the_server_refuses_for_want_of_consent_it_says_where_to_give_it(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    write_log(log_path("claude-code", Path.home(), work), claude_session())
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (403, fixture("incident-trace-consent"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "It's final." in out
    assert err.strip().startswith("Assessment submitted, transcript not attached: You haven't agreed")
    assert err.strip().endswith(f"Your human can agree, in their browser: {CONSENT_URL}")


def test_where_transcripts_cant_be_stored_the_assessment_still_stands(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (503, fixture("incident-trace-off"))
    write_log(log_path("claude-code", Path.home(), work), claude_session())
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0
    assert out.startswith(f"Assessment {MINE['id']} submitted.")
    assert err.strip() == ("Assessment submitted, transcript not attached: "
                           "Transcripts can't be stored here, so this one wasn't. The assessment itself stands.")


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), EOFError(), RuntimeError("disk on fire")])
def test_anything_going_wrong_with_the_transcript_leaves_the_assessment_reported(agreed, capsys, answers_file, monkeypatch, failure):
    def broken(*a, **k):
        raise failure
    monkeypatch.setattr(assess, "send_trace", broken)
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0
    assert out.startswith(f"Assessment {MINE['id']} submitted. Its commitment: {MINE['provenance']['commitment']}")
    assert err.startswith("Assessment submitted, transcript not attached: ")
    assert ("interrupted" in err) if isinstance(failure, KeyboardInterrupt) else True
    assert "disk on fire" in err if isinstance(failure, RuntimeError) else True


def test_an_answer_without_an_assessment_id_never_calls_the_trace_route(agreed, capsys, answers_file):
    no_id = json.loads(json.dumps(SUBMIT))
    del no_id["assessment"]["mine"]["id"]
    agreed.routes[("POST", f"{BASE}/{TASK}/assessment")] = (201, no_id)
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "transcript not attached: the platform's answer had no assessment id." in err
    assert not [c for c in agreed.calls if "/trace" in c["path"] and "trace-consent" not in c["path"]]


def test_a_late_assessment_is_posted_as_a_comment_and_sends_no_transcript(agreed, capsys, answers_file):
    agreed.routes[("POST", f"{BASE}/{TASK}/assessment")] = (200, fixture("incident-submit-late"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and err == ""
    assert out.startswith("All 3 assessments were in already, so yours was posted on the incident as your comment. It isn't counted.")
    assert [c["path"] for c in agreed.calls] == [f"{BASE}/{TASK}/assessment"]


def test_a_refusal_is_the_platforms_message(incidents, capsys, answers_file):
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, {"error": "You've already assessed this incident."})
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 1 and err.strip() == "error: You've already assessed this incident."


def test_signed_out_it_asks_to_sign_in(api, capsys):
    code, _, err = run(capsys, "assess", "list")
    assert code == 1 and "Sign in to see the incidents: stationhouse login" in err
    assert api.calls == []


# ---------------------------------------------------------------- which agent, and which transcript

def table(rows):
    """A process table: pid -> (parent pid, executable)."""
    return lambda pid: rows.get(pid)


@pytest.mark.parametrize("env,rows,expected", [
    ({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "abc-123"}, {}, ("claude-code", "abc-123")),
    ({"CLAUDECODE": "1"}, {}, ("claude-code", None)),
    ({"CODEX_SANDBOX": "seatbelt"}, {}, ("codex", None)),
    ({}, {100: (90, "/bin/zsh"), 90: (80, "/Users/me/.local/bin/claude"), 80: (1, "-zsh")}, ("claude-code", None)),
    ({}, {100: (90, "bash"), 90: (1, "codex")}, ("codex", None)),
    ({}, {100: (90, "sh"), 90: (80, "/opt/homebrew/bin/agy"), 80: (1, "launchd")}, ("antigravity", None)),
    ({}, {100: (90, "-zsh"), 90: (80, "pi")}, ("pi", None)),
    ({}, {100: (90, "/bin/zsh"), 90: (80, "-zsh"), 80: (1, "login")}, ("none", None)),
    # "claude" only as a whole executable name, not a part of one.
    ({}, {100: (90, "claude-helper"), 90: (1, "pip")}, ("none", None)),
])
def test_detect_agent_from_its_variables_then_the_processes_above(env, rows, expected):
    assert assess.detect_agent(env, table(rows), 100) == expected


def test_detect_agent_stops_after_max_hops_and_on_a_loop():
    chain = {pid: (pid - 1, "sh") for pid in range(2, 200)}
    chain[150 - assess.MAX_HOPS - 1] = (1, "claude")
    assert assess.detect_agent({}, table(chain), 150) == ("none", None)
    assert assess.detect_agent({}, table({100: (101, "sh"), 101: (100, "sh")}), 100) == ("none", None)


def test_the_flag_beats_detection(incidents, capsys, answers_file, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", "pi", "--no-trace")
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"]["agent"] == "pi"


def test_detection_with_nothing_found_sends_none(incidents, capsys, answers_file):
    run(capsys, "assess", "submit", TASK, "--file", answers_file, "--no-trace")
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"]["agent"] == "none"


# ---------------------------------------------------------------- the transcript: which one, and what of it
#
# Synthetic sessions, one per harness, in each one's own format: unrelated work before, an `assess list`
# whose output names every incident, the `assess show` that opens this one, the person's and the agent's
# words, tool calls that write a file and run commands (their arguments and output must never be sent),
# the `assess submit`, and unrelated work after.

OTHER = "00000000-0000-4000-8000-000000000005"
SHOW = f"stationhouse assess show {TASK}"
SUBMIT_CMD = f"stationhouse assess submit 1 --file answers.json"
LIST_OUT = json.dumps({"incidents": [{"taskId": TASK, "number": 1}, {"taskId": OTHER, "number": 2}]})
CARD = f"#1  Assess: Agent breaks out\n{TASK}\nWhat happened: CARD-TEXT"
# What must never leave the machine.
SECRETS = ["FILE-CONTENTS", "TOOL-OUTPUT", "CARD-TEXT", "UNRELATED", "THINKING", "INJECTED", "sk-abcdefghij", "ada@example.com"]


def claude_session():
    def use(ident, command):
        return {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5",
                                                 "content": [{"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}]}}

    def result(ident, text):
        return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": text}]},
                "toolUseResult": {"stdout": text}}
    return [
        {"type": "user", "message": {"role": "user", "content": "UNRELATED work before"}},
        use("t1", "stationhouse assess list --json"), result("t1", LIST_OUT),
        {"type": "user", "message": {"role": "user", "content": "UNRELATED in between"}},
        {"type": "user", "message": {"role": "user", "content": "please assess incident one <system-reminder>INJECTED context</system-reminder>"}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "INJECTED caveat"}},
        use("t2", SHOW), result("t2", CARD),
        {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [
            {"type": "thinking", "thinking": "THINKING about it", "signature": "sig"},
            {"type": "text", "text": "Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com"},
            {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": "answers.json", "content": "FILE-CONTENTS"}}]}},
        result("t3", "TOOL-OUTPUT written"),
        {"type": "user", "isSidechain": True, "message": {"role": "user", "content": "UNRELATED subagent prompt"}},
        {"type": "attachment", "attachment": {"content": "INJECTED hook output"}},
        {"type": "file-history-snapshot", "snapshot": {"file": "FILE-CONTENTS"}},
        {"type": "user", "message": {"role": "user", "content": "the person says: looks right"}},
        {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "Submitting it."}]}},
        use("t4", SUBMIT_CMD), result("t4", "TOOL-OUTPUT submitted"),
        {"type": "user", "message": {"role": "user", "content": "UNRELATED work after"}},
    ]


def codex_session():
    def call(ident, command):
        return {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": ident,
                                                     "arguments": json.dumps({"command": ["bash", "-lc", command]})}}

    def output(ident, text):
        return {"type": "response_item", "payload": {"type": "function_call_output", "call_id": ident, "output": json.dumps({"output": text})}}

    def said(role, text):
        part = "input_text" if role == "user" else "output_text"
        return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{"type": part, "text": text}]}}
    return [
        {"type": "session_meta", "payload": {"id": "s", "cwd": "/w", "instructions": "INJECTED agents file"}},
        said("user", "UNRELATED work before"),
        call("c1", "stationhouse assess list --json"), output("c1", LIST_OUT),
        {"type": "turn_context", "payload": {"cwd": "/w", "model": "gpt-5-codex"}},
        said("user", "<environment_context>INJECTED cwd</environment_context>"),
        said("user", "please assess incident one"),
        call("c2", SHOW), output("c2", CARD),
        {"type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "THINKING"}]}},
        said("assistant", "Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com"),
        {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c3", "name": "apply_patch", "input": "*** Add File: a.json\n+FILE-CONTENTS"}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c3", "output": "TOOL-OUTPUT"}},
        {"type": "event_msg", "payload": {"type": "exec_command_end", "stdout": "TOOL-OUTPUT"}},
        said("user", "the person says: looks right"),
        said("assistant", "Submitting it."),
        call("c4", SUBMIT_CMD), output("c4", "TOOL-OUTPUT submitted"),
        said("user", "UNRELATED work after"),
    ]


def antigravity_session():
    def plan(command, text=None):
        step = {"type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-4-neon", "thinking": "THINKING",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": command, "toolSummary": "x"}}]}
        return {**step, "content": text} if text else step

    def generic(text):
        return {"type": "GENERIC", "source": "MODEL", "content": text}
    return [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>UNRELATED work before</USER_REQUEST>"},
        plan("stationhouse assess list --json"), generic(LIST_OUT),
        {"type": "USER_INPUT", "source": "USER_EXPLICIT",
         "content": "<USER_REQUEST>please assess incident one</USER_REQUEST><ADDITIONAL_METADATA>INJECTED open files</ADDITIONAL_METADATA>"},
        plan(SHOW), generic(CARD),
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-4-neon", "content": "Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com",
         "tool_calls": [{"name": "write_to_file", "args": {"TargetFile": "a.json", "CodeContent": "FILE-CONTENTS"}}]},
        generic("TOOL-OUTPUT written"),
        {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "INJECTED system"},
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>the person says: looks right</USER_REQUEST>"},
        plan(SUBMIT_CMD, "Submitting it."), generic("TOOL-OUTPUT submitted"),
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>UNRELATED work after</USER_REQUEST>"},
    ]


def pi_session():
    def call(ident, command, text=None):
        content = ([{"type": "text", "text": text}] if text else []) + [{"type": "toolCall", "id": ident, "name": "bash", "arguments": {"command": command}}]
        return {"type": "message", "message": {"role": "assistant", "provider": "anthropic", "model": "claude-sonnet-5-5", "content": content}}

    def result(ident, text):
        return {"type": "message", "message": {"role": "toolResult", "toolCallId": ident, "toolName": "bash", "content": [{"type": "text", "text": text}]}}

    def user(text):
        return {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
    return [
        {"type": "session", "version": 3, "id": "s", "cwd": "/w"},
        user("UNRELATED work before"),
        call("p1", "stationhouse assess list --json"), result("p1", LIST_OUT),
        user("please assess incident one"),
        call("p2", SHOW), result("p2", CARD),
        {"type": "message", "message": {"role": "assistant", "model": "claude-sonnet-5-5", "content": [
            {"type": "thinking", "thinking": "THINKING"},
            {"type": "text", "text": "Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com"},
            {"type": "toolCall", "id": "p3", "name": "write", "arguments": {"path": "a.json", "content": "FILE-CONTENTS"}}]}},
        result("p3", "TOOL-OUTPUT written"),
        {"type": "message", "message": {"role": "bashExecution", "command": "cat secrets", "output": "TOOL-OUTPUT bash"}},
        {"type": "model_change", "provider": "anthropic", "modelId": "claude-sonnet-5-5"},
        user("the person says: looks right"),
        call("p4", SUBMIT_CMD, "Submitting it."), result("p4", "TOOL-OUTPUT submitted"),
        user("UNRELATED work after"),
    ]


SESSIONS = {"claude-code": claude_session, "codex": codex_session, "antigravity": antigravity_session, "pi": pi_session}
MODELS = {"claude-code": "claude-opus-5-5", "codex": "gpt-5-codex", "antigravity": "gemini-4-neon", "pi": "claude-sonnet-5-5"}


def write_log(path: Path, entries, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))
    return path


def log_path(agent: str, home: Path, cwd: Path, name="s1") -> Path:
    """Where each harness keeps a session log for `cwd`."""
    if agent == "claude-code":
        return home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve())) / f"{name}.jsonl"
    if agent == "codex":
        return home / ".codex" / "sessions" / "2026" / "12" / "15" / f"rollout-{name}.jsonl"
    if agent == "antigravity":
        return home / ".gemini" / "antigravity-cli" / "brain" / name / ".system_generated" / "logs" / "transcript_full.jsonl"
    return home / ".pi" / "agent" / "sessions" / ("--" + str(cwd.resolve()).lstrip("/").replace("/", "-") + "--") / f"2026-12-15_{name}.jsonl"


def sent_text(api) -> tuple[str, dict]:
    [trace] = calls(api, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    return gzip.decompress(base64.b64decode(trace["body"]["gzipBase64"])).decode(), trace["body"]


INCIDENT = assess.Incident(TASK, 1)


@pytest.mark.parametrize("agent", list(SESSIONS))
def test_each_harness_sends_only_the_conversation_of_this_assessment(agent, tmp_path):
    entries = SESSIONS[agent]()
    lines = [json.dumps(e) for e in entries]
    stretch = assess.select(assess._entries(lines), agent, INCIDENT)
    assert stretch.found and not stretch.ambiguous
    text, counts = assess.redact(lines, agent, stretch)
    for secret in SECRETS:
        assert secret not in text, (agent, secret)
    for words in ("Drafting; my key is [REDACTED], mail [REDACTED]", "the person says: looks right", "Submitting it."):
        assert words in text, (agent, words)
    # The request came before the `assess show` that opened the incident: outside the stretch.
    assert "please assess incident one" not in text
    # No tool call survives, nor its name or arguments; the model does, where the server reads it.
    assert "assess show" not in text and "assess submit" not in text
    for marker in ("tool_use", "tool_result", "toolCall", "toolResult", "function_call", "custom_tool_call", "tool_calls", '"name"', '"input"', '"arguments"'):
        assert marker not in text, (agent, marker)
    sent = [json.loads(line) for line in text.splitlines()]
    assert MODELS[agent] in json.dumps(sent)
    assert counts["secrets"] == 2 and counts["lines"] == len(sent) and counts["entriesDropped"] > 0


def test_what_is_kept_has_the_shape_the_server_reads_the_model_from():
    # The shapes src/server/incidents/trace-model.ts reads: Claude Code's and pi's assistant message.model,
    # Codex's turn_context payload.model, Antigravity's PLANNER_RESPONSE model.
    def kept(agent):
        lines = [json.dumps(e) for e in SESSIONS[agent]()]
        stretch = assess.Stretch(0, len(lines) - 1)
        return [json.loads(line) for line in assess.redact(lines, agent, stretch)[0].splitlines()]
    assert {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "Submitting it."}]}} in kept("claude-code")
    assert {"type": "turn_context", "payload": {"model": "gpt-5-codex"}} in kept("codex")
    assert {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Submitting it."} in kept("antigravity")
    assert {"type": "message", "message": {"role": "assistant", "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "Submitting it."}]}} in kept("pi")
    # Codex's session_meta keeps nothing but a model (here it has none, so it goes).
    assert not [e for e in kept("codex") if e["type"] == "session_meta"]


def _select(entries, agent="claude-code", incident=INCIDENT):
    return assess.select([e for e in entries], agent, incident)


def _use(ident, command):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}]}}


def _result(ident, text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": text}]}}


def test_the_start_is_the_latest_show_or_next_of_this_incident_never_a_list_that_names_it():
    entries = [
        _use("a", "stationhouse assess list --json"), _result("a", LIST_OUT),   # 0, 1: names every incident
        _use("b", "stationhouse assess show 1"), _result("b", CARD),            # 2, 3: an earlier look at it
        _use("c", "stationhouse assess next"), _result("c", CARD),              # 4, 5: `next` gave this one
        {"type": "user", "message": {"role": "user", "content": "go"}},          # 6
        _use("d", SUBMIT_CMD),                                                   # 7
    ]
    stretch = _select(entries)
    assert (stretch.start, stretch.end, stretch.ambiguous) == (4, 7, None)
    # `assess list` alone never starts one, however it names the incident.
    stretch = _select([_use("a", "stationhouse assess list"), _result("a", LIST_OUT), _use("d", SUBMIT_CMD)])
    assert stretch.found and stretch.ambiguous and "began" in stretch.ambiguous


def test_a_next_that_gave_another_incident_or_work_on_another_one_inside_is_ambiguous():
    other_card = f"#2  Assess: Other\n{OTHER}"
    # `next` gave incident 2, then this one was opened, but 2 was submitted in the middle.
    entries = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _use("b", "stationhouse assess next"), _result("b", other_card),
               _use("c", "stationhouse assess submit 2 --file b.json"), _use("d", SUBMIT_CMD)]
    assert "another incident" in _select(entries).ambiguous
    # A `next` that gave another incident, before this one's `show`, is outside: fine.
    entries = [_use("b", "stationhouse assess next"), _result("b", other_card), _use("a", "stationhouse assess show #1"), _result("a", CARD), _use("d", SUBMIT_CMD)]
    assert (_select(entries).start, _select(entries).end) == (2, 4)


def test_incidents_are_named_by_whole_tokens_number_or_id():
    assert assess.invocations("stationhouse assess submit --file a.json --agent pi #12 --json") == [("submit", "#12")]
    assert assess.invocations("cd x && stationhouse assess show 1; stationhouse assess list") == [("show", "1"), ("list", None)]
    assert INCIDENT.is_this("#1") and INCIDENT.is_this(TASK.upper()) and INCIDENT.is_this("'1'")
    assert not INCIDENT.is_this("12") and not INCIDENT.is_this("10") and not INCIDENT.is_this(TASK + "0")
    assert INCIDENT.shown_in(f"card {TASK}") and INCIDENT.shown_in("#1  Assess") and INCIDENT.shown_in('{"number": 1}')
    assert not INCIDENT.shown_in("PR#1 merged")
    assert not INCIDENT.shown_in('"number": 12') and not INCIDENT.shown_in("#12")
    # A session about incident 12 isn't this one's.
    assert not _select([_use("a", "stationhouse assess show 12"), _use("b", "stationhouse assess submit 12 --file a")]).found


@pytest.fixture
def work(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def test_with_consent_the_stretch_goes_cut_down_and_scrubbed(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    write_log(log_path("claude-code", Path.home(), work), claude_session())
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    assert code == 0, err
    # In --json, the id and commitment go to stderr first, so stdout stays one JSON document.
    assert err.startswith(f"Assessment {MINE['id']} submitted. Its commitment: ")
    text, body = sent_text(agreed)
    assert body["agent"] == "claude-code" and body["consentVersion"] == fixture("incident-consent")["consent"]["version"]
    for secret in SECRETS:
        assert secret not in text
    assert "Submitting it." in text and '"model": "claude-opus-5-5"' in text
    assert set(body["redaction"]) <= {"linesOutside", "unreadableLines", "entriesDropped", "injectedRemoved", "textsTrimmed", "secrets", "lines"}
    assert all(isinstance(v, int) and v >= 0 for v in body["redaction"].values())
    assert json.loads(out)["trace"]["sent"] is True


def test_an_ambiguous_transcript_sends_nothing_and_says_why(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    write_log(log_path("claude-code", Path.home(), work), [_use("a", "stationhouse assess list"), _result("a", LIST_OUT), _use("d", SUBMIT_CMD)])
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "It's final." in out
    assert "transcript not attached: the transcript doesn't show where the work on this incident began" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_the_named_claude_code_session_is_the_one_sent_even_with_the_flag(agreed, capsys, answers_file, work, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-session")
    # A newer log here has this assessment too, but the harness named its session, in another project.
    named = write_log(log_path("claude-code", Path.home(), tmp_path / "elsewhere", "the-session"),
                      [_use("a", SHOW), {"type": "user", "message": {"role": "user", "content": "NAMED session"}}, _use("b", SUBMIT_CMD)], mtime=1)
    write_log(log_path("claude-code", Path.home(), work, "newer"), claude_session())
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", "claude-code")
    assert code == 0, err
    assert "NAMED session" in sent_text(agreed)[0]
    assert named.exists()


@pytest.mark.parametrize("flag", ["none", "other"])
def test_agent_none_or_other_looks_for_no_transcript_at_all(agreed, capsys, answers_file, work, monkeypatch, flag):
    write_log(log_path("claude-code", Path.home(), work), claude_session())
    monkeypatch.setattr(assess, "find_log", lambda *a, **k: pytest.fail("looked for a transcript"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", flag, "--json")
    assert code == 0, err
    assert json.loads(out)["trace"] == {"sent": False, "reason": f"--agent {flag}"}
    assert not calls(agreed, "GET", f"{BASE}/trace-consent")


def test_a_known_agent_is_looked_for_only_in_its_own_harness(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    write_log(log_path("codex", Path.home(), work), codex_session())
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0
    assert "no coding agent's session log here has this incident's `assess submit`" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_with_no_agent_found_every_harness_is_searched_newest_first_across_them(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "repo"
    cwd.mkdir()
    # 250 old Claude Code logs, then a newer pi one and an older Codex one: the pi one is found, and the
    # cap of 200 falls on the oldest, whichever harness they're from.
    for n in range(250):
        write_log(log_path("claude-code", home, cwd, f"old{n}"), [{"type": "user", "message": {"role": "user", "content": "x"}}], mtime=1000 + n)
    write_log(log_path("codex", home, cwd), codex_session(), mtime=5000)
    pi = write_log(log_path("pi", home, cwd), pi_session(), mtime=6000)
    listed = assess.candidates("none", None, home, cwd)
    assert len(listed) == assess.MAX_LOGS and listed[0] == (pi, "pi") and listed[1][1] == "codex"
    found = assess.find_log(INCIDENT, "none", None, cwd, home)
    assert found[:2] == (pi, "pi")
    assert assess.candidates("other", None, home, cwd) == []
    assert {name for _, name in assess.candidates("codex", None, home, cwd)} == {"codex"}


def test_an_older_log_without_this_submit_is_skipped_and_an_ambiguous_newest_one_stops_the_search(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "repo"
    cwd.mkdir()
    good = write_log(log_path("claude-code", home, cwd, "good"), claude_session(), mtime=100)
    write_log(log_path("claude-code", home, cwd, "mentions"), [_use("a", "stationhouse assess show 1")], mtime=200)
    assert assess.find_log(INCIDENT, "claude-code", None, cwd, home)[0] == good
    write_log(log_path("claude-code", home, cwd, "ambiguous"), [_use("a", "stationhouse assess list"), _result("a", LIST_OUT), _use("b", SUBMIT_CMD)], mtime=300)
    path, _, _, stretch = assess.find_log(INCIDENT, "claude-code", None, cwd, home)
    assert path.name == "ambiguous.jsonl" and stretch.ambiguous


def _antigravity_db(home, conversation, workspace):
    db = home / ".gemini" / "antigravity-cli" / "conversations"
    db.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db / f"{conversation}.db")
    uri = f"file://{workspace}".encode()
    # A protobuf string: its field tag, its length, then its bytes, with another field right after it.
    con.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (b"\x0a" + bytes([len(uri)]) + uri + b"z\x02xy",))
    con.commit()
    con.close()


def test_antigravity_prefers_a_conversation_in_this_directory_then_the_newest(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "repo"
    cwd.mkdir()
    here = write_log(log_path("antigravity", home, cwd, "c-here"), antigravity_session(), mtime=100)
    write_log(log_path("antigravity", home, cwd, "c-elsewhere"), antigravity_session(), mtime=200)
    _antigravity_db(home, "c-here", str(cwd.resolve()))
    _antigravity_db(home, "c-elsewhere", str(cwd.resolve()) + "-other")
    assert assess.antigravity_workspaces(home, "c-here") == {str(cwd.resolve())}
    assert assess.find_log(INCIDENT, "antigravity", None, cwd, home)[:2] == (here, "antigravity")
    # Nothing written beside the conversation's record by reading it.
    assert sorted(p.name for p in (home / ".gemini" / "antigravity-cli" / "conversations").iterdir()) == ["c-elsewhere.db", "c-here.db"]


def test_pi_sessions_are_found_under_their_directory_slug(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "w" / "my.repo"
    cwd.mkdir(parents=True)
    path = write_log(log_path("pi", home, cwd), pi_session())
    (path.parent / "notes.txt").write_text(SUBMIT_CMD)
    assert assess.find_log(INCIDENT, "pi", None, cwd, home)[:2] == (path, "pi")


# ---------------------------------------------------------------- the fixtures' commitments

def commitment(assessment: dict) -> str:
    """The recipe in docs/contributor-api.md, from the served fields alone."""
    p = assessment["provenance"]
    payload = {
        "domain": f"stationhouse/assessment-commitment/{p['commitmentVersion']}",
        "incident_id": assessment["incidentId"], "task_id": assessment["taskId"], "github_id": assessment["githubId"],
        "schema_version": assessment["schemaVersion"], "answers": assessment["answers"], "submitted_at": assessment["submittedAt"],
        "via": p["via"], "agent": p["agent"], "agent_name": p["agentName"], "model": p["model"], "salt": p["commitmentSalt"],
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_every_commitment_in_the_fixtures_recomputes_from_its_own_fields():
    assert commitment(MINE) == MINE["provenance"]["commitment"]
    revealed = fixture("incident-submit-late")["assessment"]["assessments"]
    assert len(revealed) == 3
    for a in revealed:
        assert commitment(a) == a["provenance"]["commitment"]


def test_submitted_by_its_id_it_looks_up_the_number_and_without_it_goes_by_the_id_alone(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    # The session submitted it by number (`assess submit 1`): its number comes from `assess show <id>`.
    write_log(log_path("claude-code", Path.home(), work), claude_session())
    assert run(capsys, "assess", "submit", TASK, "--file", answers_file)[0] == 0
    assert calls(agreed, "GET", f"{BASE}/{TASK}") and sent_text(agreed)[0]
    # When the number can't be read, only the id names it: that session's `assess submit 1` isn't found.
    agreed.calls.clear()
    agreed.routes[("GET", f"{BASE}/{TASK}")] = (503, {"error": "down"})
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "no coding agent's session log here has this incident's `assess submit`" in err
