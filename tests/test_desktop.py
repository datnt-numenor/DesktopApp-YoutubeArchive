import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import desktop


def test_desktop_host_is_loopback_only() -> None:
    assert desktop.HOST == "127.0.0.1"
    assert desktop.APP_USER_MODEL_ID == "DesktopYouTubeArchive.LocalApp"
    assert desktop.ICON_PATH.is_file()


def test_choose_local_port_falls_back_when_preferred_port_is_busy(monkeypatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((desktop.HOST, 0))
        listener.listen()
        occupied_port = int(listener.getsockname()[1])
        monkeypatch.setattr(desktop, "PREFERRED_PORT", occupied_port)

        selected_port = desktop.choose_local_port()

    assert selected_port != occupied_port
    assert 0 < selected_port <= 65535


def test_server_supervisor_restarts_after_unexpected_exit(monkeypatch) -> None:
    stop_event = threading.Event()
    server_state = {}
    servers = []

    class FakeServer:
        should_exit = False

        def run(self) -> None:
            servers.append(self)
            if len(servers) == 2:
                stop_event.set()

    monkeypatch.setattr(desktop, "create_local_server", lambda _port: FakeServer())

    desktop.supervise_local_server(
        8765,
        stop_event,
        server_state,
        restart_delay_seconds=0,
    )

    assert len(servers) == 2
    assert server_state == {}


def test_server_supervisor_stops_after_application_startup_failure(monkeypatch) -> None:
    stop_event = threading.Event()
    startup_failed = threading.Event()
    server_state = {}
    servers = []

    class FakeServer:
        should_exit = False
        started = False

        def run(self) -> None:
            servers.append(self)
            raise SystemExit(3)

    monkeypatch.setattr(desktop, "create_local_server", lambda _port: FakeServer())

    desktop.supervise_local_server(8765, stop_event, server_state, startup_failed, restart_delay_seconds=0)

    assert len(servers) == 1
    assert startup_failed.is_set()
    assert server_state == {}


def test_wait_until_server_ready_reports_startup_failure_immediately() -> None:
    startup_failed = threading.Event()
    startup_failed.set()

    with pytest.raises(RuntimeError, match="failed during startup"):
        desktop.wait_until_server_ready(8765, startup_failed)


class FakeLoadedEvent:
    def __init__(self) -> None:
        self.handler = None

    def __iadd__(self, handler):
        self.handler = handler
        return self

    def fire(self) -> None:
        assert self.handler is not None
        self.handler()


class FakeWindow:
    def __init__(self, current_url: str) -> None:
        self.current_url = current_url
        self.events = SimpleNamespace(loaded=FakeLoadedEvent())
        self.actions = []

    def get_current_url(self) -> str:
        return self.current_url

    def maximize(self) -> None:
        self.actions.append(("maximize",))

    def restore(self) -> None:
        self.actions.append(("restore",))

    def resize(self, width: int, height: int) -> None:
        self.actions.append(("resize", width, height))

    def move(self, x: int, y: int) -> None:
        self.actions.append(("move", x, y))


def test_desktop_window_uses_application_icon_and_compact_startup(monkeypatch) -> None:
    created = []
    started = []
    screen = SimpleNamespace(x=0, y=0, width=1440, height=900)
    window = FakeWindow("http://127.0.0.1:8765/login")

    def fake_create_window(*args, **kwargs):
        created.append((args, kwargs))
        return window

    monkeypatch.setattr(desktop.webview, "screens", [screen])
    monkeypatch.setattr(desktop.webview, "create_window", fake_create_window)
    monkeypatch.setattr(desktop.webview, "start", lambda *args, **kwargs: started.append((args, kwargs)))

    def on_started(_window) -> None:
        pass

    desktop.open_desktop_window(on_started)

    assert created[0][0][0] == "Tuneshelf"
    assert "Đang mở thư viện nhạc" in created[0][1]["html"]
    assert "<svg" in created[0][1]["html"]
    assert created[0][1]["background_color"] == "#121212"
    assert created[0][1]["width"] == 900
    assert created[0][1]["height"] == 650
    assert created[0][1]["min_size"] == (760, 560)
    assert created[0][1]["screen"] is screen
    assert started[0][0] == (on_started,)
    assert started[0][1]["args"] == (window,)
    assert started[0][1]["icon"] == str(desktop.ICON_PATH)


def test_desktop_window_maximizes_after_login_and_restores_after_logout() -> None:
    screen = SimpleNamespace(x=0, y=0, width=1440, height=900)
    window = FakeWindow("http://127.0.0.1:8765/login")
    desktop.bind_window_mode_changes(window, screen)

    window.events.loaded.fire()
    assert window.actions == []

    window.current_url = "http://127.0.0.1:8765/"
    window.events.loaded.fire()
    assert window.actions == [("maximize",)]

    window.current_url = "http://127.0.0.1:8765/playlist/1"
    window.events.loaded.fire()
    assert window.actions == [("maximize",)]

    window.current_url = "http://127.0.0.1:8765/login"
    window.events.loaded.fire()
    assert window.actions[-3:] == [
        ("restore",),
        ("resize", 900, 650),
        ("move", 270, 125),
    ]


def test_desktop_auth_routes_are_detected() -> None:
    assert desktop.is_auth_url("http://127.0.0.1:8765/login?next=/")
    assert not desktop.is_auth_url("http://127.0.0.1:8765/reset-password?token=abc")
    assert not desktop.is_auth_url("http://127.0.0.1:8765/settings")


def test_second_desktop_instance_is_refused_until_the_first_exits(tmp_path) -> None:
    lock_path = tmp_path / "desktop.lock"

    first = desktop.acquire_single_instance_lock(lock_path)
    second = desktop.acquire_single_instance_lock(lock_path)
    assert first is not None
    assert second is None

    first.close()
    third = desktop.acquire_single_instance_lock(lock_path)
    assert third is not None
    third.close()


def test_second_instance_exits_before_starting_a_server(monkeypatch) -> None:
    shown = []
    monkeypatch.setattr(desktop, "configure_desktop_logging", lambda: None)
    monkeypatch.setattr(desktop, "acquire_single_instance_lock", lambda: None)
    monkeypatch.setattr(desktop, "show_already_running_message", lambda: shown.append(True))
    monkeypatch.setattr(desktop, "choose_local_port", lambda: pytest.fail("a second instance must not start a server"))

    desktop.main()

    assert shown == [True]


class SplashWindow:
    """A window whose loading screen is already showing."""

    def __init__(self) -> None:
        self.urls = []
        self.pages = []
        self.loaded_handlers = []
        self.events = SimpleNamespace(loaded=self)

    def __iadd__(self, handler):
        self.loaded_handlers.append(handler)
        return self

    def wait(self, _timeout: float) -> bool:
        return True

    def load_url(self, url: str) -> None:
        self.urls.append(url)
        for handler in self.loaded_handlers:
            handler()

    def load_html(self, page: str) -> None:
        self.pages.append(page)


def test_opening_the_desktop_module_does_not_import_the_application() -> None:
    root = Path(__file__).resolve().parents[1]
    script = "import sys, desktop; print([m for m in ('main', 'config', 'uvicorn', 'fastapi') if m in sys.modules])"

    result = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, check=True)

    assert result.stdout.strip() == "[]"


def test_loading_screen_is_replaced_by_the_app_and_timing_is_logged(monkeypatch) -> None:
    messages = []
    window = SplashWindow()
    monkeypatch.setattr(desktop, "wait_until_server_ready", lambda *_args: True)
    monkeypatch.setattr(desktop.logger, "info", lambda message, *args: messages.append(message % args))

    desktop.show_app_when_ready(window, 8765, threading.Event(), threading.Event(), desktop.StartupTimer())
    window.load_url("http://127.0.0.1:8765/settings")

    assert window.urls[0] == "http://127.0.0.1:8765"
    timing = [message for message in messages if message.startswith("Startup timing:")]
    assert len(timing) == 1
    assert all(step in timing[0] for step in ("window ready", "server ready", "first page"))


def test_startup_failure_is_shown_in_the_window(monkeypatch) -> None:
    window = SplashWindow()
    startup_failed = threading.Event()
    startup_failed.set()
    monkeypatch.setattr(desktop.logger, "exception", lambda *_args: None)

    desktop.show_app_when_ready(window, 8765, startup_failed, threading.Event(), desktop.StartupTimer())

    assert window.urls == []
    assert "Không mở được thư viện nhạc" in window.pages[0]
    assert "desktop.log" in window.pages[0]


def test_closing_the_window_while_loading_opens_nothing() -> None:
    window = SplashWindow()
    stop_event = threading.Event()
    stop_event.set()

    desktop.show_app_when_ready(window, 8765, threading.Event(), stop_event, desktop.StartupTimer())

    assert window.urls == []
    assert window.pages == []


def test_import_failure_is_reported_as_a_startup_failure(monkeypatch) -> None:
    startup_failed = threading.Event()

    def broken_import(_port: int):
        raise ImportError("missing dependency")

    monkeypatch.setattr(desktop, "create_local_server", broken_import)
    monkeypatch.setattr(desktop.logger, "exception", lambda *_args: None)

    desktop.supervise_local_server(8765, threading.Event(), {}, startup_failed, restart_delay_seconds=0)

    assert startup_failed.is_set()


def test_server_is_not_run_when_the_window_closed_during_import(monkeypatch) -> None:
    stop_event = threading.Event()

    class FakeServer:
        def run(self) -> None:
            pytest.fail("the server must not start after the window closed")

    def slow_import(_port: int) -> FakeServer:
        stop_event.set()
        return FakeServer()

    monkeypatch.setattr(desktop, "create_local_server", slow_import)

    server_state = {}
    desktop.supervise_local_server(8765, stop_event, server_state)

    assert server_state == {}


def test_page_styles_scripts_and_fonts_are_served_locally() -> None:
    root = Path(__file__).resolve().parents[1]
    for template in (root / "templates").glob("*.html"):
        source = template.read_text(encoding="utf-8")
        assert "cdn.jsdelivr.net" not in source
        assert "fonts.googleapis.com" not in source
    vendor = root / "static" / "vendor"
    font_css = (vendor / "be-vietnam-pro" / "be-vietnam-pro.css").read_text(encoding="utf-8")
    assert "https://" not in font_css
    for name in re.findall(r"url\(([^)]+)\)", font_css):
        assert (vendor / "be-vietnam-pro" / name).is_file()
    assert (vendor / "bootstrap-icons" / "fonts" / "bootstrap-icons.woff2").is_file()
