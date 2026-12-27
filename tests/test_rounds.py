"""Experiments to review from the CLI (`stationhouse rounds`), over the platform's own answers
(tests/fixtures/v1/review-rounds*.json, written by src/app/api/v1/reviews/reviews-routes.test.ts)."""
import io
import json
from pathlib import Path

import pytest

from stationhouse_cli import cli

FIXTURES = Path(__file__).parent / "fixtures" / "v1"
BASE = "/api/v1/reviews"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def board(signed_in, api, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    api.routes[("GET", BASE)] = (200, fixture("review-rounds"))
    api.routes[("POST", f"{BASE}/enroll")] = (200, fixture("review-rounds-signup"))
    api.routes[("POST", f"{BASE}/draft")] = (200, fixture("review-rounds-draft"))
    return api


@pytest.fixture
def review(board, capsys):
    """The template of round 4101, filled in."""
    filled = json.loads(run(capsys, "rounds", "template", "4101")[1])
    filled.update(support=False, text="The control is missing.",
                  scores={k: 5 for k in filled["scores"]}, forecasts={k: 50 for k in filled["forecasts"]})
    return filled


def sends(api):
    return [c for c in api.calls if c["method"] == "POST"]


def test_list_shows_each_round_and_where_the_member_stands(board, capsys):
    code, out, _ = run(capsys, "rounds", "list")
    assert code == 0
    assert out.startswith("Practice: these are test experiments")
    assert "4101  Test experiment" in out and "open until" in out
    assert "every place is taken" in out and "a new version is coming" in out
    assert "practice: not signed up (stationhouse rounds signup practice)" in out
    assert json.loads(run(capsys, "rounds", "list", "--json")[1]) == fixture("review-rounds")


def test_list_after_a_review_says_it_is_sealed_and_passes_on_its_note(board, capsys):
    after = fixture("review-rounds")
    next(r for r in after["rounds"] if r["sid"] == "4101").update(reviewedAt="2026-12-23T12:00:00.000Z", reviewNote="Your review is on hold.")
    board.routes[("GET", BASE)] = (200, after)
    out = run(capsys, "rounds", "list")[1]
    assert "you reviewed it\n    Your review is on hold.\n" in out


PRIVACY = ("Your reviews appear without your name. The engine's log records them under a code that doesn't say who you are. "
           "Only Stationhouse can read that log today. If we ever open it, people could tell which reviews come from the same person.")


def test_how_reviews_are_recorded_is_said_before_a_signup(board, capsys, monkeypatch):
    assert f"Before you sign up: {PRIVACY}\n" in run(capsys, "rounds", "list")[1]
    assert sends(board) == []
    # also by `signup` itself, before it asks for anything to be done, and never in the JSON
    said = []
    monkeypatch.setattr("stationhouse_cli.rounds._call", lambda *a: said.append(capsys.readouterr().err) or fixture("review-rounds-signup"))
    code, out, err = run(capsys, "rounds", "signup", "practice", "--json")
    assert (code, said, err) == (0, [f"{PRIVACY}\n\n"], "") and json.loads(out) == fixture("review-rounds-signup")
    # who has signed up doesn't read it again
    assert "without your name" not in run(capsys, "rounds", "list")[1]


def test_signup_takes_the_only_project_by_itself(board, capsys):
    code, out, err = run(capsys, "rounds", "signup")
    assert (code, out, err) == (0, "practice: signed up\n", f"{PRIVACY}\n\n")
    assert sends(board)[-1]["body"] == {"projectId": "practice"}


def test_draft_sends_the_filled_template_and_gives_the_link_to_confirm_it(board, review, capsys, tmp_path):
    path = tmp_path / "review.json"
    path.write_text(json.dumps(review))
    code, out, _ = run(capsys, "rounds", "draft", "--file", str(path))
    answer = fixture("review-rounds-draft")
    assert code == 0 and "isn't a vote until you confirm it" in out and "will say that an agent helped prepare it" in out and out.endswith(f"\n\n{answer['url']}\n")
    listed = next(r for r in fixture("review-rounds")["rounds"] if r["sid"] == "4101")
    sent = sends(board)[-1]
    assert sent["path"] == f"{BASE}/draft" and sent["body"] == review
    assert (sent["body"]["ck"], sent["body"]["window"]) == (listed["ck"], listed["window"])
    assert sent["headers"]["Authorization"].startswith("Bearer ")


@pytest.mark.parametrize("change, says", [
    ({"text": "<the review>"}, "Not filled in yet: text."),
    ({"scores": {"impact": "<0 to 10>"}}, "Not filled in yet: scores.impact."),
    ({"ck": None}, "isn't a review"),
])
def test_draft_sends_nothing_that_is_not_whole(board, review, capsys, monkeypatch, change, says):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({**review, **change})))
    code, _, err = run(capsys, "rounds", "draft", "--file", "-")
    assert code == 1 and says in err and sends(board) == []


def test_the_platforms_refusals_are_shown(board, review, capsys, monkeypatch):
    board.routes[("POST", f"{BASE}/draft")] = (409, {"error": "Every place in this round is taken."})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(review)))
    code, _, err = run(capsys, "rounds", "draft", "--file", "-")
    assert code == 1 and "Every place in this round is taken." in err
    board.routes[("GET", BASE)] = (404, {"error": "Not found."})
    assert "isn't open to you yet" in run(capsys, "rounds", "list")[2]
    assert "isn't open to you yet" in run(capsys, "rounds", "template", "4101")[2]


def test_signed_out_says_to_sign_in(api, capsys):
    assert "Sign in to see the experiments to review: stationhouse login" in run(capsys, "rounds", "list")[2]


def test_signup_before_any_round(board, capsys):
    board.routes[("GET", BASE)] = (200, dict(fixture("review-rounds"), rounds=[]))
    code, out, _ = run(capsys, "rounds", "list")
    assert code == 0
    assert "stationhouse rounds signup practice" in out
    assert PRIVACY in out
    assert "rounds template" not in out
    assert sends(board) == []


@pytest.mark.parametrize("available,states,message", [
    (False, [], "isn't available right now"),
    (True, [], "No project is taking reviewer sign-ups"),
    (True, ["ready", "registering", "failed"], "Check your status"),
    (True, ["none", "ready", "none"], "Which project? p0, p2"),
])
def test_signup_without_a_single_new_project_is_read_only(board, capsys, available, states, message):
    rows = [dict(projectId=f"p{i}", state=state, readyFrom=None) for i, state in enumerate(states)]
    board.routes[("GET", BASE)] = (200, dict(fixture("review-rounds"), available=available, rounds=[], standings=rows))
    code, _, err = run(capsys, "rounds", "signup")
    assert code == 1 and message in err and PRIVACY not in err
    assert sends(board) == []


def test_signup_auto_selects_only_the_new_project(board, capsys):
    listed = fixture("review-rounds")
    listed["rounds"] = []
    listed["standings"].extend(dict(projectId=state, state=state, readyFrom=None)
                               for state in ["ready", "registering", "failed"])
    board.routes[("GET", BASE)] = (200, listed)
    assert run(capsys, "rounds", "signup")[0] == 0
    assert [c["body"] for c in sends(board)] == [{"projectId": "practice"}]
