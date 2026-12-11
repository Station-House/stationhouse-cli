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


def test_share_external_html_outside_git(api, signed_in, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    page = tmp_path / "page.html"
    page.write_text("<!doctype html><html><body><h1>Hi</h1></body></html>")
    ext_answer = {
        **ANSWER,
        "cardId": "share/external/abcd1234abcd1234/my-page",
        "provenance": "external",
        "commented": False,
        "pr": None,
    }
    api.routes[("POST", SHARE)] = (201, ext_answer)
    code, out, err = run(capsys, "share", str(page), "--project", "marin-neuron-atlas", "--title", "My Page")
    assert code == 0, err
    body = api.calls[0]["body"]
    assert "repo" not in body and "branch" not in body and "pr" not in body
    assert body["projectId"] == "marin-neuron-atlas"
    assert body["title"] == "My Page"
    assert body["files"] == [{"path": "index.html", "contentType": "text/html", "data": base64.b64encode(page.read_bytes()).decode()}]
    assert "Shared (External experiment): https://stationhouse.ai/e/0123456789abcdef" in out


def test_share_external_folder_with_cover_and_update(api, signed_in, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bundle = tmp_path / "demo"
    (bundle / "assets").mkdir(parents=True)
    (bundle / "index.html").write_text("<html><body><script src='assets/app.js'></script></body></html>")
    (bundle / "assets" / "app.js").write_text("console.log(1)")
    (bundle / "assets" / "style.css").write_text("body{margin:0}")
    (bundle / "assets" / "fig.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")

    ext_answer = {**ANSWER, "provenance": "external", "commented": False, "pr": None}
    api.routes[("POST", SHARE)] = (201, ext_answer)
    code, _, err = run(capsys, "share", str(bundle), "--project", "marin-neuron-atlas", "--title", "Demo", "--cover", str(cover))
    assert code == 0, err
    body = api.calls[0]["body"]
    assert [f["path"] for f in body["files"]] == ["assets/app.js", "assets/fig.png", "assets/style.css", "index.html"]
    assert body["cover"]["contentType"] == "image/png"

    api.routes[("POST", SHARE)] = (200, {**ext_answer, "updated": True})
    code, out, err = run(capsys, "share", str(bundle), "--update", "0123456789abcdef")
    assert code == 0, err
    assert api.calls[1]["body"]["update"] == "0123456789abcdef"
    assert "Updated (External experiment): https://stationhouse.ai/e/0123456789abcdef" in out


def test_share_external_client_limits(capsys, signed_in, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Missing index.html
    no_index = tmp_path / "no_index"
    no_index.mkdir()
    (no_index / "app.js").write_text("1")
    code, _, err = run(capsys, "share", str(no_index), "--project", "marin-neuron-atlas", "--title", "T")
    assert code == 2 and "index.html" in err

    # Disallowed extension
    bad_ext = tmp_path / "bad_ext"
    bad_ext.mkdir()
    (bad_ext / "index.html").write_text("<h1>x</h1>")
    (bad_ext / "run.sh").write_text("echo hi")
    code, _, err = run(capsys, "share", str(bad_ext), "--project", "marin-neuron-atlas", "--title", "T")
    assert code == 2 and "not allowed" in err

    # Too many files (> 50)
    many = tmp_path / "many"
    many.mkdir()
    (many / "index.html").write_text("<h1>x</h1>")
    for i in range(50):
        (many / f"f{i}.js").write_text("1")
    code, _, err = run(capsys, "share", str(many), "--project", "marin-neuron-atlas", "--title", "T")
    assert code == 2 and "50" in err

    # Missing title and project
    page = tmp_path / "p.html"
    page.write_text("<h1>x</h1>")
    code, _, err = run(capsys, "share", str(page), "--project", "marin-neuron-atlas")
    assert code == 2 and "--title" in err
    monkeypatch.setattr(share.projects, "chosen", lambda flag=None: flag)
    code, _, err = run(capsys, "share", str(page), "--title", "T")
    assert code == 2 and "--project" in err


def test_share_report_posts_to_report_route(monkeypatch, capsys):
    seen = []

    def fake_request(method, path, body=None, member_only=False):
        seen.append((method, path, body, member_only))
        return {"ok": True}

    monkeypatch.setattr(share, "request", fake_request)
    code, out, err = run(capsys, "share", "--report", "layer-40-sweep", "--reason", "broken link")
    assert code == 0, err
    assert seen == [("POST", "/api/v1/experiments/shares/layer-40-sweep/report", {"reason": "broken link"}, True)]
    assert "Reported" in out


def test_share_edit_title_and_visibility(api, signed_in, capsys):
    card_id = ANSWER["cardId"]
    api.routes[("PATCH", SHARE)] = (200, {"id": card_id, "title": "Lower LR halves loss", "visibility": "project", "pageUrl": "https://spacesheep.dev/@station/lr"})
    code, out, _ = run(capsys, "share", "--edit", card_id, "--title", "Lower LR halves loss", "--visibility", "project")
    assert code == 0
    assert api.calls[0]["method"] == "PATCH"
    assert api.calls[0]["path"] == SHARE
    assert api.calls[0]["body"] == {"id": card_id, "title": "Lower LR halves loss", "visibility": "project"}
    assert f"Updated {card_id} (Project): Lower LR halves loss" in out
    assert "https://spacesheep.dev/@station/lr" in out

    # Visibility-only update omits title so the server preserves it.
    api.calls.clear()
    api.routes[("PATCH", SHARE)] = (200, {"id": card_id, "title": "Lower LR halves loss", "visibility": "link-only", "pageUrl": "https://spacesheep.dev/@station/lr"})
    code, out, _ = run(capsys, "share", "--edit", card_id, "--visibility", "link-only", "--json")
    assert code == 0
    assert api.calls[0]["body"] == {"id": card_id, "visibility": "link-only"}
    assert json.loads(out)["visibility"] == "link-only"

    # Missing both --title and --visibility fails cleanly without calling the API.
    api.calls.clear()
    code, _, err = run(capsys, "share", "--edit", card_id)
    assert code == 2 and "Provide --title and/or --visibility" in err and api.calls == []

    # --visibility without --edit is rejected.
    code, _, err = run(capsys, "share", "--visibility", "link-only")
    assert code == 2 and "--edit" in err and api.calls == []
