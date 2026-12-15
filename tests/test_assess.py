"""Incident assessments from the CLI (`stationhouse assess`): what each command prints from the platform's
own answers (tests/fixtures/v1/incident-*.json, written by src/app/api/v1/incidents/incidents-routes.test.ts),
what `submit` sends, and the transcript: sent only once the human has agreed in a terminal, never when
an agent's shell asks, and never failing the assessment itself.
"""
import base64
import gzip
import json
import re
from pathlib import Path

import pytest

from stationhouse_cli import assess, cli
from stationhouse_cli.store import load_settings, save_settings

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


@pytest.fixture
def incidents(signed_in, api, monkeypatch):
    for name in ("CLAUDECODE", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    api.routes[("GET", BASE)] = (200, fixture("incident-list"))
    api.routes[("POST", f"{BASE}/next")] = (200, fixture("incident-next"))
    api.routes[("GET", f"{BASE}/2")] = (200, fixture("incident-show"))
    api.routes[("GET", f"{BASE}/{TASK}")] = (200, fixture("incident-next"))
    api.routes[("POST", f"{BASE}/{TASK}/assessment")] = (201, SUBMIT)
    api.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (201, fixture("incident-trace"))
    return api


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


# ---------------------------------------------------------------- submitting

def test_submit_sends_the_answers_and_the_agent_and_prints_the_commitment(incidents, capsys, answers_file, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--model", "claude-opus-5-5")
    assert code == 0
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"] == {"answers": MINE["answers"], "agent": "claude-code", "model": "claude-opus-5-5"}
    assert "Submitted. It's final." in out
    assert f"Its commitment: {MINE['provenance']['commitment']}" in out
    # An agent's shell, and the human never agreed: no transcript, and one line saying how to agree.
    assert err.strip() == cli.NO_CONSENT
    assert not calls(incidents, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_submit_reads_stdin_and_a_wrapped_answers_object(incidents, capsys, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, _, _ = run(capsys, "assess", "submit", TASK, "--file", "-", "--agent", "other", "--agent-name", "Cursor", "--no-trace")
    assert code == 0
    [sent] = calls(incidents, "POST", f"{BASE}/{TASK}/assessment")
    assert sent["body"] == {"answers": MINE["answers"], "agent": "other", "agentName": "Cursor"}


def test_an_agent_cannot_agree_for_its_human(incidents, capsys):
    code, _, err = run(capsys, "assess", "consent")
    assert code == 1 and "needs your yes in a terminal" in err
    assert assess.consent() is None


def test_the_human_agrees_once_in_a_terminal(incidents, capsys, monkeypatch):
    monkeypatch.setattr(assess, "typing_person", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    code, out, _ = run(capsys, "assess", "consent")
    assert code == 0 and "Only Station House admins can read it." in out
    assert load_settings()[assess.CONSENT_KEY] == assess.CONSENT_VERSION
    code, _, _ = run(capsys, "assess", "consent", "--withdraw")
    assert code == 0 and assess.consent() is None


def _claude_log(tmp_path, monkeypatch, lines):
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    logs = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
    logs.mkdir(parents=True)
    (logs / "session.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def test_with_consent_the_assessments_stretch_of_the_transcript_goes_redacted(incidents, capsys, answers_file, tmp_path, monkeypatch):
    save_settings({assess.CONSENT_KEY: assess.CONSENT_VERSION})
    _claude_log(tmp_path, monkeypatch, [
        {"type": "user", "message": {"role": "user", "content": "unrelated work before"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "running stationhouse assess next"}]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": f"#1 {TASK} card text"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "my key is sk-abcdefghijklmnopqrstuvwx, contact ada@example.com"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"stationhouse assess submit {TASK} --file answers.json"}]}},
        {"type": "user", "message": {"role": "user", "content": "unrelated work after"}},
    ])
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    assert code == 0, err
    [trace] = calls(incidents, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    body = trace["body"]
    assert body["agent"] == "claude-code" and body["consentVersion"] == f"{assess.CONSENT_VERSION}:cli-tty"
    text = gzip.decompress(base64.b64decode(body["gzipBase64"])).decode()
    assert "unrelated work" not in text
    assert "assess next" in text and "card text" not in text  # tool output is dropped
    assert "sk-abcdefghij" not in text and "ada@example.com" not in text
    assert body["redaction"]["secrets"] == 2 and body["redaction"]["lines"] == 4
    assert json.loads(out)["trace"]["sent"] is True


def test_no_trace_sends_none_even_with_consent(incidents, capsys, answers_file):
    save_settings({assess.CONSENT_KEY: assess.CONSENT_VERSION})
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--no-trace", "--json")
    assert code == 0 and err == ""
    assert json.loads(out)["trace"] == {"sent": False, "reason": "--no-trace"}
    assert not calls(incidents, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_where_transcripts_cant_be_stored_the_assessment_still_stands(incidents, capsys, answers_file, tmp_path, monkeypatch):
    save_settings({assess.CONSENT_KEY: assess.CONSENT_VERSION})
    incidents.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (503, fixture("incident-trace-off"))
    _claude_log(tmp_path, monkeypatch, [{"type": "user", "message": {"role": "user", "content": f"assess show {TASK}"}}])
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0
    assert "Submitted. It's final." in out
    assert "The transcript wasn't stored: Transcripts can't be stored here, so this one wasn't. The assessment itself stands." in err


def test_a_late_assessment_is_posted_as_a_comment_and_sends_no_transcript(incidents, capsys, answers_file):
    save_settings({assess.CONSENT_KEY: assess.CONSENT_VERSION})
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (200, fixture("incident-submit-late"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and err == ""
    assert out.startswith("All 3 assessments were in already, so yours was posted on the incident as your comment. It isn't counted.")
    assert [c["path"] for c in incidents.calls] == [f"{BASE}/{TASK}/assessment"]


def test_a_refusal_is_the_platforms_message(incidents, capsys, answers_file):
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, {"error": "You've already assessed this incident."})
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 1 and err.strip() == "error: You've already assessed this incident."


def test_signed_out_it_asks_to_sign_in(api, capsys):
    code, _, err = run(capsys, "assess", "list")
    assert code == 1 and "Sign in to see the incidents: stationhouse login" in err
    assert api.calls == []
