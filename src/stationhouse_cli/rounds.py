"""Experiments open for review (`stationhouse rounds`): whether each should run, one final review a round
from each member. A contributor's coding agent can prepare it; only they can send it, on the site.

  GET  /api/v1/reviews           -> {available, practice, rounds, standings}
  POST /api/v1/reviews/enroll    {projectId} -> the same
  POST /api/v1/reviews/draft     the file `template` prints, filled in -> {url, confirmBy}

The template names the round and the content under review (`ck`), so a review written about one version
is never taken for another. The draft is in the link itself, and is stored nowhere. That they
wrote no part of the pull request is for the contributor to state there, so it isn't in the template.
A review sent from the link is published with the words that an agent helped prepare it.
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .client import ApiError, request

BASE = "/api/v1/reviews"
VOTES_STOP_BEFORE = timedelta(minutes=5)
SCORE, CHANCE = "<0 to 10>", "<0 to 100, in percent>"
# What a member reads before they sign up: the CTO's words (2026-12-24), the same on the site (`SIGN_UP_PRIVACY` in
# src/components/review-rounds.tsx).
SIGN_UP_PRIVACY = (
    "Your reviews appear without your name. The engine's log records them under a code that doesn't say who you are. "
    "Only Stationhouse can read that log today. If we ever open it, people could tell which reviews come from the same person."
)
STATES = {
    "new-version": "a new version is coming, so it takes no more reviews",
    "full": "every place is taken",
    "closing": "it has stopped taking reviews",
    "ended": "it's over",
}


def _call(method: str, path: str = "", body: dict | None = None) -> dict:
    try:
        return request(method, BASE + path, body) or {}
    except ApiError as e:
        if e.status == 404:
            raise ApiError("Reviewing experiments isn't open to you yet.", e.status, e.body) from None
        raise


def listing() -> dict:
    return _call("GET")


def signup(project: str | None) -> tuple[dict, str]:
    """The board after, and the project signed up on: the one named, or the only one listed for sign-up."""
    if not project:
        board = listing()
        if not board.get("available"):
            raise ApiError("The list of experiments to review isn't available right now.")
        standings = board.get("standings") or []
        projects = [s["projectId"] for s in standings if s["state"] == "none"]
        if not projects:
            if standings:
                raise ApiError("No new project to sign up on. Check your status with stationhouse rounds list.")
            raise ApiError("No project is taking reviewer sign-ups right now.")
        if len(projects) > 1:
            raise ApiError(f"Which project? {', '.join(projects)}")
        project = projects[0]
    # On stderr, so that --json stays JSON.
    print(SIGN_UP_PRIVACY + "\n", file=sys.stderr, flush=True)
    return _call("POST", "/enroll", {"projectId": project}), project


def find(board: dict, sid: str) -> dict:
    if not board.get("available"):
        raise ApiError("The list of experiments to review isn't available right now.")
    # A session's newest round: an earlier one can still be listed because they reviewed it.
    same = [r for r in board.get("rounds") or [] if r["sid"] == sid.lstrip("#")]
    if not same:
        raise ApiError(f"No round {sid} is listed. `stationhouse rounds list` shows them.")
    return max(same, key=lambda r: int(r["window"]))


def template(round_: dict) -> dict:
    """The review to fill in: an unfilled field is refused by `read_review`."""
    return {
        "sid": round_["sid"], "window": round_["window"], "ck": round_["ck"],
        "support": "<true if it should run, else false>",
        "scores": {"impact": SCORE, "soundness": SCORE, "novelty": SCORE},
        "potential": None,
        "forecasts": {k: CHANCE for k in ("run_completes", "cost_within_estimate", "pilot_metric_positive", "significance_met")},
        "text": "<the review; posted on the pull request without your name once the round has closed>",
    }


def _unfilled(value, name: str = "") -> list[str]:
    if isinstance(value, dict):
        return [n for k, v in value.items() for n in _unfilled(v, f"{name}.{k}" if name else k)]
    return [name] if isinstance(value, str) and value.startswith("<") and value.endswith(">") else []


def read_review(path: str) -> dict:
    where = "stdin" if path == "-" else path
    try:
        data = json.loads(sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError as e:
        raise ApiError(f"Couldn't read {where}: {e.strerror or e}") from None
    except ValueError as e:
        raise ApiError(f"{where} isn't JSON: {e}") from None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("sid", "window", "ck")):
        raise ApiError(f"{where} isn't a review: fill in what `stationhouse rounds template <round>` prints.")
    if unfilled := _unfilled(data):
        raise ApiError(f"Not filled in yet: {', '.join(unfilled)}. Nothing was sent.")
    return data


def draft(review: dict) -> dict:
    return _call("POST", "/draft", review)


# --- printing -----------------------------------------------------------------------------------

def _time(iso: str, before: timedelta = timedelta()) -> str:
    at = (datetime.fromisoformat(iso.replace("Z", "+00:00")) - before).astimezone()
    return f"{at:%b} {at.day}, {at:%H:%M %Z}"


def render_draft(d: dict) -> None:
    print("Draft ready. It isn't a vote until you confirm it: open this link, signed in to Stationhouse, read the review and submit it "
          f"by {_time(d['confirmBy'])}. The published review will say that an agent helped prepare it.\n\n{d['url']}")


def standing_line(standing: dict) -> str:
    ready = f" from {_time(standing['readyFrom'])}" if standing.get("readyFrom") else " soon; we don't know when yet"
    return f"{standing['projectId']}: " + {
        "none": f"not signed up (stationhouse rounds signup {standing['projectId']})",
        "registering": f"signed up; reviews can start{ready}",
        "ready": "signed up",
        "failed": "something went wrong with the sign-up; we're looking at it",
    }[standing["state"]]


def _status(r: dict) -> str:
    if r.get("reviewedAt"):
        return "you reviewed it" + ("" if r["state"] == "ended" or r.get("reviewNote") else f"; sealed until {_time(r['closesAt'])}")
    if r.get("yours"):
        return "you wrote it, so you can't review it"
    if r["state"] != "open":
        return STATES.get(r["state"], r["state"])
    places = f", {r['placesLeft']} place{'' if r['placesLeft'] == 1 else 's'} left" if r.get("placesLeft") else ""
    return f"open until {_time(r['closesAt'], VOTES_STOP_BEFORE)}{places}"


def render(board: dict) -> None:
    if not board.get("available"):
        print("The list of experiments to review isn't available right now.")
        return
    if board.get("practice"):
        print("Practice: these are test experiments, and reviews of them count for nothing.\n")
    rounds = board.get("rounds") or []
    if not rounds:
        print("There's nothing to review right now.")
    for r in rounds:
        by = f" by {r['author']}" if r.get("author") else ""
        print(f"{r['sid']}  {r['title']}")
        print(f"    {r['projectTitle']}, {r['label']}{by}: {_status(r)}")
        if r.get("reviewNote"):
            print(f"    {r['reviewNote']}")
        if r.get("url"):
            print(f"    {r['url']}")
    print()
    standings = board.get("standings") or []
    for standing in standings:
        print(standing_line(standing))
    if any(s["state"] == "none" for s in standings):
        print(f"\nBefore you sign up: {SIGN_UP_PRIVACY}")
    if not rounds:
        return
    print("\nTo review one: stationhouse rounds template <round> > review.json, fill it in, "
          "then stationhouse rounds draft --file review.json")
