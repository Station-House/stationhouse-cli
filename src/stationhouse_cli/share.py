"""Share your experiment (STA-583): `stationhouse share [file] [--pr REF]` publishes a results file
(CSV or JSON, drawn as a sweep, compare, before-after or table) or a figure (PNG or SVG, as it is) as
a public page and experiment card at once (POST /api/v1/experiments/share), and comments on its PR.
Run again, it updates the same page and card. `--mine` lists what you've shared (GET /api/v1/me/experiments).
"""
import base64
from pathlib import Path

from . import wizard
from .client import request

DATA = (".csv", ".tsv", ".json")
FIGURES = {".png": "image/png", ".svg": "image/svg+xml"}
TEMPLATES = ("sweep", "compare", "before-after", "table")
PROVENANCE = {"open-pr": "Open PR", "merged-pr": "Merged in PR", "contributor-upload": "Contributor upload", "runner-verified": "Runner verified"}


class ShareError(Exception):
    pass


def _shareable(path: str) -> bool:
    return Path(path).suffix.lower() in (*DATA, *FIGURES)


def branch_files(cwd=".") -> list[Path]:
    """The results files and figures the branch's commits add or change (against its base): data before
    figures, each in path order. Never an uncommitted or untracked file: what's shared is public, so only
    what the PR already shows is picked without being named."""
    root = wizard.repo_root(cwd)
    if root is None:
        return []
    base = None
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        base = wizard.git(root, "merge-base", ref, "HEAD")
        if base:
            break
    names = (wizard.git(root, "diff", "--name-only", "--diff-filter=AM", base, "HEAD") or "").splitlines() if base else []
    found = sorted({n for n in names if _shareable(n) and (root / n).is_file()})
    return [root / n for n in sorted(found, key=lambda n: Path(n).suffix.lower() in FIGURES)]


def checkout(cwd=".") -> dict:
    """What the checkout says about the PR: its repo (`github:owner/name`), branch, and the owner of the
    fork the branch is pushed to."""
    root = wizard.repo_root(cwd)
    if root is None:
        return {}
    repos = wizard.remote_repos(root)
    branch = wizard.current_branch(root)
    out = {}
    upstream = wizard.git(root, "remote", "get-url", "upstream")
    origin = wizard.git(root, "remote", "get-url", "origin")
    repo = wizard.repo_from_url(upstream) if upstream else None
    repo = repo or (wizard.project_repo(repos) or {}).get("repo") or (repos[0] if repos else None)
    if repo:
        out["repo"] = repo
    if branch and branch not in ("main", "master", "HEAD"):
        out["branch"] = branch
        pushed = wizard.git(root, "config", f"branch.{branch}.remote") or "origin"
        url = wizard.git(root, "remote", "get-url", pushed) or origin
        fork = wizard.repo_from_url(url) if url else None
        if fork:
            out["headOwner"] = fork.split(":", 1)[1].split("/")[0]
    return out


def build_body(path: Path, pr=None, template=None, title=None, project=None, task=None, cwd=".") -> dict:
    suffix = path.suffix.lower()
    body = {"fileName": path.name}
    if suffix in FIGURES:
        body["figure"] = {"contentType": FIGURES[suffix], "data": base64.b64encode(path.read_bytes()).decode()}
    elif suffix in DATA:
        try:
            body["data"] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise ShareError(f"{path} isn't UTF-8 text.") from e
    else:
        raise ShareError(f"{path}: share a .csv, .tsv or .json results file, or a .png or .svg figure.")
    if template:
        body["template"] = template
    if title:
        body["title"] = title
    if project:
        body["projectId"] = project
    if task:
        body["taskId"] = task
    body.update(checkout(cwd))
    if pr:
        body["pr"] = pr
        body.pop("branch", None)
    return body


def share(file=None, pr=None, template=None, title=None, project=None, task=None, cwd=".") -> dict:
    if file:
        path = Path(file)
        if not path.is_file():
            raise ShareError(f"No file {file}.")
    else:
        found = branch_files(cwd)
        if not found:
            raise ShareError("No results file or figure committed on this branch: name one, e.g. stationhouse share results.csv")
        path = found[0]
        if wizard.git(path.parent, "status", "--porcelain", "--", path.name):
            raise ShareError(f"{path} has uncommitted changes: commit them first, or name the file to share your working copy.")
    body = build_body(path, pr, template, title, project, task, cwd)
    answer = request("POST", "/api/v1/experiments/share", body=body, member_only=True) or {}
    return {**answer, "file": str(path)}


def render(data: dict, out=print) -> None:
    label = PROVENANCE.get(data.get("provenance", ""), data.get("provenance", ""))
    primary = data.get("stationhouseUrl") or data.get("link") or data.get("experimentsUrl") or ""
    out(f"Sharing {data.get('file')}")
    if data.get("queued"):
        out(f"Queued ({label}): {primary}")
        out("  spacesheep's new pages for this hour are used up; it'll publish on its own in a few minutes.")
        return
    out(f"{'Updated' if data.get('updated') else 'Shared'} ({label}): {primary}")
    if data.get("link") and data.get("link") != primary:
        out(f"  Page: {data['link']}")
    if data.get("pr"):
        out(f"  {'Commented on' if data.get('commented') else 'PR:'} {data['pr']}")


def mine() -> dict:
    return request("GET", "/api/v1/me/experiments", member_only=True) or {}


def render_mine(data: dict, out=print) -> None:
    rows = data.get("experiments") or []
    if not rows:
        out("You haven't shared an experiment yet: stationhouse share <results file>")
        return
    for e in rows:
        label = PROVENANCE.get(e.get("provenance", ""), "")
        url = e.get("stationhouseUrl") or e.get("pageUrl") or ""
        state = f"{url} (queued)" if e.get("queued") and url else "queued" if e.get("queued") else url
        out(f"{(e.get('date') or '')[:10]} · {e.get('projectId', '')} · {label}")
        out(f"  {e.get('title', '')}")
        out(f"  {state}")
