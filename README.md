# BallsDex Auto Collection

A Windows Python auto-catcher for BallsDex spawns in the Discord desktop app.

It watches a Discord channel through Chromium DevTools Protocol (CDP), finds
messages from the BallsDex bot that contain a spawn image and an enabled
**Catch me** button, identifies the countryball, and submits the answer.

## Features

- **Local artwork matching first** using 64-bit pHash + dHash fingerprints from
  the BallsDex wiki (`countryball_hashes.json`).
- **Google Lens fallback** in Chrome or Helium only when the local match is uncertain.
- **Interactive first-run setup** that asks you to paste in your channel ID,
  server ID, bot ID, and Chrome/Helium path.
- **1-second delay** in the main loop and before clicking **Catch me**.
- Keeps only the newest **30** downloaded spawn images in `received/` so disk
  usage stays bounded. The wiki artwork database is never pruned.
- No Discord token or self-bot API is used; it drives the normal Discord
  desktop UI through CDP.

## Requirements

- Windows
- Discord desktop app
- Google Chrome or [Helium](https://github.com/imputnet/helium) browser (for the Lens fallback)
- Python 3.10+ (tested with Python 3.14)
- Python packages from `requirements.txt`

## Install

```powershell
git clone https://github.com/lowf49/ballsdex-auto-collection.git
cd ballsdex-auto-collection
python -m pip install -r requirements.txt
```

Playwright is only used to attach to the already-installed Discord and Chrome/Helium
browsers over CDP, so `playwright install` is not required.

## First run / setup

Run the script from a terminal:

```powershell
python ddx_lens_auto.py
```

On the first run it will ask you to paste in your settings:

```text
=== BallsDex Auto Catcher setup ===
Paste in the Discord channel ID (or full channel URL): ...
Paste in the Discord server/guild ID: ...
Paste in the BallsDex bot ID [999736048596816014]: ...
Paste in the Chrome or Helium executable path (press Enter to auto-detect): ...
```

- **Channel ID:** paste the numeric channel ID, or paste the full Discord
  channel URL. A URL like
  `https://discord.com/channels/<server_id>/<channel_id>` fills in both the
  server and channel IDs automatically.
- **Server/guild ID:** paste the numeric server ID if it was not included in
  the URL.
- **Bot ID:** press Enter to use the default BallsDex bot ID.
- **Browser path:** press Enter to let the script look for Helium or Google
  Chrome in `PATH` and common install folders, or paste the full path to
  `chrome.exe` for either browser. The browser is only needed for the Lens
  fallback; local matching still works without it.
  - Chrome uses a dedicated profile folder at
    `%LOCALAPPDATA%\BallsDexAutoCatcher\chrome_lens_profile`, so Chrome 136+
    allows remote debugging without touching your normal Chrome profile.
  - Helium keeps using its normal profile.

The answers are saved to `config.json` next to the script. That file is in
`.gitignore`, so your personal channel/server settings are not committed.

To change the settings later:

```powershell
python ddx_lens_auto.py --setup
```

You can also pass values directly:

```powershell
python ddx_lens_auto.py --channel-id "https://discord.com/channels/SERVER_ID/CHANNEL_ID"
python ddx_lens_auto.py --channel-id CHANNEL_ID --guild-id SERVER_ID
python ddx_lens_auto.py --bot-id BOT_ID --browser-exe "C:\Program Files\Google\Chrome\Application\chrome.exe"
```

`--helium-exe` is still accepted as an alias for `--browser-exe`.

## Run

```powershell
# Run forever, catching each new spawn
python ddx_lens_auto.py

# Or double-click run.bat
```

The loop polls Discord once per second and waits one second after focusing
Discord before clicking **Catch me**.

Useful options:

```powershell
# Process at most one spawn, waiting up to 10 minutes for it to appear
python ddx_lens_auto.py --once --timeout 600

# Test the local pHash/dHash matcher on any image
python ddx_lens_auto.py --test-image received\some_spawn.png

# Test the Chrome/Helium + Google Lens fallback on any image
python ddx_lens_auto.py --test-lens received\some_spawn.png

# Run detection + matching but do not click/paste in Discord
python ddx_lens_auto.py --dry-run

# Forget which message IDs were already processed
python ddx_lens_auto.py --reset-state

# Refresh names, download new artwork and rebuild the hash index
python update_countryballs.py

# Only refresh the name list (fast, no images)
python update_countryballs.py --names-only

# Run the offline tests
python -m unittest -v test_ddx_lens_auto
```

Stop the loop with `Ctrl+C`.

## How it works

1. **Connect to Discord.** Discord is restarted with
   `--remote-debugging-port=9222` if that local port is not already open. The
   script opens the configured channel and reads the message DOM.
2. **Detect spawns.** A message is eligible when:
   - the author is the configured BallsDex bot ID,
   - it contains a fully loaded real `/attachments/` image, and
   - it has an enabled **Catch me** button.
3. **Download and validate the image.** The image is saved to `received/` and
   validated with Pillow. Invalid/partial downloads are retried on later polls.
4. **Match locally.** The image's pHash and dHash are compared against all
   fingerprints in `countryball_hashes.json`. Both hashes must agree on the same
   name, with a safe distance and margin over the runner-up.
5. **Fall back to Lens if needed.** If the local match is not confident, Chrome
   or Helium is used to upload the image to Google Lens. The script reads the AI Overview
   first, then the first 100 words of results, then uses first-bold extraction
   as a last resort.
6. **Submit.** The answer is copied to the clipboard, Discord is focused, the
   script waits one second, clicks **Catch me**, pastes the answer into the
   **Catch this countryball!** dialog, and submits it.
7. **Clean up old downloads.** After each spawn, `received/` is pruned to the
   newest 30 images. `wiki_images/`, `countryball_hashes.json`, and
   `countryball_names.json` are kept as the local matching database.

## Files

| File | Purpose |
|------|---------|
| `ddx_lens_auto.py` | Main automation script (run this) |
| `image_match.py` | pHash/dHash fingerprinting and matching logic |
| `update_countryballs.py` | Scrapes the BallsDex wiki and rebuilds the local data |
| `countryball_names.json` | BallsDex countryball names |
| `countryball_hashes.json` | pHash/dHash/colour fingerprints for the wiki spawn artworks |
| `wiki_images/` | Cached wiki spawn artwork used to build/verify the fingerprint index |
| `test_ddx_lens_auto.py` | Offline unit tests |
| `requirements.txt` | Python dependencies |
| `run.bat` | Windows launcher |
| `config.example.json` | Example `config.json` |
| `config.json` | Your local setup values (created on first run; ignored by git) |

## Notes and limitations

- Local matching is conservative. If new or changed artwork falls outside the
  hash thresholds, the script logs `not confident` and uses Lens rather than
  risking a wrong catch.
- Lens results can be non-deterministic, especially the last-resort bold-text
  fallback. A local hit is logged as `source=local_image`.
- If BallsDex adds new countryballs or changes artwork, run
  `python update_countryballs.py` to refresh `countryball_names.json`,
  `countryball_hashes.json`, and `wiki_images/`.
- `received/` keeps the newest 30 downloaded images. `logs/` is not pruned
  beyond `auto.log`'s own rotation.
- Restarting Discord/Chrome/Helium only happens when their local CDP ports are
  closed. Discord and Helium close their open windows/tabs when restarted.
  Chrome uses its dedicated Lens profile, so normal Chrome windows are left
  open; only Chrome processes using the dedicated profile are closed.
- On Chrome 136+, remote debugging requires a non-default `--user-data-dir`;
  the script supplies one automatically. If Google asks for a sign-in or shows
  a CAPTCHA in that profile, sign in once in the Lens Chrome window and the
  profile will remember it.
- This project is not affiliated with BallsDex or Discord. Use it responsibly
  and follow the rules of the server you play in.
