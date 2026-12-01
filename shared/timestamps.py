"""UTC timestamps for Bluebell's SQLite databases."""

from datetime import datetime, timezone


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
