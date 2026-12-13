"""The plugin's SessionStart hook: "You have N unread Stationhouse messages…" when there are any.
Counts only, never message text, so nothing another member wrote reaches the session unasked. Silent
when signed out, at 0, when the platform has messages off (404), on any error, and after 3 seconds.
Uses the CLI code shipped in this plugin (stdlib only) and the contributor's `stationhouse login` session.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

try:
    from stationhouse_cli import messages
except Exception:  # noqa: BLE001
    sys.exit(0)

sys.exit(messages.hook())
