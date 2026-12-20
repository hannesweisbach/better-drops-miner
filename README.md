# Better Drops Miner (headless web UI)

A headless Twitch and Kick drops miner with a local web interface served by the miner process. It needs no desktop or display, so you can run it on a server.

## Installation

Requires Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

For development, install in editable mode with the test dependencies:

```bash
pip install -e ".[dev]"
```

## Usage

Start the server with either the installed command or the module entrypoint:

```bash
drops-miner
# or
python3 -m better_drops_miner
```

Then open <http://127.0.0.1:8080> in a browser.

Options:

```text
--host HOST        Web UI bind address (default: 127.0.0.1)
--port PORT        Web UI port (default: 8080; 0 picks a free port)
--data-dir DIR     Directory for settings, cookies, caches, and logs
                   (default: current directory)
-v                 Increase logging verbosity (repeat up to 4 times)
--log              Write logs to log.txt in the data directory
--dump             Record raw Twitch responses to dump.dat
--version          Print the version
```

The data directory can also be set with the `DROPS_MINER_DATA_DIR` environment variable. Its files include `settings.json`, `cookies.jar`, `cache/`, and the optional logs. `--data-dir` takes precedence over the environment variable, and the environment variable takes precedence over the current directory.

Stop the process from the web UI's **Stop server** button, or with `Ctrl+C` / `SIGTERM`.

## Web interface

- **Main**: overview of both miners — Twitch status/progress/channels and a Kick status summary — plus websocket status and the live output log.
- **Inventory**: Twitch campaign list with progress, rewards, allowed channels, filters, and account link status.
- **Kick**: Kick status and campaigns with progress.
- **Settings**: Connections (Twitch login and Kick session token, with an enable toggle per platform), language, game selection (see below), proxy, dark mode, drop claim notifications, badge/emote support, extra available-drops check, and the Priority and Exclude lists. Request timeouts adjust automatically based on observed request timings and failures.
- **Help**: useful links and token invalidation.

Settings take effect immediately. Changes to the game selection or the advanced options trigger an automatic inventory refetch; a proxy change applies to new requests and reconnects the websockets.

### Game selection

Game names match case-insensitively.

- **Only selected games** (default): only the games on the Priority list are mined. Order them **As listed** (top of the list first), **Ending soonest**, or **Low availability** (the least spare time relative to the remaining watch time first).
- **All games except excluded**: every game is mined except the ones on the Exclude list, ordered by **Ending soonest** or **Low availability**.

Only the list of the chosen mode is used; the other one is kept. Settings files from older versions are converted on load (`priority_mode`: *Priority list only* → Only selected games / As listed; *Ending soonest* and *Low availability* → All games except excluded with that order).

## Kick drops

The **Kick** tab mines Kick drops alongside Twitch, stream-less: Kick's web player reports watch time as `tracking.user.watch.livestream` events over its viewer WebSocket (every ~2 minutes of accumulated playback, plus a `channel_handshake` every 15s), and the server credits drops from those events — it cannot tell whether a video decoder is actually running. The miner therefore sends the same handshake/ping/watch events directly, with no browser and no video downloaded.

Setup:

1. Log in at [kick.com](https://kick.com) in Firefox/Chrome/Chromium/Edge/Brave, then press **Import from browser** in **Settings → Connections** (requires `pip install ".[kick]"`). Alternatively, copy the `session_token` cookie value yourself (DevTools → Application → Cookies) and paste it into the token field. The token is stored in `settings.json` and never sent back to the browser UI.
2. Enable “Enable Kick drops miner” in the same Connections card.

Campaigns and progress are fetched from Kick's API (`/api/v1/drops/campaigns` and `/api/v1/drops/progress`); target selection uses the same [game selection](#game-selection) as Twitch. If Twitch is already targeting the same game or reward, Kick skips that campaign (and stops a watch that becomes duplicated). The picked channel is “watched” over the viewer websocket until the campaign finishes (per the progress API), the channel goes offline or changes category, or Kick is disabled. Note Kick credits only one stream per account at a time, so don't watch Kick in a browser/app on the same account while mining.

Inspired by [HyperBeats' KickDropsMiner](https://github.com/HyperBeats/KickDropsMiner).

## Login

The original Android app OAuth device flow is no longer accepted by Twitch, so the web UI uses the implicit authorization flow:

1. On startup, the **Settings → Connections** card shows an **Open Twitch authorization page** link.
2. Authorize the application in your browser. Twitch redirects to `https://www.twitch.tv/` with an access token in the URL fragment (`#access_token=...`).
3. Copy the complete redirected address from the browser's address bar and paste it into **Redirect URL**, then press **Complete login**.
4. The miner validates the token and stores the session in `cookies.jar` inside the data directory.

The pasted URL is sent only to the local miner server. Repeated invalid tokens are rejected with an error and the authorization prompt remains available.

## Development

Run the test suite from the repository root:

```bash
python3 -m unittest discover -v
# or, when pytest is installed:
pytest
```

Project layout:

```text
pyproject.toml
src/better_drops_miner/
  __init__.py
  __main__.py
  main.py
  webgui.py
  twitch.py
  ...
  lang/
  web/
tests/
```

## Notes

- This port keeps the original engine behavior and focuses on headless operation. There is no system tray: drop claim notifications are delivered as in-browser toasts when enabled.
- Images and rewards are loaded directly from Twitch CDN URLs in the browser.
- If the miner terminates with a fatal error, the web server stays up so the error and log can be inspected. Close it with **Stop server** or a signal.

## Credits

- Based on DevilXD's [TwitchDropsMiner](https://github.com/DevilXD/TwitchDropsMiner), which served as the source and inspiration for this port.
- Kick drops support is inspired by HyperBeats' [KickDropsMiner](https://github.com/HyperBeats/KickDropsMiner).
