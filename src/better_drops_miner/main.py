from __future__ import annotations

from multiprocessing import freeze_support

import argparse
import asyncio
import logging
import os
import signal
import sys
import traceback
import warnings
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from .version import __version__

if TYPE_CHECKING:
    from .settings import Settings


class ParsedArgs(argparse.Namespace):
    _verbose: int
    _debug_ws: bool
    _debug_gql: bool
    log: bool
    dump: bool
    gui: bool
    tray: bool | None
    web_host: str
    web_port: int
    data_dir: str | None


class LaunchArgs(ParsedArgs):
    @property
    def logging_level(self) -> int:
        from .constants import LOGGING_LEVELS

        return LOGGING_LEVELS[min(self._verbose, 4)]

    @property
    def debug_ws(self) -> int:
        """
        If the debug flag is True, return DEBUG.
        If the main logging level is DEBUG, return INFO to avoid seeing raw messages.
        Otherwise, return NOTSET to inherit the global logging level.
        """
        if self._debug_ws:
            return logging.DEBUG
        elif self._verbose >= 4:
            return logging.INFO
        return logging.NOTSET

    @property
    def debug_gql(self) -> int:
        if self._debug_gql:
            return logging.DEBUG
        elif self._verbose >= 4:
            return logging.INFO
        return logging.NOTSET


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drops-miner",
        description="A program that allows you to mine timed drops on Twitch (headless web UI).",
    )
    parser.add_argument("--version", action="version", version=f"v{__version__}")
    parser.add_argument("-v", dest="_verbose", action="count", default=0)
    parser.add_argument("--log", action="store_true")
    parser.add_argument("--dump", action="store_true")
    parser.add_argument(
        "--gui",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Open the web UI in the default browser once the server is up (default: on)",
    )
    parser.add_argument(
        "--tray",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run from a system tray icon that opens the web UI and starts or stops"
            " the server (default: on in the Windows executable, off otherwise)"
        ),
    )
    parser.add_argument(
        "--host",
        dest="web_host",
        default="127.0.0.1",
        help="Host address for the web UI (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        dest="web_port",
        type=int,
        default=8080,
        help="Port for the web UI (default: 8080; use 0 for a random free port)",
    )
    parser.add_argument(
        "--data-dir",
        dest="data_dir",
        default=None,
        help="Directory for settings, cookies and logs (default: current directory)",
    )
    # undocumented debug args
    parser.add_argument(
        "--debug-ws", dest="_debug_ws", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--debug-gql", dest="_debug_gql", action="store_true", help=argparse.SUPPRESS
    )
    return parser


def _open_browser(url: str) -> None:
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        print(f"Could not open a browser; open {url} yourself.", file=sys.stderr, flush=True)


def _is_frozen() -> bool:
    """True in the PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def _redirect_missing_output(data_dir: Path) -> None:
    """A windowed executable has no stdout/stderr: write them to console.log instead."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log = open(data_dir / "console.log", "w", encoding="utf8", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = log
    if sys.stderr is None:
        sys.stderr = log


async def _async_main(
    settings: Settings,
    launch_args: LaunchArgs,
    on_started: Callable[[Any, asyncio.AbstractEventLoop], None] | None = None,
) -> int:
    from . import systemd
    from .exceptions import CaptchaRequired
    from .translate import _
    from .twitch import Twitch

    exit_status = 0
    client = Twitch(settings)
    # the Output card's messages go to stdout too
    client.gui.output.echo = True
    client.gui.output.echo_timestamps = not systemd.journal_stream()
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, client.gui.close)
            except (NotImplementedError, RuntimeError):
                pass

    # Start the web server before the miner loop so the UI is reachable
    # immediately (including while waiting for interactive login).
    try:
        await client.gui.ensure_started()
    except Exception:
        logger = logging.getLogger("TwitchDrops")
        logger.exception("Failed to start the web server")
        print(
            f"Failed to start web server on {launch_args.web_host}:{launch_args.web_port}",
            file=sys.stderr,
        )
        traceback.print_exc()
        return 4

    print(f"Better Drops Miner v{__version__}", flush=True)
    print(f"Web UI: {client.gui.url()}", flush=True)
    print("Press Ctrl+C or use the web UI to stop the server.", flush=True)
    if launch_args.gui and not launch_args.dump:
        # webbrowser.open can block (it may wait for a terminal browser), so it
        # runs off the event loop; a missing browser is not an error.
        loop.run_in_executor(None, _open_browser, client.gui.url())
    if on_started is not None:
        on_started(client, loop)
    # under systemd (Type=notify): ready once the web UI answers, then keep STATUS= current
    notifier = systemd.Notifier.from_env()
    status_task: asyncio.Task[None] | None = None
    if notifier is not None:
        notifier.send(READY="1", STATUS=systemd.status_text(client.gui))
        status_task = loop.create_task(systemd.report_status(client.gui, notifier))

    try:
        await client.run()
    except CaptchaRequired:
        exit_status = 1
        client.prevent_close()
        client.print(_("error", "captcha"))
    except Exception as exc:
        exit_status = 1
        client.prevent_close()
        client.gui.report_fatal_error(exc)
        client.print("Fatal error encountered:\n")
        client.print(traceback.format_exc())
    finally:
        if sys.platform != "win32":
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
        client.print(_("gui", "status", "exiting"))
        try:
            await client.shutdown()
        except Exception:
            logging.getLogger("TwitchDrops").exception("Error during shutdown")

    if client.gui.fatal_error:
        exit_status = 1

    if not client.gui.close_requested:
        # The miner stopped on its own; keep the web server alive so the
        # user can inspect the error/logs and close it explicitly.
        client.gui.tray.change_icon("error")
        client.print(_("status", "terminated"))
        client.gui.status.update(_("gui", "status", "terminated"))
        client.gui.grab_attention(sound=True)

    # Wait for an explicit close request (web UI button or signal).
    await client.gui.wait_until_closed()
    if status_task is not None:
        status_task.cancel()
        await asyncio.gather(status_task, return_exceptions=True)
    if notifier is not None:
        notifier.send(STOPPING="1", STATUS="Stopping")

    # Save the application state after the user closes the window,
    # because settings can still be altered in the meantime.
    try:
        client.save(force=True)
    except Exception:
        logging.getLogger("TwitchDrops").exception("Failed to save application state")
    await client.gui.stop_server()
    client.gui.close_window()
    if notifier is not None:
        notifier.close()
    return exit_status


def main(argv: Sequence[str] | None = None) -> int:
    freeze_support()
    warnings.simplefilter("default", ResourceWarning)

    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 or higher is required")

    parser = build_parser()
    args = parser.parse_args(argv, namespace=ParsedArgs())

    # The data directory must be configured before importing constants/engine modules,
    # because their paths are computed at import time.
    if args.data_dir:
        data_dir = Path(args.data_dir).expanduser().resolve()
    elif os.environ.get("DROPS_MINER_DATA_DIR"):
        data_dir = Path(os.environ["DROPS_MINER_DATA_DIR"]).expanduser().resolve()
    elif _is_frozen():
        # portable: keep the data next to the executable, wherever it is started from
        data_dir = Path(sys.executable).resolve().parent
    else:
        data_dir = Path.cwd().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    _redirect_missing_output(data_dir)
    if args.tray is None:
        args.tray = _is_frozen()
    if args.dump:
        # --dump records and exits: nothing for a tray to control
        args.tray = False
    os.environ["DROPS_MINER_DATA_DIR"] = str(data_dir)

    try:
        import truststore

        truststore.inject_into_ssl()
    except ImportError:
        pass

    from .constants import FILE_FORMATTER, LOCK_PATH, LOG_PATH, OUTPUT_FORMATTER
    from .settings import Settings
    from .translate import _
    from .utils import lock_file

    launch_args = LaunchArgs()
    launch_args.__dict__.update(vars(args))

    # load settings
    try:
        settings = Settings(launch_args)
    except Exception:
        print("Settings error:\n", file=sys.stderr)
        traceback.print_exc()
        return 4
    if settings.load_warning:
        print(f"Warning: {settings.load_warning}", file=sys.stderr)

    # set language
    try:
        _.set_language(settings.language)
    except ValueError:
        # this language doesn't exist - stick to English
        pass

    # handle logging stuff
    if settings.logging_level > logging.DEBUG:
        # redirect the root logger into a NullHandler, effectively ignoring all logging calls
        # that aren't ours. This always runs, unless the main logging level is DEBUG or lower.
        logging.getLogger().addHandler(logging.NullHandler())
    logger = logging.getLogger("TwitchDrops")
    logger.setLevel(settings.logging_level)
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setFormatter(OUTPUT_FORMATTER)
    logger.addHandler(console_handler)
    if settings.log:
        handler = logging.FileHandler(LOG_PATH)
        handler.setFormatter(FILE_FORMATTER)
        logger.addHandler(handler)
    logging.getLogger("TwitchDrops.gql").setLevel(settings.debug_gql)
    logging.getLogger("TwitchDrops.websocket").setLevel(settings.debug_ws)

    # use lock_file to check if we're not already running
    success, file = lock_file(LOCK_PATH)
    if not success:
        file.close()
        message = "Another instance of Better Drops Miner is already running."
        if launch_args.tray:
            from .tray import show_error

            show_error(message)
        else:
            print(message, file=sys.stderr)
        return 3

    try:
        if launch_args.tray:
            return _run_tray(settings, launch_args)
        return asyncio.run(_async_main(settings, launch_args))
    finally:
        file.close()


def _run_tray(settings: Settings, launch_args: LaunchArgs) -> int:
    from .tray import TrayApp, TrayUnavailable, show_error

    def run_server(on_started: Callable[[Any, asyncio.AbstractEventLoop], None]) -> int:
        try:
            return asyncio.run(_async_main(settings, launch_args, on_started))
        finally:
            # open the browser on the first start only; the tray opens it after that
            launch_args.gui = False

    try:
        return TrayApp(run_server).run()
    except TrayUnavailable as exc:
        show_error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
