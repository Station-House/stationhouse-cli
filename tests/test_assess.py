"""Incident assessments from the CLI (`stationhouse assess`): what each command prints from the platform's
own answers (tests/fixtures/v1/incident-*.json, written by src/app/api/v1/incidents/incidents-routes.test.ts),
what `submit` sends, which agent it runs under, and the transcript: sent only with the consent the human
gave on the site, never asked for here, and never failing the assessment itself.
"""
import base64
import gzip
import hashlib
import io
import json
import os
import re
from pathlib import Path

import pytest

from stationhouse_cli import assess, cli, traces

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
    assert "#1  Agent breaks out (one)  (0/3)" in out
    assert "#2  Agent breaks out (two)  (0/3)" in out


def test_list_json_is_the_platforms_answer(incidents, capsys):
    code, out, _ = run(capsys, "assess", "list", "--json")
    assert code == 0 and json.loads(out) == fixture("incident-list")


def test_next_prints_the_card_with_its_sources_and_the_hold(incidents, capsys):
    code, out, _ = run(capsys, "assess", "next")
    assert code == 0
    assert "\n#1  Agent breaks out (one)\nhttp://localhost/incident-assessments/tasks/1\n" in out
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
    assert code == 0 and "\n#2  Agent breaks out (two)\n" in out
    assert incidents.calls[-1]["path"] == f"{BASE}/2"


def test_next_and_show_first_invite_the_member_to_write_it_on_the_site(incidents, capsys):
    for argv, url in ((("assess", "next"), "http://localhost/incident-assessments/tasks/1"),
                      (("assess", "show", "2"), "http://localhost/incident-assessments/tasks/2")):
        out = run(capsys, *argv)[1]
        assert out.startswith(f"{assess.WEB_INVITATION}\n  {url}\n{assess.OR_HERE}\n\n#")
        # The card under it is still the one a transcript's `next` is read as opening.
        assert assess.card_of(out, False) == (url.rsplit("/", 1)[1], url.rsplit("/", 1)[1])


def test_next_and_show_json_carry_the_invitation_beside_the_card(incidents, capsys):
    data = json.loads(run(capsys, "assess", "next", "--json")[1])
    assert data["incident"] == fixture("incident-next")["incident"] and data["holdMinutes"] == 120
    assert data["invitation"] == {"url": "http://localhost/incident-assessments/tasks/1", "text": assess.WEB_INVITATION, "orHere": assess.OR_HERE}
    out = run(capsys, "assess", "show", "2", "--json")[1]
    assert json.loads(out)["invitation"]["url"] == "http://localhost/incident-assessments/tasks/2"
    assert assess.card_of(out, True) == (fixture("incident-show")["incident"]["taskId"], "2")


def test_no_invitation_once_theirs_is_in_or_they_cant_assess_it(incidents, capsys):
    card = fixture("incident-next")["incident"]
    done = {**card, "assessment": SUBMIT["assessment"]}
    blocked = {**card, "assessment": {**card["assessment"], "blocked": "join"}}
    assert assess.invitation(done) is None and assess.invitation(blocked) is None
    assert assess.invitation({**card, "url": None}) is None
    incidents.routes[("GET", f"{BASE}/2")] = (200, {"incident": done})
    out = run(capsys, "assess", "show", "2")[1]
    assert out.startswith("#1  ") and assess.WEB_INVITATION not in out
    assert "invitation" not in json.loads(run(capsys, "assess", "show", "2", "--json")[1])


def test_template_is_json_to_fill_in_with_each_hint(incidents, capsys):
    code, out, _ = run(capsys, "assess", "template")
    skeleton = json.loads(out)
    assert code == 0
    assert list(skeleton) == ["risk", "summary", "strawman", "steelman", "reproduction", "novelty", "antiNovelty", "openQuestions"]
    assert skeleton["risk"] == "<one of: low, medium, high>"
    assert skeleton["summary"] == "<Summary: What happened? At least 100 characters.>"


def test_template_json_carries_each_fields_tips_from_the_platform(incidents, capsys):
    form = json.loads(run(capsys, "assess", "template", "--json")[1])["form"]
    assert form == fixture("incident-list")["form"]
    assert all(isinstance(f["tips"], list) for f in form["fields"])
    # The risk's tips and the site's opening guide come too, for the skill to show as they are.
    assert form["riskTips"] and all(isinstance(t, str) for t in form["riskTips"])
    assert form["guide"]["video"]["url"].startswith("https://") and form["guide"]["video"]["title"]
    assert form["guide"]["tips"] and all(set(t) == {"lead", "text"} for t in form["guide"]["tips"])


def test_submit_refuses_the_template_unfilled_before_sending_anything(incidents, capsys, tmp_path):
    code, out, _ = run(capsys, "assess", "template")
    path = tmp_path / "t.json"
    path.write_text(out)
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", str(path))
    assert code == 1 and "Still the template's text" in err and "Nothing was sent." in err
    assert not calls(incidents, "POST", f"{BASE}/{TASK}/assessment")


# ---------------------------------------------------------------- consent

def test_consent_sends_nobody_to_a_page_with_no_switch(incidents, capsys):
    code, out, err = run(capsys, "assess", "consent")
    assert code == 0 and err == ""
    assert "you haven't agreed to share them" in out
    assert "The site has no switch for this at the moment, so there's nothing to agree to and nothing for you to do." in out
    # The API still names the page that had the switch: nobody is sent there.
    assert CONSENT_URL not in out and "browser" not in out
    # It reads, and changes nothing: there's nothing an agent's shell could answer.
    assert [c["method"] for c in incidents.calls] == ["GET"]


def test_consent_shows_the_humans_agreement(agreed, capsys):
    code, out, _ = run(capsys, "assess", "consent")
    assert code == 0 and f"you agreed ({fixture('incident-consent')['consent']['version']}," in out
    # No switch to withdraw with either: the way to send none is said instead of the page.
    assert "you can't withdraw there. `assess submit --no-trace` sends none." in out and CONSENT_URL not in out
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
    # The human never agreed: no transcript, never a question, and one line that sends them nowhere (the site has no switch).
    assert err.strip() == ("Assessment submitted, transcript not attached: your human hasn't agreed to share agent transcripts. "
                           "The site has no switch for this at the moment, so there's nothing for them to do.")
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


def test_when_the_server_refuses_for_want_of_consent_it_names_no_page(agreed, capsys, answers_file, work, monkeypatch):
    claude_here(monkeypatch, work)
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (403, fixture("incident-trace-consent"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "It's final." in out
    # Not the server's "You can agree on the site", and not its consentUrl: the site has no switch.
    assert err.strip() == ("Assessment submitted, transcript not attached: your human hasn't agreed to share agent transcripts. "
                           "The site has no switch for this at the moment, so there's nothing for them to do.")
    code, out, _ = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    trace = json.loads(out)["trace"]
    assert trace["sent"] is False and trace["code"] == "traceConsentRequired" and "consentUrl" not in trace


def test_where_transcripts_cant_be_stored_the_assessment_still_stands(agreed, capsys, answers_file, work, monkeypatch):
    agreed.routes[("POST", f"{BASE}/assessments/{MINE['id']}/trace")] = (503, fixture("incident-trace-off"))
    claude_here(monkeypatch, work)
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0
    assert out.startswith(f"Assessment {MINE['id']} submitted.")
    assert err.strip() == ("Assessment submitted, transcript not attached: "
                           "Transcripts can't be stored here, so this one wasn't. The assessment itself stands.")


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), EOFError(), RuntimeError("disk on fire")])
def test_anything_going_wrong_with_the_transcript_leaves_the_assessment_reported(agreed, capsys, answers_file, work, monkeypatch, failure):
    def broken(*a, **k):
        raise failure
    claude_here(monkeypatch, work)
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


def test_list_and_show_say_an_incident_is_held_for_the_log(incidents, capsys):
    held = fixture("incident-list-held")
    incidents.routes[("GET", BASE)] = (200, held)
    code, out, _ = run(capsys, "assess", "list")
    assert code == 0
    assert f"#{held['incidents'][0]['number']}  {held['incidents'][0]['title']}  (3/3, revealing once the log confirms)" in out
    card = fixture("incident-show-held")["incident"]
    incidents.routes[("GET", f"{BASE}/{card['taskId']}")] = (200, {"incident": card})
    code, out, _ = run(capsys, "assess", "show", card["taskId"])
    assert code == 0
    assert "3 of 3 in, revealing once the log confirms (usually within about an hour). Nobody reads any until then." in out
    mine = card["assessment"]["mine"]
    assert f"In the public log at leaf {mine['rplLeafIndex']}: https://rpl.stationhouse.ai/receipt/{mine['rplLeafIndex']}" in out


def test_a_revealed_view_says_when(capsys):
    view = fixture("incident-submit-late")["assessment"]
    assess.render_view(view)
    assert capsys.readouterr().out.startswith(f"All 3 assessments are in (revealed {view['revealedAt']}); the discussion is open on the site.")


def test_a_submission_while_the_reveal_is_held_keeps_the_answers_and_says_to_send_them_again(incidents, capsys, answers_file):
    body = fixture("incident-submit-reveal-pending")
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, body)
    before = Path(answers_file).read_text()
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 1 and out == ""
    assert err.startswith(body["error"])
    assert f"are still in {answers_file}. Once the incident is revealed, `stationhouse assess submit {TASK} --file {answers_file}` posts them as a public comment (not a counted assessment)" in err
    assert Path(answers_file).read_text() == before
    assert [c["path"] for c in incidents.calls] == [f"{BASE}/{TASK}/assessment"], "no transcript, nothing else"
    code, out, _ = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    assert code == 1 and json.loads(out) == {"status": "reveal-pending", "counted": False, "message": body["error"], "answersFile": answers_file}


def test_piped_answers_refused_while_the_reveal_is_held_are_kept_in_a_private_file(incidents, capsys, monkeypatch, tmp_path):
    body = fixture("incident-submit-reveal-pending")
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, body)
    kept_paths = []
    for flags in ([], ["--json"]):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
        code, out, err = run(capsys, "assess", "submit", TASK, "--file", "-", *flags)
        assert code == 1
        if flags:
            answer = json.loads(out)
            path = Path(answer["answersFile"])
            assert answer == {"status": "reveal-pending", "counted": False, "message": body["error"], "answersFile": str(path)}
        else:
            [path_text] = re.findall(r"are still in (\S+)\. Once", err)
            path = Path(path_text)
            assert f"`stationhouse assess submit {TASK} --file {path}` posts them as a public comment" in err
        # Under the CLI's own config directory, readable by this user only, holding exactly what was piped.
        assert path.parent == tmp_path / "cfg" / "stationhouse" / "kept-answers"
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert json.loads(path.read_text()) == {"answers": MINE["answers"]}
        assert assess.read_answers(str(path)) == MINE["answers"], "sendable again as it is"
        kept_paths.append(path)
    assert kept_paths[0] != kept_paths[1], "one file each, never overwritten"


def test_kept_answers_are_escaped_json_so_a_lone_surrogate_is_kept_too(incidents, capsys, monkeypatch, tmp_path):
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, fixture("incident-submit-reveal-pending"))
    odd = {**MINE["answers"], "risk": "\ud800"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": odd})))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", "-", "--json")
    assert code == 1
    path = Path(json.loads(out)["answersFile"])
    assert path.read_bytes().isascii()
    assert json.loads(path.read_text()) == {"answers": odd}


def test_kept_answers_without_fchmod_and_the_descriptor_closed_when_fdopen_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(assess, "config_dir", lambda: tmp_path / "cfg")
    # Windows has no os.fchmod: mkstemp's 0600 stands.
    monkeypatch.delattr(assess.os, "fchmod")
    path, private = assess.keep_answers("12", {"risk": "low"})
    assert private and json.loads(path.read_text()) == {"answers": {"risk": "low"}}
    monkeypatch.setattr(assess.tempfile, "gettempdir", lambda: str(tmp_path / "sys-tmp"))
    (tmp_path / "sys-tmp").mkdir()
    opened = []
    real_mkstemp = assess.tempfile.mkstemp

    def mkstemp(**kwargs):
        fd, name = real_mkstemp(**kwargs)
        opened.append((fd, name))
        return fd, name

    def fdopen(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(assess.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(assess.os, "fdopen", fdopen)
    with pytest.raises(assess.AnswersNotKept):
        assess.keep_answers("12", {"risk": "low"})
    # The config directory's file, then the temp directory's: both closed, neither deleted.
    assert [Path(name).parent for _, name in opened] == [tmp_path / "cfg" / "kept-answers", tmp_path / "sys-tmp"]
    for fd, name in opened:
        with pytest.raises(OSError):
            os.fstat(fd)  # closed
        assert Path(name).exists(), "nothing written is deleted"


def _blocked_config(monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("a file where the config folder would be")
    monkeypatch.setattr(assess, "config_dir", lambda: blocker)
    return blocker


def test_piped_answers_that_cant_go_under_the_config_directory_go_to_a_private_temp_file_never_stdout(incidents, capsys, monkeypatch, tmp_path):
    body = fixture("incident-submit-reveal-pending")
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, body)
    _blocked_config(monkeypatch, tmp_path)
    system_tmp = tmp_path / "sys-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(assess.tempfile, "gettempdir", lambda: str(system_tmp))
    for flags in ([], ["--json"]):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
        code, out, err = run(capsys, "assess", "submit", TASK, "--file", "-", *flags)
        assert code == 1
        if flags:
            answer = json.loads(out)
            path = Path(answer["answersFile"])
            assert answer == {"status": "reveal-pending", "counted": False, "message": body["error"], "answersFile": str(path), "answersFileTemporary": True}
        else:
            assert out == ""
            [path_text] = re.findall(r"private temporary file, (\S+) \(the system may clear it", err)
            path = Path(path_text)
            assert f"`stationhouse assess submit {TASK} --file {path}` posts them as a public comment" in err
        assert path.parent == system_tmp
        assert path.stat().st_mode & 0o777 == 0o600
        assert assess.read_answers(str(path)) == MINE["answers"], "sendable again as it is"


def test_piped_answers_that_cant_be_kept_anywhere_are_printed_only_when_asked(incidents, capsys, monkeypatch, tmp_path):
    body = fixture("incident-submit-reveal-pending")
    incidents.routes[("POST", f"{BASE}/{TASK}/assessment")] = (409, body)
    blocker = _blocked_config(monkeypatch, tmp_path)
    monkeypatch.setattr(assess.tempfile, "gettempdir", lambda: str(blocker))
    marker = json.dumps(MINE["answers"], ensure_ascii=True)[:60]
    # Not asked: never printed, a non-zero exit, and where they still are.
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", "-")
    assert code == 1 and out == ""
    assert err.startswith(body["error"])
    assert "they weren't kept: no file could be written (" in err and "then the temp directory:" in err
    # Never promises the input still has them (a one-shot command's output is gone), never suggests resending.
    assert "They may be lost" in err and "Save whatever you still have to a local file now" in err
    assert "still has them" not in err and "run this again" not in err and "Send yours again" not in err
    assert "sending them again posts them as a public comment" in err
    for answer in MINE["answers"].values():
        assert len(answer) < 20 or answer not in err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, out, _ = run(capsys, "assess", "submit", TASK, "--file", "-", "--json")
    answer = json.loads(out)
    assert code == 1 and answer["answersFile"] is None and "answers" not in answer and answer["keepError"]
    assert marker not in out
    # Asked: printed on stdout, with why.
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", "-", "--print-answers-on-failure")
    assert code == 1
    assert "couldn't be kept in a file (" in err and "printed on stdout, as --print-answers-on-failure asked" in err
    assert json.loads(out) == {"answers": MINE["answers"]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"answers": MINE["answers"]})))
    code, out, _ = run(capsys, "assess", "submit", TASK, "--file", "-", "--json", "--print-answers-on-failure")
    answer = json.loads(out)
    assert code == 1 and answer["answersFile"] is None and answer["answers"] == MINE["answers"] and answer["keepError"]


def test_the_retry_command_quotes_the_task_for_the_shell():
    [_, line] = assess.reveal_pending_lines("held", "#12", "/tmp/my answers.json")
    assert "`stationhouse assess submit '#12' --file '/tmp/my answers.json'` posts them as a public comment" in line
    for printed in (False, True):
        [_, line] = assess.unkept_lines("held", "#12", "why", printed)
        assert "assess submit" not in line and "public comment" in line, "unkept: no resend suggested"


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
# whose output names every incident, the person's request, the agent's opening of this incident (`show`
# or `next`, in text or JSON), the person's and the agent's words, a file write whose contents hold an
# `assess` command (never a marker), commands whose arguments and output must never be sent, the
# `assess submit` (still running, so no output of it yet), and unrelated work after.

OTHER = "00000000-0000-4000-8000-000000000005"
SHOW = f"stationhouse assess show {TASK}"
SUBMIT_CMD = "stationhouse assess submit 1 --file answers.json"
LIST_OUT = json.dumps({"incidents": [{"taskId": TASK, "number": 1}, {"taskId": OTHER, "number": 2}]})
CARD = f"#1  Agent breaks out\nhttp://localhost/incident-assessments/tasks/1\n\nWhat happened: CARD-TEXT"
CARD_JSON = json.dumps({"incident": {"taskId": TASK, "number": 1, "title": "Agent breaks out", "body": "CARD-TEXT"}, "holdMinutes": 120}, indent=2)
# Incident 2's card, whose body cites "#1" (an issue), at the start of a line too.
OTHER_CARD = f"#2  Other\nhttp://localhost/incident-assessments/tasks/2\n\nSee #1 upstream.\n#1 was the first report."
OTHER_JSON = json.dumps({"incident": {"taskId": OTHER, "number": 2, "body": "See #1 and taskId " + TASK}}, indent=2)
# A file the agent writes that holds `assess` commands: never a marker, whatever it says.
DRAFT = "FILE-CONTENTS\nstationhouse assess submit 2 --file b.json\nstationhouse assess show 1"
# What must never leave the machine.
SECRETS = ["FILE-CONTENTS", "TOOL-OUTPUT", "CARD-TEXT", "UNRELATED", "THINKING", "INJECTED", "sk-abcdefghij", "ada@example.com", "example123456"]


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
        {"type": "user", "message": {"role": "user", "content": "please assess incident one"}},
        use("t2", SHOW), result("t2", CARD),
        {"type": "user", "message": {"role": "user", "content": "<system-reminder>INJECTED context</system-reminder>"}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "INJECTED caveat"}},
        {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [
            {"type": "thinking", "thinking": "THINKING about it", "signature": "sig"},
            {"type": "text", "text": 'Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com, config {"api_key":"example123456"}'},
            {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": "answers.json", "content": DRAFT}}]}},
        result("t3", "TOOL-OUTPUT written"),
        # The person ran a command themselves: its output, holding its own closing tag, then a file.
        {"type": "user", "message": {"role": "user", "content": "<bash-input>cat notes</bash-input>"}},
        {"type": "user", "message": {"role": "user", "content": "<bash-stdout>INJECTED </bash-stdout> FILE-CONTENTS</bash-stdout><bash-stderr></bash-stderr>"}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "<ide_selection>INJECTED selected FILE-CONTENTS</ide_selection>"}]}},
        {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "INJECTED summary of UNRELATED work"}},
        {"type": "user", "isSidechain": True, "message": {"role": "user", "content": "UNRELATED subagent prompt"}},
        {"type": "attachment", "attachment": {"content": "INJECTED hook output"}},
        {"type": "file-history-snapshot", "snapshot": {"file": "FILE-CONTENTS"}},
        {"type": "user", "message": {"role": "user", "content": "the person says: looks right"}},
        {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "Submitting it."}]}},
        # This submit: its output isn't in the log while it runs.
        use("t4", SUBMIT_CMD),
        {"type": "user", "message": {"role": "user", "content": "UNRELATED work after"}},
    ]


def codex_session():
    def call(ident, command):
        return {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": ident,
                                                     "arguments": json.dumps({"command": ["bash", "-lc", command]})}}

    def output(ident, text):
        return {"type": "response_item", "payload": {"type": "function_call_output", "call_id": ident,
                                                     "output": json.dumps({"output": text, "metadata": {"exit_code": 0}})}}

    def said(role, text):
        part = "input_text" if role == "user" else "output_text"
        return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [{"type": part, "text": text}]}}
    return [
        {"type": "session_meta", "payload": {"id": "s", "cwd": "/w", "instructions": "INJECTED agents file"}},
        said("user", "UNRELATED work before"),
        call("c1", "stationhouse assess list --json"), output("c1", LIST_OUT),
        {"type": "turn_context", "payload": {"cwd": "/w", "model": "gpt-5-codex"}},
        said("user", "please assess incident one"),
        # `next --json` as argv, run with no shell, its output its card as JSON.
        {"type": "response_item", "payload": {"type": "local_shell_call", "call_id": "c2", "status": "completed",
                                              "action": {"type": "exec", "command": ["stationhouse", "assess", "next", "--json"]}}},
        {"type": "response_item", "payload": {"type": "local_shell_call_output", "call_id": "c2", "output": CARD_JSON}},
        said("user", "<environment_context>INJECTED cwd</environment_context>"),
        said("user", "# AGENTS.md instructions for /w\nINJECTED rules"),
        {"type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "THINKING"}]}},
        said("assistant", 'Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com, config {"api_key":"example123456"}'),
        {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c3", "name": "apply_patch", "input": "*** Add File: a.json\n+" + DRAFT}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c3", "output": "TOOL-OUTPUT"}},
        {"type": "event_msg", "payload": {"type": "exec_command_end", "stdout": "TOOL-OUTPUT"}},
        said("user", "the person says: looks right"),
        said("assistant", "Submitting it."),
        # `arguments` null: its command is read from `input`.
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell_command", "call_id": "c4", "arguments": None,
                                              "input": json.dumps({"command": SUBMIT_CMD})}},
        said("user", "UNRELATED work after"),
    ]


def antigravity_session():
    def plan(command, text=None):
        step = {"type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-4-neon", "thinking": "THINKING",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": command, "toolSummary": "x"}}]}
        return {**step, "content": text} if text else step

    def ran(text):
        # A command's result: the harness's own lines, then its output.
        return {"type": "GENERIC", "source": "MODEL", "status": "DONE", "exit_code": 0,
                "content": f"Started at: x\nCommand exited with code 0.\n\nCommand output:\n{text}".replace("\n", "\r\n")}
    return [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>UNRELATED work before</USER_REQUEST>"},
        plan("stationhouse assess list --json"), ran(LIST_OUT),
        {"type": "USER_INPUT", "source": "USER_EXPLICIT",
         "content": "<USER_REQUEST>please assess incident one</USER_REQUEST><ADDITIONAL_METADATA>INJECTED open files</ADDITIONAL_METADATA>"},
        plan("stationhouse assess next"), ran(CARD),
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-4-neon",
         "content": 'Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com, config {"api_key":"example123456"}',
         "tool_calls": [{"name": "write_to_file", "args": {"TargetFile": "a.json", "CodeContent": DRAFT}}]},
        {"type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "TOOL-OUTPUT written"},
        {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "INJECTED system"},
        {"type": "USER_INPUT", "source": "USER_EXPLICIT",
         "content": "<USER_REQUEST>the person says: looks right</USER_REQUEST><ADDITIONAL_METADATA><USER_REQUEST>INJECTED</USER_REQUEST></ADDITIONAL_METADATA>"},
        plan(SUBMIT_CMD, "Submitting it."),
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
        call("p2", "stationhouse assess show 1 --json"), result("p2", CARD_JSON),
        {"type": "message", "message": {"role": "assistant", "model": "claude-sonnet-5-5", "content": [
            {"type": "thinking", "thinking": "THINKING"},
            {"type": "text", "text": 'Drafting; my key is sk-abcdefghijklmnopqrstuvwx, mail ada@example.com, config {"api_key":"example123456"}'},
            {"type": "toolCall", "id": "p3", "name": "write", "arguments": {"path": "a.json", "content": DRAFT}}]}},
        result("p3", "TOOL-OUTPUT written"),
        {"type": "message", "message": {"role": "bashExecution", "command": "cat secrets", "output": "TOOL-OUTPUT bash"}},
        {"type": "model_change", "provider": "anthropic", "modelId": "claude-sonnet-5-5"},
        user("<skill name=\"x\">INJECTED skill</skill>"),
        user("the person says: looks right"),
        call("p4", SUBMIT_CMD, "Submitting it."),
        user("UNRELATED work after"),
    ]


SESSIONS = {"claude-code": claude_session, "codex": codex_session, "antigravity": antigravity_session, "pi": pi_session}
MODELS = {"claude-code": "claude-opus-5-5", "codex": "gpt-5-codex", "antigravity": "gemini-4-neon", "pi": "claude-sonnet-5-5"}
SESSION_ID = "0d2b7c1e-5a8f-4c3e-9b1a-2f6e8d4c7a90"


def write_log(path: Path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    return path


def claude_log(home: Path, cwd: Path, session=SESSION_ID) -> Path:
    """Where Claude Code keeps a session's log: ~/.claude/projects/<cwd, its / and . as ->/<session>.jsonl."""
    return home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve())) / f"{session}.jsonl"


def claude_here(monkeypatch, work, entries=None):
    """Under Claude Code, in a session it names, whose log is `entries` (claude_session by default)."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION_ID)
    return write_log(claude_log(Path.home(), work), claude_session() if entries is None else entries)


def sent_text(api) -> tuple[str, dict]:
    [trace] = calls(api, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    return gzip.decompress(base64.b64decode(trace["body"]["gzipBase64"])).decode(), trace["body"]


INCIDENT = assess.Incident(TASK, 1)


@pytest.mark.parametrize("agent", list(SESSIONS))
def test_each_harness_sends_only_the_conversation_of_this_assessment(agent):
    entries = SESSIONS[agent]()
    lines = [json.dumps(e) for e in entries]
    stretch = assess.select(assess._entries(lines), agent, INCIDENT)
    assert stretch.found and not stretch.ambiguous, stretch.ambiguous
    text, counts = assess.redact(lines, agent, stretch)
    for secret in SECRETS:
        assert secret not in text, (agent, secret)
    for words in ("Drafting; my key is [REDACTED], mail [REDACTED], config {\\\"api_key\\\":\\\"[REDACTED]\\\"}", "the person says: looks right", "Submitting it."):
        assert words in text, (agent, words)
    # The request came before the agent opened the incident: outside the stretch.
    assert "please assess incident one" not in text
    # No tool call survives, nor its name or arguments; the model does, where the server reads it.
    assert "assess show" not in text and "assess submit" not in text and "assess next" not in text
    for marker in ("tool_use", "tool_result", "toolCall", "toolResult", "function_call", "custom_tool_call", "local_shell", "tool_calls", '"name"', '"input"', '"arguments"'):
        assert marker not in text, (agent, marker)
    sent = [json.loads(line) for line in text.splitlines()]
    assert MODELS[agent] in json.dumps(sent)
    assert counts["secrets"] == 3 and counts["lines"] == len(sent) and counts["entriesDropped"] > 0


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


def test_turns_the_harness_wrote_go_whole_and_nothing_is_cut_out_of_a_turn():
    counts: dict = {}

    def said(content, **flags):
        return assess.conversation({"type": "user", **flags, "message": {"role": "user", "content": content}}, "claude-code", counts)
    # A command's output holding its own closing tag, and what follows it: the whole turn goes.
    assert said("<bash-stdout>x</bash-stdout> FILE-CONTENTS</bash-stdout>") is None
    for content in ("<local-command-stdout>x</local-command-stdout>", "<command-name>/clear</command-name>", "  <system-reminder>x",
                    "<task-notification><summary>x</summary></task-notification>", [{"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"}]):
        assert said(content) is None, content
    for flag in ("isMeta", "isSidechain", "isCompactSummary", "isVisibleInTranscriptOnly"):
        assert said("words", **{flag: True}) is None, flag
    # The person's own words stay as they wrote them, angle brackets and all.
    assert said("why does <div> wrap?")["message"]["content"] == [{"type": "text", "text": "why does <div> wrap?"}]
    assert counts["injectedTurns"] == 6
    # A reviewer's case: a wrapper anywhere in the turn, after the person's own words, takes the turn with it.
    for content in ("ordinary text <bash-stdout>FILE-CONTENTS</bash-stdout>", "see this:\n<SYSTEM-REMINDER>INJECTED</system-reminder>",
                    "tail of it FILE-CONTENTS</local-command-stdout>",
                    [{"type": "text", "text": "my words"}, {"type": "text", "text": "and <ide_selection>FILE-CONTENTS</ide_selection>"}]):
        assert said(content) is None, content
    assert counts["injectedTurns"] == 10
    for agent, entry in (
        ("codex", {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "words then <environment_context>INJECTED</environment_context>"}]}}),
        ("pi", {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "words <skill name=\"x\">INJECTED</skill>"}]}}),
        ("antigravity", {"type": "USER_INPUT", "source": "USER_EXPLICIT",
                         "content": "<USER_REQUEST>words <ide_opened_file>INJECTED</ide_opened_file></USER_REQUEST>"}),
    ):
        assert assess.conversation(entry, agent, counts) is None, agent
    # Antigravity: only the request it opens with, up to its first close; another shape goes whole.
    ag = lambda content: assess.conversation({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": content}, "antigravity", counts)
    assert ag("<USER_REQUEST>hi</USER_REQUEST><ADDITIONAL_METADATA><USER_REQUEST>INJECTED</USER_REQUEST></ADDITIONAL_METADATA>")["content"] == "hi"
    assert ag("hi <ADDITIONAL_METADATA>INJECTED</ADDITIONAL_METADATA>") is None
    assert ag("<USER_REQUEST>no close INJECTED") is None


def test_secrets_are_scrubbed_from_each_string_before_it_is_serialised():
    entry = {"type": "user", "message": {"role": "user", "content": 'the config: {"api_key":"example123456", "token": "abcdefghijkl"}'}}
    lines = [json.dumps(entry)]
    text, counts = assess.redact(lines, "claude-code", assess.Stretch(0, 0))
    assert "example123456" not in text and "abcdefghijkl" not in text and counts["secrets"] == 2
    assert json.loads(text)["message"]["content"][0]["text"].startswith("the config: {")


# The cases the CLI's scrub (traces.scrub) and the server's (src/lib/design-traces.ts) are both tested on.
SCRUB_CASES = json.loads((Path(__file__).parent / "fixtures" / "secret-scrub.json").read_text())


@pytest.mark.parametrize("case", SCRUB_CASES, ids=[c["note"] for c in SCRUB_CASES])
def test_each_secret_goes_whole_as_text_in_a_message_and_in_a_raw_json_line(case):
    assert traces.scrub(case["text"])[0] == case["scrubbed"]
    # Text that is JSON stays JSON: only values are redacted, never a name or a separator.
    try:
        json.loads(case["text"])
    except ValueError:
        pass
    else:
        json.loads(case["scrubbed"])
    # In a message: each string is scrubbed decoded (assess.redact).
    entry = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": case["text"]}]}}
    sent, _ = assess.redact([json.dumps(entry)], "claude-code", assess.Stretch(0, 0))
    # As raw JSONL (a design trace): the line stays JSON. A case marked decodedOnly is found only decoded.
    texts = [json.loads(sent)["message"]["content"][0]["text"]]
    if not case.get("decodedOnly"):
        texts.append(json.loads(traces.scrub(json.dumps(entry))[0])["message"]["content"][0]["text"])
    for text in texts:
        for secret in case["gone"]:
            assert secret not in text, (secret, text)


# ---------------------------------------------------------------- which commands mark the stretch

def test_a_marker_is_exactly_one_stationhouse_assess_next_show_or_submit():
    m = assess.command_marker
    assert repr(m('stationhouse assess submit --file "my answers.json" --agent pi "#12" --json')) == "Marker('submit', '#12', True)"
    assert repr(m("/usr/local/bin/sth --json assess next")) == "Marker('next', None, True)"
    assert repr(m("stationhouse assess submit 1 --file=a.json 2>&1")) == "Marker('submit', '1', False)"
    assert repr(m(["bash", "-lc", "stationhouse assess show 1"])) == "Marker('show', '1', False)"
    assert repr(m(["stationhouse", "assess", "submit", "1", "--file", "a b.json"])) == "Marker('submit', '1', False)"
    # `list`, `template` and `consent` never mark anything; a redirection is no operator.
    for command in ("stationhouse assess list --json", "stationhouse assess template > answers.json", "sth assess consent", "git status", "echo assess next"):
        assert m(command) is None, command
    # Anything else that runs the CLI's `assess` is unclear: never a marker.
    for command in ("stationhouse assess next && stationhouse assess list --json", "cd x; stationhouse assess show 1", "stationhouse assess next | tee c",
                    "echo $(stationhouse assess next)", "echo `sth assess next`", "stationhouse assess show 1\nstationhouse assess show 2",
                    "uv run stationhouse assess show 1", "stationhouse assess show 1 2", "stationhouse assess submit 1 --file", "stationhouse assess show '1",
                    "stationhouse assess show --help", "FOO=1 stationhouse assess next", "stationhouse assess next &"):
        assert m(command) is assess.UNCLEAR, command


def test_markers_know_every_option_the_cli_takes():
    # A submit run with an option the markers don't know is unclear, so its transcript is never sent:
    # every option `assess submit` takes must be a marker flag or a marker option.
    parser = cli.build_parser()
    submit = parser._subparsers._group_actions[0].choices["assess"]._subparsers._group_actions[0].choices["submit"]
    flags, valued = assess.MARKERS["submit"]
    for action in submit._actions:
        for option in action.option_strings:
            if option in ("-h", "--help"):
                continue
            assert option in (flags if action.nargs == 0 else valued), option
    m = assess.command_marker
    assert repr(m("stationhouse assess submit 1 --file - --print-answers-on-failure")) == "Marker('submit', '1', False)"


def test_the_card_a_next_printed_is_read_from_its_header_or_its_json_never_from_its_body():
    assert assess.card_of(CARD, False) == ("1", "1")
    assert assess.card_of(OTHER_CARD, False) == ("2", "2")
    assert not INCIDENT.is_card(*assess.card_of(OTHER_CARD, False))
    assert assess.card_of(CARD_JSON, True) == (TASK, "1")
    assert assess.card_of("Exit code: 0\nOutput:\n" + CARD_JSON + "\n", True) == (TASK, "1")
    assert not INCIDENT.is_card(*assess.card_of(OTHER_JSON, True))
    # JSON that's an `assess list`'s, or text read as JSON, shows no card.
    assert assess.card_of(LIST_OUT, True) is None and assess.card_of(CARD, True) is None
    assert assess.card_of("No incident is waiting for you right now", False) is None


def _use(ident, command, sidechain=False):
    return {"type": "assistant", **({"isSidechain": True} if sidechain else {}),
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}]}}


def _result(ident, text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": text}]}}


def _write(ident, text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": ident, "name": "Write", "input": {"file_path": "x.md", "content": text}}]}}


def _say(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _select(entries, agent="claude-code", incident=INCIDENT):
    return assess.select(entries, agent, incident)


def test_the_start_is_the_latest_opening_of_this_incident_never_a_list_that_names_it():
    entries = [
        _use("a", "stationhouse assess list --json"), _result("a", LIST_OUT),   # 0, 1: names every incident
        _use("b", "stationhouse assess show 1"), _result("b", CARD),            # 2, 3: an earlier look at it
        _use("c", "stationhouse assess next"), _result("c", CARD),              # 4, 5: `next` gave this one
        _say("go"),                                                              # 6
        _use("d", SUBMIT_CMD),                                                   # 7
    ]
    stretch = _select(entries)
    assert (stretch.start, stretch.end, stretch.ambiguous) == (4, 7, None)
    # `assess list` alone never opens one, however it names the incident.
    stretch = _select([_use("a", "stationhouse assess list"), _result("a", LIST_OUT), _use("d", SUBMIT_CMD)])
    assert stretch.found and stretch.ambiguous and "began" in stretch.ambiguous
    # A session about incident 12 isn't this one's.
    assert not _select([_use("a", "stationhouse assess show 12"), _use("b", "stationhouse assess submit 12 --file a")]).found


def test_a_file_write_holding_assess_commands_is_never_a_marker():
    # Before: a drafted doc that "shows" incident 1 starts nothing.
    entries = [_write("w", "stationhouse assess show 1"), _say("UNRELATED"), _use("d", SUBMIT_CMD)]
    assert "began" in _select(entries).ambiguous
    # Inside: one that "submits" incident 2 doesn't make it ambiguous.
    entries = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _write("w", DRAFT), _use("d", SUBMIT_CMD)]
    assert (_select(entries).start, _select(entries).end, _select(entries).ambiguous) == (0, 3, None)
    # Nor does prose.
    entries = [_use("a", "stationhouse assess show 1"), _say("we should assess next steps; stationhouse assess submit 2"), _use("d", SUBMIT_CMD)]
    assert _select(entries).ambiguous is None


def test_a_combined_command_opens_nothing_and_inside_a_stretch_makes_it_ambiguous():
    # A reviewer's case: `next && list` printed incident 2's card and the list naming incident 1.
    entries = [_use("a", "stationhouse assess next && stationhouse assess list --json"), _result("a", OTHER_CARD + "\n" + LIST_OUT),
               _say("UNRELATED"), _use("d", SUBMIT_CMD)]
    assert "began" in _select(entries).ambiguous
    entries = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _use("b", "cd /w && stationhouse assess list"), _use("d", SUBMIT_CMD)]
    assert "can't read" in _select(entries).ambiguous


def test_a_next_opens_this_incident_only_when_its_own_output_is_this_card():
    # Incident 2's card cites "#1" in its body: not this one's.
    entries = [_use("a", "stationhouse assess next"), _result("a", OTHER_CARD), _say("UNRELATED"), _use("d", SUBMIT_CMD)]
    assert "began" in _select(entries).ambiguous
    entries = [_use("a", "stationhouse assess next --json"), _result("a", OTHER_JSON), _use("d", SUBMIT_CMD)]
    assert "began" in _select(entries).ambiguous
    entries = [_use("a", "stationhouse assess next --json"), _result("a", [{"type": "text", "text": CARD_JSON}]), _use("d", SUBMIT_CMD)]
    assert _select(entries).start == 0 and not _select(entries).ambiguous
    # Another call's output is never this one's: a result goes to its own call by id.
    entries = [_use("a", "stationhouse assess next"), _use("b", "stationhouse assess list"), _result("b", CARD), _result("a", OTHER_CARD),
               _use("d", SUBMIT_CMD)]
    assert "began" in _select(entries).ambiguous


def test_a_failed_submit_and_its_retry_need_a_fresh_opening_between_them():
    failed = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _use("b", SUBMIT_CMD), _result("b", "Error: the platform is down"),
              _say("UNRELATED chat about other things")]
    assert "assess submit` came between" in _select(failed + [_use("c", SUBMIT_CMD)]).ambiguous
    retried = failed + [_use("e", "stationhouse assess show 1"), _result("e", CARD), _use("c", SUBMIT_CMD)]
    assert (_select(retried).start, _select(retried).end, _select(retried).ambiguous) == (5, 7, None)
    # Another incident's submit, or opening, in between: the same.
    other = [_use("a", "stationhouse assess show 1"), _use("b", "stationhouse assess submit 2 --file b.json"), _use("c", SUBMIT_CMD)]
    assert "assess submit` came between" in _select(other).ambiguous
    other = [_use("a", "stationhouse assess show 1"), _use("b", f"stationhouse assess show {OTHER}"), _use("c", SUBMIT_CMD)]
    assert "another incident" in _select(other).ambiguous


def test_the_end_is_the_last_assess_command_and_must_be_this_unfinished_submit():
    # A reviewer's case: a `--no-trace` submit failed; after a fresh opening, the retry ran in a combined
    # command. The last `assess` command is unclear, so the earlier submit is never taken as the end.
    failed = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _say("EARLIER discussion"),
              _use("b", "stationhouse assess submit 1 --file a.json --no-trace"), _result("b", "Error: the platform is down"),
              _use("c", "stationhouse assess show 1"), _result("c", CARD), _say("UNRELATED")]
    stretch = _select(failed + [_use("d", "cd task && stationhouse assess submit 1 --file new.json")])
    assert stretch.found and "last `assess` command" in stretch.ambiguous
    # Run clean, it's the end, and the stretch starts at the fresh opening.
    stretch = _select(failed + [_use("d", "stationhouse assess submit 1 --file new.json")])
    assert (stretch.start, stretch.end, stretch.ambiguous) == (5, 8, None)
    # A submit whose output is in the log already finished: it isn't this invocation.
    stretch = _select(failed[:5])
    assert "already finished" in stretch.ambiguous
    # Anything of `assess` after it, even a list, or another incident's submit: this one isn't the last.
    opened = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _use("b", SUBMIT_CMD)]
    for after in ("stationhouse assess list", "stationhouse assess submit 2 --file b.json", "stationhouse assess show 1"):
        assert "isn't this incident's" in _select(opened + [_use("z", after)]).ambiguous, after
    # An `assess list` between the opening and the submit is harmless.
    stretch = _select(opened[:2] + [_use("l", "stationhouse assess list --json"), _result("l", LIST_OUT), _use("b", SUBMIT_CMD)])
    assert (stretch.start, stretch.end, stretch.ambiguous) == (0, 4, None)


def test_the_reviewers_stale_submit_sends_nothing(agreed, capsys, answers_file, work, monkeypatch):
    claude_here(monkeypatch, work, [
        _use("a", "stationhouse assess show 1"), _result("a", CARD), _say("EARLIER discussion"),
        _use("b", "stationhouse assess submit 1 --file a.json --no-trace"), _result("b", "Error: the platform is down"),
        _use("c", "stationhouse assess show 1"), _result("c", CARD),
        _use("d", "cd task && stationhouse assess submit 1 --file new.json")])
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "transcript not attached: the last `assess` command" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_a_hash_is_never_read_as_a_comment_and_one_a_shell_could_is_unclear():
    m = assess.command_marker
    # A reviewer's case: bash reads `incident#1.json` as a file name, so the command runs the submit too.
    hidden = "stationhouse assess list > incident#1.json && stationhouse assess submit 1 --file a.json"
    assert m(hidden) is assess.UNCLEAR
    retry = [_use("a", "stationhouse assess show 1"), _result("a", CARD), _use("b", SUBMIT_CMD), _result("b", "Error: down"),
             _say("UNRELATED conversation"), _use("c", hidden)]
    assert "last `assess` command" in _select(retry).ambiguous
    # Inside a word, quoted or escaped, a `#` is text.
    assert repr(m("stationhouse assess submit 1 --file incident#1.json")) == "Marker('submit', '1', False)"
    assert repr(m('stationhouse assess show "#1"')) == "Marker('show', '#1', False)"
    assert repr(m("stationhouse assess show \\#1")) == "Marker('show', '#1', False)"
    # Where a shell could start a comment, nothing is read.
    for command in ("stationhouse assess show #1", "stationhouse assess show 1 # the first", "stationhouse assess show 1;#x",
                    "stationhouse assess submit 1 --file a.json #&& stationhouse assess submit 2 --file b.json"):
        assert m(command) is assess.UNCLEAR, command


def test_commands_the_person_or_a_subagent_ran_are_never_markers_and_make_it_ambiguous():
    typed = [_use("a", "stationhouse assess show 1"), _say("<bash-input>stationhouse assess submit 2 --file b.json</bash-input>"), _use("c", SUBMIT_CMD)]
    assert "can't read" in _select(typed).ambiguous
    sub = [_use("a", "stationhouse assess show 1"), _use("b", "stationhouse assess submit 2 --file b.json", sidechain=True), _use("c", SUBMIT_CMD)]
    assert "can't read" in _select(sub).ambiguous
    assert not _select([_use("a", "stationhouse assess show 1", sidechain=True), _use("c", SUBMIT_CMD, sidechain=True)]).found


def test_antigravitys_parallel_calls_each_get_their_own_result_in_order():
    def plan(*commands):
        return {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": c}} for c in commands]}

    def ran(text):
        return {"type": "GENERIC", "exit_code": 0, "content": text}
    # A reviewer's case: `list --json` and `next` at once; `next` gave incident 2, the list names 1.
    entries = [plan("stationhouse assess list --json", "stationhouse assess next"), ran(LIST_OUT), ran(OTHER_CARD),
               {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>UNRELATED</USER_REQUEST>"}, plan(SUBMIT_CMD)]
    assert "began" in _select(entries, "antigravity").ambiguous
    # In the other order, `next`'s own result is this card.
    entries = [plan("stationhouse assess next", "stationhouse assess list --json"), ran(CARD), ran(LIST_OUT), plan(SUBMIT_CMD)]
    assert _select(entries, "antigravity").start == 0 and not _select(entries, "antigravity").ambiguous
    # A file read's result (no exit code) is never a command's.
    entries = [{"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "view_file", "args": {}}, {"name": "run_command", "args": {"CommandLine": "stationhouse assess next"}}]},
               {"type": "GENERIC", "content": CARD}, plan(SUBMIT_CMD)]
    assert "began" in _select(entries, "antigravity").ambiguous


def test_codex_reads_local_shell_calls_argv_lists_and_its_output_wrappers_and_never_its_code_runner():
    def item(payload):
        return {"type": "response_item", "payload": payload}
    shell = item({"type": "local_shell_call", "call_id": "a", "action": {"type": "exec", "command": ["stationhouse", "assess", "next"]}})
    out = item({"type": "local_shell_call_output", "call_id": "a", "output": json.dumps({"output": CARD, "metadata": {"exit_code": 0}})})
    submit = item({"type": "function_call", "name": "shell", "call_id": "b", "arguments": json.dumps({"command": ["stationhouse", "assess", "submit", "1", "--file", "a.json"]})})
    assert (_select([shell, out, submit], "codex").start, _select([shell, out, submit], "codex").ambiguous) == (0, None)
    exec_cmd = item({"type": "function_call", "name": "exec_command", "call_id": "c", "arguments": json.dumps({"cmd": "stationhouse assess show 1"})})
    assert _select([exec_cmd, submit], "codex").start == 0
    # Code mode's `exec` runs JavaScript: an `assess` in it is never a marker, and inside a stretch it's unclear.
    code = item({"type": "custom_tool_call", "name": "exec", "call_id": "d", "input": "await tools.exec_command({cmd: 'stationhouse assess submit 2 --file b'})"})
    assert not _select([code], "codex").found
    assert "can't read" in _select([exec_cmd, code, submit], "codex").ambiguous


# ---------------------------------------------------------------- which log, and the command

@pytest.fixture
def work(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def test_with_consent_the_stretch_goes_cut_down_and_scrubbed(agreed, capsys, answers_file, work, monkeypatch):
    claude_here(monkeypatch, work)
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--json")
    assert code == 0, err
    # In --json, the id and commitment go to stderr first, so stdout stays one JSON document.
    assert err.startswith(f"Assessment {MINE['id']} submitted. Its commitment: ")
    text, body = sent_text(agreed)
    assert body["agent"] == "claude-code" and body["consentVersion"] == fixture("incident-consent")["consent"]["version"]
    for secret in SECRETS:
        assert secret not in text
    assert "Submitting it." in text and '"model": "claude-opus-5-5"' in text
    assert set(body["redaction"]) <= {"linesOutside", "unreadableLines", "entriesDropped", "injectedTurns", "textsTrimmed", "secrets", "lines"}
    assert all(isinstance(v, int) and v >= 0 for v in body["redaction"].values())
    assert json.loads(out)["trace"]["sent"] is True


def test_an_ambiguous_transcript_sends_nothing_and_says_why(agreed, capsys, answers_file, work, monkeypatch):
    claude_here(monkeypatch, work, [_use("a", "stationhouse assess list"), _result("a", LIST_OUT), _use("d", SUBMIT_CMD)])
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "It's final." in out
    assert "transcript not attached: the session's log doesn't show where the work on this incident began" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_claude_codes_own_session_is_the_only_one_found_and_nothing_is_searched_for(agreed, capsys, answers_file, work, monkeypatch, tmp_path):
    # The session it names, in another project, is the one sent.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION_ID)
    named = write_log(claude_log(Path.home(), tmp_path / "elsewhere"),
                      [_use("a", SHOW), _say("NAMED session"), _use("b", SUBMIT_CMD)])
    # Another log, here, with this assessment: never read.
    write_log(claude_log(Path.home(), work, "11111111-2222-4333-8444-555555555555"), claude_session())
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", "claude-code")
    assert code == 0, err
    assert "NAMED session" in sent_text(agreed)[0]
    assert named.exists()
    # With no log of that session, none is sent, and it says how to attach one.
    named.unlink()
    agreed.calls.clear()
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "Claude Code's log of this session wasn't found" in err and "--transcript" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


def test_claude_code_without_a_session_id_sends_none(agreed, capsys, answers_file, work, monkeypatch):
    claude_here(monkeypatch, work)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "wasn't found" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


@pytest.mark.parametrize("agent", ["codex", "antigravity", "pi"])
def test_other_harnesses_send_only_the_log_passed_with_transcript(agreed, capsys, answers_file, work, monkeypatch, agent):
    log = write_log(work / "session.jsonl", SESSIONS[agent]())
    # Without --transcript: none, whatever logs there are, and one line on how to attach one.
    write_log(Path.home() / ".codex" / "sessions" / "2026" / "12" / "15" / "rollout-x.jsonl", codex_session())
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", agent)
    assert code == 0
    assert err.strip() == (f"Assessment submitted, transcript not attached: only a Claude Code session's own log is found by itself. "
                           f"To attach {agent}'s, pass --transcript <its session log> --agent {agent} with `assess submit`.")
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", agent, "--transcript", str(log))
    assert code == 0, err
    text, body = sent_text(agreed)
    assert body["agent"] == agent and "Submitting it." in text and MODELS[agent] in text
    for secret in SECRETS:
        assert secret not in text


@pytest.mark.parametrize("flag", ["none", "other"])
def test_agent_none_or_other_looks_for_no_transcript_at_all(agreed, capsys, answers_file, work, monkeypatch, flag):
    claude_here(monkeypatch, work)
    monkeypatch.setattr(assess, "send_trace", lambda *a, **k: pytest.fail("sent a transcript"))
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", flag, "--json")
    assert code == 0, err
    assert json.loads(out)["trace"] == {"sent": False, "reason": f"--agent {flag}"}
    assert not calls(agreed, "GET", f"{BASE}/trace-consent")
    # With --transcript, it says the log needs its format.
    code, out, err = run(capsys, "assess", "submit", TASK, "--file", answers_file, "--agent", flag, "--transcript", "x.jsonl")
    assert code == 0 and "--transcript needs --agent claude-code|codex|antigravity|pi" in err


def test_with_no_agent_detected_none_is_looked_for(agreed, capsys, answers_file, work):
    write_log(claude_log(Path.home(), work), claude_session())
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "no coding agent whose transcript the CLI reads was detected" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")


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
    # The session submitted it by number (`assess submit 1`): its number comes from `assess show <id>`.
    claude_here(monkeypatch, work)
    assert run(capsys, "assess", "submit", TASK, "--file", answers_file)[0] == 0
    assert calls(agreed, "GET", f"{BASE}/{TASK}") and sent_text(agreed)[0]
    # When the number can't be read, only the id names it: that session's `assess submit 1` isn't found.
    agreed.calls.clear()
    agreed.routes[("GET", f"{BASE}/{TASK}")] = (503, {"error": "down"})
    code, _, err = run(capsys, "assess", "submit", TASK, "--file", answers_file)
    assert code == 0 and "has no `assess submit` of this incident among the agent's shell commands" in err
    assert not calls(agreed, "POST", f"{BASE}/assessments/{MINE['id']}/trace")
