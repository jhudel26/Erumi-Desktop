#!/usr/bin/env python3
"""
Erumi Desktop App - Native WebView2 Desktop Shell (Option A)
Embeds the Erumi web UI + Anime & Manga/Manhua engine in a frameless Yorumi-style desktop window,
while keeping LAN streaming active for the Erumi Android app.
"""

import io
import socket
import sys

# Ensure stdout/stderr exist in windowed/noconsole builds
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

import webview
import web_server
from web_server import start_server_in_background, stop_server, get_local_ip


def _is_port_in_use(port: int) -> bool:
    """Return True if anything is already listening on IPv4 or IPv6 loopback for this port."""
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
    return False


def _pick_free_port(preferred: int = 3456) -> int:
    for p in [preferred, *range(3457, 3500), 0]:
        if p == 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]
        if not _is_port_in_use(p):
            return p
    return preferred


class DesktopWindowApi:
    """JS-to-Python bridge for custom frameless titlebar window controls."""

    def __init__(self) -> None:
        self._window = None
        self._maximized = False

    def attach(self, window) -> None:
        self._window = window

    def is_desktop(self) -> bool:
        return True

    def minimize(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def toggle_maximize(self) -> bool:
        if self._window is None:
            return False
        if self._maximized:
            self._window.restore()
            self._maximized = False
        else:
            self._window.maximize()
            self._maximized = True
        return self._maximized

    def set_maximized(self, state: bool) -> None:
        self._maximized = bool(state)

    def close(self) -> None:
        if self._window is not None:
            self._window.destroy()


def main(port: int = None) -> None:
    cfg = web_server.load_config()
    preferred = int(port if port is not None else cfg.get("server", {}).get("port", 3000))
    chosen_port = _pick_free_port(preferred)
    start_server_in_background(chosen_port)
    actual_port = getattr(web_server, "CURRENT_PORT", chosen_port)
    local_url = f"http://127.0.0.1:{actual_port}"
    lan_url = f"http://{get_local_ip()}:{actual_port}"

    if sys.stdout is not None:
        sys.stdout.write(f"[Erumi Desktop] Local UI: {local_url} | LAN: {lan_url}\n")
        sys.stdout.flush()

    api = DesktopWindowApi()
    window = webview.create_window(
        title="Erumi — Anime & Manga",
        url=local_url,
        width=1360,
        height=850,
        min_size=(960, 620),
        background_color="#050a0e",
        frameless=True,
        easy_drag=False,
        text_select=True,
        js_api=api,
    )
    api.attach(window)

    def _push_max_state(state: bool) -> None:
        try:
            flag = "true" if state else "false"
            window.evaluate_js(
                f"if (window.yorumiShell && typeof window.yorumiShell.setMaximizedState === 'function') "
                f"{{ window.yorumiShell.setMaximizedState({flag}); }}"
            )
        except Exception:
            pass

    def _on_maximized():
        api.set_maximized(True)
        _push_max_state(True)

    def _on_restored():
        api.set_maximized(False)
        _push_max_state(False)

    if hasattr(window.events, "maximized"):
        window.events.maximized += _on_maximized
    if hasattr(window.events, "restored"):
        window.events.restored += _on_restored

    def _on_loaded():
        """Inject is-pywebview class as soon as the page DOM is ready."""
        try:
            window.evaluate_js(
                "document.body.classList.add('is-pywebview');"
                "document.body.classList.add('pywebview-controls-visible');"
            )
        except Exception:
            pass

    window.events.loaded += _on_loaded

    storage_dir = web_server.get_data_dir() / "webview_data"
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        storage_dir = None

    try:
        webview.start(
            debug=False,
            private_mode=False,
            storage_path=str(storage_dir) if storage_dir is not None else None,
        )
    finally:
        stop_server()


if __name__ == "__main__":
    main()
