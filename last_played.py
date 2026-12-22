"""Remember the last song played, for "Continue listening" on the dashboard.

The desktop window runs in private mode, so localStorage is lost when the app closes; this file is
what survives a restart.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from config import LOCAL_DATA_DIR

logger = logging.getLogger(__name__)

LAST_PLAYED_PATH = LOCAL_DATA_DIR / "last-played.json"
_lock = threading.Lock()


@dataclass(frozen=True)
class LastPlayed:
    playlist_id: int
    video_id: int


def read_last_played(path: Path | None = None) -> LastPlayed | None:
    path = path or LAST_PLAYED_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return LastPlayed(playlist_id=int(data["playlist_id"]), video_id=int(data["video_id"]))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Ignoring unreadable last-played file %s", path, exc_info=True)
        return None


def write_last_played(played: LastPlayed, path: Path | None = None) -> None:
    path = path or LAST_PLAYED_PATH
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(played)), encoding="utf-8")
        temporary.replace(path)
