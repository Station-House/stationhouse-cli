"""The agent's transcript of a design review: which stretch of which log, what of it goes, and when none does."""
import base64
import gzip
import json
import re
from pathlib import Path

import pytest

from stationhouse_cli import cli, design_trace

SID = "ds_" + "C" * 22
AGENT_SESSION = "0b5a2c1e-1111-4222-8333-444455556666"
TRACES = f"/api/v1/design/sessions/{SID}/traces"
SESSION = {"id": SID, "transcriptSharing": "on", "finalizedAt": 5, "answerUrl": f"https://x/wizard/{SID}"}


OTHER = "ds_" + "D" * 22
PLUGIN = ("mcp__plugin_stationhouse_stationhouse__design_start", "mcp__plugin_stationhouse_stationhouse__design_finalize")
HOSTED = ("mcp__stationhouse__design_start", "mcp__stationhouse__design_finalize")


def person(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def agent(text):
    return {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": text}]}}


_ids = iter(range(10_000))


def ran(name, given, result=None):
    """A tool call, and its result unless it's still running."""
    ident = f"toolu_{next(_ids)}"
    call = {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "tool_use", "id": ident, "name": name, "input": given}]}}
    if result is None:
        return [call]
    return [call, {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": [{"type": "text", "text": result}]}]}}]


def review(sid, words, tools=PLUGIN, finalized=True):
    """A whole review as an agent session has it: started, talked through and finalized."""
    return [*ran(tools[0], {"title": "t"}, json.dumps({"session": {"id": sid}})), agent(f"Started {words}."), person(f"{words} is five points"),
            *ran("Read", {"file_path": "/private/notes"}, "PRIVATE NOTES"), agent(f"Finalizing {words}."),
            *(ran(tools[1], {"sessionId": sid}, json.dumps({"marker": f"Design-Session: {sid}"})) if finalized else ran(tools[1], {"draft_path": "D.md"}))]


BEFORE = [person("BEFORE: fix my dotfiles"), agent("BEFORE: done.")]
AFTER = [person("AFTER: now book my flight"), agent(f"AFTER: pushed, with Design-Session: {SID} in the PR.")]
FLOOR = ["Started floor.", "floor is five points", "Finalizing floor."]


def sent(api):
    [body] = uploads(api)
    text = gzip.decompress(base64.b64decode(body["gzipBase64"])).decode()
    return [block["text"] for line in text.splitlines() for block in json.loads(line)["message"]["content"]]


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


@pytest.mark.parametrize("tools", [PLUGIN, HOSTED])
def test_only_the_reviews_conversation_goes(claude, api, tools):
    claude([*BEFORE, *review(SID, "floor", tools), *AFTER])
    assert design_trace.share(SESSION)["sent"]
    # From the call that started it to its finalize: nothing before or after, no tool call or output.
    assert sent(api) == FLOOR
    [body] = uploads(api)
    assert (body["agent"], body["consentVersion"]) == ("claude-code", design_trace.TRACE_NOTICE_VERSION)
    assert "claude-opus-5-5" in gzip.decompress(base64.b64decode(body["gzipBase64"])).decode()


def test_the_clis_own_commands_count_as_the_tools_do(claude, api):
    claude([*BEFORE, *ran("Bash", {"command": "cd x && stationhouse design start 't'"}, f"Started design review {SID}"), agent("Started floor."),
            *ran("Bash", {"command": "sth design finalize D.md"}, f"Finalized.\nDesign-Session: {SID}"), *AFTER])
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == ["Started floor."]


def test_inside_the_finalize_it_goes_up_to_now(claude, api):
    claude([*BEFORE, *review(SID, "floor", finalized=False)])
    assert design_trace.share(SESSION, finalizing=True)["sent"]
    assert sent(api) == FLOOR


def test_an_intents_status_can_say_its_finalized(claude, api):
    # The hosted finalize waits for a passkey: a harness that can't open the page follows it with intent.status.
    start, _ = HOSTED
    claude([*ran(start, {"title": "t"}, SID), agent("Started floor."), *ran(HOSTED[1], {"sessionId": SID}, "Waiting for your member's approval."),
            person("signed"), *ran("mcp__stationhouse__intent_status", {"intentId": "int_1"}, f'{{"marker": "Design-Session: {SID}"}}'), *AFTER])
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == ["Started floor.", "signed"]


def test_an_earlier_review_in_the_same_session_isnt_swept_in(claude, api):
    claude([*BEFORE, *review(OTHER, "OTHER"), person("OTHER: my salary"), person(f"pick up review {SID}"), agent("Picking it up."),
            *ran(PLUGIN[1], {"sessionId": SID}, f"Design-Session: {SID}")])
    assert design_trace.share(SESSION)["sent"]
    # Started in another session: from its first mention here.
    assert sent(api) == [f"pick up review {SID}", "Picking it up."]


def test_a_later_review_isnt_either(claude, api):
    claude([*review(SID, "floor"), *AFTER, *review(OTHER, "OTHER"), *AFTER])
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == FLOOR


@pytest.mark.parametrize("finalizing", [True, False])
def test_nothing_goes_when_another_review_came_up_in_between(claude, api, finalizing):
    end = [] if finalizing else ran(PLUGIN[1], {"sessionId": SID}, f"Design-Session: {SID}")
    claude([*review(SID, "floor")[:3], *review(OTHER, "OTHER"), person("back to the first"), *end])
    assert "another design review" in design_trace.share(SESSION, finalizing=finalizing)["reason"]
    assert api.calls == []


def test_finalizing_again_sends_nothing_said_since_the_first_time(claude, api):
    again = [*AFTER, person("one small edit"), *ran(PLUGIN[1], {"draft_path": "D.md"})]
    claude([*review(SID, "floor"), *again])
    assert "first time it was finalized" in design_trace.share(SESSION, finalizing=True)["reason"]
    assert api.calls == []
    # Shared afterwards, it still ends where the review first did.
    claude([*review(SID, "floor"), *AFTER, *ran(PLUGIN[1], {"draft_path": "D.md"}, f"Design-Session: {SID}")])
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == FLOOR


def test_another_reviews_id_counts_right_after_a_line_break(claude, api):
    claude([*review(SID, "floor", finalized=False)[:3], *ran("Bash", {"command": "ls"}, f"Sessions:\n{OTHER}\tother")])
    assert "another design review" in design_trace.share(SESSION, finalizing=True)["reason"]


def test_only_calls_count_not_what_mentions_them(claude, api):
    claude([*ran("Bash", {"command": "stationhouse design start --help"}, "usage: ..."), person("BEFORE: private"), *review(SID, "floor"), person("AFTER: my passport number"),
            *ran("Write", {"file_path": "n.md", "content": f"run stationhouse design finalize D.md\nDesign-Session: {SID}"}, f"Design-Session: {SID}"),
            *ran("Bash", {"command": f"grep 'stationhouse design finalize' n.md; echo {SID}"}, f"Design-Session: {SID}")])
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == FLOOR


@pytest.mark.parametrize("command, step", [
    ("stationhouse design finalize D.md", "finalize"), ("sth --json design finalize D.md 2>&1", "finalize"),
    ("cd x && stationhouse design start 'a && b'", "start"), (["bash", "-lc", "/usr/local/bin/stationhouse design finalize D.md"], "finalize"),
    (["stationhouse", "design", "start", "t"], "start"),
    ("stationhouse design finalize D.md 2>&1 | tail -20", "finalize"), ("stationhouse design finalize D.md || true", "finalize"),
    ("stationhouse design finalize --help && git log -1", None), ("echo 'stationhouse design finalize D.md' && git log -1", None),
    ("cat <<EOF\nstationhouse design finalize D.md\nEOF", None), ("git commit -m 'note; stationhouse design finalize'", None),
    ("stationhouse design status", None), ("echo x | stationhouse design finalize", None), ("stationhouse design finalize 'unclosed", None),
    (["printf", "%s", ";", "stationhouse", "design", "finalize"], None), (["bash", 3], None), (None, None)])
def test_a_command_counts_only_when_its_run(command, step):
    assert design_trace._command_step(command) == step


def test_nothing_goes_when_the_log_doesnt_show_the_finalize(claude, api):
    claude([*review(SID, "floor", finalized=False), *AFTER])
    assert "doesn't show this review being finalized" in design_trace.share(SESSION)["reason"]
    assert api.calls == []


def test_what_looks_like_a_key_or_an_email_is_removed(claude, api):
    entries = review(SID, "floor")
    entries.insert(3, person("use sk-ant-api03-abcdefghijklmnopqrstuv at postgres://a:hunter22@10.0.0.5/db or mail ada@example.com"))
    claude(entries)
    assert design_trace.share(SESSION)["redaction"]["secrets"] == 3
    text = " ".join(sent(api))
    assert "sk-ant" not in text and "hunter22" not in text and "ada@" not in text and "[REDACTED]" in text


@pytest.mark.parametrize("text", [
    "Another Claude session sent a message:\n<agent-message from=\"x\">THEIRS</agent-message>", "<teammate-message id=\"x\">THEIRS</teammate-message>",
    "<channel source=\"x\">THEIRS</channel>", "[Image: source: /home/ada/THEIRS.png]", "[Request interrupted by user]", "Caveat: The messages below were THEIRS"])
def test_a_turn_the_harness_wrote_isnt_the_persons(claude, api, text):
    entries = review(SID, "floor")
    entries.insert(3, person(text))
    claude(entries)
    assert design_trace.share(SESSION)["sent"]
    assert sent(api) == FLOOR


@pytest.mark.parametrize("over", [{"transcriptSharing": "off"}, {"transcriptSharing": "ask"}, {"transcriptSharing": None}, {"finalizedAt": None}])
def test_nothing_is_sent_unless_sharing_is_on_and_the_review_is_finalized(claude, api, over):
    claude(review(SID, "floor"))
    assert not design_trace.share({**SESSION, **over})["sent"]
    assert api.calls == []


def test_no_other_log_is_searched_for(claude, api):
    claude(review(SID, "floor"), name="another-session")
    assert "wasn't found" in design_trace.share(SESSION)["reason"]
    claude([person("something else")])
    assert "doesn't mention this review" in design_trace.share(SESSION)["reason"]
    assert api.calls == []


def test_another_agents_log_is_sent_only_when_its_named(claude, api, monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.setenv("CODEX_SANDBOX", "seatbelt")
    assert "--file" in design_trace.share(SESSION)["reason"]
    path = tmp_path / "rollout.jsonl"

    def write(*said):
        path.write_text("".join(json.dumps(e) + "\n" for e in [
            {"type": "turn_context", "payload": {"model": "gpt-6.3"}},
            *({"type": "response_item", "payload": p} for p in [
                {"type": "function_call", "call_id": "c1", "name": "stationhouse__design_start", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": SID},
                *({"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]} for t in said),
                {"type": "local_shell_call", "call_id": "c2", "action": {"command": ["bash", "-lc", "stationhouse design finalize D.md"]}},
                {"type": "local_shell_call_output", "call_id": "c2", "output": f"Design-Session: {SID}"},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "AFTER"}]}])]))

    write()
    assert "nothing of this review" in design_trace.share(SESSION, "codex", str(path))["reason"], "the model's line alone isn't a transcript"
    write("five points")
    assert design_trace.share(SESSION, "codex", str(path))["sent"]
    text = gzip.decompress(base64.b64decode(uploads(api)[0]["gzipBase64"])).decode()
    assert "five points" in text and "gpt-6.3" in text and "AFTER" not in text


def test_a_log_that_makes_no_sense_never_fails_the_finalize(claude, api):
    broken = ran(PLUGIN[0], {}, SID)
    broken[0]["message"]["content"][0]["id"] = broken[1]["message"]["content"][0]["tool_use_id"] = {"not": "an id"}
    claude(broken)
    assert "couldn't be read" in design_trace.share(SESSION, finalizing=True)["reason"]


def test_a_refused_upload_is_a_reason_not_a_failure(claude, api):
    claude(review(SID, "floor"))
    api.routes[("POST", TRACES)] = (409, {"error": "This review's transcript isn't shared."})
    assert design_trace.share(SESSION) == {"sent": False, "reason": "This review's transcript isn't shared."}


@pytest.mark.parametrize("flags, sent", [([], 1), (["--no-trace"], 0)])
def test_design_finalize_shares_it_unless_told_not_to(claude, api, tmp_path, capsys, monkeypatch, flags, sent):
    monkeypatch.chdir(tmp_path)
    claude(review(SID, "floor", finalized=False))
    (tmp_path / "D.md").write_text("# Claim\nx\n")
    api.routes[("POST", f"/api/v1/design/sessions/{SID}/finalize")] = (200, {"marker": f"Design-Session: {SID}", "session": SESSION, "verdict": None})
    assert cli.main(["design", "finalize", "D.md", "--session", SID, *flags]) in (0, None)
    assert len(uploads(api)) == sent
    assert ("Transcript shared" if sent else "Transcript not shared: --no-trace") in capsys.readouterr().out


def test_attach_trace_shares_it_without_asking(claude, api, capsys):
    # What the hosted server's design.finalize has the agent run: no terminal to answer in.
    claude(review(SID, "floor", HOSTED))
    api.routes[("GET", f"/api/v1/design/sessions/{SID}")] = (200, {"session": SESSION, "rounds": []})
    assert cli.main(["design", "attach-trace", "--session", SID]) in (0, None)
    assert "Transcript shared" in capsys.readouterr().out
    api.routes[("GET", f"/api/v1/design/sessions/{SID}")] = (200, {"session": {**SESSION, "transcriptSharing": "off"}, "rounds": []})
    assert cli.main(["design", "attach-trace", "--session", SID]) == 1
    assert len(uploads(api)) == 1


def test_the_notice_is_given_when_a_review_starts_and_the_platform_told_so(api, signed_in, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_repo_args", lambda _args: ("github:a/b", None, None))
    api.routes[("POST", "/api/v1/design/sessions")] = (201, {"session": SESSION})
    cli.main(["design", "start", "t"])
    out = capsys.readouterr().out
    assert api.calls[-1]["body"]["transcriptNotice"] == design_trace.TRACE_NOTICE_VERSION
    assert design_trace.TRACE_NOTICE in out and f"turn sharing off at https://x/wizard/{SID}" in out
    cli.main(["--json", "design", "start", "t"])
    assert json.loads(capsys.readouterr().out)["transcriptNotice"] == design_trace.notice(SESSION)
    api.routes[("POST", "/api/v1/design/sessions")] = (201, {"session": {**SESSION, "transcriptSharing": "ask"}})
    cli.main(["design", "start", "t"])
    assert "transcript" not in capsys.readouterr().out


def test_the_notice_is_the_platforms():
    source = Path(__file__).parents[2] / "src" / "lib" / "design-transcripts.ts"
    if not source.exists():
        pytest.skip("the CLI's public mirror doesn't have the platform")
    text = source.read_text(encoding="utf-8")
    assert re.search(r'TRANSCRIPT_NOTICE_VERSION = "([^"]+)"', text).group(1) == design_trace.TRACE_NOTICE_VERSION
    assert re.search(r'TRANSCRIPT_NOTICE =\s*"([^"]+)"', text).group(1) == design_trace.TRACE_NOTICE
