"""The agent's transcript of a design review: which stretch of which log, what of it goes, and when none does."""
import base64
import gzip
import json
import re
from pathlib import Path

import pytest

from stationhouse_cli import cli, design_trace, wizard

SID = "ds_" + "C" * 22
AGENT_SESSION = "0b5a2c1e-1111-4222-8333-444455556666"
TRACES = f"/api/v1/design/sessions/{SID}/traces"
SESSION = {"id": SID, "transcriptSharing": "on", "finalizedAt": 5, "answerUrl": f"https://x/wizard/{SID}"}


def person(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def agent(text, *calls):
    return {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [
        {"type": "text", "text": text}, *({"type": "tool_use", "name": name, "input": given} for name, given in calls)]}}


def result(text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": text}]}}


def log(start, finalize):
    return [
        person("fix my dotfiles"), agent("Done with the dotfiles."),
        person("let's design start-to-finish, my key is sk-ant-api03-abcdefghijklmnopqrstuv"),
        agent("Starting the review.", start), result(f"session {SID}"),
        person("my floor is five points"), agent("Revised.", ("Read", {"file_path": "/private/notes"})), result("PRIVATE NOTES"),
        agent("Finalizing.", finalize), result(f"Design-Session: {SID}"),
        person("now book my flight"), agent(f"Pushed, with {SID} in the PR."),
    ]


CALLS = {
    "the plugin's tools": (("mcp__plugin_stationhouse_stationhouse__design_start", {"title": "t"}), ("mcp__plugin_stationhouse_stationhouse__design_finalize", {"draft_path": "D.md"})),
    "the hosted server's tools": (("mcp__stationhouse__design.start", {"title": "t"}), ("mcp__stationhouse__design.finalize", {"sessionId": SID})),
    "the CLI": (("Bash", {"command": "stationhouse design start 't'"}), ("Bash", {"command": f"sth design finalize D.md --session {SID}"})),
}


@pytest.fixture
def claude(tmp_path, monkeypatch, api, signed_in):
    """Running under Claude Code, whose log of this session `write` writes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", AGENT_SESSION)
    folder = tmp_path / ".claude" / "projects" / "-work"
    folder.mkdir(parents=True)

    def write(entries, name=AGENT_SESSION):
        path = folder / f"{name}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return path

    api.routes[("POST", TRACES)] = (201, {"traceId": "tr_1"})
    return write


def uploads(api):
    return [c["body"] for c in api.calls if c["path"] == TRACES]


@pytest.mark.parametrize("calls", CALLS.values(), ids=CALLS.keys())
def test_only_the_reviews_conversation_goes(claude, api, calls):
    claude(log(*calls))
    assert design_trace.share(SESSION)["sent"]
    [body] = uploads(api)
    text = gzip.decompress(base64.b64decode(body["gzipBase64"])).decode()
    said = [block["text"] for line in text.splitlines() for block in json.loads(line)["message"]["content"]]
    # From the call that started it to its finalize: nothing before or after, no tool call or output.
    assert said == ["Starting the review.", "my floor is five points", "Revised.", "Finalizing."]
    assert "claude-opus-5-5" in text and "PRIVATE" not in text and "/private" not in text
    assert (body["agent"], body["consentVersion"]) == ("claude-code", design_trace.TRACE_NOTICE_VERSION)


def test_what_looks_like_a_key_or_an_email_is_removed(claude, api):
    start, finalize = CALLS["the CLI"]
    entries = log(start, finalize)
    entries.insert(5, person("use sk-ant-api03-abcdefghijklmnopqrstuv or mail ada@example.com"))
    claude(entries)
    assert design_trace.share(SESSION)["redaction"]["secrets"] == 2
    text = gzip.decompress(base64.b64decode(uploads(api)[0]["gzipBase64"])).decode()
    assert "sk-ant" not in text and "ada@" not in text and "[REDACTED]" in text


def test_a_review_started_in_another_session_goes_from_its_first_mention(claude, api):
    claude([person("hello"), agent("Picking up the review.", ("mcp__stationhouse__design_status", {"sessionId": SID})), agent("Finalizing.", CALLS["the CLI"][1])])
    assert design_trace.share(SESSION)["sent"]
    assert "hello" not in gzip.decompress(base64.b64decode(uploads(api)[0]["gzipBase64"])).decode()


@pytest.mark.parametrize("over", [{"transcriptSharing": "off"}, {"transcriptSharing": "ask"}, {"transcriptSharing": None}, {"finalizedAt": None}])
def test_nothing_is_sent_unless_sharing_is_on_and_the_review_is_finalized(claude, api, over):
    claude(log(*CALLS["the CLI"]))
    assert not design_trace.share({**SESSION, **over})["sent"]
    assert api.calls == []


def test_no_other_log_is_searched_for(claude, api):
    claude(log(*CALLS["the CLI"]), name="another-session")
    assert "wasn't found" in design_trace.share(SESSION)["reason"]
    claude([person("something else")])
    assert "doesn't mention this review" in design_trace.share(SESSION)["reason"]
    assert api.calls == []


def test_another_agents_log_is_sent_only_when_its_named(claude, api, monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.setenv("CODEX_SANDBOX", "seatbelt")
    assert "--file" in design_trace.share(SESSION)["reason"]
    path = tmp_path / "rollout.jsonl"
    path.write_text("".join(json.dumps({"type": "response_item", "payload": p}) + "\n" for p in [
        {"type": "function_call", "name": "stationhouse__design_start", "arguments": "{}"},
        {"type": "function_call_output", "output": SID},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "five points"}]},
        {"type": "function_call", "name": "stationhouse__design_finalize", "arguments": "{}"}]))
    assert design_trace.share(SESSION, "codex", str(path))["sent"]
    assert "five points" in gzip.decompress(base64.b64decode(uploads(api)[0]["gzipBase64"])).decode()


def test_a_refused_upload_is_a_reason_not_a_failure(claude, api):
    claude(log(*CALLS["the CLI"]))
    api.routes[("POST", TRACES)] = (409, {"error": "This review's transcript isn't shared."})
    assert design_trace.share(SESSION) == {"sent": False, "reason": "This review's transcript isn't shared."}


@pytest.mark.parametrize("flags, sent", [([], 1), (["--no-trace"], 0)])
def test_design_finalize_shares_it_unless_told_not_to(claude, api, tmp_path, capsys, monkeypatch, flags, sent):
    monkeypatch.chdir(tmp_path)
    claude(log(*CALLS["the CLI"]))
    (tmp_path / "D.md").write_text("# Claim\nx\n")
    api.routes[("POST", f"/api/v1/design/sessions/{SID}/finalize")] = (200, {"marker": f"Design-Session: {SID}", "session": SESSION, "verdict": None})
    assert cli.main(["design", "finalize", "D.md", "--session", SID, *flags]) in (0, None)
    assert len(uploads(api)) == sent
    assert ("Transcript shared" if sent else "Transcript not shared: --no-trace") in capsys.readouterr().out


def test_attach_trace_shares_it_without_asking(claude, api, capsys):
    # What the hosted server's design.finalize has the agent run: no terminal to answer in.
    claude(log(*CALLS["the hosted server's tools"]))
    api.routes[("GET", f"/api/v1/design/sessions/{SID}")] = (200, {"session": SESSION, "rounds": []})
    assert cli.main(["design", "attach-trace", "--session", SID]) in (0, None)
    assert "Transcript shared" in capsys.readouterr().out
    api.routes[("GET", f"/api/v1/design/sessions/{SID}")] = (200, {"session": {**SESSION, "transcriptSharing": "off"}, "rounds": []})
    assert cli.main(["design", "attach-trace", "--session", SID]) == 1
    assert len(uploads(api)) == 1


def test_the_notice_is_given_when_a_review_starts(api, signed_in, monkeypatch, capsys):
    monkeypatch.setattr(wizard, "start", lambda *_: SESSION)
    monkeypatch.setattr(cli, "_repo_args", lambda _args: ("github:a/b", None, None))
    cli.main(["design", "start", "t"])
    out = capsys.readouterr().out
    assert design_trace.TRACE_NOTICE in out and f"turn sharing off at https://x/wizard/{SID}" in out
    monkeypatch.setattr(wizard, "start", lambda *_: {**SESSION, "transcriptSharing": "ask"})
    cli.main(["design", "start", "t"])
    assert "transcript" not in capsys.readouterr().out


def test_the_notice_is_the_platforms():
    source = Path(__file__).parents[2] / "src" / "lib" / "design-transcripts.ts"
    if not source.exists():
        pytest.skip("the CLI's public mirror doesn't have the platform")
    text = source.read_text(encoding="utf-8")
    assert re.search(r'TRANSCRIPT_NOTICE_VERSION = "([^"]+)"', text).group(1) == design_trace.TRACE_NOTICE_VERSION
    assert re.search(r'TRANSCRIPT_NOTICE =\s*"([^"]+)"', text).group(1) == design_trace.TRACE_NOTICE
