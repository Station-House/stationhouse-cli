"""Social Today from the CLI (STA-529): the experiment cards (`stationhouse experiments`, GET
/api/v1/experiments/cards) and Today's two rows (`stationhouse feed`, GET /api/v1/feed). Anyone may
read both, signed in or not, where the server has public reading on.
"""
import urllib.parse

from .client import NotFound, request
from .research import day_label


def fetch_experiments(days: int | None = 7, project: str | None = None) -> dict:
    query = {"days": str(days) if days else "all"}
    if project:
        query["project"] = project
    return request("GET", "/api/v1/experiments/cards", query=query) or {}


def render_experiments(data: dict, days: int | None = 7, out=print) -> None:
    """Each card, newest first: date · project · status, its title, its subheading, its link; featured ones marked."""
    cards = data.get("cards") or []
    if not cards:
        out(f"No experiments in the past {days} days." if days else "No experiments yet.")
        return
    featured = {i for ids in (data.get("featured") or {}).values() for i in ids}
    for i, card in enumerate(cards):
        if i:
            out("")
        mark = " · Featured on Today" if card.get("id") in featured else ""
        out(f"{day_label(card.get('date'))} · {card.get('projectId', '')} · {card.get('status', '')}{mark}")
        out(f"  {card.get('title', '')}")
        if card.get("subheading"):
            out(f"  {card['subheading']}")
        out(f"  {card.get('pageUrl') or card.get('href') or ''}")


def featured_path(project_id: str) -> str:
    return f"/api/v1/projects/{urllib.parse.quote(project_id, safe='')}/featured-experiments"


def set_featured(card_id: str, on: bool) -> dict:
    """Features (or unfeatures) one experiment card on Today, for one who runs its project: the
    project's other featured cards stay. The server refuses a third, and anyone who isn't a lead."""
    cards = fetch_experiments(None).get("cards") or []
    card = next((c for c in cards if c.get("id") == card_id), None)
    if card is None:
        raise NotFound(f"Not found: {card_id}", 404, {})
    path = featured_path(card["projectId"])
    ids = (request("GET", path) or {}).get("ids") or []
    wanted = [*ids, card_id] if on and card_id not in ids else [i for i in ids if on or i != card_id]
    saved = request("PUT", path, {"ids": wanted}) or {}
    return {"projectId": card["projectId"], "card": card_id, "ids": saved.get("ids", wanted)}


def render_featured(data: dict, out=print) -> None:
    ids = data.get("ids") or []
    out(f"Featured on Today for {data.get('projectId', '')}: {len(ids)} of 2")
    for i in ids:
        out(f"  {i}")


def fetch_feed() -> dict:
    return request("GET", "/api/v1/feed") or {}


def _row(title: str, items: list, out) -> None:
    out(title)
    for item in items:
        out(f"  {item.get('label', '')}: {item.get('title', '')}")
        if item.get("subheading"):
            out(f"    {item['subheading']}")
        out(f"    {item.get('href', '')}")


def render_feed(data: dict, out=print) -> None:
    """News for you, then Trending from Stationhouse; an empty row is left out."""
    rows = [("News for you", data.get("news") or []), ("Trending from Stationhouse", data.get("trending") or [])]
    shown = [(title, items) for title, items in rows if items]
    if not shown:
        out("Nothing new on Stationhouse yet.")
        return
    for i, (title, items) in enumerate(shown):
        if i:
            out("")
        _row(title, items, out)
