"""Social Today from the CLI (STA-529): `stationhouse experiments` reads GET /api/v1/experiments/cards
and `stationhouse feed` GET /api/v1/feed, signed out too."""
import json

from stationhouse_cli import cli, today_feed

CARDS = "/api/v1/experiments/cards"
FEED = "/api/v1/feed"
CARD = {"id": "conspiracybench-pr-12", "projectId": "conspiracybench", "title": "Judges disagree on satire",
        "subheading": "Agreement falls to chance on satire.", "date": "2026-12-07T10:00:00.000Z", "status": "open",
        "pageUrl": "https://judges.spacesheep.dev/", "href": "/conspiracybench/experiments/prs/12"}
ITEM = {"id": "p1", "kind": "discussion", "label": "Post", "title": "Which layers first?",
        "subheading": "Questions · 3 comments, last reply 2h ago", "href": "/marin/posts/which-layers-p1"}


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_experiments_reads_the_past_7_days_signed_out(api, capsys):
    api.routes[("GET", CARDS)] = (200, {"cards": [CARD], "featured": {"conspiracybench": [CARD["id"]]}, "runs": []})
    code, out, _ = run(capsys, "experiments")
    assert code == 0
    assert "conspiracybench · open · Featured on Today" in out and "https://judges.spacesheep.dev/" in out
    assert api.calls[0]["path"] == f"{CARDS}?days=7"
    assert "authorization" not in {k.lower() for k in api.calls[0]["headers"]}


def test_experiments_days_project_and_json(api, capsys):
    answer = {"cards": [], "featured": {}, "runs": []}
    api.routes[("GET", CARDS)] = (200, answer)
    code, out, _ = run(capsys, "experiments", "--days", "30", "--project", "marin-neuron-atlas", "--json")
    assert code == 0 and json.loads(out) == answer
    assert api.calls[0]["path"] == f"{CARDS}?days=30&project=marin-neuron-atlas"


def test_experiments_empty_window():
    lines = []
    today_feed.render_experiments({"cards": []}, 7, out=lines.append)
    assert lines == ["No experiments in the past 7 days."]


def test_feed_prints_both_rows_and_leaves_out_an_empty_one(api, capsys):
    api.routes[("GET", FEED)] = (200, {"news": [ITEM], "trending": []})
    code, out, _ = run(capsys, "feed")
    assert code == 0
    assert out == ("News for you\n"
                   "  Post: Which layers first?\n"
                   "    Questions · 3 comments, last reply 2h ago\n"
                   "    /marin/posts/which-layers-p1\n")
    assert [c["path"] for c in api.calls] == [FEED]


FEATURED = "/api/v1/projects/conspiracybench/featured-experiments"


def test_experiments_feature_adds_the_card_to_its_projects_featured(api, signed_in, capsys):
    other = {**CARD, "id": "conspiracybench-pr-9"}
    api.routes[("GET", CARDS)] = (200, {"cards": [CARD, other], "featured": {}, "runs": []})
    api.routes[("GET", FEATURED)] = (200, {"ids": [other["id"]]})
    api.routes[("PUT", FEATURED)] = (200, {"ids": [other["id"], CARD["id"]]})
    code, out, _ = run(capsys, "experiments", "feature", CARD["id"])
    assert code == 0
    assert "Featured on Today for conspiracybench: 2 of 2" in out
    put = [c for c in api.calls if c["method"] == "PUT"][0]
    assert put["path"] == FEATURED and put["body"] == {"ids": [other["id"], CARD["id"]]}
    assert api.calls[0]["path"] == f"{CARDS}?days=all"


def test_experiments_unfeature_keeps_the_other_featured_card(api, signed_in, capsys):
    api.routes[("GET", CARDS)] = (200, {"cards": [CARD], "featured": {}, "runs": []})
    api.routes[("GET", FEATURED)] = (200, {"ids": ["conspiracybench-pr-9", CARD["id"]]})
    api.routes[("PUT", FEATURED)] = (200, {"ids": ["conspiracybench-pr-9"]})
    code, out, _ = run(capsys, "experiments", "unfeature", CARD["id"])
    assert code == 0 and "1 of 2" in out
    put = [c for c in api.calls if c["method"] == "PUT"][0]
    assert put["body"] == {"ids": ["conspiracybench-pr-9"]}


def test_experiments_feature_shows_the_servers_refusal(api, signed_in, capsys):
    api.routes[("GET", CARDS)] = (200, {"cards": [CARD], "featured": {}, "runs": []})
    api.routes[("GET", FEATURED)] = (200, {"ids": ["a", "b"]})
    api.routes[("PUT", FEATURED)] = (400, {"error": "A project can feature two experiments at a time."})
    code, _, err = run(capsys, "experiments", "feature", CARD["id"])
    assert code != 0 and "A project can feature two experiments at a time." in err


def test_experiments_feature_needs_a_card_id(api, signed_in, capsys):
    code, _, err = run(capsys, "experiments", "feature")
    assert code == 2 and "Usage: stationhouse experiments feature <card-id>" in err
