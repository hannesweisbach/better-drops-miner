"""
A system tray icon that runs the miner's server: open the web UI, start or
stop the server, quit. Used by the Windows executable (--tray).

The server runs in a worker thread with its own event loop; pystray owns the
main thread. pystray and Pillow are optional (the "tray" extra) and are only
imported when the tray is used.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
import webbrowser
from typing import Any, Callable, TYPE_CHECKING

from .constants import WINDOW_TITLE

if TYPE_CHECKING:
    from PIL.Image import Image

    from .twitch import Twitch

# called by the server thread once the web server is up
StartedCallback = Callable[["Twitch", asyncio.AbstractEventLoop], None]
# runs one server lifetime (blocking) and returns its exit status
ServerRunner = Callable[[StartedCallback], int]

logger = logging.getLogger("TwitchDrops")

# icon state -> colour of the state dot; "pickaxe" (starting) has none
STATE_COLOURS: dict[str, tuple[int, int, int] | None] = {
    "pickaxe": None,
    "active": (46, 204, 113),
    "idle": (241, 196, 15),
    "maint": (52, 152, 219),
    "error": (231, 76, 60),
    "stopped": (127, 140, 141),
}
INSTALL_HINT = (
    "The tray icon needs pystray and Pillow: pip install 'better-drops-miner[tray]'"
)


class TrayUnavailable(RuntimeError):
    pass


def make_icon(state: str = "pickaxe", size: int = 64) -> Image:
    """A pickaxe, with a dot in the corner coloured by the miner's state."""
    from PIL import Image, ImageDraw

    scale = 4  # draw large, then shrink: cheap antialiasing
    s = 256 * scale
    image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def p(*xy: float) -> list[float]:
        return [v * scale for v in xy]

    # handle: from the bottom left up to the head, at 45 degrees
    draw.line(p(40, 226, 190, 76), fill=(160, 104, 56, 255), width=30 * scale)
    draw.ellipse(p(25, 211, 55, 241), fill=(160, 104, 56, 255))
    # head: a thick arc across the handle's top end, centred on the handle,
    # with thinner tips so it reads as pointed
    box = p(16, 26, 240, 250)
    draw.arc(box, start=250, end=380, fill=(189, 195, 199, 255), width=34 * scale)
    draw.arc(box, start=244, end=386, fill=(189, 195, 199, 255), width=14 * scale)
    if (colour := STATE_COLOURS.get(state)) is not None:
        draw.ellipse(p(150, 150, 250, 250), fill=(30, 30, 30, 255))
        draw.ellipse(p(162, 162, 238, 238), fill=(*colour, 255))
    return image.resize((size, size), Image.LANCZOS)


class ServerController:
    """Starts and stops the server in a worker thread; safe to call from any thread."""

    def __init__(self, run_server: ServerRunner, on_change: Callable[[], None]) -> None:
        self._run_server = run_server
        self._on_change = on_change
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._client: Twitch | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_requested = False
        self.exit_status: int | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def client(self) -> Twitch | None:
        return self._client

    @property
    def url(self) -> str | None:
        client = self._client
        return client.gui.url() if client is not None else None

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop_requested = False
            self.exit_status = None
            self._thread = threading.Thread(target=self._run, name="miner-server", daemon=True)
            self._thread.start()
        self._on_change()
        return True

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            client, loop = self._client, self._loop
        if client is not None and loop is not None:
            # the same graceful close as the web UI's Stop server button
            with _suppress_closed_loop():
                loop.call_soon_threadsafe(client.gui.close)

    def join(self, timeout: float | None = None) -> bool:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return not self.running

    def _started(self, client: Twitch, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._client, self._loop = client, loop
            stop = self._stop_requested
        if stop:
            # Stop or Quit was chosen while the server was starting
            loop.call_soon_threadsafe(client.gui.close)
        self._on_change()

    def _run(self) -> None:
        status = 1
        try:
            status = self._run_server(self._started)
        except BaseException:
            logger.exception("The miner's server stopped with an error")
        finally:
            with self._lock:
                self._client = self._loop = None
                self.exit_status = status
            self._on_change()


class _suppress_closed_loop:
    """call_soon_threadsafe raises RuntimeError once the loop has closed."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return exc_type is RuntimeError


class TrayApp:
    def __init__(
        self,
        run_server: ServerRunner,
        *,
        open_url: Callable[[str], Any] = webbrowser.open,
    ) -> None:
        self._open_url = open_url
        self._icon: Any = None
        self._images: dict[str, Image] = {}
        self._quitting = False
        self.controller = ServerController(run_server, self._refresh)

    # -- state shown by the icon --------------------------------------------------
    def _state(self) -> str:
        client = self.controller.client
        if client is not None:
            return client.gui.tray.icon_state
        return "pickaxe" if self.controller.running else "stopped"

    def _title(self) -> str:
        client = self.controller.client
        if client is not None:
            return client.gui.tray.title
        if self.controller.running:
            return f"{WINDOW_TITLE}: starting"
        status = self.controller.exit_status
        if status:
            return f"{WINDOW_TITLE}: stopped (exit status {status})"
        return f"{WINDOW_TITLE}: stopped"

    def _image(self, state: str) -> Image:
        if state not in self._images:
            self._images[state] = make_icon(state)
        return self._images[state]

    def _refresh(self) -> None:
        icon = self._icon
        if icon is None:
            return
        client = self.controller.client
        if client is not None and client.gui.tray.listener is None:
            client.gui.tray.listener = self._on_tray_event
        try:
            icon.icon = self._image(self._state())
            # Windows limits tray tooltips to 127 characters
            icon.title = self._title()[:127]
            icon.update_menu()
        except Exception:
            logger.debug("Tray icon update failed", exc_info=True)

    def _on_tray_event(self, kind: str, entry: dict[str, Any] | None) -> None:
        if kind == "notification" and entry is not None and self._icon is not None:
            try:
                self._icon.notify(entry["message"], entry["title"])
            except Exception:
                logger.debug("Tray notification failed", exc_info=True)
        self._refresh()

    # -- menu actions ---------------------------------------------------------------
    def open_web_ui(self, *args: Any) -> None:
        if (url := self.controller.url) is not None:
            self._open_url(url)

    def toggle_server(self, *args: Any) -> None:
        if self.controller.running:
            self.controller.stop()
        else:
            self.controller.start()

    def quit(self, *args: Any) -> None:
        if self._quitting:
            return
        self._quitting = True
        # wait for the server off the tray's thread, so the icon stays responsive
        threading.Thread(target=self._shutdown, name="tray-quit", daemon=True).start()

    def _shutdown(self) -> None:
        self.controller.stop()
        if not self.controller.join(timeout=30):
            logger.warning("The server did not stop within 30 seconds; quitting anyway")
        if self._icon is not None:
            self._icon.stop()

    # -- main loop ------------------------------------------------------------------
    def run(self) -> int:
        try:
            import pystray
        except ImportError as exc:
            raise TrayUnavailable(INSTALL_HINT) from exc

        menu = pystray.Menu(
            pystray.MenuItem(
                "Open web UI",
                self.open_web_ui,
                default=True,
                enabled=lambda item: self.controller.url is not None,
            ),
            pystray.MenuItem(
                lambda item: "Stop server" if self.controller.running else "Start server",
                self.toggle_server,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self.quit),
        )
        self._icon = pystray.Icon(
            "better-drops-miner", self._image("pickaxe"), WINDOW_TITLE, menu
        )

        def setup(icon: Any) -> None:
            icon.visible = True
            self.controller.start()

        # Ctrl+C / SIGTERM (when started from a terminal) quit like the menu does.
        # pystray's loop can block in a system call, so a KeyboardInterrupt alone
        # may never be raised.
        previous: dict[int, Any] = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[sig] = signal.signal(sig, lambda signum, frame: self.quit())
            except (ValueError, OSError):
                pass
        try:
            self._icon.run(setup=setup)
        except KeyboardInterrupt:
            pass
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            # the icon is gone: stop the server too
            self.controller.stop()
            self.controller.join(timeout=30)
        status = self.controller.exit_status
        return status or 0


def show_error(message: str) -> None:
    """Show an error where a windowed app's user can see it."""
    if sys.platform == "win32":
        try:
            import ctypes

            MB_ICONERROR = 0x10
            ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, MB_ICONERROR)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        print(message, file=sys.stderr, flush=True)
