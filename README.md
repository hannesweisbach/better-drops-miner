# Better Drops Miner (headless web UI)

A headless Twitch and Kick drops miner with a local web interface served by the miner process. It needs no desktop or display, so you can run it on a server. On Windows it also comes as a single executable with a tray icon.

## Windows

Download `BetterDropsMiner.exe` from the [latest release](https://github.com/hannesweisbach/better-drops-miner/releases/latest) and run it. Nothing needs to be installed.

- The miner runs in the background, with a tray icon. The web UI opens in your browser once the server is up.
- Tray menu: **Open web UI** (also a double-click on the icon), **Stop server** / **Start server**, and **Quit**. The icon shows the miner's state, and its tooltip shows the drop being mined. Drop claim notifications appear as Windows notifications when enabled.
- Settings, cookies and logs are kept next to the executable, so put it in a folder of its own. Output that would go to a console is written to `console.log` there.
- The executable is not code-signed, so Windows SmartScreen warns about it on the first start: choose **More info** → **Run anyway**.
- The command-line options below work as well, e.g. `BetterDropsMiner.exe --no-tray` runs without the tray icon.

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

The tray icon (`--tray`) needs the optional `tray` extra (pystray and Pillow): `pip install ".[tray]"`.

## Usage

Start the server with either the installed command or the module entrypoint:

```bash
drops-miner
# or
python3 -m better_drops_miner
```

The web UI opens in your default browser once the server is up (pass `--no-gui` to skip that); it is at <http://127.0.0.1:8080> by default.

Options:

```text
--gui / --no-gui    Open the web UI in the default browser once the server is up
                   (default: --gui)
--tray / --no-tray  Run from a system tray icon that opens the web UI and starts or
                   stops the server (default: on in the Windows executable, off
                   otherwise; needs the "tray" extra)
--host HOST        Web UI bind address (default: 127.0.0.1)
--port PORT        Web UI port (default: 8080; 0 picks a free port)
--data-dir DIR     Directory for settings, cookies, caches, and logs
                   (default: current directory; next to the Windows executable)
-v                 Increase logging verbosity (repeat up to 4 times)
--log              Write logs to log.txt in the data directory
--dump             Record raw Twitch responses to dump.dat and exit
                   (the Log tab's Create dump button does this without exiting)
--version          Print the version
```

The data directory can also be set with the `DROPS_MINER_DATA_DIR` environment variable. Its files include `settings.json`, `cookies.jar`, `cache/`, and the optional logs. `--data-dir` takes precedence over the environment variable, and the environment variable takes precedence over the current directory.

Stop the process from the web UI's **Stop server** button, or with `Ctrl+C` / `SIGTERM`.

The miner's messages (the **Log** tab's output) are also printed to stdout; log records (`-v`) go to stderr.

## Linux service (systemd)

[`packaging/systemd/`](packaging/systemd/) has two unit files. Each file starts with its install commands.

- **[`user/`](packaging/systemd/user/better-drops-miner.service)**: a user service for a `pipx install better-drops-miner`. The data goes to `~/.local/state/better-drops-miner`. Run `loginctl enable-linger $USER` to keep it running while you are logged out.
- **[`system/`](packaging/systemd/system/better-drops-miner.service)**: a system service for a server, installed in a venv in `/opt/better-drops-miner`. It runs as a temporary user (`DynamicUser`) with sandboxing, and the data goes to `/var/lib/better-drops-miner`. It cannot read home directories, so Kick's **Import from browser** finds no cookies: paste the token instead.

Under systemd, the miner:

- tells systemd that it is ready when the web UI answers (`Type=notify`);
- shows its state in `systemctl status`: the status line and the drop being mined, or "Login required";
- writes its messages to the journal (`journalctl --user -u better-drops-miner`, or without `--user` for the system service), without its own timestamps.

`systemctl stop` saves the settings and stops the miner. `Restart=on-failure` starts it again if the process dies, but not after you stop it from the web UI. After a fatal error the miner does not exit: the web server stays up so you can read the error (see [Notes](#notes)), and `systemctl status` shows "Terminated". Run `systemctl restart` to start it again.

The web UI has no password. Keep the default `--host 127.0.0.1`, and connect from another machine through SSH:

```bash
ssh -L 8080:127.0.0.1:8080 your-server
```

Then open <http://127.0.0.1:8080> locally. The Twitch login works through the tunnel as well.

## Web interface

- **Main**: a *Now mining* card with one column per platform (state, channel, campaign and drop progress, or why the platform is idle), and one channel list for Twitch and Kick (filter by platform). Select a Twitch channel and press **Switch** to watch it; Kick lists the channels it checked for its current campaign. ☆ makes a channel a favourite, 🚫 blocks it.
- **Campaigns**: the game and channel selection (see below) next to the Twitch and Kick campaign lists, with progress, rewards, allowed channels and account link status. The filters are shared by both lists, and each campaign has a button to select or exclude its game.
- **Settings**: the Twitch and Kick connections (login / session token, with an enable toggle per platform), general options (language, dark mode, drop claim notifications, proxy) and the Twitch-only advanced options (badge/emote support, extra available-drops check). Request timeouts adjust automatically based on observed request timings and failures.
- **Log**: the live output, the websocket status (Twitch's event websockets, Kick's viewer websocket), and **Create dump**: like `--dump`, but without exiting, it fetches the Twitch campaigns again and writes their raw data plus Kick's last campaign and progress responses to `dump.dat` in the data directory, for bug reports (also downloadable from there). Drop instance and claim IDs are replaced with `...`.
- **Help**: links to the Twitch and Kick drop pages, how mining works on each platform, how the channel is chosen, and token invalidation.

Tabs can be opened directly, e.g. <http://127.0.0.1:8080/#log>.

Settings take effect immediately. Changes to the game selection or the advanced options trigger an automatic inventory refetch; a proxy change applies to new requests and reconnects the websockets.

### Game selection

One game list, and one set of rules for both Twitch and Kick (game names match case-insensitively):

- **Only selected games** (default): only the games in the list are mined. Order them **As listed** (top of the list first), **Ending soonest**, or **Low availability** (the least spare time relative to the remaining watch time first).
- **All games except excluded**: every game is mined except the ones in the list, ordered by **Ending soonest** or **Low availability**.

Both lists are kept: switching the mode shows the other list instead of clearing one. Settings files from older versions are converted on load (`priority_mode`: *Priority list only* → Only selected games / As listed; *Ending soonest* and *Low availability* → All games except excluded with that order).

### Channel selection

The game selection picks the game; the channel selection picks which channel streaming it is watched. It applies to Twitch and Kick alike:

- **Favourite channels** (ordered) are watched first, top of the list first. The miner looks them up by name, so a favourite is found even when it isn't among the biggest channels of the game, and it switches to a favourite that goes live (Kick checks every ~5 minutes).
- **Blocked channels** are never watched.
- **Watch**: **Any channel** (default), or **Only favourite channels** (nothing is watched for a game none of them is streaming).
- **Order**: **Favourites, then most viewers** (default) or **Favourites, then fewest viewers**: the second part orders the channels that aren't favourites. Viewer counts alone never make the miner switch channels.

Channels that a campaign is restricted to (ACL-based) still go before favourites that aren't, so the restricted campaign keeps progressing. A name matches a Twitch login or display name, or a Kick channel, case-insensitively; `@name` and channel addresses (`twitch.tv/name`, `kick.com/name`) are accepted. Adding a channel to one list removes it from the other.

**Drop claim notifications** show a pop-up in the open web UI when a Twitch or Kick drop is claimed.

## Kick drops

The miner mines Kick drops alongside Twitch, stream-less: Kick's web player reports watch time as `tracking.user.watch.livestream` events over its viewer WebSocket (every ~2 minutes of accumulated playback, plus a `channel_handshake` every 15s), and the server credits drops from those events — it cannot tell whether a video decoder is actually running. The miner therefore sends the same handshake/ping/watch events directly, with no browser and no video downloaded.

Setup:

1. Log in at [kick.com](https://kick.com) in Firefox/Chrome/Chromium/Edge/Brave, then press **Import from browser** in the **Kick connection** card in **Settings**. Alternatively, copy the `session_token` cookie value yourself (DevTools → Application → Cookies) and paste it into the token field. The token is stored in `settings.json` and never sent back to the browser UI.
2. Enable “Enable Kick drops miner” in the same card.

Campaigns and progress are fetched from Kick's API (`/api/v1/drops/campaigns` and `/api/v1/drops/progress`); target selection uses the same [game selection](#game-selection) as Twitch. If Twitch is already targeting the same game or reward, Kick skips that campaign (and stops a watch that becomes duplicated). The picked channel is “watched” over the viewer websocket until the campaign finishes (per the progress API), the channel goes offline or changes category, or Kick is disabled. Note Kick credits only one stream per account at a time, so don't watch Kick in a browser/app on the same account while mining.

Inspired by [HyperBeats' KickDropsMiner](https://github.com/HyperBeats/KickDropsMiner).

## Login

The original Android app OAuth device flow is no longer accepted by Twitch, so the web UI uses the implicit authorization flow:

1. On startup, the **Twitch connection** card in **Settings** shows an **Open Twitch authorization page** link.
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

### Building the Windows executable

The `Windows executable` workflow builds `BetterDropsMiner.exe` with PyInstaller on a Windows runner and smoke-tests it. Pushing a tag `v<version>` (matching `version.py`) attaches the executable to a GitHub release; running the workflow by hand leaves it as a build artifact. To build locally on Windows:

```bash
pip install ".[tray]" pyinstaller
python packaging/windows/make_icon.py
pyinstaller packaging/windows/better-drops-miner.spec
```

## Notes

- This port keeps the original engine behavior and focuses on headless operation. Drop claim notifications are delivered as in-browser toasts when enabled, and as tray notifications with `--tray`.
- Images and rewards are loaded directly from Twitch CDN URLs in the browser.
- If the miner terminates with a fatal error, the web server stays up so the error and log can be inspected. Close it with **Stop server** or a signal.

## Credits

- Based on DevilXD's [TwitchDropsMiner](https://github.com/DevilXD/TwitchDropsMiner), which served as the source and inspiration for this port.
- Kick drops support is inspired by HyperBeats' [KickDropsMiner](https://github.com/HyperBeats/KickDropsMiner).
