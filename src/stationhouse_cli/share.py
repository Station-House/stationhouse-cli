"""Share your experiment (STA-583, STA-593): `stationhouse share [file|folder] [--pr REF]` publishes:
- a results file (CSV or JSON) or figure (PNG or SVG) from a PR or on its own, or
- an external HTML page (`.html`) or folder containing `index.html` with local CSS/JS/images
as a public page and experiment card at once (POST /api/v1/experiments/share).
Run again (or pass `--update <slug>`), it updates the same page and card. `--mine` lists yours.
"""
import base64
from pathlib import Path
from urllib.parse import quote

from . import projects, wizard
from .client import request

DATA = (".csv", ".tsv", ".json")
FIGURES = {".png": "image/png", ".svg": "image/svg+xml"}
TEMPLATES = ("sweep", "compare", "before-after", "table")
VISIBILITIES = ("link-only", "project", "public")
VISIBILITY_LABELS = {"link-only": "Link only", "project": "Project", "public": "Public"}
PROVENANCE = {
    "open-pr": "Open PR",
    "merged-pr": "Merged in PR",
    "contributor-upload": "Contributor upload",
    "runner-verified": "Runner verified",
    "external": "External experiment",
}

EXTERNAL_MAX_FILES = 50
EXTERNAL_MAX_TOTAL_BYTES = 10 * 1024 * 1024
EXTERNAL_CONTENT_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".csv": "text/csv",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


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


def is_external_target(path: Path) -> bool:
    return path.is_dir() or path.suffix.lower() == ".html"


def collect_external_files(target: Path) -> list[dict]:
    """Reads a single `.html` file or a folder containing `index.html` into the API's `files` payload,
    enforcing the same file count (50), total size (10 MB), path safety, and extension limits as the server."""
    if target.is_file():
        if target.suffix.lower() != ".html":
            raise ShareError(f"{target}: external pages must be an .html file or a folder containing index.html.")
        raw = target.read_bytes()
        if len(raw) > EXTERNAL_MAX_TOTAL_BYTES:
            raise ShareError("Upload exceeds the 10 MB total size limit.")
        return [{"path": "index.html", "contentType": "text/html", "data": base64.b64encode(raw).decode()}]

    root = target.resolve()
    entries = sorted(p for p in target.rglob("*") if p.is_file())
    files: list[dict] = []
    total_bytes = 0
    has_index = False

    for entry in entries:
        rel_parts = entry.relative_to(target).parts
        if any(part in (".git", ".DS_Store") for part in rel_parts):
            continue
        try:
            entry.resolve().relative_to(root)
        except ValueError as e:
            raise ShareError(f"Unsafe path outside folder: {'/'.join(rel_parts)}") from e
        rel_posix = "/".join(rel_parts)
        ext = entry.suffix.lower()
        content_type = EXTERNAL_CONTENT_TYPES.get(ext)
        if not content_type:
            allowed = ", ".join(k.lstrip(".") for k in EXTERNAL_CONTENT_TYPES)
            raise ShareError(f"File type not allowed for \"{rel_posix}\". Allowed types: {allowed}.")
        if len(files) >= EXTERNAL_MAX_FILES:
            raise ShareError(f"Too many files: at most {EXTERNAL_MAX_FILES} files per shared page.")
        raw = entry.read_bytes()
        total_bytes += len(raw)
        if total_bytes > EXTERNAL_MAX_TOTAL_BYTES:
            raise ShareError("Upload exceeds the 10 MB total size limit.")
        if rel_posix == "index.html":
            has_index = True
        files.append({"path": rel_posix, "contentType": content_type, "data": base64.b64encode(raw).decode()})

    if not has_index:
        raise ShareError("An external page folder must include index.html at the root.")
    return files


def read_cover(cover_path: str) -> dict:
    p = Path(cover_path)
    if not p.is_file():
        raise ShareError(f"No cover file {cover_path}.")
    suffix = p.suffix.lower()
    if suffix not in FIGURES:
        raise ShareError(f"{cover_path}: cover must be a .png or .svg image.")
    return {"contentType": FIGURES[suffix], "data": base64.b64encode(p.read_bytes()).decode()}


def build_body(path: Path, pr=None, template=None, title=None, project=None, task=None, cover=None, update=None, cwd=".") -> dict:
    body: dict = {"fileName": path.name}
    external = is_external_target(path)

    if external:
        body["files"] = collect_external_files(path)
        resolved_project = project or projects.chosen()
        if resolved_project:
            body["projectId"] = resolved_project
        elif not pr and not update:
            raise ShareError("Which project is it for? Pass --project <id>, or pick one with `stationhouse project use <id>`.")
        if title:
            body["title"] = title
        elif not pr and not update:
            raise ShareError("An external experiment needs a title: pass --title \"...\".")
        if pr:
            git_info = checkout(cwd)
            if git_info.get("repo"):
                body["repo"] = git_info["repo"]
            body["pr"] = pr
    else:
        suffix = path.suffix.lower()
        if suffix in FIGURES:
            body["figure"] = {"contentType": FIGURES[suffix], "data": base64.b64encode(path.read_bytes()).decode()}
        elif suffix in DATA:
            try:
                body["data"] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as e:
                raise ShareError(f"{path} isn't UTF-8 text.") from e
        else:
            raise ShareError(f"{path}: share a .csv, .tsv or .json results file, a .png or .svg figure, or an .html page/folder.")
        if template:
            body["template"] = template
        if title:
            body["title"] = title
        if project:
            body["projectId"] = project
        body.update(checkout(cwd))
        if pr:
            body["pr"] = pr
            body.pop("branch", None)

    if task:
        body["taskId"] = task
    if cover:
        body["cover"] = read_cover(cover)
    if update:
        body["update"] = update
    return body


def share(file=None, pr=None, template=None, title=None, project=None, task=None, cover=None, update=None, cwd=".") -> dict:
    if file:
        path = Path(file)
        if not path.is_file() and not path.is_dir():
            raise ShareError(f"No file or folder {file}.")
    else:
        found = branch_files(cwd)
        if not found:
            raise ShareError("No results file or figure committed on this branch: name one, e.g. stationhouse share results.csv")
        path = found[0]
        if wizard.git(path.parent, "status", "--porcelain", "--", path.name):
            raise ShareError(f"{path} has uncommitted changes: commit them first, or name the file to share your working copy.")
    body = build_body(path, pr=pr, template=template, title=title, project=project, task=task, cover=cover, update=update, cwd=cwd)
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


def report(slug: str, *, reason: str | None = None) -> dict:
    target = slug.strip()
    if not target:
        raise ShareError("Which shared experiment? Pass a slug with --report <slug>.")
    body = {"reason": reason.strip()} if reason and reason.strip() else {}
    return request("POST", f"/api/v1/experiments/shares/{quote(target, safe='')}/report", body=body, member_only=True) or {}


def render_report(data: dict, out=print) -> None:
    out("Reported to the Station House team.")


def edit(card_id: str, title=None, visibility=None) -> dict:
    if not title and not visibility:
        raise ShareError("Provide --title and/or --visibility.")
    body = {"id": card_id}
    if title is not None:
        body["title"] = title
    if visibility is not None:
        body["visibility"] = visibility
    return request("PATCH", "/api/v1/experiments/share", body=body, member_only=True) or {}


def render_edit(data: dict, out=print) -> None:
    vis = VISIBILITY_LABELS.get(data.get("visibility", ""), data.get("visibility", ""))
    out(f"Updated {data.get('id', '')} ({vis}): {data.get('title', '')}")
    if data.get("pageUrl"):
        out(f"  {data['pageUrl']}")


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
