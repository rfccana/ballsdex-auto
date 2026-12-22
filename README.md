# BallsDex Auto: BallsDex Automator and Auto Catcher for Discord

[Project page](https://rfccana.github.io/ballsdex-auto/) | [GitHub repository](https://github.com/rfccana/ballsdex-auto) | [Release v1.0.0](https://github.com/rfccana/ballsdex-auto/releases/tag/v1.0.0)

**BallsDex Auto** is a free, open-source **BallsDex automator** and **BallsDex auto catcher** for the Discord desktop app. It watches a BallsDex channel, detects new countryball spawns, identifies the countryball with local pHash/dHash artwork matching, and submits the correct name automatically. If the local match is uncertain, it falls back to Google Lens in Chrome or Helium.

## BallsDex Auto at a glance

- **363** BallsDex countryball artworks indexed in `countryball_hashes.json`.
- **64-bit pHash + 64-bit dHash** fingerprints, plus a colour-grid check, for local matching.
- **1-second** Discord polling interval and a **1-second** wait before clicking **Catch me**.
- **30** newest downloaded spawn images kept in `received/`.
- **26** offline tests covering setup, browser launch, matching, and cleanup.

## Features

- **BallsDex auto catching:** detects spawn messages with an enabled **Catch me** button and submits the answer automatically.
- **Local artwork matching first:** compares the spawn image against 64-bit pHash and dHash fingerprints from the BallsDex wiki. Local matches take milliseconds.
- **Google Lens fallback:** if the local match is not confident, the script uses Chrome or Helium to search with Google Lens. It reads the AI Overview first, then the first 100 words of results, then falls back to first-bold extraction.
- **Chrome and Helium support:** works with either Chromium-based browser for the Lens fallback.
- **Interactive first-run setup:** asks you to paste in your Discord channel ID, server/guild ID, bot ID, and Chrome/Helium path.
- **1-second delay:** polls Discord once per second and waits one second before clicking **Catch me**.
- **Automatic cleanup:** keeps only the newest 30 downloaded spawn images in `received/`.
- **No Discord token or self-bot API:** drives the normal Discord desktop UI through Chromium DevTools Protocol (CDP).

## Requirements

- Windows
- Discord desktop app
- Google Chrome or [Helium](https://github.com/imputnet/helium) browser (for the Lens fallback)
- Python 3.10+ (tested with Python 3.14)
- Python packages from `requirements.txt`

## Install

```powershell
git clone https://github.com/rfccana/ballsdex-auto.git
cd ballsdex-auto
python -m pip install -r requirements.txt
```

Playwright is only used to attach to the already-installed Discord and Chrome/Helium browsers over CDP, so `playwright install` is not required.

## First run and setup

Run the script from a terminal:

```powershell
python ddx_lens_auto.py
```

On the first run it asks for your settings:

```text
=== BallsDex Auto setup ===
Paste in the Discord channel ID (or full channel URL): ...
Paste in the Discord server/guild ID: ...
Paste in the BallsDex bot ID [999736048596816014]: ...
Paste in the Chrome or Helium executable path (press Enter to auto-detect): ...
```

- **Channel ID:** paste the numeric channel ID, or paste the full Discord channel URL. A URL like `https://discord.com/channels/<server_id>/<channel_id>` fills in both the server and channel IDs automatically.
- **Server/guild ID:** paste the numeric server ID if it was not included in the URL.
- **Bot ID:** press Enter to use the default BallsDex bot ID.
- **Browser path:** press Enter to let the script look for Helium or Google Chrome in `PATH` and common install folders, or paste the full path to `chrome.exe` for either browser. The browser is only needed for the Lens fallback; local matching still works without it.
  - Chrome uses a dedicated profile folder at `%LOCALAPPDATA%\BallsDexAutoCatcher\chrome_lens_profile`, so Chrome 136+ allows remote debugging without touching your normal Chrome profile.
  - Helium keeps using its normal profile.

The answers are saved to `config.json` next to the script. That file is in `.gitignore`, so your personal channel/server settings are not committed.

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

The loop polls Discord once per second and waits one second after focusing Discord before clicking **Catch me**.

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

1. **Connect to Discord.** Discord is restarted with `--remote-debugging-port=9222` if that local port is not already open. The script opens the configured channel and reads the message DOM.
2. **Detect spawns.** A message is eligible when:
   - the author is the configured BallsDex bot ID,
   - it contains a fully loaded real `/attachments/` image, and
   - it has an enabled **Catch me** button.
3. **Download and validate the image.** The image is saved to `received/` and validated with Pillow. Invalid or partial downloads are retried on later polls.
4. **Match locally.** The image's pHash and dHash are compared against all 363 fingerprints in `countryball_hashes.json`. Both hashes must agree on the same name, with a safe distance and margin over the runner-up. The current thresholds are pHash distance <= 14, dHash distance <= 8, and a minimum margin of 4.
5. **Fall back to Lens if needed.** If the local match is not confident, Chrome or Helium is used to upload the image to Google Lens. The script reads the AI Overview first, then the first 100 words of results, then uses first-bold extraction as a last resort.
6. **Submit.** The answer is copied to the clipboard, Discord is focused, the script waits one second, clicks **Catch me**, pastes the answer into the **Catch this countryball!** dialog, and submits it.
7. **Clean up old downloads.** After each spawn, `received/` is pruned to the newest 30 images. `wiki_images/`, `countryball_hashes.json`, and `countryball_names.json` are kept as the local matching database.

## BallsDex Auto FAQ

### What is BallsDex Auto?

BallsDex Auto is an open-source Python **BallsDex automator** that watches a Discord channel for BallsDex spawns, identifies the countryball from its artwork, and catches it automatically. It uses local pHash and dHash artwork matching first, then falls back to Google Lens when the local match is uncertain.

### Is BallsDex Auto a BallsDex auto catcher or BallsDex automator?

Both. It is a **BallsDex auto catcher** for spawn messages and a **BallsDex automator** for the full catch flow: detection, image download, local matching, Lens fallback, and answer submission.

### Does BallsDex Auto work with Chrome?

Yes. The Google Lens fallback works with **Google Chrome or Helium**. Chrome uses a dedicated profile folder so remote debugging works on Chrome 136+ without affecting your normal Chrome profile.

### Does BallsDex Auto use local matching or Google Lens?

It uses **local pHash/dHash artwork matching first** because it is fast and reliable. Google Lens is only a fallback when the local match is uncertain, such as for new or changed artwork.

### Does BallsDex Auto send messages or spam?

No. It only submits the countryball name into the BallsDex **Catch** dialog. It does not send chat messages, spam channels, or use a Discord token.

### Is BallsDex Auto free?

Yes. BallsDex Auto is free and open source on GitHub, with 26 offline tests included in the repository.

## Files

| File | Purpose |
|------|---------|
| `ddx_lens_auto.py` | Main BallsDex auto catcher and automator script (run this) |
| `image_match.py` | pHash/dHash fingerprinting and local artwork matching |
| `update_countryballs.py` | Scrapes the BallsDex wiki and rebuilds the local data |
| `countryball_names.json` | BallsDex countryball names |
| `countryball_hashes.json` | pHash/dHash/colour fingerprints for the 363 wiki spawn artworks |
| `wiki_images/` | Cached wiki spawn artwork used to build and verify the fingerprint index |
| `test_ddx_lens_auto.py` | 26 offline unit tests |
| `requirements.txt` | Python dependencies |
| `run.bat` | Windows launcher |
| `config.example.json` | Example `config.json` |
| `config.json` | Your local setup values (created on first run; ignored by git) |
| `docs/` | Project landing page published with GitHub Pages |

## Notes and limitations

- Local matching is conservative. If new or changed artwork falls outside the hash thresholds, the script logs `not confident` and uses Lens rather than risking a wrong catch.
- Lens results can be non-deterministic, especially the last-resort bold-text fallback. A local hit is logged as `source=local_image`.
- If BallsDex adds new countryballs or changes artwork, run `python update_countryballs.py` to refresh `countryball_names.json`, `countryball_hashes.json`, and `wiki_images/`.
- `received/` keeps the newest 30 downloaded images. `logs/` is not pruned beyond `auto.log`'s own rotation.
- Restarting Discord/Chrome/Helium only happens when their local CDP ports are closed. Discord and Helium close their open windows/tabs when restarted. Chrome uses its dedicated Lens profile, so normal Chrome windows are left open; only Chrome processes using the dedicated profile are closed.
- On Chrome 136+, remote debugging requires a non-default `--user-data-dir`; the script supplies one automatically. If Google asks for a sign-in or shows a CAPTCHA in that profile, sign in once in the Lens Chrome window and the profile will remember it.
- This project is not affiliated with BallsDex or Discord. Use it responsibly and follow the rules of the server you play in.
