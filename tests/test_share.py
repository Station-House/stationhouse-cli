"""`stationhouse share` (STA-583): a results file or figure from the branch, or named, sent to
POST /api/v1/experiments/share with the checkout's repo and branch; prints the page's link, or queued."""
import base64
import json
import subprocess

from stationhouse_cli import cli, share

SHARE = "/api/v1/experiments/share"
MINE = "/api/v1/me/experiments"
ANSWER = {"cardId": "share/github:station-house/marin-neuron-hunt#12", "stationhouseUrl": "https://stationhouse.ai/e/0123456789abcdef",
          "link": "https://spacesheep.dev/@station/lr", "experimentsUrl": "https://stationhouse.ai/experiments",
          "provenance": "open-pr", "queued": False, "updated": False, "commented": True, "pr": "https://github.com/Station-House/marin-neuron-hunt/pull/12"}


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def hunt_checkout(tmp_path):
    repo = tmp_path / "hunt"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "a@example.com")
    git(repo, "config", "user.name", "A")
    (repo / "README.md").write_text("hi\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    git(repo, "remote", "add", "origin", "https://github.com/alice/marin-neuron-hunt.git")
    git(repo, "remote", "add", "upstream", "https://github.com/Station-House/marin-neuron-hunt.git")
    git(repo, "checkout", "-qb", "lr-sweep")
    (repo / "results").mkdir()
    (repo / "results" / "lr.csv").write_text("lr,loss\n0.1,2\n")
    (repo / "results" / "plot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "results")
    return repo


def test_share_finds_the_branchs_results_and_its_pr(api, signed_in, capsys, tmp_path, monkeypatch):
    repo = hunt_checkout(tmp_path)
    (repo / "results" / "a-private.csv").write_text("x,y\n1,2\n")
    (repo / "results" / "lr.csv").write_text("lr,loss\n0.1,9\n")
    monkeypatch.chdir(repo)
    api.routes[("POST", SHARE)] = (201, ANSWER)
    assert [p.name for p in share.branch_files(repo)] == ["lr.csv", "plot.png"]
    code, _, err = run(capsys, "share")
    assert code == 2 and "uncommitted changes" in err and api.calls == []
    git(repo, "stash", "-q")
    code, out, _ = run(capsys, "share")
    assert code == 0
    body = api.calls[0]["body"]
    assert body == {"fileName": "lr.csv", "data": "lr,loss\n0.1,2\n", "repo": "github:Station-House/marin-neuron-hunt", "branch": "lr-sweep", "headOwner": "alice"}
    assert api.calls[0]["headers"].get("Authorization", "").startswith("Bearer ")
    assert "Shared (Open PR): https://stationhouse.ai/e/0123456789abcdef" in out
    assert "  Page: https://spacesheep.dev/@station/lr" in out
    assert "  Commented on https://github.com/Station-House/marin-neuron-hunt/pull/12" in out
    assert out.index("https://stationhouse.ai/e/0123456789abcdef") < out.index("https://spacesheep.dev/@station/lr")


def test_share_a_figure_with_pr_template_and_title(api, signed_in, capsys, tmp_path, monkeypatch):
    repo = hunt_checkout(tmp_path)
    monkeypatch.chdir(repo)
    api.routes[("POST", SHARE)] = (200, {**ANSWER, "updated": True})
    code, out, _ = run(capsys, "share", "results/plot.png", "--pr", "#12", "--template", "compare", "--title", "Plot", "--project", "marin-neuron-atlas")
    assert code == 0
    body = api.calls[0]["body"]
    assert body["figure"] == {"contentType": "image/png", "data": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()}
    assert body["pr"] == "#12" and "branch" not in body
    assert (body["template"], body["title"], body["projectId"]) == ("compare", "Plot", "marin-neuron-atlas")
    assert "Updated (Open PR): https://stationhouse.ai/e/0123456789abcdef" in out


def test_share_reports_queued(api, signed_in, capsys, tmp_path):
    f = tmp_path / "r.json"
    f.write_text('[{"a": 1}]')
    api.routes[("POST", SHARE)] = (201, {**ANSWER, "queued": True, "link": None, "provenance": "contributor-upload", "pr": None})
    code, out, _ = run(capsys, "share", str(f), "--json")
    parsed = json.loads(out)
    assert code == 0 and parsed["queued"] is True and parsed["stationhouseUrl"] == "https://stationhouse.ai/e/0123456789abcdef"
    lines = []
    share.render({**ANSWER, "queued": True, "link": None, "file": "r.json"}, out=lines.append)
    assert lines[1] == "Queued (Open PR): https://stationhouse.ai/e/0123456789abcdef"
    assert "publish on its own" in lines[2]


def test_share_needs_a_file(capsys, signed_in, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, _, err = run(capsys, "share")
    assert code == 2 and "No results file" in err
    (tmp_path / "notes.txt").write_text("x")
    code, _, err = run(capsys, "share", "notes.txt")
    assert code == 2 and ".csv" in err


def test_share_mine(api, signed_in, capsys):
    rows = [
        {"cardId": "c", "slug": "0123456789abcdef", "projectId": "marin-neuron-atlas", "title": "LR sweep", "date": "2026-12-09T00:00:00Z",
         "provenance": "merged-pr", "stationhouseUrl": "https://stationhouse.ai/e/0123456789abcdef", "pageUrl": "https://spacesheep.dev/@station/lr", "prUrl": None, "queued": False},
        {"cardId": "q", "slug": "fedcba9876543210", "projectId": "marin-neuron-atlas", "title": "Queued run", "date": "2026-12-10T00:00:00Z",
         "provenance": "open-pr", "stationhouseUrl": "https://stationhouse.ai/e/fedcba9876543210", "pageUrl": None, "prUrl": None, "queued": True},
    ]
    api.routes[("GET", MINE)] = (200, {"experiments": rows})
    code, out, _ = run(capsys, "share", "--mine")
    assert code == 0
    assert "2026-12-09 · marin-neuron-atlas · Merged in PR" in out and "LR sweep" in out
    assert "https://stationhouse.ai/e/0123456789abcdef" in out
    assert "https://stationhouse.ai/e/fedcba9876543210 (queued)" in out
    code, out, _ = run(capsys, "share", "--mine", "--json")
    assert code == 0 and json.loads(out)["experiments"][0]["stationhouseUrl"] == "https://stationhouse.ai/e/0123456789abcdef"
