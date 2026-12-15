"""Incident assessments from the CLI (`stationhouse assess`): what each command prints from the platform's
own answers (tests/fixtures/v1/incident-*.json, written by src/app/api/v1/incidents/incidents-routes.test.ts),
what `submit` sends, which agent it runs under, and the transcript: sent only with the consent the human
gave on the site, never asked for here, and never failing the assessment itself.
"""
import base64
import gzip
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
    assert code == 0 and "you agreed (incident-trace-consent-v1," in out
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


def _claude_log(home: Path, cwd: Path, lines, name="session"):
    logs = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{name}.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return logs / f"{name}.jsonl"


@pytest.fixture
def work(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


SESSION = [
    {"type": "user", "message": {"role": "user", "content": "unrelated work before"}},
    {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "running stationhouse assess next"}]}},
    {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": f"#1 {TASK} card text"}]}},
    {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5",
                                      "content": [{"type": "text", "text": "my key is sk-abcdefghijklmnopqrstuvwx, contact ada@example.com"}]}},
    {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"stationhouse assess submit {TASK} --file answers.json"}]}},
    {"type": "user", "message": {"role": "user", "content": "unrelated work after"}},
]


def test_with_consent_the_assessments_stretch_of_the_transcript_goes_redacted(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    _claude_log(Path.home(), work, SESSION)
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    assert code == 0, err
    # In --json, the id and commitment go to stderr first, so stdout stays one JSON document.
    assert err.startswith(f"Assessment {MINE['id']} submitted. Its commitment: ")
    [trace] = calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    body = trace["body"]
    assert body["agent"] == "claude-code" and body["consentVersion"] == "incident-trace-consent-v1"
    text = gzip.decompress(base64.b64decode(body["gzipBase64"])).decode()
    assert "unrelated work" not in text
    assert "assess next" in text and "card text" not in text  # tool output is dropped
    assert "sk-abcdefghij" not in text and "ada@example.com" not in text
    assert '"model": "claude-opus-5-5"' in text  # the server reads the model from it
    assert body["redaction"]["secrets"] == 2 and body["redaction"]["lines"] == 4
    assert json.loads(out)["trace"]["sent"] is True


def test_the_named_claude_code_session_is_the_one_sent(agreed, capsys, answers_file, work, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-session")
    # A newer log here mentions the incident too, but the harness named its session, in another project.
    named = _claude_log(Path.home(), tmp_path / "elsewhere", [{"type": "user", "message": {"role": "user", "content": f"assess show {TASK} named"}}],
                        name="the-session")
    _claude_log(Path.home(), work, SESSION, name="newer")
    import os
    os.utime(named, (1, 1))
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0, err
    [trace] = calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    assert "named" in gzip.decompress(base64.b64decode(trace["body"]["gzipBase64"])).decode()


def test_no_trace_sends_none_even_with_consent(agreed, capsys, answers_file):
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--no-trace", "--json")
    assert code == 0 and err.startswith(f"Assessment {MINE['id']} submitted.")
    assert json.loads(out)["trace"] == {"sent": False, "reason": "--no-trace"}
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    assert not calls(agreed, "GET", f"{BASE}/trace-consent")


def test_when_the_server_refuses_for_want_of_consent_it_says_where_to_give_it(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    _claude_log(Path.home(), work, SESSION)
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (403, fixture("incident-trace-consent"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "It's final." in out
    assert err.strip().startswith("Assessment submitted, transcript not attached: You haven't agreed")
    assert err.strip().endswith(f"Your human can agree, in their browser: {CONSENT_URL}")


def test_where_transcripts_cant_be_stored_the_assessment_still_stands(agreed, capsys, answers_file, work, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (503, fixture("incident-trace-off"))
    _claude_log(Path.home(), work, [{"type": "user", "message": {"role": "user", "content": f"assess show {TASK}"}}])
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


def test_a_mention_is_the_whole_number_or_the_task_id():
    by_number = assess.mention_pattern("1", TASK)
    assert by_number.search("stationhouse assess show 1 --json")
    assert by_number.search("stationhouse assess submit #1 --file a.json")
    assert by_number.search(f"the card of {TASK}")
    assert not by_number.search("stationhouse assess show 12")
    assert not by_number.search("stationhouse assess submit 10 --file a.json")
    assert not by_number.search("I ran assess submit and got 1 error")
    by_id = assess.mention_pattern(TASK, None)
    assert by_id.search(f"assess submit {TASK}") and not by_id.search("assess submit 1")
    assert not assess.mention_pattern("nonsense", None).search("nonsense")


def test_the_stretch_starts_at_the_command_that_opened_this_incident(work):
    pattern = assess.mention_pattern("1", None)
    lines = ["assess show 12", "work on twelve", "assess next", "assess show 1", "drafting", "assess submit 1", "after"]
    assert assess.stretch(lines, pattern) == ["assess show 1", "drafting", "assess submit 1"]


def test_pi_sessions_are_found_under_their_directory_slug(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "w" / "my.repo"
    cwd.mkdir(parents=True)
    slug = "--" + str(cwd.resolve()).lstrip("/").replace("/", "-") + "--"
    sessions = home / ".pi" / "agent" / "sessions" / slug
    sessions.mkdir(parents=True)
    (sessions / "2026-12-15T09-00-00-000Z_s1.jsonl").write_text(json.dumps({"type": "message", "text": "assess show 3"}) + "\n")
    (sessions / "notes.txt").write_text("assess show 3")
    assert assess.find_log(assess.mention_pattern("3", None), "pi", None, cwd, home) == (sessions / "2026-12-15T09-00-00-000Z_s1.jsonl", "pi")


def _antigravity(home, conversation, workspace, text, mtime):
    logs = home / ".gemini" / "antigravity-cli" / "brain" / conversation / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    path = logs / "transcript_full.jsonl"
    path.write_text(json.dumps({"type": "USER_INPUT", "content": text}) + "\n")
    import os
    os.utime(path, (mtime, mtime))
    db = home / ".gemini" / "antigravity-cli" / "conversations"
    db.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db / f"{conversation}.db")
    uri = f"file://{workspace}".encode()
    # A protobuf string: its field tag, its length, then its bytes, with another field right after it.
    con.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (b"\x0a" + bytes([len(uri)]) + uri + b"z\x02xy",))
    con.commit()
    con.close()
    return path


def test_antigravity_prefers_a_conversation_in_this_directory_then_the_newest(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "repo"
    cwd.mkdir()
    here = _antigravity(home, "c-here", str(cwd.resolve()), "assess show 4", mtime=100)
    _antigravity(home, "c-elsewhere", str(cwd.resolve()) + "-other", "assess show 4", mtime=200)
    assert assess.antigravity_workspaces(home, "c-here") == {str(cwd.resolve())}
    assert assess.find_log(assess.mention_pattern("4", None), "antigravity", None, cwd, home) == (here, "antigravity")
    # Nothing written beside the conversation's record by reading it.
    assert sorted(p.name for p in (home / ".gemini" / "antigravity-cli" / "conversations").iterdir()) == ["c-elsewhere.db", "c-here.db"]


def test_unknown_agent_looks_in_every_harness(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "repo"
    cwd.mkdir()
    codex = home / ".codex" / "sessions" / "2026" / "12"
    codex.mkdir(parents=True)
    (codex / "rollout-1.jsonl").write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-5-codex"}, "text": "assess submit 5"}) + "\n")
    assert assess.find_log(assess.mention_pattern("5", None), "none", None, cwd, home) == (codex / "rollout-1.jsonl", "codex")
