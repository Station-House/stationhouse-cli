import argparse
import urllib.parse
import contextlib
import difflib
import getpass
import http.client
import io
import json
import os
import re
import shutil
import ssl
import sys
import webbrowser
from datetime import datetime
from importlib import resources
from pathlib import Path

from . import (__version__, activity_log, assess, chat, config, connect, design, design_trace, discussions, email_switches, explore as explore_mod, following, gate, inbox, leads, messages, pm,
               projects, research, rounds, sessions, share as share_mod, sources, today_feed, train, updates, upgrade, versioncheck, wizard, work)
from .auth import (AuthError, DeviceLoginUnavailable, WrongCodeError, current_credentials, device_login,
                   is_platform_page, login, login_with_email_code, normalize_email, request_email_code, sign_out)
from .client import ApiError, NotFound, SignInRequired, UpgradeRequired, request, signed_in
from .store import clear_credentials, load_credentials

# A catalog task's id, a project-management task's number (`12`, `#12`, `llm-self-attribution#12`)
# or its full id.
TASK_ID = r"^(?:(?:[A-Za-z0-9][A-Za-z0-9-]{0,63})?#)?[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"


def _emit(args, data, human):
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        human(data)


def _ago(person):
    if person.get("stale"):
        return "stale"
    return "active"


def _people_line(p):
    prs = ", ".join(f"#{n}" for n in p.get("prNums") or [])
    return f"  {p['hfUsername']}  ({_ago(p)}{', ' + prs if prs else ''})"


def cmd_login(args):
    """First connects the member's coding agents to the hosted MCP server (connect.py), then signs in
    this terminal. Approve the sign-in in a browser where you're signed in to Station House (any way in: email
    code, Google, GitHub, Hugging Face). A platform that can't do that yet, --email or --password
    signs in with the older Cognito account instead: a code emailed to you, or your password."""
    if not args.no_mcp and connect.offered():
        connect.connect_agents(no_browser=args.no_browser)
    if not (args.password or args.email):
        try:
            creds = device_login(lambda code: _show_device_code(code, open_browser=not args.no_browser))
            print(f"Signed in as {creds['email']}.")
            return
        except DeviceLoginUnavailable:
            print("This Stationhouse can't approve sign-ins in the browser yet, so we'll email you a code instead.")
    email = normalize_email(args.email or input("Stationhouse email: "))
    if args.password:
        creds = login(email, getpass.getpass("Password: "))
    else:
        creds = _login_with_email_code(email)
    print(f"Signed in as {creds['email']}.")


def _login_with_email_code(email: str, attempts: int = 3) -> dict:
    session = request_email_code(email)
    print(f"We emailed a sign-in code to {email}. Check spam if you don't see it.")
    for attempt in range(1, attempts + 1):
        try:
            return login_with_email_code(email, session, input("Code: "))
        except WrongCodeError as e:
            if attempt == attempts:
                raise AuthError(f"{e} Run `stationhouse login` for a new one.") from None
            print(f"{e} Try again.", file=sys.stderr)


def _show_device_code(code, open_browser=True):
    user_code = code["user_code"]
    shown = f"{user_code[:4]}-{user_code[4:]}" if len(user_code) == 8 else user_code
    # The plain page, never the link with the code in it: the member types the code, so a link
    # someone else sends them can't carry one.
    url = code["verification_uri"]
    print("To sign in, open this page in a browser where you're signed in to Stationhouse:\n"
          f"\n    {url}\n\n"
          f"and enter this code:\n\n    {shown}\n\n"
          "Then check where the page says the request came from, and approve it.")
    if not is_platform_page(url):
        # Only a page on the platform the CLI signs in to, over https, is opened (or worth trusting).
        print(f"Careful: that page isn't on {config.api_url()}, so it wasn't opened. Approve the sign-in only on "
              f"{config.api_url()}/device.", file=sys.stderr)
    elif open_browser and sys.stdout.isatty():
        with contextlib.suppress(webbrowser.Error):
            webbrowser.open(url)
    print("Waiting for your approval (Ctrl-C to stop)...", flush=True)


def cmd_logout(args):
    note = sign_out(load_credentials())
    if note:
        print(note, file=sys.stderr)
    print("Signed out." if clear_credentials() else "You weren't signed in.")


NOT_SIGNED_IN = {
    True: "Not signed in. Public reads work on this server; sign in to act: stationhouse login",
    False: "Not signed in, and this server doesn't have public reading on: sign in to read or act: stationhouse login",
    None: "Not signed in. Reads work signed out only where the server has public reading on; sign in to act: stationhouse login",
}


def _public_reading():
    """Whether this server answers reads signed out (its "signed-out-reading" switch, #457): one
    visitor read of the project list. True on a 200, False on a 401, None when there's no telling."""
    try:
        request("GET", "/api/v1/projects")
        return True
    except SignInRequired:
        return False
    except ApiError:
        return None


def cmd_whoami(args):
    if not signed_in():
        public = _public_reading()
        _emit(args, {"signedIn": False, "publicReads": public}, lambda d: print(NOT_SIGNED_IN[public]))
        return
    creds = current_credentials()
    me = request("GET", "/api/v1/me")
    _emit(args, {"email": creds["email"], **(me or {})}, lambda d: print(
        f"{d['email']}" + (f"  HF: {d['hfUsername']}" if d.get("hfUsername") else "  (no verified HF username)")
        + ("  [admin]" if d.get("isAdmin") else "")))


def cmd_projects(args):
    out = {"projects": projects.list_projects(), "current": projects.chosen()}

    def human(d):
        if not d["projects"]:
            print("You can't see any projects yet.")
        for p in d["projects"]:
            mark = "*" if p["id"] == d["current"] else " "
            print(f"{mark} {p['id']}  {p['title']}")
            if p.get("summary"):
                print(f"    {p['summary'][:160]}")
        if len(d["projects"]) > 1 and not d["current"]:
            print("\nPick one to work in: stationhouse project use <id>")
    _emit(args, out, human)


def _found(target: str, call):
    """`call()`, with the platform's 404 for an unknown project or task, or one the caller may not see
    (it answers both alike), as "Not found: <id>"."""
    try:
        return call()
    except NotFound:
        raise
    except ApiError as e:
        if e.status == 404 and e.body.get("error") in ("Unknown project.", "Unknown task."):
            raise NotFound(f"Not found: {target}", 404, e.body) from None
        raise


def cmd_project(args):
    if args.action == "use":
        if not args.project_id:
            raise ApiError("Which one? stationhouse project use <id>  (see `stationhouse projects`)")
        project = _found(args.project_id, lambda: projects.use(args.project_id))
        _emit(args, project, lambda p: print(f"Working in {p['id']} ({p['title']}) from now on."))
        return
    if args.action == "clear":
        had = projects.forget()
        _emit(args, {"cleared": had}, lambda d: print("Forgot your project; commands will ask again." if had else "No project was picked."))
        return
    project_id = projects.resolve(args.project_id)
    out = _found(project_id, lambda: request("GET", projects.project_path(project_id)))

    def human(d):
        p, o, about = d["project"], d.get("overview") or {}, d.get("about")
        print(f"{p['title']} ({p['id']})")
        if about:
            # A project on full (STA-415): its board's About and the milestone it's on.
            if about.get("summary"):
                print(f"  {about['summary']}")
            if about.get("currentMilestone"):
                print(f"  Now: {about['currentMilestone']}")
            if not about.get("summary") and not about.get("currentMilestone"):
                print("  No About or milestone on its board yet.")
        else:
            if o.get("researchQuestion"):
                print(f"  {o['researchQuestion']}")
            if o.get("currentMilestone"):
                print(f"  Now: {o['currentMilestone']}")
        top = pm.top_this_month(d.get("topThisMonth"))
        if top:
            print(f"  Top this month: {top}")
        for r in (o.get("resources") or [])[:5]:
            print(f"  {r['label']}: {r['href']}")
    _emit(args, out, human)


def cmd_unclaimed(args):
    project = projects.resolve(args.project)
    out = request("GET", projects.project_path(project, "/unclaimed"))
    if pm.is_pm(out):
        _emit(args, out, lambda d: pm.render_list(pm.filtered(d, {"open"}), project, unclaimed=True))
        return

    def human(d):
        tasks = d.get("tasks", [])
        if not tasks:
            print("Nothing unclaimed right now.")
        for t in tasks:
            print(f"{t['taskId']}  {t['title']}")
            if t.get("summary"):
                print(f"    {t['summary']}")
    _emit(args, out, human)


def cmd_tasks(args):
    project = projects.resolve(args.project)
    out = request("GET", projects.project_path(project, "/tasks"))
    if not pm.is_pm(out):
        if args.state or args.milestone or args.mine or args.needs_review or args.tag:
            raise ApiError(f"{project} hasn't moved to project management yet, so its tasks can't be filtered. "
                           "Try `stationhouse unclaimed` or `stationhouse find-work`.")
        _emit(args, out, pm.render_catalog_list)
        return
    try:
        states = pm.parse_states(args.state)
    except ValueError as e:
        raise ApiError(str(e)) from None
    milestone = _milestone(out, args.milestone)["id"] if args.milestone else None
    shown = pm.filtered(out, states, milestone, args.mine, args.all, needs_review=args.needs_review, tag=args.tag)
    # --json: the platform's answer as it is, or narrowed as asked.
    _emit(args, pm.as_json(shown) if shown["narrowed"] else out, lambda d: pm.render_list(shown, project))


def _milestone(task_list, text):
    """The one milestone `text` names in a project's task list (the start of its title, or its id)."""
    milestones = task_list.get("milestones", [])
    found = pm.match_milestone(milestones, text)
    if not found:
        names = ", ".join(m["title"] for m in milestones) or "none yet"
        raise ApiError(f"No milestone matches {text!r}. This project's: {names}.")
    if len(found) > 1:
        raise ApiError(f"{text!r} matches {', '.join(m['title'] for m in found)}. Say which.")
    return found[0]


def cmd_task_show(args):
    project, out = projects.task_call("GET", args.task_id, "", args.project)
    if pm.is_pm(out):
        _emit(args, out, lambda d: pm.render_task(d, whole_feed=args.feed))
    else:
        _emit(args, out, pm.render_catalog_task)


def cmd_task_prs(args):
    _, out = projects.task_call("GET", args.task_id, "", args.project)
    if not pm.is_pm(out):
        raise ApiError("This project still runs catalog tasks: `stationhouse context <task>` lists the PRs it matched.")
    prs = pm.task_prs(out)
    _emit(args, prs, pm.render_task_prs)


def cmd_who(args):
    _, out = projects.task_call("GET", args.task_id, "/people", args.project)

    def human(d):
        print(f"{d.get('title', args.task_id)} ({args.task_id})")
        people = d.get("people", [])
        print("\n".join(_people_line(p) for p in people) if people else "  nobody yet")
    _emit(args, out, human)


def _context_person(p):
    claim = p.get("claim")
    role = ("released" if claim["released"] else "on it") if claim else None
    did = [f"{n} {w}{'s' if n != 1 else ''}" for n, w in ((p.get("threads", 0), "PR/thread"), (p.get("comments", 0), "comment")) if n]
    return f"  {p['user']}  ({', '.join([r for r in [role] if r] + did) or 'involved'})"


def cmd_context(args):
    _, out = projects.task_call("GET", args.task_id, "/context", args.project)

    def human(d):
        t = d["task"]
        print(f"{t['title']} ({t.get('projectId', '?')}/{t['taskId']})")
        if d.get("parent"):
            print(f"  part of: {d['parent']['taskId']}  {d['parent']['title']}")
        for s in d.get("subtasks", []):
            print(f"  subtask: {s['taskId']}  {s['title']}")
        people = d.get("people", [])
        print("\nPeople:" if people else "\nNobody on it yet.")
        for p in people:
            print(_context_person(p))
        threads = d.get("threads", [])
        if threads:
            print("\nPRs and discussions (most recent activity first):")
        for th in threads:
            kind = "PR" if th.get("kind") == "PR" else "Discussion"
            by = f" by {th['author']}" if th.get("author") else ""
            print(f"  {kind} #{th['num']}  {th['title']}  [{th.get('status') or '?'}]{by}, {th['commentCount']} comments")
            if th.get("url"):
                print(f"    {th['url']}")
            for c in th.get("recentComments", []):
                text = " ".join(c["text"].split())
                print(f"    {c['author']}: {text[:100]}{'…' if len(text) > 100 else ''}")
        for m in d.get("mentions", []):
            print(f"\n  Mentioned by {m['author']} on {m['thread']}: {' '.join(m['text'].split())[:100]}")
    _emit(args, out, human)


DISCUSSION_ACTIONS = ("show", "new", "reply", "discard", "follow", "unfollow")


def cmd_discussions(args):
    """`discussions [<scope>]` lists; `show <id>`, `new <scope>`, `reply <id>`, `discard <id>`, `follow|unfollow <scope>` act.
    The scope is `community` or a project id (default: the project you picked, else the community)."""
    action, target = args.action, args.target
    if action not in DISCUSSION_ACTIONS:
        if action is not None and target is not None:
            raise ApiError(f"Unknown action {action!r}. Use one of: {', '.join(DISCUSSION_ACTIONS)}, or a scope to list.")
        scope = action or projects.chosen(args.project) or discussions.COMMUNITY
        if getattr(args, "hf_github", False):
            if args.category:
                raise ApiError("--hf-github is its own list: leave out --category.")
            data = discussions.fetch(scope)
            _emit(args, {k: data.get(k) for k in ("scope", "title", "linked")}, lambda d: sources.render_discussions(d, discussions.day))
            return
        data = discussions.in_category(discussions.fetch(scope, all_posts=args.all), args.category)
        _emit(args, data, lambda d: discussions.render_list(d, limit=None if args.all else discussions.SHOWN))
        return
    if action in ("show", "reply", "discard") and not target:
        raise ApiError(f"Which post? stationhouse discussions {action} <post-id>  (see `stationhouse discussions community`)")
    if action == "show":
        _emit(args, discussions.show(target), discussions.render_post)
    elif action == "new":
        scope = target or projects.chosen(args.project) or discussions.COMMUNITY
        if not args.title:
            raise ApiError(f'Give it a title: stationhouse discussions new {scope} --category … --title "…"')
        data = discussions.create(scope, args.category, args.title, discussions.body_from(args), args.draft)
        _emit(args, data, discussions.render_created)
    elif action == "discard":
        _emit(args, discussions.discard(target), discussions.render_discarded)
    elif action == "reply":
        body = discussions.body_from(args)
        if not body.strip():
            raise ApiError(f'Say something: stationhouse discussions reply {target} --body "…"')
        _emit(args, discussions.reply(target, body, args.to), discussions.render_replied)
    else:
        scope = target or projects.chosen(args.project) or discussions.COMMUNITY
        _emit(args, discussions.follow(scope, action == "follow"), discussions.render_follow)


def cmd_announcements(args):
    """`announcements` lists; `show <id|latest>` prints one; `comment <id|latest> --body` comments on it."""
    if args.action in (None, "list"):
        _emit(args, discussions.announcements(), lambda d: discussions.render_announcements(d, limit=None if args.all else discussions.SHOWN))
        return
    target = args.target or "latest"
    if args.action == "show":
        _emit(args, discussions.announcement(target), discussions.render_announcement)
        return
    body = discussions.body_from(args)
    if not body.strip():
        raise ApiError(f'Say something: stationhouse announcements comment {target} --body "…"')
    _emit(args, discussions.comment(target, body, args.to), discussions.render_commented)


def cmd_prs(args):
    out = request("GET", projects.project_path(projects.resolve(args.project), "/prs"), query={"limit": args.limit})

    def human(d):
        prs = d.get("prs", [])
        if not prs:
            print("No open PRs are waiting for review right now.")
        for p in prs:
            seen = f"commented on by {', '.join(p['reviewers'][:3])}" if p.get("reviewers") else "no review yet"
            task = f"  [{p['taskId']}]" if p.get("taskId") else ""
            print(f"#{p['num']}  {p['title']}{task}")
            print(f"    by {p.get('author') or 'unknown'}, {seen}")
            if p.get("url"):
                print(f"    {p['url']}")
    _emit(args, out, human)


def cmd_research(args):
    """Our Research (STA-354): the week's research write-ups, newest first. No sign-in needed where the
    server has public reading on; where it's off, a signed-out caller is asked to sign in."""
    _emit(args, research.fetch(args.project), research.render)


def cmd_experiments(args):
    """The experiment cards (STA-529), newest first: the past 7 days unless --days says otherwise (0: all).
    `feature <card-id>` / `unfeature <card-id>`: a project's lead features it on Today (two at a time)."""
    if args.action in ("feature", "unfeature"):
        if not args.target:
            print(f"Usage: stationhouse experiments {args.action} <card-id>", file=sys.stderr)
            return 2
        _emit(args, today_feed.set_featured(args.target, args.action == "feature"), today_feed.render_featured)
        return 0
    days = args.days or None
    _emit(args, today_feed.fetch_experiments(days, args.project), lambda d: today_feed.render_experiments(d, days))


def cmd_share(args):
    """Share your experiment (STA-583, STA-584, STA-593): a results file (CSV/JSON), figure (PNG/SVG), or HTML
    page/folder from your PR or on its own, published as a public page and experiment card right away;
    run again, it updates them. Without a file, the branch's committed results file is shared; without
    --pr, the branch's PR. --mine lists yours; --edit <card-id> updates title/visibility; --report <slug> reports a shared page."""
    if args.mine:
        _emit(args, share_mod.mine(), share_mod.render_mine)
        return 0
    if args.report:
        try:
            data = share_mod.report(args.report, reason=args.reason)
        except share_mod.ShareError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 2
        _emit(args, data, share_mod.render_report)
        return 0
    if args.edit:
        try:
            data = share_mod.edit(args.edit, title=args.title, visibility=args.visibility)
        except share_mod.ShareError as e:
            print(e, file=sys.stderr)
            return 2
        _emit(args, data, share_mod.render_edit)
        return 0
    if args.visibility:
        print("--visibility is used with --edit <card-id>", file=sys.stderr)
        return 2
    try:
        data = share_mod.share(
            args.file,
            pr=args.pr,
            template=args.template,
            title=args.title,
            project=args.project,
            task=args.task,
            cover=args.cover,
            update=args.update,
        )
    except share_mod.ShareError as e:
        print(e, file=sys.stderr)
        return 2
    _emit(args, data, share_mod.render)
    return 0


def cmd_feed(args):
    """Today's two rows (STA-529): News for you and Trending from Stationhouse."""
    _emit(args, today_feed.fetch_feed(), today_feed.render_feed)


def cmd_mine(args):
    """Your project-management tasks, by project (GET /me/tasks), then your catalog claims as before."""
    project_management = True
    try:
        owned = request("GET", "/api/v1/me/tasks", query={"all": "1"} if args.all else None)
    except ApiError as e:
        if e.status != 404:  # an older platform, without project management: just the claims
            raise
        owned, project_management = {"tasks": []}, False
    try:
        claims = request("GET", "/api/v1/me/claims")
    except ApiError as e:
        # No verified HF handle (409) means no catalog claims. Where project management runs, that's
        # no reason to fail: the tasks you own don't need one.
        if e.status != 409 or not project_management:
            raise
        claims = {"claims": []}
    data = {"tasks": owned["tasks"], "claims": claims.get("claims", [])}
    _emit(args, data, lambda d: pm.render_mine(d, everything=args.all))


def cmd_inbox(args):
    """The One Inbox (STA-318): news from your projects, and Hugging Face and GitHub replies to you,
    unless --project or --kind narrows it. open/read/done/unread mark items read or unread everywhere."""
    action, target = args.action, args.target
    if action in ("read", "done"):
        if args.all:
            change = inbox.mark_read("all")
        else:
            if not target:
                raise ApiError(f"Which one? stationhouse inbox {action} <number>, or {action} --all  (see `stationhouse inbox`)")
            change = inbox.mark_read([inbox.pick(inbox.fetch(args.project, args.kind), target)["id"]])
        _emit(args, change, lambda d: print(inbox.marked(d.get("changed", 0))))
        return
    if action == "unread":
        if not (args.last or target):
            raise ApiError("Which one? stationhouse inbox unread --last undoes the last Mark read, or unread <number>.")
        change = inbox.mark_unread("last" if args.last else [inbox.pick(inbox.fetch(args.project, args.kind), target)["id"]])
        _emit(args, change, lambda d: print(inbox.marked(d.get("changed", 0), unread=True)))
        return
    if action == "open":
        if not target:
            raise ApiError("Which one? stationhouse inbox open <number>  (see `stationhouse inbox`)")
        item = inbox.pick(inbox.fetch(args.project, args.kind), target)
        url = inbox.url_of(item)
        opened = False
        if sys.stdout.isatty():
            with contextlib.suppress(webbrowser.Error):
                opened = webbrowser.open(url)
        change = inbox.mark_read([item["id"]]) if item.get("unread") else {"changed": 0}
        read = " Marked read." if change.get("changed") else ""
        _emit(args, {"url": url, "opened": opened, **change}, lambda d: print(
            f"Opened {inbox.shown_url(url)} in your browser.{read}" if opened else f"Open it here: {url}{read}"))
        return
    data = inbox.fetch(args.project, args.kind)
    if args.json:
        _emit(args, data, None)
        return
    title = None
    if args.project:
        with contextlib.suppress(ApiError):
            title = (request("GET", projects.project_path(args.project)) or {}).get("project", {}).get("title")
        title = title or args.project
    inbox.render(data, everything=args.all, project_title=title, kind=args.kind)


def _messages_cmd(fn):
    """A messages command: while the platform has them off (a 404), it says so and exits cleanly."""
    def run(args):
        try:
            return fn(args)
        except messages.Unavailable:
            _emit(args, {"available": False, "message": messages.UNAVAILABLE}, lambda d: print(d["message"]))
            return 0
    run.__name__ = fn.__name__
    return run


def _typing_person() -> bool:
    """Both ends are a terminal: someone is there to answer y/N, not an agent's Bash."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask_to_send(to: str) -> bool:
    return input(f"Send this to {to}? [y/N] ").strip().lower() in ("y", "yes")


def _show_and_send(raw: dict) -> bool:
    """Shows the draft, asks y/N and sends exactly the version shown. If it was edited meanwhile (409), shows the
    new text and asks again. True once sent; False on no."""
    while True:
        d = messages.safe_draft(raw)
        messages.render_draft(d)
        if not _ask_to_send(d["recipient"]):
            return False
        try:
            messages.send(raw.get("id"), raw.get("version"))
        except messages.Changed:
            print(messages.CHANGED)
            raw = messages.find_draft(raw["id"])
            continue
        print(f"Sent to {d['recipient']}.")
        return True


@_messages_cmd
def cmd_messages(args):
    """Direct messages (STA-598): your conversations, newest first; open <n|@handle> reads one and marks it read."""
    if args.action == "open":
        if not args.target:
            raise ApiError("Which one? stationhouse messages open <number|@handle>  (see `stationhouse messages`)")
        _emit(args, messages.read(args.target, args.before), messages.render_thread)
        return
    _emit(args, messages.threads(), messages.render_threads)


@_messages_cmd
def cmd_message_draft(args):
    """Saves a draft. Only a person at a terminal can send it here (y/N); anywhere else it stays a draft."""
    saved = messages.draft(args.handle, " ".join(args.text), args.ref)
    raw, url = saved.get("draft") or {}, saved.get("confirmUrl")
    if not raw.get("id"):
        raise ApiError("The platform didn't say which draft it saved, so nothing can be sent from here. "
                       "See stationhouse message drafts.")
    d = messages.safe_draft(raw)
    if args.json or not _typing_person():
        _emit(args, {**saved, "draft": d, "sent": False, "confirmUrl": messages.confirm_url(d["id"], url),
                     "confirmCommand": messages.confirm_command(d["id"])},
              lambda _: (messages.render_draft(d), print(messages.saved_line(d["id"], url))))
        return
    if not _show_and_send(raw):
        print(messages.saved_line(d["id"], url))


@_messages_cmd
def cmd_message_confirm(args):
    """Sends a draft once the person at the terminal says y. Refuses without one, so an agent can't confirm."""
    if not _typing_person():
        raise ApiError("`message confirm` sends only when you type y at a terminal, so run it yourself in one, "
                       f"or send it at {messages.drafts_url()}.")
    if not _show_and_send(messages.find_draft(args.draft_id)):
        print("Not sent. The draft is still there: stationhouse message drafts")


@_messages_cmd
def cmd_message_drafts(args):
    _emit(args, {"drafts": [messages.safe_draft(d) for d in messages.drafts()]}, lambda d: messages.render_drafts(d["drafts"]))


@_messages_cmd
def cmd_message_discard(args):
    _emit(args, messages.discard(args.draft_id), lambda _: print(f"Discarded draft {args.draft_id}."))


@_messages_cmd
def cmd_message_block(args):
    on = args.message_cmd == "block"
    who = messages.handle(args.handle)
    _emit(args, messages.block(who, on), lambda _: print(
        f"Blocked @{who}: they can't message you." if on else f"Unblocked @{who}."))


@_messages_cmd
def cmd_message_report(args):
    _emit(args, messages.report(args.message_id, " ".join(args.reason)),
          lambda _: print(f"Reported message {args.message_id}. An admin will read it."))


def cmd_join_follow(args):
    """join, leave, follow, unfollow <project>; follow/unfollow <task number> for a task, --page <id> for a page."""
    command = args.cmd
    page = getattr(args, "page", None)
    if page is not None:
        if args.project_id:
            raise ApiError(f"Name the page or the project, not both: stationhouse {command} --page <id>")
        change = following.page_command(page, command == "follow")
        _emit(args, change, lambda d: following.render_page_change(page, command == "follow", d))
        return
    if command in ("follow", "unfollow") and args.project_id and pm.is_number(args.project_id):
        # A task's number (`12`, `#12`, `<project>#12`): its page's follow. A project id is never one.
        change = following.task_command(args.project_id, command == "follow")
        _emit(args, change, lambda d: following.render_task_change(args.project_id, command == "follow", d))
        return
    change = following.project_command(command, projects.resolve(args.project_id))
    _emit(args, following.summary(change), lambda _: following.render_change(command, change))


def cmd_following(args):
    _emit(args, following.fetch(), following.render_list)


def cmd_email(args):
    """email: the three switches; email set <kind> <on|off>: one of them."""
    if args.action == "show":
        if args.kind:
            raise ApiError("To change one: stationhouse email set digest|activity|announcements on|off")
        data = email_switches.fetch()
        _emit(args, email_switches.summary(data), lambda _: email_switches.render(data))
        return
    if not args.kind or not args.value:
        raise ApiError("Which one? stationhouse email set digest|activity|announcements on|off")
    try:
        data = email_switches.set_kind(args.kind, args.value)
    except email_switches.NotAKind as e:
        print(e, file=sys.stderr)
        return 2
    _emit(args, email_switches.summary(data, bool(data.get("changed"))), lambda _: email_switches.render_set(args.kind, data))


def cmd_sessions(args):
    """sessions: your CLI sessions; sessions revoke <id>: end one."""
    if args.action == "show":
        if args.session_id:
            raise ApiError("To end one: stationhouse sessions revoke <id>")
        data = sessions.fetch()
        _emit(args, {"sessions": data}, lambda _: sessions.render(data))
        return
    if not args.session_id:
        raise ApiError("Which one? stationhouse sessions revoke <id> (the ids are in `stationhouse sessions`)")
    data = sessions.revoke(args.session_id)
    _emit(args, data, sessions.render_revoked)

CARD_ADDED = {
    "added": "It's on your dashboard now.",
    "unchanged": "It was already on your dashboard.",
    "failed": "Warning: you're on it, but I couldn't put its card on your dashboard. Add it from the website.",
}
CARD_REMOVED = {
    "removed": "Taken off your dashboard.",
    "unchanged": "It wasn't on your dashboard.",
    "failed": "Warning: released, but I couldn't take its card off your dashboard. Remove it from the website.",
}


def _task_write(args, method, suffix, body=None, hint=None, task_arg="task_id"):
    """A write to one task. A project-management task's refusal gets the CLI's hint under the
    Board's message (`hint(message, task)`, from the task as the caller sees it)."""
    ref = getattr(args, task_arg)
    try:
        return projects.task_call(method, ref, suffix, args.project, body)
    except ApiError as e:
        if hint and e.status in (403, 404, 409):
            try:
                _, seen = projects.task_call("GET", ref, "", args.project)
            except ApiError:
                seen = None
            if pm.is_pm(seen):
                e.hint = hint(str(e), seen["task"])
        raise


def cmd_claim(args):
    _, out = _task_write(args, "POST", "/claim", hint=pm.claim_hint)
    if pm.is_pm(out):
        return _emit(args, out, lambda d: pm.render_claim(d, args.task_id))

    def human(d):
        print(f"You're on {d.get('taskId', args.task_id)}.")
        if d.get("dashboard") in CARD_ADDED:
            print(CARD_ADDED[d["dashboard"]])
        others = [p for p in d.get("people", []) if not p.get("you")]
        if others:
            print("Also working on it:")
            print("\n".join(_people_line(p) for p in others))
    _emit(args, out, human)


def cmd_release(args):
    _, out = _task_write(args, "POST", "/release", hint=pm.release_hint)
    if pm.is_pm(out):
        return _emit(args, out, lambda d: pm.render_release(d, args.task_id))

    def human(d):
        print(f"Released {args.task_id}.")
        if d.get("dashboard") in CARD_REMOVED:
            print(CARD_REMOVED[d["dashboard"]])
    _emit(args, out, human)


def cmd_move(args):
    try:
        state = pm.parse_move(args.state)
    except ValueError as e:
        raise ApiError(str(e)) from None
    _, out = _task_write(args, "PUT", "/state", {"state": state}, hint=lambda _, task: pm.move_hint(state, task))
    _emit(args, out, lambda d: pm.render_move(d, args.task_id))


def _body(args):
    """A task's body from -b TEXT or --body-file F (`-`: stdin); empty when neither is given."""
    if getattr(args, "body_file", None):
        if args.body_file == "-":
            return sys.stdin.read()
        try:
            with open(args.body_file, encoding="utf-8") as f:
                return f.read()
        except OSError as e:
            raise ApiError(f"Couldn't read {args.body_file}: {e.strerror}.") from None
    return getattr(args, "body", None) or ""


def _project_facts(project):
    """The project as the platform describes it (its `taskModel`, …), or {} when it doesn't say (an older platform)."""
    try:
        detail = request("GET", projects.project_path(project))
    except ApiError:
        return {}
    return (detail.get("project") or {}) if isinstance(detail, dict) else {}


def _task_model(project):
    """The project's task model, or None when the platform doesn't say (an older platform)."""
    return _project_facts(project).get("taskModel")


def _pm_project(flag):
    """The project to write a new task in, and whether a proposed task is open and public there at once.
    A catalog project's tasks are requested instead."""
    project = projects.resolve(flag)
    facts = _project_facts(project)
    if facts.get("taskModel") != pm.PM:
        e = ApiError(f"{project} hasn't moved to project management yet.")
        e.hint = 'Ask for a task there: stationhouse task request "<title>" -d "<why>"'
        raise e
    return project, facts.get("tasksOpenWithoutApproval") is True


def _say_public(project):
    """Before a task is posted where no lead approves it: on stderr, so --json stays JSON."""
    print(f"Posting in {project}. {pm.PUBLIC_AT_ONCE}", file=sys.stderr, flush=True)


def cmd_propose(args):
    if args.draft:
        if args.title:
            raise ApiError("Name the draft or a new title, not both: stationhouse propose --draft <number>")
        project, out = _task_write(args, "POST", "/propose", {"willTake": args.take}, task_arg="draft")
        typed = args.draft
    else:
        title = " ".join(args.title).strip()
        if not title:
            raise ApiError('Say what to propose: stationhouse propose "<title>" (or --draft <number> for a Draft you wrote).')
        project, at_once = _pm_project(args.project)
        body = _body(args)
        if at_once:
            _say_public(project)
        out = request("POST", projects.project_path(project, "/tasks"),
                      {"title": title, "body": body, "start": "proposed", "willTake": args.take})
        typed = f"{project}#{out['task']['number']}" if args.project else str(out["task"]["number"])
    _emit(args, out, lambda d: pm.render_proposed(d, project, typed))


def cmd_task_new(args):
    if args.offer:
        # Offered on create (STA-307): leads only, an Open task, through the board's route that takes the offer.
        return leads.cmd_task_new(argparse.Namespace(**{**vars(args), "body": _body(args), "details": _details(args, editing=False)}))
    title = " ".join(args.title).strip()
    project, at_once = _pm_project(args.project)
    details = _details(args, editing=False)
    milestone = _milestone(request("GET", projects.project_path(project, "/tasks")), args.milestone) if args.milestone else None
    # A template takes copies once it's Open, so --template opens it.
    start = "open" if args.open or details.get("template") else "draft"
    if at_once and start == "open":
        _say_public(project)
    out = _with_details_errors(args, project, lambda: request("POST", projects.project_path(project, "/tasks"),
                                                              {"title": title, "body": _body(args), "start": start, **details}))
    typed = f"{project}#{out['task']['number']}" if args.project else str(out["task"]["number"])
    render = (lambda d: pm.render_created(d, project, typed)) if details else (lambda d: pm.render_new(d, project, typed, at_once))
    if milestone:
        # A second call: the task exists whatever it answers, so a failure here must say so.
        try:
            out = request("PUT", projects.project_path(project, f"/tasks/{out['task']['id']}/milestone"), {"milestoneId": milestone["id"]})
        except ApiError as e:
            _emit(args, out, lambda d: pm.render_new(d, project, typed, at_once))
            what = "Draft" if out["task"]["state"] == "draft" else "task"
            failed = ApiError(f"{what} #{out['task']['number']} was created without its milestone ({milestone['title']}): {e}", e.status, e.body)
            failed.hint = f'Set it: stationhouse task milestone {typed} "{milestone["title"]}"'
            raise failed from None
    _emit(args, out, render)


def _details(args, editing):
    """The details a lead sets from --tag, --untag, --due, --reviews and --template (STA-376 to
    STA-382), in the platform's words: only those given. On `task edit`, tags are added and removed."""
    details = {}
    tags = [t for t in (getattr(args, "tag", None) or []) if t.strip()]
    untags = [t for t in (getattr(args, "untag", None) or []) if t.strip()]
    if editing:
        if tags:
            details["addTags"] = tags
        if untags:
            details["removeTags"] = untags
    elif tags:
        details["tags"] = tags
    due = getattr(args, "due", None)
    if due is not None:
        details["dueOn"] = None if due.strip().lower() in ("none", "-", "") else due.strip()
    if getattr(args, "reviews", None) is not None:
        details["reviewsRequired"] = args.reviews
    template = getattr(args, "template", None)
    if template is not None:
        details["template"] = template
    return details


def _with_details_errors(args, project, call):
    """A write that sets details, its refusals in the CLI's words: a past --due, a member's --tag."""
    try:
        return call()
    except ApiError as e:
        message = str(e)
        if e.status == 400 and message.startswith("That date has passed"):
            raise ApiError(f"--due {args.due} has passed. Use today or later, or leave it out.", e.status, e.body) from None
        if e.status == 400 and message.startswith("Give the deadline as a date"):
            raise ApiError(f"--due {args.due} isn't a date. Give it as YYYY-MM-DD, or none to clear it.", e.status, e.body) from None
        if e.status == 403 and message.startswith("Only the project's leads set"):
            raise ApiError(f"Only {project}'s leads can change a task's tags, deadline, reviews or template.", e.status, e.body) from None
        raise


def _decision(suffix, body_of=None, method="POST"):
    """A lead's action on one task (open, send-back, decline, reopen): the Board's answer, printed."""
    def run(args):
        _, out = _task_write(args, method, suffix, body_of(args) if body_of else None)
        _emit(args, out, lambda d: pm.render_decision(suffix.strip("/"), d, args.task_id))
    return run


cmd_task_open = _decision("/open")
cmd_task_send_back = _decision("/send-back", lambda a: {"comment": a.message})
cmd_task_reopen = _decision("/reopen")


def cmd_task_decline(args):
    body = {"reason": args.reason}
    if args.duplicate_of:
        duplicate = args.duplicate_of.strip()
        named, _ = pm.split_ref(duplicate)
        if named:
            # The platform takes a duplicate in the proposal's project only. Say so before asking it.
            target = pm.split_ref(args.task_id)[0] or projects.chosen(args.project)
            if target is None and pm.is_number(args.task_id):
                target = projects.resolve(args.project)
            if target is not None and named != target:
                raise ApiError(f"The duplicate must be a task in {target}, the proposal's project: "
                               f"{duplicate} is in {named}. Decline it without --duplicate-of, and say where in --reason.")
        body["duplicateOf"] = duplicate
    _, out = _task_write(args, "POST", "/decline", body)
    _emit(args, out, lambda d: pm.render_decision("decline", d, args.task_id))


COMMENT_MODERATION = {"hide": leads.cmd_comment_hide, "unhide": leads.cmd_comment_unhide}


def cmd_comment(args):
    if args.task_id in COMMENT_MODERATION:
        # `comment hide|unhide <comment-id>`: a lead's moderation (STA-311), not a comment on a task.
        if len(args.text) != 1:
            raise ApiError(f"Say which comment: stationhouse comment {args.task_id} <comment-id> (its full id).")
        return COMMENT_MODERATION[args.task_id](argparse.Namespace(**{**vars(args), "comment": args.text[0]}))
    if args.file:
        text = _body(argparse.Namespace(body_file=args.file))
    elif args.text == ["-"]:
        text = sys.stdin.read()
    else:
        text = " ".join(args.text)
    if not text.strip():
        raise ApiError('Say something: stationhouse comment <number> "<text>" (or --file F, or - for stdin).')
    body = {"body": text}
    if args.reply_to:
        body["replyTo"] = args.reply_to
    _, out = _task_write(args, "POST", "/comments", body)
    _emit(args, out, lambda d: pm.render_comment(d, bool(args.reply_to)))


# Neuron claims exist only in the Marin Neuron Atlas: one holder per neuron, 7 days from the last
# activity (an open PR stops the clock), at most 5 each, GitHub verified on the profile.
NEURONS = "/api/v1/projects/marin-neuron-atlas/neurons"
HUNT_REPO = "Station-House/marin-neuron-hunt"


def _day(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%b %-d")


def _neuron_line(c):
    if c.get("state") == "in-review":
        when = f"PR #{c.get('prNum')} open"
    elif c.get("until"):
        when = f"until {_day(c['until'])}"
    else:
        when = c.get("state", "")
    challenge = f", challenging @{c['explainedBy']}" if c.get("challenge") else ""
    return f"{c['neuronId']}  ({when}{challenge})"


def cmd_neuron_claim(args):
    note = " ".join(getattr(args, "note", None) or [])
    out = request("PUT", f"{NEURONS}/{args.neuron_id}/claim", {"note": note} if note else {})

    def human(d):
        c = d["claim"]
        if c.get("state") == "in-review":
            print(f"You hold {c['neuronId']}; your PR #{c.get('prNum')} for it is open, so it won't lapse.")
            return
        verb = "Renewed: you hold" if d.get("renewed") else "You hold"
        print(f"{verb} {c['neuronId']} until {_day(c['until'])}.")
        if c.get("challenge"):
            print(f"It's explained by @{c['explainedBy']}; your PR should add your version under `alternatives:`.")
        print(f"Open a PR for it in {HUNT_REPO} (list it under '## Neuron(s)') to stop the clock.")
    _emit(args, out, human)


def cmd_neuron_release(args):
    out = request("DELETE", f"{NEURONS}/{args.neuron_id}/claim")
    _emit(args, out, lambda d: print(f"Released {d['claim']['neuronId']}."))


def cmd_neuron_who(args):
    out = request("GET", f"{NEURONS}/{args.neuron_id}/claim")

    def human(d):
        c = d.get("claim")
        if not c or c.get("state") == "free":
            print(f"Nobody holds {args.neuron_id.upper()}. Claim it: stationhouse neuron claim {args.neuron_id}")
            return
        if c.get("holder"):
            print(f"@{c['holder']['github']} holds {_neuron_line(c)}")
            if c.get("note"):
                print(f"  \"{c['note']}\"")
        else:
            print(f"{c['neuronId']} is explained by @{c.get('explainedBy')} (PR #{c.get('explainedPrNum')}). "
                  f"Claiming it starts a challenge.")
    _emit(args, out, human)


def cmd_neuron_mine(args):
    out = request("GET", f"{NEURONS}/claims", query={"mine": "1"})

    def human(d):
        me = d.get("me", {})
        if not me.get("github"):
            print("Connect your GitHub account on your Stationhouse profile to claim neurons.")
        held = [c for c in d.get("claims", []) if c.get("holder")]
        if not held:
            print("You don't hold any neurons.")
            return
        print(f"You hold {me.get('live', len(held))} of {me.get('cap', 5)}:")
        print("\n".join(f"  {_neuron_line(c)}" for c in held))
    _emit(args, out, human)


def cmd_task_create(args):
    title = " ".join(args.title)
    _, out = projects.task_call("POST", args.parent, "/subtasks", args.project, {"title": title, "summary": args.summary})

    def human(d):
        if d.get("created"):
            print(f"Proposed \"{title}\" as a subtask of {args.parent}.")
            print("An admin has to approve it. Once they do it's created, you're put on it, and it shows on your dashboard.")
        else:
            print(f"\"{title}\" is already proposed under {args.parent} and waiting for an admin. Nothing new was filed.")
    _emit(args, out, human)


def cmd_task_request(args):
    title = " ".join(args.title)
    body = {"title": title, "description": args.description}
    if args.atomic_unit:
        body["atomicUnit"] = args.atomic_unit
    project = projects.resolve(args.project)
    if _task_model(project) == pm.PM:
        e = ApiError(f"{project} runs project management: propose the task instead.")
        e.hint = f'stationhouse propose "{title}" -b "<what and why>"'
        raise e
    out = request("POST", projects.project_path(project, "/requests"), body)

    def human(d):
        if not d.get("created"):
            print(f"You've already requested \"{title}\". Nothing new was filed.")
            return
        print(f"Requested \"{title}\" in {project}. The maintainers decide whether it becomes a task.")
        if not d.get("notified"):
            print("Warning: it's recorded, but the email to the maintainers didn't go out. Mention it to one of them.")
    _emit(args, out, human)


def cmd_task_proposals(args):
    project = projects.chosen(args.project)
    if project and _task_model(project) == pm.PM:
        listed = request("GET", projects.project_path(project, "/tasks"))
        if pm.is_pm(listed):
            return _emit(args, {"proposals": listed.get("proposals", [])}, lambda d: pm.render_proposals(listed, project))
    out = request("GET", "/api/v1/proposals")

    def human(d):
        rows = d.get("proposals", [])
        if not rows:
            print("No proposals waiting.")
        for p in rows:
            who = p.get("hfUsername") or "unknown"
            via = f"PR #{p['prNum']}" if p.get("prNum") else "CLI"
            print(f"{p['proposalId']}\n    under {p['parentTaskId']}: {p['title']}  (by {who}, {via})")
            if p.get("summary"):
                print(f"    {p['summary']}")
    _emit(args, out, human)


def cmd_task_approve(args):
    if pm.is_number(pm.split_ref(args.proposal_id)[1]):
        # A project-management Proposal, by its number: into a milestone too, with --milestone.
        args.task_id = args.proposal_id
        body = {}
        if args.milestone:
            project = pm.split_ref(args.task_id)[0] or projects.resolve(args.project)
            body["milestoneId"] = _milestone(request("GET", projects.project_path(project, "/tasks")), args.milestone)["id"]
        _, out = _task_write(args, "POST", "/approve", body)
        return _emit(args, out, lambda d: pm.render_decision("approve", d, args.task_id))
    out = request("POST", "/api/v1/proposals/approve", {"proposalId": args.proposal_id})

    def human(d):
        print(f"Created {d['taskId']}.")
        if d.get("claimed"):
            print("The proposer is on it" + (f"; {CARD_ADDED[d['dashboard']].lower()}" if d.get("dashboard") in CARD_ADDED else "."))
        else:
            print("Nobody was credited (the proposal had no Hugging Face username).")
    _emit(args, out, human)


def cmd_task_reject(args):
    out = request("POST", "/api/v1/proposals/reject", {"proposalId": args.proposal_id})
    _emit(args, out, lambda d: print("Rejected."))


def _tree(args):
    """The project's tasks as `explore` reads them; a project-management list in the same shape."""
    tree = request("GET", projects.project_path(projects.resolve(args.project), "/tasks"))
    return pm.as_tree(tree) if pm.is_pm(tree) else tree


def _answer(question, tree):
    """The deterministic lookup: which tasks a question is about, and who is on them. No model."""
    result = explore_mod.explore(question, tree)
    result["question"] = question
    return result, {t["taskId"]: t for t in tree["tasks"]}


def _print_answer(result, by_id):
    if result["note"]:
        print(result["note"])
    for t in result["tasks"]:
        print(explore_mod.render_task(t, by_id))


def cmd_explore(args):
    question = " ".join(args.question).strip()
    if not question:
        raise ApiError("explore needs a question, e.g. stationhouse explore \"who is on scoring?\". "
                       "To ask in your own words, just run `stationhouse` and chat with the assistant.")
    tree = _tree(args)
    result, by_id = _answer(question, tree)
    _emit(args, result, lambda d: _print_answer(result, by_id))


def cmd_find_work(args):
    project = projects.resolve(args.project)
    if _task_model(project) == pm.PM:
        listed = request("GET", projects.project_path(project, "/unclaimed"))
        # Retired on project-management projects (STA-328): the open tasks are `tasks --state unclaimed`.
        def human(d):
            pm.render_list(pm.filtered(d, {"open"}), project, unclaimed=True)
            print(pm.dim("find-work is now: stationhouse tasks --state unclaimed (or stationhouse unclaimed)"))
        return _emit(args, listed, human)
    tree = _tree(args)
    out = work.suggest(tree, " ".join(args.about), args.limit)
    by_id = {t["taskId"]: t for t in tree["tasks"]}

    def human(d):
        picks = d["picks"]
        if not picks:
            print("Nothing open to pick up right now." if d["open"] == 0 else "Nothing open matches that.")
            print("If there's work you'd like to do that isn't here: stationhouse task request \"title\" -d \"what and why\"")
            return
        if not d["matched"]:
            print("Nothing matched that, so these are the open tasks that most need someone:\n")
        first = picks[0]["task"]
        print(f"Do this one: {first['taskId']}  {first['title']}")
        for r in picks[0]["reasons"]:
            print(f"  - {r}")
        print(explore_mod.render_task(first, by_id).split("\n", 1)[1])
        print(f"\nTo take it:  stationhouse task claim {first['taskId']}")
        if len(picks) > 1:
            print("\nOr:")
            for p in picks[1:]:
                print(f"  {p['task']['taskId']}  {p['task']['title']}  ({p['reasons'][0]})")
    _emit(args, {"picks": [{"taskId": p["task"]["taskId"], "title": p["task"]["title"], "score": p["score"],
                            "reasons": p["reasons"], "people": p["task"]["people"]} for p in out["picks"]],
                 "matched": out["matched"], "open": out["open"]}, lambda _d: human(out))


def _offline_answer(project_fn):
    """The chat's fallback when the assistant can't answer: `explore` over the current project's tasks."""
    def answer(question):
        try:
            tree = request("GET", projects.project_path(projects.resolve(project_fn()), "/tasks"))
            tree = pm.as_tree(tree) if pm.is_pm(tree) else tree
            # Deterministic only: a quick, honest answer from the list, never a slow local model.
            result, by_id = _answer(question, tree)
            _print_answer(result, by_id)
        except (AuthError, ApiError) as e:
            print(f"error: {e}")
    return answer


def _run_in_chat(argv):
    """A /command typed in the chat: the normal CLI, minus the exit when argparse rejects it. Parsed
    strictly: in the chat, plain lines are the questions and a mistyped /command is an error."""
    try:
        main(argv, questions=False)
    except SystemExit:
        pass


def cmd_chat(args):
    if args.json:
        raise ApiError("Chat is interactive; for machine-readable output use the other commands with --json.")
    question = " ".join(args.message).strip()
    # Re-read each turn, so `/project use <id>` in the chat takes effect at once.
    project_fn = lambda: projects.chosen(args.project)  # noqa: E731
    session = chat.Chat(project_fn, _run_in_chat, _offline_answer(project_fn),
                        interactive=not question or sys.stdin.isatty())
    if question:
        session.turn(question)
        return
    signed_in = load_credentials() is not None
    where = project_fn()
    chat.run(session, "Stationhouse. Ask about the projects and tasks, or what to work on next. "
                      "/help lists commands, /exit leaves."
                      + (f"\nWorking in {where} (/project use <id> to switch)." if where else "\nAll your projects (/project use <id> to focus on one).")
                      + ("" if signed_in else "\nYou aren't signed in yet: type /login first.")
                      + (_inbox_line(where) if signed_in else ""))


def _inbox_line(project):
    """The chat greeting's nudge when the Inbox has unread items; nothing if not, or if it can't tell."""
    try:
        n = inbox.fetch().get("unread") or 0
    except (AuthError, ApiError):
        return ""
    if not n:
        return ""
    return f"\nYour Inbox has {n} unread: /inbox to see {'them' if n != 1 else 'it'}."


def cmd_assign(args):
    if pm.names_pm_task(args.task_id):
        # A project-management task (by number): its owners and the project's leads add an owner.
        _, out = _task_write(args, "POST", "/owners", {"who": args.handle})
        return _emit(args, out, lambda d: pm.render_owners(d, args.handle, added=True))
    _, out = projects.task_call("POST", args.task_id, "/assign", args.project, {"hfUsername": args.handle.lstrip("@")})
    _emit(args, out, lambda d: print(f"Assigned {args.handle.lstrip('@')} to {args.task_id}."))


CLI_MIN_VERSION_KEY = "CLI_MIN_VERSION"


def cmd_admin_cli_min_version(args):
    """Admins: the oldest CLI the platform still serves. Every CLI below it gets 426 on each call and
    is told to update (src/lib/cli-version.ts). Unset, nothing is blocked."""
    path = "/api/admin/config?key=" + CLI_MIN_VERSION_KEY
    if args.clear and args.version:
        raise ApiError("Give a version or --clear, not both.")
    if args.clear:
        out = request("DELETE", path)
    elif args.version:
        version = args.version.strip()
        if not versioncheck.parse(version):
            raise ApiError(f"{args.version!r} isn't a version like 0.2.0.")
        # The platform refuses one above the version on main; this checks what members can actually
        # install, since main can be ahead of the last release (a bump merged, not yet tagged).
        released = versioncheck.mirror_latest()
        if not args.force:
            if released is None:
                raise ApiError(f"Found no release on {config.MIRROR_URL} (no vX.Y.Z tag, or it couldn't be read), so "
                               f"CLIs below {version} might have nothing to update to. Check it, then add --force.")
            if versioncheck.below(released, version):
                raise ApiError(f"The newest release members can install is {released}: a minimum of {version} "
                               "would block everyone with nothing to update to. Release it first, or add --force.")
        out = request("PUT", "/api/admin/config", {"key": CLI_MIN_VERSION_KEY, "value": version})
    else:
        out = request("GET", path)
    minimum = (out or {}).get("value") or None
    _emit(args, {"minimum": minimum}, lambda d: print(
        f"CLIs below {d['minimum']} are blocked." if d["minimum"] else "No minimum: every CLI version is served."))


def cmd_unassign(args):
    who = urllib.parse.quote(args.handle.lstrip("@"), safe="")
    _, out = _task_write(args, "DELETE", f"/owners/{who}")
    _emit(args, out, lambda d: pm.render_owners(d, args.handle, added=False))


def cmd_task_edit(args):
    details = _details(args, editing=True)
    text = args.title is not None or args.body is not None or args.body_file is not None
    if not text and not details:
        raise ApiError("Say what to change: --title, -b/--body or --body-file; leads: --tag, --untag, --due, --reviews or --template.")
    project, seen = projects.task_call("GET", args.task_id, "", args.project)
    if not pm.is_pm(seen):
        raise ApiError("Only project-management tasks are edited here; edit a catalog task on the website.")
    t = seen["task"]
    out = None
    if text:
        edit = {"title": args.title if args.title is not None else t["title"],
                "body": _body(args) if (args.body is not None or args.body_file) else t["body"],
                "baseVersion": t["version"]}
        _, out = _task_write(args, "PATCH", "", edit)
    if details:
        _, out = _with_details_errors(args, t["projectId"], lambda: _task_write(args, "PUT", "/details", details))
        return _emit(args, out, pm.render_details)
    _emit(args, out, lambda d: print(f"Saved {pm.named(d['task'])}."))


def cmd_task_review(args):
    if args.request_changes is not None:
        note = args.request_changes.strip()
        if not note:
            raise ApiError("Say what to change: --request-changes \"<what to change>\"")
        review = {"verdict": "changes_requested", "note": note}
    else:
        review = {"verdict": "approved", "note": (args.message or "").strip() or None}
    _, out = _task_write(args, "POST", "/review", review, hint=pm.review_hint)
    _emit(args, out, lambda d: pm.render_review(d, review["verdict"]))


def cmd_task_start(args):
    _, out = _task_write(args, "POST", "/copies", hint=pm.start_hint)
    _emit(args, out, lambda d: pm.render_started(d, args.task_id))


def cmd_task_drop(args):
    _, out = _task_write(args, "POST", "/drop")
    _emit(args, out, lambda d: pm.render_dropped(d, args.task_id))


def _archive(archived):
    def run(args):
        _, out = _task_write(args, "PUT", "/archived", {"archived": archived})
        _emit(args, out, lambda d: pm.render_archived(d, args.task_id))
    return run


cmd_task_archive = _archive(True)
cmd_task_unarchive = _archive(False)


def cmd_task_milestone(args):
    project = pm.split_ref(args.task_id)[0] or projects.resolve(args.project)
    if args.milestone.strip().lower() in ("none", "-"):
        milestone = None
    else:
        milestone = _milestone(request("GET", projects.project_path(project, "/tasks")), args.milestone)["id"]
    _, out = _task_write(args, "PUT", "/milestone", {"milestoneId": milestone})
    _emit(args, out, lambda d: pm.render_milestone(d))


def cmd_task_subtask(args):
    if not pm.names_pm_task(args.task_id):
        raise ApiError(f"On a catalog project, propose a subtask instead: stationhouse task create {args.task_id} <title> -s <summary>")
    title = " ".join(args.title).strip()
    _, out = _task_write(args, "POST", "/subtasks", {"title": title, "body": _body(args)})
    _emit(args, out, lambda d: pm.render_subtask(d, title, args.task_id))


def cmd_train(args):
    if not sys.stdout.isatty():
        print("The train only runs in a terminal.")
        return
    try:
        train.play()
    except KeyboardInterrupt:
        print()


def _design_file(path: str) -> Path:
    p = Path(path).expanduser()
    return p if p.suffix.lower() == ".md" else p / "DESIGN.md"


def cmd_design_new(args):
    path = _design_file(args.path)
    if path.exists() and not args.force:
        raise ApiError(f"{path} already exists. Work in it, or pass --force to start it over.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(design.template(), encoding="utf-8")
    _emit(args, {"path": str(path)}, lambda d: print(
        f"Wrote {path}. Fill in each section before you run anything, then: stationhouse design check {path}"))


def _read_design(path: str) -> tuple[Path, str]:
    p = _design_file(path)
    if not p.is_file():
        raise ApiError(f"{p} doesn't exist. Start one with: stationhouse design new {path}")
    return p, p.read_text(encoding="utf-8")


def _print_findings(path, findings):
    errors = [f for f in findings if f["level"] == "error"]
    if not findings:
        print(f"{path}: all six stages are filled in and nothing obvious is missing.")
        print("That's the floor, not a review: next, stationhouse design review " + str(path))
        return
    for f in findings:
        print(f"{f['level']}: {f['section']}: {f['message']}")
    print(f"\n{len(errors)} error(s), {len(findings) - len(errors)} warning(s)."
          + (" Fix the errors before running anything." if errors else " Keep a warning only if the file says why."))


def cmd_design_check(args):
    path, text = _read_design(args.path)
    findings = design.check(text)
    errors = sum(f["level"] == "error" for f in findings)
    _emit(args, {"path": str(path), "ready": not errors, "findings": findings},
          lambda d: _print_findings(path, findings))
    return 1 if errors else 0


def cmd_design_guide(args):
    _emit(args, {"guide": design.guide(), "template": design.template()}, lambda d: print(d["guide"]))


def cmd_design_review(args):
    path, text = _read_design(args.path)
    findings = design.check(text)
    question, truncated = design.review_question(text, chat.MAX_QUESTION)
    try:
        res = request("POST", "/api/v1/agent/chat",
                      {"messages": [{"role": "user", "text": question}], "project": projects.chosen(args.project)},
                      member_only=True)
        reply = (res or {}).get("reply") or "(no reply)"
    except ApiError as e:
        if e.status not in chat.OFFLINE_STATUSES and e.status is not None:
            raise
        reply = None
        why = str(e)

    def human(_d):
        if findings:
            _print_findings(path, findings)
            print()
        if truncated:
            print("(The design is longer than the assistant takes in one question, so it saw the six stages only, cut to fit.)\n")
        if reply is None:
            print(f"The assistant can't review it right now ({why}). The checks above still apply; a coding agent "
                  "can review it too (it gets the method from `stationhouse design guide`).")
        else:
            print(reply)
    _emit(args, {"path": str(path), "findings": findings, "truncated": truncated, "review": reply}, human)


def _here():
    """(repo id, project id, branch) for the current directory's Station House project repo."""
    root = wizard.repo_root(".") or Path(".").resolve()
    project = wizard.project_repo(wizard.remote_repos(root))
    if not project:
        raise ApiError("This folder isn't a clone of a Stationhouse project repo. Pass --repo hf:owner/name or github:owner/name.")
    return project["repo"], project.get("projectId"), wizard.current_branch(root)


def _repo_args(args):
    if getattr(args, "repo", None):
        project = wizard.project_repo([args.repo]) or {"repo": args.repo, "projectId": None}
        return project["repo"], project.get("projectId"), wizard.current_branch(".")
    return _here()


def _session_id(args) -> str:
    if getattr(args, "session", None):
        return args.session
    repo, _, branch = _repo_args(args)
    session = wizard.find(repo, branch)
    if not session:
        raise ApiError("No design review for this branch yet. Start one: stationhouse design start \"<title>\"")
    return session["id"]


def cmd_design_start(args):
    repo, project_id, branch = _repo_args(args)
    session = wizard.start(repo, branch, " ".join(args.title), project_id)
    notice = design_trace.notice(session)
    _emit(args, {"session": session, **({"transcriptNotice": notice} if notice else {})}, lambda d: print(
        f"Started design review {session['id']} for {repo}{' (' + branch + ')' if branch else ''}.\n"
        + (f"\n{notice}\n\n" if notice else "") +
        f"Next: stationhouse design round <design file>"))


def _design_files(args, root, design_path):
    """The PR's files to send with the design, or [] with --no-files, STATIONHOUSE_DESIGN_FILES=0 or no git checkout."""
    if not root or getattr(args, "no_files", False) or not wizard.files_wanted():
        return []
    return wizard.pr_files(root, Path(design_path) if design_path else None)


def _auto_run(args, root, design_path):
    """The auto-run estimate for this branch, or None (no checkout, files opted out, or any error)."""
    if not root or not wizard.files_wanted():
        return None
    try:
        repo = _repo_args(args)[0]
    except ApiError:
        return None
    return wizard.auto_run_estimate(repo, root, Path(design_path) if design_path else None)


def cmd_design_round(args):
    path, text = _read_design(args.path)
    sid = _session_id(args)
    root = wizard.repo_root(".")
    files = gate.changed_files(root) if root else []
    sent = _design_files(args, root, path)
    auto_run = _auto_run(args, root, path)
    res = wizard.ask_round(sid, text, wizard.results_summary(files, root) if root else "", wizard.format_check(text),
                           getattr(args, "no_change_reason", None), sent)
    round_, session = res["round"], res["session"]

    def human(_d):
        print(wizard.describe_round(round_))
        if sent:
            print("\n" + wizard.files_summary(sent))
        if wizard.auto_run_line(auto_run):
            print("\n" + wizard.auto_run_line(auto_run))
        print(f"\nAnswer these yourself at {session['answerUrl']}\nor in a separate terminal: stationhouse design answer")
        print("\n(Coding agents: STOP here. Show the contributor these questions word for word; don't answer them.)")
    _emit(args, {"session": session, "round": round_, **({"autoRun": auto_run} if auto_run else {})}, human)
    return 3  # waiting for a human


def cmd_design_answer(args):
    import sys
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ApiError("`design answer` takes the contributor's own answers, typed in a terminal. Run it in a separate "
                       "terminal window, or answer at the link from `design round`.")
    sid = _session_id(args)
    full = wizard.get(sid)
    waiting = next((r for r in reversed(full["rounds"]) if not r.get("answers")), None)
    if not waiting:
        print("No round is waiting for answers. Submit the next round with: stationhouse design round <file>")
        return 0
    if waiting["n"] == 1 and design_trace.notice(full["session"]):
        print(design_trace.notice(full["session"]) + "\n")
    print(wizard.describe_round(waiting))
    print(f"\nType each answer; finish it with an empty line. At least {wizard.MIN_ANSWER} characters, or \"n/a: <why>\".")
    answers = {}
    questions = waiting["feedback"]["questions"]
    pending = questions
    while True:
        while pending:
            for q in pending:
                print(f"\n[{q['id']}] {q['question']}")
                lines = []
                while True:
                    line = input("> ")
                    if not line.strip():
                        break
                    lines.append(line)
                answers[q["id"]] = "\n".join(lines)
            problems = wizard.answer_problems(questions, answers)
            for qid, problem in problems.items():
                print(f"{qid}: {problem}")
            pending = [q for q in questions if q["id"] in problems]
        try:
            res = wizard.answer(sid, waiting["n"], answers, "cli-tty")
            break
        except ApiError as e:
            if e.status != 400 or not e.body.get("problems"):
                raise
            # Graded vague or evasive: say what's missing and ask those again.
            print(f"\n{e}")
            problems = {p["id"]: p["problem"] for p in e.body["problems"]}
            for qid, problem in problems.items():
                print(f"{qid}: {problem}")
            pending = [q for q in questions if q["id"] in problems]
    done = res["session"]["roundsAnswered"] >= wizard.ROUNDS
    print(f"\nSaved round {waiting['n']}. " + ("All three rounds are answered: finalize with stationhouse design finalize <file>."
                                              if done else "Revise the design, then: stationhouse design round <file>"))
    return 0


def cmd_design_status(args):
    sid = _session_id(args)
    full = wizard.get(sid)
    s = full["session"]

    def human(_d):
        print(f"{s['id']}  {s['title']}  ({s['repo']})")
        print(f"{s['roundsAnswered']}/{wizard.ROUNDS} rounds answered" + ("; finalized" if s.get("finalSha256") else ""))
        for r in full["rounds"]:
            print(f"  round {r['n']}: {r['focus']}: " + (f"answered via {r['answeredVia']}" if r.get("answers") else "waiting"))
        print(f"Web: {s['answerUrl']}")
    _emit(args, full, human)


def cmd_design_finalize(args):
    path, text = _read_design(args.path)
    root = wizard.repo_root(".")
    auto_run = _auto_run(args, root, path)
    res = wizard.finalize(_session_id(args), text, _design_files(args, root, path))
    if auto_run:
        res = {**res, "autoRun": auto_run}
    if assess.detect_agent(os.environ, assess.parent_process, os.getpid())[0] != "none":
        res = {**res, "transcript": {"sent": False, "reason": "--no-trace"} if args.no_trace else design_trace.share(res["session"], finalizing=True)}

    def human(d):
        v = d.get("verdict")
        if v:
            print("Closing review:\n" + v.get("summary", ""))
            for s in v.get("stages", []):
                print(f"  {s['stage']}: {s['status']}" + (f"  (\u201c{s['quote']}\u201d)" if s.get("quote") else ""))
            for b in v.get("blockers", []):
                print(f"  {'resolved' if b['resolved'] else 'OPEN'} blocker: {b['issue']}")
            p = v.get("preregistration", {})
            for k in ("claim", "unit", "metric", "pass", "refute", "prediction"):
                print(f"  {k}: {p.get(k) or 'not stated'}")
            print()
        print(f"Finalized. Put this line in the PR description:\n{d['marker']}")
        if d.get("transcript"):
            print("\n" + design_trace.outcome_line(d["transcript"]))
        if wizard.auto_run_line(auto_run):
            print("\n" + wizard.auto_run_line(auto_run))
    _emit(args, res, human)


def cmd_design_gate(args):
    import sys
    if args.hook:
        code, message = gate.hook(sys.stdin.read())
        if message:
            print(message, file=sys.stderr)
        return code
    if args.pre_push is not None:
        return gate.main_pre_push(args.pre_push or None)
    body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else ""
    result = gate.check(".", repo=args.repo, base=args.base, body=body)
    _emit(args, result, lambda d: print(d.get("message", "")))
    return gate.BLOCK if result["outcome"] == "blocked" else 0


def cmd_design_attach_trace(args):
    shared = design_trace.share(wizard.get(_session_id(args))["session"], args.agent, args.file)
    _emit(args, {"transcript": shared}, lambda d: print(design_trace.outcome_line(d["transcript"])))
    return 0 if shared["sent"] else 1


# --- experiments to review ----------------------------------------------------------------------

def cmd_rounds_list(args):
    _emit(args, rounds.listing(), rounds.render)


def cmd_rounds_signup(args):
    board, project = rounds.signup(args.project_id)
    _emit(args, board, lambda d: print(rounds.standing_line(next(s for s in d["standings"] if s["projectId"] == project))))


def cmd_rounds_template(args):
    print(json.dumps(rounds.template(rounds.find(rounds.listing(), args.round)), indent=2, ensure_ascii=False))


def cmd_rounds_draft(args):
    _emit(args, rounds.draft(rounds.read_review(args.file)), rounds.render_draft)


# --- incident assessments -----------------------------------------------------------------------

def cmd_assess_list(args):
    _emit(args, assess.listing(), assess.render_list)


def _with_invitation(data: dict) -> dict:
    """The answer with the invitation to write it on the site (assess.invitation) after its `incident`."""
    offer = assess.invitation(data["incident"]) if isinstance(data.get("incident"), dict) else None
    return {**data, "invitation": offer} if offer else data


def cmd_assess_next(args):
    data = _with_invitation(assess.pick_next())

    def human(d):
        if not d.get("incident"):
            print("No incident is waiting for you right now: you've assessed or can't assess the rest.")
            return
        assess.render_card(d["incident"])
        print(pm.dim(f"\nIt's yours for {d.get('holdMinutes', 120)} minutes: others' `next` gives them other incidents first "
                     "(they can still open this one).", sys.stdout))
    _emit(args, data, human)


def cmd_assess_show(args):
    _emit(args, _with_invitation({"incident": assess.show(args.task_id)}), lambda d: assess.render_card(d["incident"]))


def cmd_assess_template(args):
    form = assess.listing().get("form") or {}
    skeleton = assess.template(form)
    if args.json:
        print(json.dumps({"form": form, "answers": skeleton}, indent=2))
    else:
        print(json.dumps(skeleton, indent=2, ensure_ascii=False))


def cmd_assess_consent(args):
    # Read-only: consent is the human's to give on the site, in their browser, never from here (the site has no switch now).
    _emit(args, assess.consent_status(), assess.render_consent)


def _no_trace(why: str) -> dict:
    """The one line a transcript that wasn't attached gets, on stderr: the assessment is in regardless."""
    print(f"Assessment submitted, transcript not attached: {why}", file=sys.stderr)
    return {"sent": False, "reason": why}


def _assess_trace(args, res: dict, agent: str, session_id: str | None) -> dict:
    """The transcript for a counted assessment, only with the consent the human gave on the site. Never
    asks, never fails the submission: anything that goes wrong (Ctrl-C included) is one line on stderr.
    Which log: `--transcript FILE` (read in the format of `agent`); else, only under Claude Code, the
    session it names itself (CLAUDE_CODE_SESSION_ID); nothing is searched for. `--agent none` (or
    other) says no agent whose transcript we read helped: nothing is looked for."""
    if args.no_trace:
        return {"sent": False, "reason": "--no-trace"}
    if args.agent in ("none", "other") and not args.transcript:
        return {"sent": False, "reason": f"--agent {args.agent}"}
    try:
        mine = (res.get("assessment") or {}).get("mine") or {}
        assessment_id = mine.get("id") or ""
        if not assessment_id:
            return _no_trace("the platform's answer had no assessment id.")
        status = assess.consent_status()
        consent = status.get("consent") or {}
        if not status.get("current") or not consent.get("version"):
            return _no_trace(assess.NO_CONSENT)
        if agent not in assess.TRACE_AGENTS and args.transcript:
            return _no_trace(f"--transcript needs --agent {'|'.join(assess.TRACE_AGENTS)}, the log's format.")
        if agent not in assess.TRACE_AGENTS:
            return _no_trace("no coding agent whose transcript the CLI reads was detected. To attach one, pass --transcript <its session log> "
                             f"--agent {'|'.join(assess.TRACE_AGENTS)} with `assess submit`.")
        if args.transcript:
            log = Path(args.transcript).expanduser()
        elif agent == "claude-code":
            log = assess.claude_code_log(Path.home(), session_id)
            if log is None:
                return _no_trace("Claude Code's log of this session wasn't found (its session id names exactly one ~/.claude/projects/*/<id>.jsonl). "
                                 "To attach one, pass --transcript <its session log> --agent claude-code with `assess submit`.")
        else:
            return _no_trace(f"only a Claude Code session's own log is found by itself. To attach {agent}'s, pass --transcript <its session log> "
                             f"--agent {agent} with `assess submit`.")
        task_id = mine.get("taskId") or args.task_id
        number = args.task_id if args.task_id.lstrip("#").isdigit() else None
        if number is None:
            # Named by its id: its number, for an `assess show 12` that opened it (by its id alone if that can't be read).
            try:
                number = (assess.show(task_id) or {}).get("number")
            except ApiError:
                number = None
        incident = assess.Incident(task_id, number)
        trace = assess.send_trace(assessment_id, incident, agent, log, consent["version"])
        if not trace["sent"]:
            # The server's own refusal says "you can agree on the site": not while the site has no switch.
            refused = trace.get("code") == "traceConsentRequired"
            out = _no_trace(assess.NO_CONSENT if refused else f"{trace['reason'].rstrip('.')}.")
            return {**{k: v for k, v in trace.items() if k != "consentUrl"}, **out}
        return trace
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 - the assessment is in whatever happens here
        why = "interrupted." if isinstance(e, KeyboardInterrupt) else f"{str(e).rstrip('.') or type(e).__name__}."
        return _no_trace(why)


def cmd_assess_submit(args):
    answers = assess.read_answers(args.file)
    detected, detected_session = assess.detect_agent(os.environ, assess.parent_process, os.getpid())
    # The flag names the agent; the session the harness names is kept when it's that agent's.
    agent = args.agent or detected
    session_id = detected_session if agent == detected else None
    try:
        res = assess.submit(args.task_id, answers, agent, args.agent_name, args.model)
    except ApiError as e:
        # Held for the public log: too late to count, too early to post as a comment. Nothing of theirs is lost.
        if e.status != 409 or e.body.get("code") != assess.REVEAL_PENDING:
            raise
        # Piped in, they'd go with stdin: kept in a private file of their own (or, failing that, a private
        # temporary one), and that's where they are. If neither can be written, they're never printed
        # unless asked (--print-answers-on-failure): stdout may be a log. Never lost silently.
        kept, temporary, why = args.file, False, None
        if args.file == "-":
            try:
                path, private = assess.keep_answers(args.task_id, answers)
                kept, temporary = str(path), not private
            except assess.AnswersNotKept as err:
                kept, why = None, err.why
        printing = kept is None and args.print_answers_on_failure
        if args.json:
            out = {"status": "reveal-pending", "counted": False, "message": str(e), "answersFile": kept}
            if temporary:
                out["answersFileTemporary"] = True
            if kept is None:
                out["keepError"] = why
                if printing:
                    out["answers"] = answers
            print(json.dumps(out, indent=2))
        elif kept is None:
            print("\n".join(assess.unkept_lines(str(e), args.task_id, why, printing)), file=sys.stderr)
            if printing:
                print(json.dumps({"answers": answers}, ensure_ascii=True, indent=2))
        else:
            print("\n".join(assess.reveal_pending_lines(str(e), args.task_id, kept, temporary)), file=sys.stderr)
        return 1
    out = dict(res)
    if res.get("status") == "submitted":
        # Its id and commitment first, before anything that might go wrong with the transcript.
        mine = (res.get("assessment") or {}).get("mine") or {}
        line = f"Assessment {mine.get('id', '?')} submitted. Its commitment: {(mine.get('provenance') or {}).get('commitment', '?')}"
        print(line, file=sys.stderr if args.json else sys.stdout, flush=True)
        out["trace"] = _assess_trace(args, res, agent, session_id)

    def human(d):
        view = d.get("assessment") or {}
        if d.get("status") == "posted-as-comment":
            print(f"All {view.get('needed', 3)} assessments were in already, so yours was posted on the incident as your comment. "
                  "It isn't counted.")
            return
        print("It's final.")
        assess.render_view(view, commitment=False)
        trace = d.get("trace") or {}
        if trace.get("sent"):
            print(f"Transcript attached ({trace.get('bytes', 0)} bytes gzipped, {trace.get('redaction', {}).get('secrets', 0)} keys/tokens/emails removed).")
    _emit(args, out, human)


# --- project updates (STA-287) -------------------------------------------------------------------

def _update_project(args) -> str:
    return projects.resolve(getattr(args, "project_id", None) or getattr(args, "project", None))


def _interactive(args) -> bool:
    return getattr(args, "file", None) != "-" and sys.stdin.isatty() and not getattr(args, "json", False)


def cmd_update_post(args):
    if not signed_in():  # before the editor opens: don't let them write an update they can't post
        raise SignInRequired("You aren't signed in. Run `stationhouse login`.", 401, {})
    project = _update_project(args)
    if args.status is not None:
        try:
            status = updates.status_arg(args.status)
        except ValueError as e:
            raise ApiError(str(e)) from None
    else:
        status = ...
    if args.file is None:
        print("Write the update in your editor (Markdown)…", end="", flush=True)
    text, from_editor = updates.read_text(args.file)
    if from_editor:
        print(f" saved, {len(text.strip())} characters.")
    if not text.strip():
        raise ApiError("The update is empty, so nothing was posted. Its first line is its title.")
    if status is ... and _interactive(args):
        start = updates.listing(project).get("nextStatus")
        word = input(f"Status (none, on-track, at-risk, off-track) [{updates.status_word(start)}]: ").strip()
        try:
            status = updates.status_arg(word) if word else start
        except ValueError as e:
            raise ApiError(str(e)) from None
    update = updates.post(project, text, status)

    def human(u):
        if _interactive(args):
            updates.render_preview(u)
        print("Published.")
        if updates.page_url(u):
            print(updates.page_url(u))
    _emit(args, {"update": update}, lambda d: human(d["update"]))


def cmd_update_edit(args):
    current = updates.show(args.update_id)
    body = {"baseVersion": current["version"]}
    if args.status is not None:
        try:
            status = updates.status_arg(args.status)
        except ValueError as e:
            raise ApiError(str(e)) from None
        if status != current.get("status"):
            body["status"] = status
    # The text: from --file, else your editor, unless only --status was given.
    if args.file is not None or args.status is None:
        if args.file is None:
            print("Opens the update in your editor…", end="", flush=True)
        text, from_editor = updates.read_text(args.file, current.get("text", ""))
        if from_editor:
            print(" saved.")
        if not text.strip():
            raise ApiError(f"The update would be empty, so nothing was saved. To remove it: stationhouse update delete {args.update_id}")
        if text.rstrip() != current.get("text", ""):
            body["text"] = text
    if set(body) == {"baseVersion"}:
        _emit(args, {"update": current}, lambda _d: print("Nothing changed."))
        return 0
    update = updates.edit(args.update_id, body)
    _emit(args, {"update": update}, lambda _d: print("Saved. The email already sent isn't changed."))


def cmd_update_delete(args):
    if not args.yes:
        if not sys.stdin.isatty():
            raise ApiError("Deleting an update can't be undone: add --yes to delete it without asking.")
        current = updates.show(args.update_id)
        if input(f"Delete \"{current.get('title', '')}\"? It leaves the Overview and Activity. [y/N] ").strip().lower() not in ("y", "yes"):
            print("Kept it.")
            return 0
    updates.delete(args.update_id)
    _emit(args, {"ok": True, "id": args.update_id}, lambda _d: print("Deleted. Emails not sent yet won't go."))


def cmd_update_show(args):
    _emit(args, {"update": updates.show(args.update_id)}, lambda d: updates.render_update(d["update"]))


def cmd_update_latest(args):
    project = _update_project(args)
    latest = (updates.listing(project).get("updates") or [None])[0]

    def human(d):
        if d["update"] is None:
            print("No updates yet.")
        else:
            updates.render_update(d["update"])
    _emit(args, {"update": latest}, human)


def cmd_activity(args):
    if args.member:
        # Your own log, across every project unless --project names one (STA-383).
        data = activity_log.fetch(getattr(args, "project_id", None) or getattr(args, "project", None), args.since)
        _emit(args, data, activity_log.render)
        return
    if args.since:
        raise ApiError("--since is for your own log: stationhouse activity --member --since this-month")
    project = _update_project(args)
    only = next((f for f in updates.FILTERS if getattr(args, f.replace("-", "_"), False)), None)
    data = updates.activity(project, only, args.all)
    _emit(args, data, lambda d: updates.render_activity(d, only))


SOURCE_ACTIONS = ("add", "remove", "hide", "show")


def cmd_sources(args):
    """`sources [<project>]` lists a project's Hugging Face & GitHub repos; leads `add|remove <project> <link>`
    and `hide|show <project> <thread>` (hf#44, gh#203, owner/name#44 or its link)."""
    words = list(args.words)
    action = words.pop(0) if words and words[0] in SOURCE_ACTIONS else None
    if action is None:
        if len(words) > 1:
            raise ApiError(f"Unknown action {words[0]!r}. Use one of: {', '.join(SOURCE_ACTIONS)}, or a project to list.")
        project = projects.resolve(words[0] if words else args.project)
        _emit(args, sources.fetch(project), lambda d: sources.render(d, project))
        return
    what = "<link>" if action in ("add", "remove") else "<thread, e.g. hf#44>"
    if len(words) == 1 and args.project:
        words.insert(0, args.project)
    if len(words) != 2:
        raise ApiError(f"stationhouse sources {action} <project> {what}")
    project, ref = projects.resolve(words[0]), words[1]
    if action == "add":
        _emit(args, sources.add(project, ref), sources.render_added)
    elif action == "remove":
        _emit(args, sources.remove(project, ref), lambda d: sources.render_removed(d, ref))
    elif action == "hide":
        _emit(args, sources.set_hidden(project, ref, True), lambda d: sources.render_hidden(d, project, ref))
    else:
        _emit(args, sources.set_hidden(project, ref, False), lambda d: sources.render_shown(d, project))


def cmd_open(args):
    """`open <n>`: a thread from the last Hugging Face & GitHub list, on Hugging Face or GitHub."""
    item = sources.pick(args.n)
    url = item["url"]
    opened = not args.print and not args.json and sources.open_url(url)
    _emit(args, {"url": url, "opened": opened}, lambda d: print(f"Opened {url} in your browser." if opened else url))


def cmd_hooks_install(args):
    import os
    import stat
    root = wizard.repo_root(args.dir)
    if not root:
        raise ApiError(f"{args.dir} isn't inside a git repo.")
    hooks_dir = Path(wizard.git(root, "rev-parse", "--git-path", "hooks") or ".git/hooks")
    hooks_dir = hooks_dir if hooks_dir.is_absolute() else root / hooks_dir
    target = hooks_dir / "pre-push"
    if target.exists() and "stationhouse design gate" not in target.read_text(errors="replace") and not args.force:
        raise ApiError(f"{target} already exists and isn't ours. Merge it by hand, or pass --force to replace it.")
    exe = shutil.which("stationhouse")
    command = f'"{exe}"' if exe else f'"{sys.executable}" -m stationhouse_cli.cli'
    hooks_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(gate.PRE_PUSH_HOOK.format(command=command))
    os.chmod(target, target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    _emit(args, {"path": str(target)}, lambda d: print(
        f"Installed the design gate as {target}. Experiment pushes to Stationhouse projects now need a reviewed design."))


def cmd_mcp(args):
    from . import mcp_server
    try:
        import mcp  # noqa: F401
    except ImportError:
        raise ApiError("The MCP server needs the `mcp` package: pip install 'stationhouse-cli[mcp]'") from None
    return mcp_server.main()


SKILLS = ("stationhouse", "experiment-design")


def cmd_skills_install(args):
    dest = Path(args.dir).expanduser() if args.dir else Path.home() / ".claude" / "skills"
    for name in SKILLS:
        src = resources.files("stationhouse_cli") / "skills" / name
        target = dest / name
        target.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            if f.name.endswith(".md"):
                with resources.as_file(f) as real:
                    shutil.copyfile(real, target / f.name)
        print(f"Installed the {name} skill to {target}")


AGENTS_BEGIN = "<!-- stationhouse:begin (written by `stationhouse agents-md`; edits inside are replaced) -->"
AGENTS_END = "<!-- stationhouse:end -->"
# One marked section per skill, so each is refreshed in place on its own.
MARKERS = {
    "stationhouse": (AGENTS_BEGIN, AGENTS_END),
    "experiment-design": ("<!-- stationhouse-design:begin (written by `stationhouse agents-md`; edits inside are replaced) -->",
                          "<!-- stationhouse-design:end -->"),
}


def agents_section(skill: str = "stationhouse") -> str:
    """The usage rules for any coding agent, from the same source as the Claude Code skill (frontmatter dropped)."""
    text = (resources.files("stationhouse_cli") / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    body = text.split("---", 2)[2].strip() if text.startswith("---") else text.strip()
    begin, end = MARKERS[skill]
    return f"{begin}\n{body}\n{end}\n"


def with_section(existing: str, section: str, begin: str = AGENTS_BEGIN, end_marker: str = AGENTS_END) -> str:
    """`existing` with our section added, or replaced in place if it is already there. Nothing outside it changes."""
    start = existing.find(begin)
    end = existing.find(end_marker, start) if start != -1 else -1
    if start != -1 and end != -1:
        rest = existing[end + len(end_marker):].lstrip("\n")
        return existing[:start] + section + ("\n" + rest if rest else "")
    return (existing.rstrip() + "\n\n" if existing.strip() else "") + section


def cmd_agents_md(args):
    if args.print:
        print("\n".join(agents_section(name) for name in SKILLS), end="")
        return
    path = Path(args.dir).expanduser() / "AGENTS.md"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    text = existing
    for name in SKILLS:
        text = with_section(text, agents_section(name), *MARKERS[name])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(f"{'Updated' if existing else 'Wrote'} the stationhouse sections of {path}")


def _body_args(sp):
    g = sp.add_mutually_exclusive_group()
    g.add_argument("-b", "--body", help="what it is and when it's done (markdown)")
    g.add_argument("--body-file", metavar="FILE", help="read the body from FILE (- for stdin)")


def _detail_args(sp, editing):
    """Leads: --tag, --untag, --due, --reviews and --template on `task new` and `task edit`."""
    sp.add_argument("--tag", action="append", metavar="TAG", help="leads: add this tag (again for more)")
    if editing:
        sp.add_argument("--untag", action="append", metavar="TAG", help="leads: take this tag off (again for more)")
    sp.add_argument("--due", metavar="DATE", help="leads: its deadline, YYYY-MM-DD" + (" (none: clear it)" if editing else ""))
    sp.add_argument("--reviews", type=int, metavar="N", help="leads: approvals it needs to complete from In review (0: none)")
    if editing:
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--template", action="store_true", default=None, help="leads: make it a template members copy")
        g.add_argument("--no-template", dest="template", action="store_false", help="leads: stop it being a template (no copies yet)")
    else:
        sp.add_argument("--template", action="store_true", default=None, help="leads: a template members start their own copies of (opens it)")


def build_parser():
    p = argparse.ArgumentParser(
        prog="stationhouse",
        description="Stationhouse from the terminal. Asking something? Run `stationhouse` to chat with the "
                    "assistant, or type the question: stationhouse what could I work on? The commands below "
                    "answer with plain facts (add --json), for scripts and coding agents to reason over.",
    )
    p.add_argument("--version", action="version", version=f"stationhouse-cli {__version__}")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    # No command at all opens the chat.
    p.set_defaults(fn=cmd_chat, message=[], project=None)
    sub = p.add_subparsers(dest="cmd")

    def project(sp):
        sp.add_argument("--project", help="project id (default: the one from `project use`, or the only one)")
        return sp

    def add(name, fn, help, task=False, under=None, aliases=()):
        sp = (under or sub).add_parser(name, help=help, aliases=list(aliases))
        sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable output")
        if task:
            sp.add_argument("task_id", metavar="task-id")
            project(sp)
        sp.set_defaults(fn=fn)
        return sp

    ch = project(add("chat", cmd_chat, "talk with the Stationhouse assistant (also `stationhouse` on its own, "
                                       "or just type your question: stationhouse what could I work on?)", aliases=["ask"]))
    ch.add_argument("message", nargs="*", help="ask one question and exit, e.g. what could I work on?")
    lg = add("login", cmd_login, "connect your coding agent to Stationhouse (MCP), then sign in this terminal: approve both in your browser")
    lg.add_argument("--email", help="sign in with a code emailed to this address instead (older accounts only)")
    lg.add_argument("--password", action="store_true", help="sign in with your Stationhouse password instead (older accounts only)")
    lg.add_argument("--no-browser", action="store_true", help="print the approval link without opening a browser")
    lg.add_argument("--no-mcp", action="store_true", help="skip connecting your coding agent; only sign in this terminal")
    add("logout", cmd_logout, "forget the stored session")
    add("whoami", cmd_whoami, "who you are signed in as")
    add("projects", cmd_projects, "the projects you can see (* = the one you're working in)")
    pj = add("project", cmd_project, "show the project you're working in, or `project use <id>` / `project clear`")
    pj.add_argument("action", nargs="?", choices=["show", "use", "clear"], default="show")
    pj.add_argument("project_id", nargs="?", metavar="project-id")
    project(add("unclaimed", cmd_unclaimed, "open tasks nobody is on (same as `tasks --state unclaimed`)"))
    ts = project(add("tasks", cmd_tasks, "the project's tasks by milestone, Proposed apart (each with its number)"))
    ts.add_argument("--state", help="only these states, comma-separated: open (or unclaimed), claimed, doing, review, done, proposed, draft")
    ts.add_argument("--milestone", help="only this milestone (the start of its title, or its id)")
    ts.add_argument("--mine", action="store_true", help="only the tasks you own")
    ts.add_argument("--all", action="store_true", help="Completed ones too")
    ts.add_argument("--needs-review", action="store_true", help="only the tasks In review that you can review (not your own)")
    ts.add_argument("--tag", help="only the tasks with this tag")
    add("who", cmd_who, "who is working on a task", task=True)
    add("context", cmd_context, "a task's neighbourhood: people, PRs and their latest comments", task=True)
    add("mine", cmd_mine, "every task you're on, in every project").add_argument(
        "--all", action="store_true", help="Completed ones too")
    ib = project(add("inbox", cmd_inbox, "your Inbox: news from your projects, and Hugging Face and GitHub replies to you",
                     aliases=["follow-ups", "todo"]))
    ib.add_argument("action", nargs="?", choices=["list", "open", "read", "unread", "done"], default="list",
                    help="open <n> opens one and marks it read; read <n> (or done <n>) marks it read; unread --last undoes the last")
    ib.add_argument("target", nargs="?", metavar="number", help="the item's number in the list (or its id)")
    ib.add_argument("--all", action="store_true", help="Earlier (read) items too; with `read`, marks every unread one read")
    ib.add_argument("--kind", help="only this kind: " + ", ".join(inbox.KINDS))
    ib.add_argument("--last", action="store_true", help="with `unread`: undo the last Mark read")
    ms = add("messages", cmd_messages, "your direct messages, newest first; open <n|@handle> reads one")
    ms.add_argument("action", nargs="?", choices=["list", "open"], default="list")
    ms.add_argument("target", nargs="?", metavar="n|@handle", help="with open: the conversation's number in the list, or @handle")
    ms.add_argument("--before", metavar="cursor", help="with open: the older messages (the cursor its last page printed)")
    mg = sub.add_parser("message", help="write a direct message (a draft only a person sends), see drafts, block or report: "
                                        "message @handle \"text\"")
    msub = mg.add_subparsers(dest="message_cmd", required=True)
    md = add("draft", cmd_message_draft, "save a draft to @handle; at a terminal it asks y/N before sending (also `message @handle \"text\"`)",
             under=msub)
    md.add_argument("handle", metavar="@handle")
    md.add_argument("text", nargs="+")
    md.add_argument("--ref", action="append", metavar="kind:<id>|kind:<https url>",
                    help="link a task, pr, experiment or page, e.g. task:12 or pr:https://… (up to 5)")
    add("confirm", cmd_message_confirm, "send one of your drafts, after you type y (in a terminal only)",
        under=msub).add_argument("draft_id", metavar="draft-id")
    add("drafts", cmd_message_drafts, "your drafts waiting to be sent", under=msub)
    add("discard", cmd_message_discard, "drop a draft", under=msub).add_argument("draft_id", metavar="draft-id")
    for name, help in (("block", "stop @handle messaging you"), ("unblock", "let @handle message you again")):
        add(name, cmd_message_block, help, under=msub).add_argument("handle", metavar="@handle")
    rp = add("report", cmd_message_report, "report a message to the admins", under=msub)
    rp.add_argument("message_id", metavar="message-id")
    rp.add_argument("reason", nargs="+")
    ds = project(add("discussions", cmd_discussions, "the community's (or a project's) discussions: list, show, new, reply, discard, follow"))
    ds.add_argument("action", nargs="?", metavar="scope|action",
                    help="`community` or a project id to list; or show <id>, new <scope>, reply <id>, discard <id> (your own draft), follow|unfollow <scope>")
    ds.add_argument("target", nargs="?", metavar="id|scope")
    ds.add_argument("--category", help="list one category; with `new`, the post's category (e.g. questions)")
    ds.add_argument("--title", help="with `new`: the post's title")
    ds.add_argument("--body", help="with `new` or `reply`: the text (Markdown)")
    ds.add_argument("--body-file", help="with `new` or `reply`: read the text from a file (`-` for stdin)")
    ds.add_argument("--draft", action="store_true", help="with `new`: keep it as a Draft instead of publishing")
    ds.add_argument("--to", metavar="comment-id", help="with `reply`: answer this comment")
    ds.add_argument("--all", action="store_true", help="list every post, the archived ones too")
    ds.add_argument("--hf-github", action="store_true",
                    help="a project's Hugging Face discussions and GitHub issues instead; they open there (stationhouse open <n>)")
    an = add("announcements", cmd_announcements, "the announcements the team emailed everyone: list, show, comment")
    an.add_argument("action", nargs="?", choices=["list", "show", "comment"])
    an.add_argument("target", nargs="?", metavar="id|latest", help="with show or comment (default: latest)")
    an.add_argument("--body", help="with `comment`: the text (Markdown)")
    an.add_argument("--body-file", help="with `comment`: read the text from a file (`-` for stdin)")
    an.add_argument("--to", metavar="comment-id", help="with `comment`: reply to this comment")
    an.add_argument("--all", action="store_true", help="list every announcement")
    rs = add("research", cmd_research, "Our Research: the week's research write-ups (discussions, PRs, experiments), newest first")
    rs.add_argument("--project", help="only this project (its id or slug)")
    ex = add("experiments", cmd_experiments, "experiment cards, newest first: the past 7 days by default; a lead can feature one on Today")
    ex.add_argument("action", nargs="?", choices=["list", "feature", "unfeature"], help="list (default), or feature / unfeature a card on Today")
    ex.add_argument("target", nargs="?", metavar="card-id", help="with feature or unfeature: the card's id")
    ex.add_argument("--days", type=int, default=7, help="the past N days (0: all of them)")
    ex.add_argument("--project", help="only this project (its id or slug)")
    sh = add("share", cmd_share, "share your experiment: a results file, figure, or HTML page/folder becomes a public page and experiment card right away")
    sh.add_argument("file", nargs="?", help="a .csv/.tsv/.json results file, a .png/.svg figure, or an .html file or folder with index.html (default: the one your branch adds)")
    sh.add_argument("--pr", metavar="REF", help="the PR: its link, owner/name#12, or #12 (default: your branch's PR)")
    sh.add_argument("--template", choices=list(share_mod.TEMPLATES), help="how a results file is drawn (default: picked from its columns)")
    sh.add_argument("--title", help="the page's and card's title (required for external HTML pages; default: the PR's title or file name)")
    sh.add_argument("--project", help="project id (default: the PR's repo's project, or `project use` for external pages)")
    sh.add_argument("--task", help="the task it's for, in that project")
    sh.add_argument("--cover", metavar="FILE", help="optional PNG or SVG cover image for the card (SVG must have no text)")
    sh.add_argument("--update", metavar="SLUG", help="update an existing shared experiment in place by its slug")
    sh.add_argument("--edit", metavar="card-id", help="edit an existing shared experiment's title or visibility (with --title / --visibility)")
    sh.add_argument("--visibility", choices=list(share_mod.VISIBILITIES), help="with --edit: who sees it (link-only, project, or public)")
    sh.add_argument("--mine", action="store_true", help="list the experiments you've shared")
    sh.add_argument("--report", metavar="SLUG", help="report a shared experiment page to the Stationhouse team")
    sh.add_argument("--reason", help="with --report: why you're reporting it")
    add("feed", cmd_feed, "Today's rows: News for you and Trending from Stationhouse")
    pr = project(add("prs", cmd_prs, "open PRs waiting for a review (not your own), unreviewed first"))
    pr.add_argument("--limit", type=int, default=10)
    for name, help in (("join", "join a project: you work on it, and you follow it too"),
                       ("leave", "leave a project; tasks you're on stay yours and you still follow it"),
                       ("follow", "follow a project without joining it (only its Project updates), a task by its number, or a page with --page <id>"),
                       ("unfollow", "stop hearing about a project (a member stays one), a task by its number, or a page with --page <id>")):
        jf = add(name, cmd_join_follow, help)
        follows = name in ("follow", "unfollow")
        jf.add_argument("project_id", nargs="?", metavar="project|task" if follows else "project",
                        help="project id (default: the one from `project use`, or the only one)"
                        + ("; or a task's number: 12, or <project>#12" if follows else ""))
        if follows:
            jf.add_argument("--page", metavar="id", help="a page (a post, task or update) instead of a project")
    add("following", cmd_following, "the projects you joined or follow, and the pages you follow")
    em = add("email", cmd_email, "the emails you get (Daily digest, Project activity, Announcements), "
                                 "or `email set <kind> <on|off>`")
    em.add_argument("action", nargs="?", choices=["show", "set"], default="show")
    em.add_argument("kind", nargs="?", metavar="kind", help="with `set`: digest, activity or announcements")
    em.add_argument("value", nargs="?", metavar="on|off", help="with `set`: on or off")
    ss = add("sessions", cmd_sessions, "where you're signed in with the CLI (30 days at most each), "
                                       "or `sessions revoke <id>` to end one")
    ss.add_argument("action", nargs="?", choices=["show", "revoke"], default="show")
    ss.add_argument("session_id", nargs="?", metavar="id", help="with `revoke`: the session's id")
    add("claim", cmd_claim, "claim a task (same as `task claim`)", task=True)
    add("release", cmd_release, "release a task you claimed (same as `task release`)", task=True, aliases=["unclaim"])
    cm = add("comment", cmd_comment, "comment on a task (- reads stdin); leads: comment hide|unhide <comment-id>", task=True)
    cm.add_argument("text", nargs="*", help="what you want to say")
    cm.add_argument("--file", metavar="FILE", help="read the comment from FILE (- for stdin)")
    cm.add_argument("--reply-to", metavar="comment-id", help="reply to this comment (its id, from task <number> --json)")
    add("move", cmd_move, "move a task you own: claimed, doing, review or open (leads: done too)", task=True).add_argument(
        "state", help="claimed, doing, review (or in-review), done (or completed), open")
    a = add("assign", cmd_assign, "add an owner to a task (its owners and leads; catalog tasks: admins)", task=True)
    a.add_argument("handle", help="their Hugging Face username (project-management tasks: or member id; leads: or email)")
    u = add("unassign", cmd_unassign, "leads: take an owner off a task (yourself: same as release)", task=True)
    u.add_argument("handle", help="their Hugging Face username or member id (leads: or email)")

    pp = project(add("propose", cmd_propose, "propose a task: in most projects a lead approves it; in some (OpenAudit) it's open and public at once (--take: you'll take it)"))
    pp.add_argument("title", nargs="*")
    _body_args(pp)
    pp.add_argument("--take", action="store_true", help="you'll take it: you're its owner once it's approved, or at once where no lead approves tasks")
    pp.add_argument("--draft", metavar="number", help="propose a Draft you wrote instead (in OpenAudit that makes it public at once)")

    t = sub.add_parser("task", help="one task (`task 12`), or claim, create or request tasks")
    tsub = t.add_subparsers(dest="task_cmd", required=True)
    add("show", cmd_task_show, "one task: state, owners, body, subtasks, the latest activity (also `task <number>`)",
        task=True, under=tsub).add_argument("--feed", action="store_true", help="all of its activity, not just the last 5")
    add("prs", cmd_task_prs, "the pull requests that name a task, on GitHub and Hugging Face, and where each stands",
        task=True, under=tsub)
    add("claim", cmd_claim, "claim an existing task or subtask; it shows on your dashboard", task=True, under=tsub)
    add("release", cmd_release, "release a task you claimed; it comes off your dashboard", task=True, under=tsub)
    c = project(add("create", cmd_task_create, "propose a SUBTASK of an existing task (an admin approves it)", under=tsub))
    c.add_argument("parent", metavar="parent-task-id", help="the existing task it belongs under")
    c.add_argument("title", nargs="+")
    c.add_argument("-s", "--summary", required=True, help="what the subtask is and when it's done")
    r = add("request", cmd_task_request, "ask for a new top-level task that isn't a subtask of an existing one", under=tsub)
    r.add_argument("title", nargs="+")
    r.add_argument("-d", "--description", required=True, help="what the task is and why it's worth doing")
    r.add_argument("--atomic-unit", help="the smallest unit of contribution someone could make")
    project(r)
    project(add("proposals", cmd_task_proposals, "the Proposals waiting for a lead (catalog projects: admins' subtask proposals)", under=tsub))
    ap = add("approve", cmd_task_approve, "leads: approve a Proposal by its number (catalog: admins create a proposed subtask)", under=tsub)
    ap.add_argument("proposal_id", metavar="number", help="the Proposal's number (catalog: the proposal id)")
    ap.add_argument("--milestone", help="put it in this milestone as you approve it (the start of its title)")
    project(ap)
    add("reject", cmd_task_reject, "admins only: decline a proposed subtask (catalog projects)", under=tsub).add_argument("proposal_id", metavar="proposal-id")
    tn = project(add("new", cmd_task_new, "write a task: a Draft (leads: --open to open it now)", under=tsub))
    tn.add_argument("title", nargs="+")
    _body_args(tn)
    tn.add_argument("--open", action="store_true", help="leads: open it now, for anyone who joined to claim")
    tn.add_argument("--milestone", help="put it in this milestone: the start of its title (with --offer, or its number)")
    tn.add_argument("--offer", metavar="PERSON", help="leads: open it and offer it to this member: their name (or its start), or member id")
    _detail_args(tn, editing=False)
    add("open", cmd_task_open, "leads: open a Draft", task=True, under=tsub)
    add("send-back", cmd_task_send_back, "leads: send a Proposal back to its author as a Draft, with your comment",
        task=True, under=tsub).add_argument("-m", "--message", required=True, help="your comment for its author")
    dc = add("decline", cmd_task_decline, "leads: decline a Proposal", task=True, under=tsub)
    dc.add_argument("--reason", required=True, help="why, for its author")
    dc.add_argument("--duplicate-of", metavar="task", help="the task it duplicates, a task in this project: its number or id")
    add("reopen", cmd_task_reopen, "leads: reopen a declined Proposal", task=True, under=tsub)
    te = add("edit", cmd_task_edit, "change a task's title or body (leads; its author while it's a Draft or Proposed)", task=True, under=tsub)
    te.add_argument("--title")
    _body_args(te)
    _detail_args(te, editing=True)
    rv = add("review", cmd_task_review, "review a task In review that you don't own: approve it, or ask for changes",
             task=True, under=tsub)
    verdict = rv.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--approve", action="store_true", help="approve it")
    verdict.add_argument("--request-changes", nargs="?", const="", metavar="NOTE", help="ask for changes, saying what to change")
    rv.add_argument("-m", "--message", help="with --approve: a note for its owners")
    add("start", cmd_task_start, "start your own copy of a template: it's yours, Claimed, with the template's brief",
        task=True, under=tsub)
    add("drop", cmd_task_drop, "drop a copy of a template you own (deleted if you started it and nobody else touched it; archived otherwise)",
        task=True, under=tsub)
    add("archive", cmd_task_archive, "leads: archive a template (no new copies), or a task, off the Tasks tab", task=True, under=tsub)
    add("unarchive", cmd_task_unarchive, "leads: unarchive a template, a task, or an archived copy", task=True, under=tsub)
    add("milestone", cmd_task_milestone, "put a task in a milestone (the start of its title), or none", task=True,
        under=tsub).add_argument("milestone", help="the milestone, or none")
    st = add("subtask", cmd_task_subtask, "add a subtask to a task you own (leads: any task)", task=True, under=tsub)
    st.add_argument("title", nargs="+")
    _body_args(st)
    # Leads run projects (STA-304 to STA-312): about, milestones, offers, post/comment moderation, admin.
    # `task new --offer` and `comment hide|unhide` are theirs too, reached through task new and comment above.
    leads.register(sub, tsub, add, project)

    n = sub.add_parser("neuron", help="Marin Neuron Atlas: claim a neuron so nobody else takes it")
    nsub = n.add_subparsers(dest="neuron_cmd", required=True)
    for name, fn, help in (
        ("claim", cmd_neuron_claim, "hold a neuron for 7 days (again on one you hold: renew); an explained one is a challenge"),
        ("renew", cmd_neuron_claim, "restart the 7 days on a neuron you hold"),
        ("release", cmd_neuron_release, "give a neuron up"),
        ("who", cmd_neuron_who, "who holds a neuron, if anyone"),
    ):
        sp = add(name, fn, help, under=nsub)
        sp.add_argument("neuron_id", metavar="neuron-id", help="e.g. L40-N25546")
        if name == "claim":
            sp.add_argument("note", nargs="*", help="optional: what you'll test (up to 140 characters)")
    add("mine", cmd_neuron_mine, "the neurons you hold", under=nsub)

    d = sub.add_parser("design", help="design an experiment before you run it: template, checks, review")
    dsub = d.add_subparsers(dest="design_cmd", required=True)
    dn = add("new", cmd_design_new, "write a DESIGN.md with the six stages to fill in", under=dsub)
    dn.add_argument("path", nargs="?", default=".", help="a folder (gets DESIGN.md) or a .md file, e.g. EXPERIMENT.md")
    dn.add_argument("--force", action="store_true", help="overwrite an existing file")
    add("check", cmd_design_check, "check a design file: every stage filled in, a baseline named, ... (no model)",
        under=dsub).add_argument("path", nargs="?", default=".", help="the design file, or its folder")
    add("guide", cmd_design_guide, "how to design one, stage by stage", under=dsub)
    project(add("review", cmd_design_review, "ask the Stationhouse assistant to critique a design (signed in)",
                under=dsub)).add_argument("path", nargs="?", default=".", help="the design file, or its folder")

    def wiz(name, fn, help, path=False):
        sp = add(name, fn, help, under=dsub)
        sp.add_argument("--session", help="design session id (default: this repo and branch's)")
        sp.add_argument("--repo", help="hf:owner/name or github:owner/name (default: from the git remote)")
        if path:
            sp.add_argument("path", nargs="?", default=".", help="the design file, or its folder")
        return sp

    st = wiz("start", cmd_design_start, "Experimentation Wizard: start the three-round design review before an experiment PR")
    st.add_argument("title", nargs="+")
    no_files = "send the design alone, without the files this branch changes"
    rd = wiz("round", cmd_design_round, "submit the design for the next review round (the contributor answers it)", path=True)
    rd.add_argument("--no-change-reason", help="why the design stays as it was after the last round's answers")
    rd.add_argument("--no-files", action="store_true", help=no_files)
    wiz("answer", cmd_design_answer, "answer the waiting round yourself, in a terminal")
    wiz("status", cmd_design_status, "the review's rounds and answers")
    fin = wiz("finalize", cmd_design_finalize, "after round 3: record the design and get the Design-Session line for the PR",
              path=True)
    fin.add_argument("--no-files", action="store_true", help=no_files)
    fin.add_argument("--no-trace", action="store_true", help="don't share your coding agent's transcript of the review")
    at = wiz("attach-trace", cmd_design_attach_trace, "share your coding agent's transcript of a finalized review, unless you turned that off on its page")
    at.add_argument("--file", help="the agent's session log (default: under Claude Code, this session's own)")
    at.add_argument("--agent", choices=design_trace.AGENTS, help="the agent whose log --file is (default: the one this runs under)")
    g = add("gate", cmd_design_gate, "is this push an experiment, and was its design reviewed? (exit 2 = blocked)", under=dsub)
    g.add_argument("--repo", help="hf:owner/name or github:owner/name (default: from the git remote)")
    g.add_argument("--base", help="compare against this ref (default: origin's default branch)")
    g.add_argument("--body-file", help="the PR description, if the design is in its ## Design section")
    g.add_argument("--hook", action="store_true", help="run as a Claude Code PreToolUse hook (tool call on stdin)")
    g.add_argument("--pre-push", nargs="?", const="", default=None, metavar="REMOTE_URL", help="run as a git pre-push hook")

    rdx = sub.add_parser("rounds", help="experiments open for review: say whether each should run; your coding agent can prepare the review")
    rdsub = rdx.add_subparsers(dest="rounds_cmd", required=True)
    add("list", cmd_rounds_list, "the experiments open for review, until when, and the ones you reviewed", under=rdsub)
    add("signup", cmd_rounds_signup, "sign up as a reviewer on a project, once", under=rdsub).add_argument(
        "project_id", nargs="?", metavar="project", help="project id (default: the only one with experiments to review)")
    add("template", cmd_rounds_template, "print the review to fill in, as JSON", under=rdsub).add_argument(
        "round", help="the round's number in `rounds list`")
    add("draft", cmd_rounds_draft, "prepare a review: checks it, and gives the link where you confirm and send it", under=rdsub).add_argument(
        "--file", required=True, help="the review as JSON (from `rounds template`), or - for stdin")
    asx = sub.add_parser("assess", help="incident assessments: three people assess each blind; your coding agent can help")
    asub = asx.add_subparsers(dest="assess_cmd", required=True)
    add("list", cmd_assess_list, "the incidents, how far along each is, and which you can assess", under=asub)
    add("next", cmd_assess_next, "pick an incident for you to assess (the one closest to its reveal), and hold it a while", under=asub)
    add("show", cmd_assess_show, "an incident's card: what happened, its sources, and where its assessments stand",
        under=asub).add_argument("task_id", metavar="task", help="its number (12) or id")
    add("template", cmd_assess_template, "print the answers to fill in, as JSON, each with its hint", under=asub)
    asb = add("submit", cmd_assess_submit, "submit your assessment of an incident (final); after the third, it's posted as a comment",
              under=asub)
    asb.add_argument("task_id", metavar="task", help="its number (12) or id")
    asb.add_argument("--file", required=True, help="the answers as JSON (from `assess template`), or - for stdin")
    asb.add_argument("--agent", choices=assess.AGENTS,
                     help="the coding agent that helped (default: the one this runs under: Claude Code, Codex, Antigravity or pi, else none)")
    asb.add_argument("--agent-name", help="the agent's name, if it's another one (e.g. Cursor)")
    asb.add_argument("--model", help="the model it ran, e.g. claude-opus-5-5")
    asb.add_argument("--no-trace", action="store_true", help="don't send the agent's transcript with this one")
    asb.add_argument(assess.PRINT_ANSWERS_FLAG, action="store_true",
                     help="with --file -, if the incident is held for the public log and the answers can't be kept in any file, "
                          "print them on stdout (by default they aren't printed: stdout may be logged)")
    asb.add_argument("--transcript", metavar="FILE",
                     help="the agent's session log to send the transcript from, in --agent's format (claude-code, codex, antigravity or pi); "
                          "without it, only a Claude Code session's own log is found")
    add("consent", cmd_assess_consent, "whether your agent's transcripts go with your assessments (read-only; the site has no switch for it at the moment)",
        under=asub)

    act = project(add("activity", cmd_activity, "a project's updates and what happened: tasks completed, posts, milestones"))
    act.add_argument("project_id", nargs="?", metavar="project", help="the project (default: the one you work in)")
    only = act.add_mutually_exclusive_group()
    for f in updates.FILTERS:
        only.add_argument(f"--{f}", action="store_true",
                          help="only pull requests and discussions from its Hugging Face & GitHub repos" if f == "hf-github" else f"only {f}")
    act.add_argument("--all", action="store_true", help="everything, not just the latest 30")
    act.add_argument("--member", action="store_true",
                     help="your own activity log instead: counts and the date of the last one (only you see it)")
    act.add_argument("--since", metavar="PERIOD", help="with --member: all, this-month, this-week or a date (YYYY-MM-DD)")

    src = project(add("sources", cmd_sources, "a project's Hugging Face & GitHub repos; leads: add, remove, hide, show"))
    src.add_argument("words", nargs="*", metavar="[action] project [link|thread]",
                     help="<project> to list; leads: add|remove <project> <link>, hide|show <project> hf#44")
    unp = project(add("unnamed-prs", leads.cmd_unnamed_prs, "leads: open PRs in two-way repos that name no task; link, propose or dismiss each"))
    unp.add_argument("words", nargs="*", metavar="[action] project [pr] [task]",
                     help="<project> to list; leads: link <project> hf#57 <task>, propose|dismiss <project> hf#57")
    op = add("open", cmd_open, "open a thread from the last `discussions|activity <project> --hf-github` list")
    op.add_argument("n", help="its row number (discussions) or #number (activity)")
    op.add_argument("--print", action="store_true", help="print the link instead of opening a browser")

    up = sub.add_parser("update", help="project updates: leads post them (admins, on a project with no leads); followers get them by email and in their Inbox")
    usub = up.add_subparsers(dest="update_cmd", required=True)
    statuses = ", ".join(updates.STATUSES)
    upp = project(add("post", cmd_update_post, "leads only (admins, on a project with no leads): post an update (its first line is its title); opens $EDITOR without --file",
                      under=usub))
    upp.add_argument("project_id", nargs="?", metavar="project", help="the project (default: the one you work in)")
    upp.add_argument("--status", help=f"one of {statuses} (default: the last one used; on-track for the first)")
    upp.add_argument("--file", help="read the Markdown from this file, or - for stdin")
    upe = add("edit", cmd_update_edit, "leads only (an admin their own, on a project with no leads): edit an update; nobody is emailed again", under=usub)
    upe.add_argument("update_id", metavar="update-id")
    upe.add_argument("--status", help=f"one of {statuses}")
    upe.add_argument("--file", help="the new Markdown from this file, or - for stdin (default: your editor)")
    upd = add("delete", cmd_update_delete, "leads only (an admin their own, on a project with no leads): delete an update", under=usub)
    upd.add_argument("update_id", metavar="update-id")
    upd.add_argument("--yes", action="store_true", help="don't ask first")
    add("show", cmd_update_show, "one update in full", under=usub).add_argument("update_id", metavar="update-id")
    upl = project(add("latest", cmd_update_latest, "a project's latest update", under=usub))
    upl.add_argument("project_id", nargs="?", metavar="project", help="the project (default: the one you work in)")

    hk = sub.add_parser("hooks", help="git hooks for Stationhouse project repos")
    hsub = hk.add_subparsers(dest="hooks_cmd", required=True)
    hi = add("install", cmd_hooks_install, "add the design gate as this repo's git pre-push hook", under=hsub)
    hi.add_argument("--dir", default=".", help="the repo (default: here)")
    hi.add_argument("--force", action="store_true", help="replace an existing pre-push hook")
    add("mcp", cmd_mcp, "run the Experimentation Wizard MCP server (stdio) for coding agents")

    e = project(add("explore", cmd_explore, "for agents/scripts: which tasks a question is about and who is on them (no model)"))
    e.add_argument("question", nargs="*", help="e.g. who is working on the scorer?")
    # explore no longer uses a local model at all; the flag is still accepted so old scripts don't break.
    e.add_argument("--no-llm", action="store_true", help=argparse.SUPPRESS)
    w = project(add("find-work", cmd_find_work, "pick an open task for you to do (project management: tasks --state unclaimed)",
                    aliases=["work"]))
    w.add_argument("about", nargs="*", help="what you're into, e.g. adversarial prompts")
    w.add_argument("--limit", type=int, default=3, help="how many tasks to suggest (default 3)")
    add("train", cmd_train, "watch the welcome train again")
    ad = sub.add_parser("admin", help="admins only: platform settings")
    adsub = ad.add_subparsers(dest="admin_cmd", required=True)
    mv = add("cli-min-version", cmd_admin_cli_min_version,
             "the oldest CLI version still served (older ones are blocked); give a version to set it", under=adsub)
    mv.add_argument("version", nargs="?", help="e.g. 0.2.0")
    mv.add_argument("--clear", action="store_true", help="remove the minimum: every version is served")
    mv.add_argument("--force", action="store_true",
                    help="set it even above the newest release on the public mirror, or when that can't be read")
    leads.register_admin(adsub, add)
    add("skills-install", cmd_skills_install, "install the agent skills (Claude Code)").add_argument("--dir", help="skills directory (default ~/.claude/skills)")
    am = add("agents-md", cmd_agents_md, "write the usage rules into AGENTS.md for other coding agents (Codex, Cursor, ...)")
    am.add_argument("--dir", default=".", help="project directory (default: here)")
    am.add_argument("--print", action="store_true", help="print the section instead of writing a file")
    ug = add("upgrade", upgrade.cmd_upgrade, "update this CLI to the newest release, with the tool that installed it "
             "(uv, pipx or pip); runs even when this version is no longer supported", aliases=("self-update",))
    ug.add_argument("--check", action="store_true", help="only say whether a newer release is out")
    ug.add_argument("--version", metavar="X.Y.Z", help="install this release instead (to go back to one, say)")
    return p


def _command_names(parser) -> set[str]:
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))  # noqa: SLF001
    return set(sub.choices)


# Commands a question can start with ("who is on the scorer?", "claim the scorer task for me"): when
# what follows doesn't parse as the command, it's a question. Commands with free text or required
# options (task, explore, assign, ...) always get their own error instead.
QUESTION_STARTERS = {"who", "context", "claim", "release", "mine", "projects", "project", "unclaimed", "prs", "whoami", "inbox", "todo",
                     "about", "milestones", "offers"}


def _task_show(parser, argv):
    """`task 12` is `task show 12`: argparse can't hold both `task <number>` and `task claim`."""
    if len(argv) >= 2 and argv[0] == "task" and not argv[1].startswith("-"):
        task = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices["task"]  # noqa: SLF001
        names = _command_names(task)
        if argv[1] not in names:
            return ["task", "show", *argv[1:]]
    return argv


def _message_draft(parser, argv):
    """`message @ada "text"` is `message draft @ada "text"`, as `task 12` is `task show 12`."""
    lead = next((i for i, a in enumerate(argv) if a != "--json"), len(argv))
    rest = argv[lead:]
    if len(rest) >= 2 and rest[0] == "message" and not rest[1].startswith("-"):
        message = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices["message"]  # noqa: SLF001
        if rest[1] not in _command_names(message):
            return [*argv[:lead], "message", "draft", *rest[1:]]
    return argv


def _parse(parser, argv, questions=True):
    """Commands run as commands; anything else a person types is a question for the assistant.
    `stationhouse who add-question` is the `who` command; `stationhouse who is working on the scorer?`
    and `stationhouse what should I do next` are questions. A near-miss like `claimm x` is an error,
    not a question, so a typo never quietly goes to the assistant. questions=False (a /command typed
    in the chat) parses strictly."""
    argv = _message_draft(parser, _task_show(parser, argv))
    if not questions or not argv or argv[0].startswith("-"):
        return parser.parse_args(argv)
    if argv[0] == "help":
        parser.print_help()
        raise SystemExit(0)
    commands = _command_names(parser)
    if argv[0] not in commands:
        close = difflib.get_close_matches(argv[0], commands, n=1, cutoff=0.8)
        if close and len(argv) <= 3:
            parser.error(f"unknown command {argv[0]!r}; did you mean `{close[0]}`?")
        return parser.parse_args(["ask", *argv])
    looks_like_a_sentence = argv[0] in QUESTION_STARTERS and len(argv) >= 3 and not any(a.startswith("-") for a in argv)
    if not looks_like_a_sentence:
        return parser.parse_args(argv)
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return parser.parse_args(argv)
    except SystemExit as e:
        if e.code == 0:
            raise
        return parser.parse_args(["ask", *argv])


def _sign_in_to(args) -> str:
    """What a signed-out caller was trying to do, for "Sign in to <this>: stationhouse login"."""
    task, neuron = getattr(args, "task_id", "that task"), getattr(args, "neuron_id", "that neuron")
    update, project = getattr(args, "update_id", "that update"), getattr(args, "project_id", None) or "this project"
    if args.fn is cmd_join_follow:
        page = getattr(args, "page", None)
        return f"{args.cmd} " + (f"page {page}" if page else (getattr(args, "project_id", None) or "this project"))
    return {
        cmd_claim: f"claim {task}", cmd_release: f"release {task}", cmd_assign: f"assign {task}",
        cmd_mine: "see your tasks", cmd_inbox: "see your inbox", cmd_messages: "read your messages",
        cmd_message_draft: "write a message", cmd_message_confirm: "send a message", cmd_message_drafts: "see your drafts",
        cmd_message_discard: "discard a draft", cmd_message_block: "block or unblock someone", cmd_message_report: "report a message",
        cmd_neuron_claim: f"claim {neuron}", cmd_neuron_release: f"release {neuron}", cmd_neuron_mine: "see your neurons",
        cmd_task_create: "propose a subtask", cmd_task_request: "request a task",
        cmd_task_proposals: "review proposals", cmd_task_approve: "approve a proposal", cmd_task_reject: "reject a proposal",
        cmd_chat: "ask the assistant", cmd_explore: "ask the assistant", cmd_find_work: "find work for you",
        cmd_following: "see what you follow", cmd_research: "read Our Research",
        # Project management from the CLI (#452): every write signs in first.
        cmd_move: f"move {task}", cmd_comment: f"comment on {task}", cmd_unassign: f"change who's on {task}",
        cmd_propose: "propose a task", cmd_task_new: "write a task", cmd_task_decline: f"decline {task}",
        cmd_task_edit: f"edit {task}", cmd_task_milestone: f"move {task} to a milestone", cmd_task_subtask: "add a subtask",
        # Updates and Activity (#444): members only, like the site's Activity.
        cmd_activity: f"see the activity in {project}", cmd_update_latest: f"read the latest update in {project}",
        cmd_update_show: f"read update {update}", cmd_update_post: f"post an update to {project}",
        cmd_update_edit: f"edit update {update}", cmd_update_delete: f"delete update {update}",
        # Incident assessments: the project is members' (admins', while it's admin-only) alone.
        cmd_rounds_list: "see the experiments to review", cmd_rounds_signup: "sign up to review",
        cmd_rounds_template: "review an experiment", cmd_rounds_draft: "review an experiment",
        cmd_assess_list: "see the incidents", cmd_assess_next: "pick an incident", cmd_assess_show: f"see incident {task}",
        cmd_assess_template: "get the assessment form", cmd_assess_submit: f"assess incident {task}",
        cmd_assess_consent: "see whether your agent's transcripts go with your assessments",
    }.get(args.fn, "do that")


def _print_sign_in(args, argv):
    """Signed out, an action (or a member-only read): say what to sign in for, and to run it again (STA-335)."""
    print(f"Sign in to {_sign_in_to(args)}: stationhouse login", file=sys.stderr)
    print(f"(then run stationhouse {' '.join(argv)} again)", file=sys.stderr)


def main(argv=None, questions=True):
    import re
    argv = sys.argv[1:] if argv is None else list(argv)
    # Below the platform's minimum, no command runs, even ones that never call it, but `upgrade` (which
    # fixes it) and help and --version (which say to run it): versioncheck.exempt.
    # The design gate is the exception: it runs as a git or agent hook and lets a push through when it
    # can't decide, and its own calls to the platform get the 426 (versioncheck.py).
    if [a for a in argv if not a.startswith("-")][:2] != ["design", "gate"]:
        try:
            versioncheck.check(argv=argv)
        except UpgradeRequired as e:
            print(e, file=sys.stderr)
            return 1
    parser = build_parser()
    args = _parse(parser, argv, questions)
    for attr in ("task_id", "parent"):
        if hasattr(args, attr) and not re.match(TASK_ID, getattr(args, attr)):
            print(f"error: {getattr(args, attr)!r} isn't a valid task id", file=sys.stderr)
            return 2
    # The train never plays for hooks and the MCP server: their stdout/stderr belong to the agent.
    if args.fn not in (cmd_train, cmd_mcp, cmd_design_gate):
        train.welcome(bool(getattr(args, "json", False)))
    try:
        code = args.fn(args)
    except UpgradeRequired as e:
        print(e, file=sys.stderr)
        return 1
    except SignInRequired:
        _print_sign_in(args, argv)
        return 1
    except NotFound as e:
        print(e, file=sys.stderr)
        return 1
    except (AuthError, ApiError) as e:
        print(f"error: {e}", file=sys.stderr)
        hint = getattr(e, "hint", None)
        if hint:
            # The CLI's own line under the platform's message, grey (dim) on a terminal.
            print(" " * len("error: ") + pm.dim(hint, sys.stderr), file=sys.stderr)
        return 1
    except TimeoutError:
        # A call that got no answer in time, wherever it was made: say so, don't dump a traceback.
        print("error: Stationhouse didn't answer in time. Check your connection and try again.", file=sys.stderr)
        return 1
    except (ConnectionError, http.client.HTTPException, ssl.SSLError) as e:
        print(f"error: the connection to Stationhouse failed ({e or type(e).__name__}). Try again.", file=sys.stderr)
        return 1
    except EOFError:
        # No terminal to read from (a piped or background shell): say so, don't dump a traceback.
        print("error: this needs a terminal to type into. Run it in a normal terminal window.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if signed_in() and not getattr(args, "json", False) and args.fn not in (cmd_train, cmd_mcp, cmd_design_gate):
        connect.tip()
    return code or 0


if __name__ == "__main__":
    sys.exit(main())
