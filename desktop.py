"""Launch the local FastAPI application in a native desktop window.

The window opens first with a loading screen. The web application and its libraries take seconds
to import when Windows has to read them from disk, so the server thread imports them instead.
Keep module-level imports here light: no uvicorn, config, main or anything that imports them.
"""

from __future__ import annotations

import ctypes
import html
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from urllib.parse import urlparse

import webview

from paths import LOCAL_DATA_DIR
from sync_lock import acquire_file_lock

if TYPE_CHECKING:
    import uvicorn


HOST = "127.0.0.1"
PREFERRED_PORT = 8765
APP_USER_MODEL_ID = "DesktopYouTubeArchive.LocalApp"
APP_TITLE = "Tuneshelf"
ICON_PATH = Path(__file__).resolve().parent / "static" / "img" / "tuneshelf.ico"
AUTH_WINDOW_WIDTH = 900
AUTH_WINDOW_HEIGHT = 650
AUTH_WINDOW_MIN_SIZE = (760, 560)
WINDOW_BACKGROUND = "#121212"
SERVER_RESTART_DELAY_SECONDS = 1.0
# Startup errors are reported at once; this only bounds a slow disk on the first run after a boot.
SERVER_START_TIMEOUT_SECONDS = 120.0
DESKTOP_LOG_PATH = LOCAL_DATA_DIR / "logs" / "desktop.log"
INSTANCE_LOCK_PATH = LOCAL_DATA_DIR / "desktop.lock"
ALREADY_RUNNING_MESSAGE = f"{APP_TITLE} đang chạy. Hãy dùng cửa sổ đang mở."
AUTH_PATHS = {"/login"}
SPLASH_LOGO_PATH = ICON_PATH.with_name("logo-small.svg")
SPLASH_TEMPLATE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><title>Tuneshelf</title><style>
html, body { height: 100%; margin: 0; }
body { background: #121212; color: #fff; display: grid; place-content: center; justify-items: center;
       gap: 14px; padding: 24px; box-sizing: border-box; text-align: center; cursor: default;
       font: 15px "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif; }
svg { width: 88px; height: 88px; }
h1 { font-size: 24px; margin: 6px 0 0; }
p { color: #b3b3b3; margin: 0; max-width: 46ch; line-height: 1.5; }
.bar { width: 160px; height: 3px; border-radius: 2px; background: #2e2e2e; overflow: hidden; }
.bar::after { content: ""; display: block; width: 40%; height: 100%; border-radius: 2px;
              background: #a9dcae; animation: slide 1.2s ease-in-out infinite alternate; }
@keyframes slide { to { transform: translateX(150%); } }
@media (prefers-reduced-motion: reduce) { .bar::after { animation: none; width: 100%; } }
</style></head><body>__LOGO__<h1>Tuneshelf</h1>__BODY__</body></html>"""
SPLASH_LOADING = '<p role="status">Đang mở thư viện nhạc…</p><div class="bar" aria-hidden="true"></div>'
SPLASH_ERROR = '<p role="alert">Không mở được thư viện nhạc. Hãy đóng cửa sổ rồi mở lại. Chi tiết lỗi nằm trong __LOG__</p>'
logger = logging.getLogger("desktop")


class StartupTimer:
    """Collect when each startup step finished, in seconds since Windows created the process."""

    def __init__(self) -> None:
        self._offset = process_age_seconds() - time.perf_counter()
        self._marks: list[tuple[str, float]] = []

    def mark(self, step: str) -> None:
        self._marks.append((step, time.perf_counter() + self._offset))

    def log(self) -> None:
        logger.info("Startup timing: %s", ", ".join(f"{step} {at:.1f}s" for step, at in self._marks))


def process_age_seconds() -> float:
    """Return how long this process has existed, which includes starting Python itself."""
    if sys.platform != "win32":  # pragma: no cover - desktop target is Windows
        return 0.0
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    created, exited, kernel, user, now = (ctypes.c_ulonglong() for _ in range(5))
    handle = ctypes.c_void_p(kernel32.GetCurrentProcess())
    if not kernel32.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
    ):
        return 0.0
    kernel32.GetSystemTimeAsFileTime(ctypes.byref(now))
    return max(0.0, (now.value - created.value) / 10_000_000)


def splash_html(body: str = SPLASH_LOADING) -> str:
    logo = SPLASH_LOGO_PATH.read_text(encoding="utf-8")
    return SPLASH_TEMPLATE.replace("__LOGO__", logo).replace("__BODY__", body)


def configure_desktop_logging() -> None:
    """Persist desktop and background-server failures for later diagnosis."""
    DESKTOP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        DESKTOP_LOG_PATH,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    for target in (logger, logging.getLogger("uvicorn.error")):
        target.handlers.clear()
        target.addHandler(handler)
        target.setLevel(logging.INFO)
        target.propagate = False


def acquire_single_instance_lock(path: Path = INSTANCE_LOCK_PATH) -> BinaryIO | None:
    """Return a lock held for the process lifetime, or None when another app instance owns it.

    Two instances would run two download queues on one database, and each startup closes the
    other's in-progress syncs as interrupted.
    """
    try:
        return acquire_file_lock(path)
    except OSError:
        return None


def show_already_running_message() -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, ALREADY_RUNNING_MESSAGE, APP_TITLE, 0x40)
    else:  # pragma: no cover - desktop target is Windows
        print(ALREADY_RUNNING_MESSAGE, file=sys.stderr)


def configure_windows_app_identity() -> None:
    """Give the pythonw-hosted window its own taskbar application identity."""
    if sys.platform == "win32":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)


def choose_local_port() -> int:
    """Use the stable desktop port when available, otherwise choose a free one."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        try:
            probe.bind((HOST, PREFERRED_PORT))
            return PREFERRED_PORT
        except OSError:
            probe.bind((HOST, 0))
            return int(probe.getsockname()[1])


def wait_until_listening(port: int, timeout_seconds: float = 15.0) -> None:
    wait_until_server_ready(port, threading.Event(), timeout_seconds)


def wait_until_server_ready(
    port: int,
    startup_failed: threading.Event,
    timeout_seconds: float = 15.0,
    stop_event: threading.Event | None = None,
) -> bool:
    """Wait for the local server, failing early after an application startup error.

    Return False when stop_event is set first, because the window was closed while loading.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if startup_failed.is_set():
            raise RuntimeError("The local application server failed during startup; see desktop.log")
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
            probe.settimeout(0.25)
            if probe.connect_ex((HOST, port)) == 0:
                return True
        time.sleep(0.1)
    raise RuntimeError("The local application server did not start in time")


def create_local_server(port: int) -> uvicorn.Server:
    """Build the server. The first call imports the whole application, which is the slow part."""
    import uvicorn

    from main import app

    config = uvicorn.Config(
        app,
        host=HOST,
        port=port,
        log_level="info",
        access_log=False,
        log_config=None,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    return server


def supervise_local_server(
    port: int,
    stop_event: threading.Event,
    server_state: dict[str, uvicorn.Server],
    startup_failed: threading.Event | None = None,
    *,
    restart_delay_seconds: float = SERVER_RESTART_DELAY_SECONDS,
    timer: StartupTimer | None = None,
) -> None:
    """Keep the local API alive while the desktop window is open."""
    restart_count = 0
    while not stop_event.is_set():
        server = None
        try:
            server = create_local_server(port)
            if timer is not None and restart_count == 0:
                timer.mark("app loaded")
            server_state["server"] = server
            # The window may have been closed while the application was still importing.
            if stop_event.is_set():
                break
            server.run()
        except BaseException:  # noqa: BLE001 - a dead server must not leave a frozen-looking UI
            logger.exception("Local media server crashed")
            if startup_failed is not None and (server is None or not server.started):
                startup_failed.set()
                break
        finally:
            if server is not None and server_state.get("server") is server:
                server_state.pop("server", None)

        if stop_event.is_set():
            break

        restart_count += 1
        logger.error(
            "Local media server stopped unexpectedly; restarting in %.1f second(s) (attempt %d)",
            restart_delay_seconds,
            restart_count,
        )
        stop_event.wait(restart_delay_seconds)


def is_auth_url(url: str | None) -> bool:
    """Return whether a desktop URL belongs to the public authentication flow."""
    if not url:
        return False
    return urlparse(url).path in AUTH_PATHS


def center_auth_window(window: webview.Window, screen: object | None) -> None:
    """Restore the compact login window and place it in the screen center."""
    window.restore()
    window.resize(AUTH_WINDOW_WIDTH, AUTH_WINDOW_HEIGHT)
    if screen is None:
        return

    x = int(screen.x + max(0, (screen.width - AUTH_WINDOW_WIDTH) // 2))
    y = int(screen.y + max(0, (screen.height - AUTH_WINDOW_HEIGHT) // 2))
    window.move(x, y)


def bind_window_mode_changes(window: webview.Window, screen: object | None) -> None:
    """Keep authentication compact and maximize all authenticated pages."""
    current_mode = "auth"

    def update_window_mode() -> None:
        nonlocal current_mode
        current_url = window.get_current_url()
        if not current_url:
            return

        next_mode = "auth" if is_auth_url(current_url) else "app"
        if next_mode == current_mode:
            return

        if next_mode == "app":
            window.maximize()
        else:
            center_auth_window(window, screen)
        current_mode = next_mode

    window.events.loaded += update_window_mode


def show_app_when_ready(
    window: webview.Window,
    port: int,
    startup_failed: threading.Event,
    stop_event: threading.Event,
    timer: StartupTimer,
) -> None:
    """Replace the loading screen with the app once the server answers. Runs beside the GUI loop."""
    try:
        # Navigating before the loading screen has finished could be undone by it.
        while not window.events.loaded.wait(0.1):
            if stop_event.is_set():
                return
        timer.mark("window ready")
        if not wait_until_server_ready(port, startup_failed, SERVER_START_TIMEOUT_SECONDS, stop_event):
            return
        timer.mark("server ready")
        logger.info("Desktop app started on http://%s:%d", HOST, port)

        logged = False

        def log_first_page() -> None:
            nonlocal logged
            if not logged:
                logged = True
                timer.mark("first page")
                timer.log()

        window.events.loaded += log_first_page
        window.load_url(f"http://{HOST}:{port}")
    except Exception:  # noqa: BLE001 - shown in the window; nothing else would report it
        if stop_event.is_set():
            return
        logger.exception("The desktop window could not open the application")
        window.load_html(splash_html(SPLASH_ERROR.replace("__LOG__", html.escape(str(DESKTOP_LOG_PATH)))))


def open_desktop_window(on_started: Callable[[webview.Window], None]) -> None:
    """Show the loading screen, run on_started in a thread, and block until the window closes."""
    primary_screen = webview.screens[0] if webview.screens else None
    window = webview.create_window(
        APP_TITLE,
        html=splash_html(),
        width=AUTH_WINDOW_WIDTH,
        height=AUTH_WINDOW_HEIGHT,
        min_size=AUTH_WINDOW_MIN_SIZE,
        screen=primary_screen,
        background_color=WINDOW_BACKGROUND,
    )
    if window is None:
        raise RuntimeError("The desktop window could not be created")
    bind_window_mode_changes(window, primary_screen)
    webview.start(on_started, args=(window,), debug=False, icon=str(ICON_PATH))


def stop_active_downloads() -> None:
    """Stop yt-dlp, unless the window closed before the downloader was even imported."""
    request_shutdown = getattr(sys.modules.get("downloader"), "request_download_shutdown", None)
    if request_shutdown is not None:
        request_shutdown()


def main() -> None:
    timer = StartupTimer()
    timer.mark("python")
    configure_desktop_logging()
    instance_lock = acquire_single_instance_lock()
    if instance_lock is None:
        logger.info("Another desktop instance is already running; exiting")
        show_already_running_message()
        return
    configure_windows_app_identity()
    if not ICON_PATH.is_file():
        raise FileNotFoundError(f"Application icon not found: {ICON_PATH}")

    port = choose_local_port()
    stop_event = threading.Event()
    startup_failed = threading.Event()
    server_state: dict[str, uvicorn.Server] = {}
    server_thread = threading.Thread(
        target=supervise_local_server,
        args=(port, stop_event, server_state, startup_failed),
        kwargs={"timer": timer},
        name="ytarchive-local-server-supervisor",
        daemon=False,
    )
    server_thread.start()

    try:
        open_desktop_window(
            lambda window: show_app_when_ready(window, port, startup_failed, stop_event, timer)
        )
    finally:
        stop_event.set()
        # Stop yt-dlp first so the server's worker threads can finish within the join timeout.
        stop_active_downloads()
        server = server_state.get("server")
        if server is not None:
            server.should_exit = True
        server_thread.join(timeout=10)
        if server_thread.is_alive():
            logger.error("Local media server did not stop within the shutdown timeout")
        else:
            logger.info("Desktop app stopped")
        instance_lock.close()


if __name__ == "__main__":
    main()
