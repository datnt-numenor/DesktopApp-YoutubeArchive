"""Data location shared by every entry point; standard library only, so the window can open early."""

import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
# Keep the desktop edition completely separate from the web project's database
# and downloaded media. The directory can still be moved with this environment
# variable when the user wants to place a large archive on another drive.
LOCAL_DATA_DIR = Path(os.environ.get("YTARCHIVE_DESKTOP_DATA_DIR", BASE_DIR / "data"))
