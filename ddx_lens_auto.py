#!/usr/bin/env python3
"""
ddx_lens_auto.py
----------------
BallsDex Auto - BallsDex automator / auto-catcher for Discord with fast local artwork matching.

What it does, in a loop:
  1. Watches the configured Discord channel in the Discord desktop app via CDP.
  2. When the BallsDex bot posts an image message with an enabled "Catch me"
     button, downloads the image.
  3. Identifies the countryball locally by comparing the image's pHash and
     dHash against the fingerprints in countryball_hashes.json (built from
     the wiki spawn-art images by update_countryballs.py).  If both hashes
     agree on the same candidate with a safe distance and margin, the name
     is returned in milliseconds.
  4. Only when the local match is uncertain (new artwork, changed art, etc.)
     does it fall back to Chrome or Helium + Google Lens, using the AI Overview / first
     100 words of results and the old bold-text method as a last resort.
  5. Copies the name to the clipboard, returns to Discord, waits one second,
     clicks "Catch me", pastes the name into the Catch dialog, and submits it.
  6. Repeats for every new spawn.

Usage:
  python ddx_lens_auto.py                   # first run prompts for setup
  python ddx_lens_auto.py --setup           # change channel/bot/browser settings
  python ddx_lens_auto.py --once            # process one spawn and exit
  python ddx_lens_auto.py --test-image IMG  # test local pHash/dHash matching
  python ddx_lens_auto.py --test-lens IMG   # test the Lens fallback step
  python ddx_lens_auto.py --dry-run         # never click/paste in Discord
  python ddx_lens_auto.py --reset-state     # forget processed message IDs

Setup:
  On first run the terminal asks you to paste in:
    * the Discord channel ID (or full channel URL)
    * the Discord server/guild ID (unless it was in the URL)
    * the BallsDex bot ID (press Enter for the default)
    * the Chrome or Helium executable path (press Enter to auto-detect)
  The answers are saved in config.json next to this script.  config.json is
  intentionally ignored by git so each user keeps their own settings.

Notes:
  * Discord (and Chrome/Helium when the Lens fallback is needed) use localhost-only
    CDP debugging ports. Login sessions, cookies and settings live in their
    normal profile folders and are kept. Chrome uses a dedicated profile folder
    so remote debugging works on Chrome 136+; your normal Chrome profile is not
    touched.
  * Run with the normal Python interpreter (python.exe), not pythonw, so you
    can see the prompts and log output.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

import psutil
import requests
import win32clipboard
from PIL import Image
import image_match
from playwright.sync_api import (
    Browser,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
LOG_DIR = ROOT / "logs"
RECEIVED_DIR = ROOT / "received"
STATE_PATH = ROOT / "state.json"
NAMES_PATH = ROOT / "countryball_names.json"   # scraped by update_countryballs.py
HASHES_PATH = ROOT / "countryball_hashes.json" # artwork fingerprints from the same updater

DEFAULT_BOT_ID = "999736048596816014"
CHANNEL_ID = ""
GUILD_ID = ""
BOT_ID = DEFAULT_BOT_ID
CHANNEL_URL = ""

DISCORD_DEBUG_PORT = 9222
LENS_DEBUG_PORT = 9223
LENS_BROWSER_EXE = Path("")
CHROME_LENS_PROFILE_DIR = (
    Path(os.environ.get("LOCALAPPDATA", str(ROOT)))
    / "BallsDexAutoCatcher"
    / "chrome_lens_profile"
)
GOOGLE_URL = "https://www.google.com/?hl=en"

POLL_INTERVAL = 1.0          # seconds between Discord DOM polls (1-second delay)
CATCH_DELAY = 1.0            # seconds to wait after focusing Discord before clicking Catch me
LENS_RESULT_TIMEOUT = 50     # seconds to wait for AI Overview + a known name
LENS_LOAD_TIMEOUT = 45       # seconds to wait for Lens results page
SEARCH_WORDS = 100           # words from the top of the results used for name matching
OVERVIEW_GRACE = 4.0         # extra seconds to wait for AI Overview before using earlier results
STATE_MAX_ENTRIES = 300
IMAGE_RETRY_LIMIT = 10       # attempts to get a valid image before giving up on a message
CATCH_MODAL_TIMEOUT = 5.0    # seconds to wait for BallsDex's Catch dialog to open
RECEIVED_KEEP_LIMIT = 30     # keep only the newest N downloaded spawn images

# Make console output UTF-8 safe on Windows.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

log = logging.getLogger("ddx")
_image_retry_counts: dict[str, int] = {}


# --------------------------------------------------------------------------
# Logging / state helpers
# --------------------------------------------------------------------------
def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    RECEIVED_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.setLevel(logging.INFO)
    log.addHandler(sh)

    fh = RotatingFileHandler(
        LOG_DIR / "auto.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    fh.setLevel(logging.DEBUG)
    log.addHandler(fh)


# --------------------------------------------------------------------------
# First-run setup / config.json
# --------------------------------------------------------------------------
def parse_channel_reference(value: str) -> tuple[str, str]:
    """Return ``(guild_id, channel_id)`` from a channel ID or Discord URL."""
    text = (value or "").strip()
    if not text:
        return "", ""

    # https://discord.com/channels/<guild>/<channel> or /channels/@me/<channel>
    match = re.search(r"/channels/(?:@me|\d+)/(\d+)", text)
    if match:
        guild_match = re.search(r"/channels/(\d+)/", text)
        return (guild_match.group(1) if guild_match else ""), match.group(1)

    # "<guild> <channel>" or "<guild>/<channel>"
    match = re.fullmatch(r"(\d+)\s*[/, ]\s*(\d+)", text)
    if match:
        return match.group(1), match.group(2)

    if re.fullmatch(r"\d+", text):
        return "", text

    # Be forgiving if the user pasted something like "channel: 123456789".
    digits = re.findall(r"\d{5,}", text)
    if len(digits) == 1:
        return "", digits[0]
    if len(digits) >= 2:
        return digits[0], digits[1]
    return "", ""


def lens_browser_name(exe: Optional[Path] = None) -> str:
    """Return a friendly name for the selected Lens browser."""
    path = str(exe if exe is not None else LENS_BROWSER_EXE).replace("\\", "/").lower()
    if "helium" in path:
        return "Helium"
    if "chrome" in path or "chromium" in path:
        return "Chrome"
    return "browser"


def auto_detect_lens_browser() -> str:
    """Find Helium or Google Chrome from env vars, PATH or common install folders."""
    for env_name in ("LENS_BROWSER_EXE", "HELIUM_EXE", "CHROME_EXE"):
        env_value = os.environ.get(env_name, "").strip()
        if env_value:
            return env_value

    # Helium first (the original default), then Google Chrome.
    for name in ("helium", "helium-browser", "helium.exe"):
        found = shutil.which(name)
        if found:
            return found
    for name in ("chrome", "chrome.exe", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return found

    candidates: list[Path] = []
    for env_name in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(env_name, "").strip()
        if not base:
            continue
        base_path = Path(base)
        candidates.extend(
            [
                base_path / "Helium" / "Application" / "chrome.exe",
                base_path / "Programs" / "Helium" / "Application" / "chrome.exe",
                base_path / "imput" / "Helium" / "Application" / "chrome.exe",
                base_path / "Programs" / "imput" / "Helium" / "Application" / "chrome.exe",
            ]
        )
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name, "").strip()
        if not base:
            continue
        base_path = Path(base)
        candidates.extend(
            [
                base_path / "Google" / "Chrome" / "Application" / "chrome.exe",
                base_path / "Google" / "Chrome Beta" / "Application" / "chrome.exe",
                base_path / "Google" / "Chrome SxS" / "Application" / "chrome.exe",
            ]
        )
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def load_config() -> dict[str, str]:
    cfg = {
        "channel_id": "",
        "guild_id": "",
        "bot_id": DEFAULT_BOT_ID,
        "lens_browser_exe": "",
    }
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in cfg:
                    value = data.get(key)
                    if value is not None:
                        cfg[key] = str(value).strip()
                # Backward compatibility with the old Helium-only config key.
                if not cfg["lens_browser_exe"] and data.get("helium_exe") is not None:
                    cfg["lens_browser_exe"] = str(data.get("helium_exe")).strip()
        except Exception as exc:
            log.warning("Could not read %s (%s); using defaults.", CONFIG_PATH.name, exc)
    if not cfg["bot_id"]:
        cfg["bot_id"] = DEFAULT_BOT_ID
    return cfg


def save_config(cfg: dict[str, str]) -> None:
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def _prompt(label: str, default: str = "") -> str:
    shown = f"{label} [{default}]" if default else label
    try:
        value = input(f"{shown}: ").strip()
    except EOFError:
        value = ""
    return value or default


def apply_config(cfg: dict[str, str]) -> None:
    global CHANNEL_ID, GUILD_ID, BOT_ID, CHANNEL_URL, LENS_BROWSER_EXE
    CHANNEL_ID = str(cfg.get("channel_id", "")).strip()
    GUILD_ID = str(cfg.get("guild_id", "")).strip()
    BOT_ID = str(cfg.get("bot_id", "")).strip() or DEFAULT_BOT_ID
    CHANNEL_URL = (
        f"https://discord.com/channels/{GUILD_ID}/{CHANNEL_ID}"
        if GUILD_ID and CHANNEL_ID
        else ""
    )
    browser = str(cfg.get("lens_browser_exe", "")).strip()
    if not browser:
        browser = str(cfg.get("helium_exe", "")).strip()
    if not browser:
        browser = auto_detect_lens_browser()
    LENS_BROWSER_EXE = Path(browser) if browser else Path("")


def configure_from_user(
    args: argparse.Namespace,
    require_channel: bool = True,
) -> dict[str, str]:
    """Load config.json, prompt for missing setup values, and apply them."""
    cfg = load_config()

    # Optional command-line overrides (useful for scripted setups).
    if getattr(args, "channel_id", None):
        guild, channel = parse_channel_reference(args.channel_id)
        if channel:
            cfg["channel_id"] = channel
        if guild:
            cfg["guild_id"] = guild
    if getattr(args, "guild_id", None):
        cfg["guild_id"] = str(args.guild_id).strip()
    if getattr(args, "bot_id", None):
        cfg["bot_id"] = str(args.bot_id).strip() or DEFAULT_BOT_ID
    browser_override = getattr(args, "browser_exe", None) or getattr(args, "helium_exe", None)
    if browser_override:
        cfg["lens_browser_exe"] = str(browser_override).strip()

    force = bool(getattr(args, "setup", False))
    if require_channel:
        if force or not cfg.get("channel_id"):
            print("\n=== BallsDex Auto setup ===")
            raw = _prompt(
                "Paste in the Discord channel ID (or full channel URL)",
                cfg.get("channel_id", ""),
            )
            guild, channel = parse_channel_reference(raw)
            if not channel:
                raise RuntimeError(
                    "No Discord channel ID was entered. Run again with --setup."
                )
            cfg["channel_id"] = channel
            if guild:
                cfg["guild_id"] = guild
        if force or not cfg.get("guild_id"):
            cfg["guild_id"] = _prompt(
                "Paste in the Discord server/guild ID",
                cfg.get("guild_id", ""),
            )
            if not cfg.get("guild_id"):
                raise RuntimeError(
                    "No Discord server/guild ID was entered. Paste the full channel "
                    "URL or run again with --setup."
                )
        if force or not cfg.get("bot_id"):
            cfg["bot_id"] = _prompt(
                "Paste in the BallsDex bot ID",
                cfg.get("bot_id") or DEFAULT_BOT_ID,
            )

    if force or not cfg.get("lens_browser_exe"):
        if require_channel or getattr(args, "test_lens", None):
            detected = auto_detect_lens_browser()
            cfg["lens_browser_exe"] = _prompt(
                "Paste in the Chrome or Helium executable path (press Enter to auto-detect)",
                detected,
            )

    save_config(cfg)
    apply_config(cfg)
    log.info(
        "Config loaded from %s (channel=%s, guild=%s, bot=%s).",
        CONFIG_PATH.name,
        CHANNEL_ID or "(not set)",
        GUILD_ID or "(not set)",
        BOT_ID,
    )
    return cfg


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("processed", {})
                return data
        except Exception as exc:  # pragma: no cover
            log.warning("Could not read state file (%s); starting fresh.", exc)
    return {"processed": {}}


def save_state(state: dict[str, Any]) -> None:
    processed: dict[str, Any] = state.get("processed", {})
    if len(processed) > STATE_MAX_ENTRIES:
        keep = sorted(processed.items(), key=lambda kv: kv[1].get("time", 0))[
            -STATE_MAX_ENTRIES:
        ]
        state["processed"] = dict(keep)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def prune_received_images(
    keep: int = RECEIVED_KEEP_LIMIT,
    state: Optional[dict[str, Any]] = None,
) -> list[Path]:
    """Delete old downloaded spawn images, keeping the newest ``keep`` files.

    Only ``received/`` is pruned. The wiki artwork cache (``wiki_images/``) and
    ``countryball_hashes.json`` are the phash database and are never touched.
    Stale image paths are also removed from ``state.json`` so it does not point
    at files that no longer exist.
    """
    keep = max(0, int(keep))
    try:
        files = [p for p in RECEIVED_DIR.iterdir() if p.is_file()]
    except FileNotFoundError:
        return []
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    to_remove = files[keep:]
    removed: list[Path] = []
    for path in to_remove:
        try:
            path.unlink()
            removed.append(path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("Could not remove old received image %s: %s", path, exc)

    if state is not None:
        processed = state.get("processed", {})
        changed = False
        for entry in processed.values():
            img = entry.get("image")
            if not img:
                continue
            try:
                img_path = Path(img)
                if img_path in removed or not img_path.exists():
                    entry.pop("image", None)
                    changed = True
            except Exception:
                continue
        if changed:
            save_state(state)
    return removed


# --------------------------------------------------------------------------
# Windows clipboard helpers
# --------------------------------------------------------------------------
def _open_clipboard(retries: int = 20) -> None:
    for i in range(retries):
        try:
            win32clipboard.OpenClipboard()
            return
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("Could not open the Windows clipboard (it is locked).")


def copy_text_to_clipboard(text: str) -> None:
    _open_clipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


def copy_image_to_clipboard(image_path: Path) -> None:
    """Put the image on the clipboard in the formats apps actually paste."""
    png_bytes = image_path.read_bytes()
    img = Image.open(io.BytesIO(png_bytes))
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    # CF_DIB expects an RGB bitmap (no alpha channel in the BMP payload).
    rgb = img.convert("RGB")
    buf = io.BytesIO()
    rgb.save(buf, "BMP")
    dib_bytes = buf.getvalue()[14:]  # strip BITMAPFILEHEADER

    png_fmt = win32clipboard.RegisterClipboardFormat("PNG")
    _open_clipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
        try:
            win32clipboard.SetClipboardData(png_fmt, png_bytes)
        except Exception:
            pass
    finally:
        win32clipboard.CloseClipboard()


# --------------------------------------------------------------------------
# Process / CDP helpers
# --------------------------------------------------------------------------
def cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=1.5
        ) as r:
            return r.status == 200
    except Exception:
        return False


def cdp_targets(port: int) -> list[dict[str, Any]]:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=2
        ) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return []


def find_discord_exe() -> str:
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Discord"
    candidates = list(base.glob("app-*/Discord.exe"))
    if not candidates:
        raise RuntimeError(f"Discord.exe not found under {base}")
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(candidates[0])


def kill_processes_named_or_in(match) -> None:
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        name = (proc.info.get("name") or "").lower()
        exe = (proc.info.get("exe") or "").lower()
        if match(name, exe):
            try:
                proc.kill()
            except Exception:
                pass


def _launch_detached(args: list[str]) -> None:
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )


def ensure_discord_debugging() -> None:
    if cdp_alive(DISCORD_DEBUG_PORT):
        return
    exe = find_discord_exe()
    log.info("Discord is not exposing CDP; restarting %s with debugging port %d", exe, DISCORD_DEBUG_PORT)
    kill_processes_named_or_in(
        lambda n, e: n.startswith("discord") or "\\discord\\" in e or "/discord/" in e
    )
    time.sleep(2.0)
    _launch_detached([exe, f"--remote-debugging-port={DISCORD_DEBUG_PORT}"])
    deadline = time.time() + 60
    while time.time() < deadline:
        if cdp_alive(DISCORD_DEBUG_PORT):
            targets = cdp_targets(DISCORD_DEBUG_PORT)
            if any(
                t.get("type") == "page" and "discord.com" in (t.get("url") or "")
                for t in targets
            ):
                log.info("Discord CDP is up on port %d", DISCORD_DEBUG_PORT)
                return
        time.sleep(1.0)
    raise RuntimeError("Timed out waiting for Discord's debugging port.")


def _normalize_path_text(value: str) -> str:
    return value.replace("/", "\\").lower()


def _browser_process_predicate(target_exe: Path):
    target = _normalize_path_text(str(target_exe))
    target_name = Path(target).name.lower()
    target_dir = _normalize_path_text(str(Path(target).parent))
    target_is_helium = "helium" in target

    def match(name: str, exe: str) -> bool:
        if not exe:
            return False
        exe_norm = _normalize_path_text(exe)
        if exe_norm == target:
            return True
        if target_dir and exe_norm.startswith(target_dir + "\\"):
            return True
        if target_is_helium:
            return "helium" in exe_norm or "helium" in name
        # Chrome: don't touch Helium's chrome.exe; only Chrome/Chromium processes.
        if "helium" in exe_norm:
            return False
        return name == target_name or name == "chrome.exe"

    return match


def _kill_chrome_profile_processes(profile_dir: Path) -> None:
    """Close only Chrome processes using our dedicated Lens profile."""
    target = _normalize_path_text(str(LENS_BROWSER_EXE))
    profile = _normalize_path_text(str(profile_dir))
    predicate = _browser_process_predicate(LENS_BROWSER_EXE)
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        name = (proc.info.get("name") or "").lower()
        exe = proc.info.get("exe") or ""
        if not exe or not predicate(name, exe):
            continue
        try:
            cmdline = _normalize_path_text(" ".join(proc.cmdline() or []))
        except Exception:
            cmdline = ""
        if profile and profile in cmdline:
            try:
                proc.kill()
            except Exception:
                pass


def ensure_lens_browser_debugging() -> None:
    if cdp_alive(LENS_DEBUG_PORT):
        return
    if not LENS_BROWSER_EXE.is_file():
        raise RuntimeError(
            "Chrome or Helium executable not found. Run 'python ddx_lens_auto.py --setup' "
            "and paste in the Chrome or Helium executable path, or set the "
            "LENS_BROWSER_EXE environment variable."
        )
    label = lens_browser_name()
    log.info(
        "%s is not exposing CDP; restarting it with debugging port %d",
        label,
        LENS_DEBUG_PORT,
    )
    use_chrome_profile = label == "Chrome"
    if use_chrome_profile:
        _kill_chrome_profile_processes(CHROME_LENS_PROFILE_DIR)
    else:
        kill_processes_named_or_in(_browser_process_predicate(LENS_BROWSER_EXE))
    time.sleep(2.0)
    launch_args = [
        str(LENS_BROWSER_EXE),
        f"--remote-debugging-port={LENS_DEBUG_PORT}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_chrome_profile:
        CHROME_LENS_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        launch_args.append(f"--user-data-dir={CHROME_LENS_PROFILE_DIR}")
    launch_args.append("https://www.google.com/")
    _launch_detached(launch_args)
    deadline = time.time() + 40
    while time.time() < deadline:
        if cdp_alive(LENS_DEBUG_PORT):
            log.info("%s CDP is up on port %d", label, LENS_DEBUG_PORT)
            return
        time.sleep(1.0)
    raise RuntimeError(f"Timed out waiting for {label}'s debugging port.")


def connect_browser(pw, port: int) -> Browser:
    last_exc: Optional[Exception] = None
    for _ in range(5):
        try:
            return pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=8000)
        except Exception as exc:
            last_exc = exc
            time.sleep(1.5)
    raise RuntimeError(f"Playwright could not attach to CDP port {port}: {last_exc}")


# --------------------------------------------------------------------------
# Discord DOM helpers
# --------------------------------------------------------------------------
DISCORD_SNAPSHOT_JS = r"""
() => {
  const clean = (s) => (s || '')
      .replace(/\u00a0/g, ' ')
      .replace(/[\u200b-\u200d\u2060\ufeff]/g, '')
      .replace(/\s+/g, ' ')
      .trim();

  const result = [];
  let lastAuthorId = null;
  for (const li of document.querySelectorAll('[id^="chat-messages-"]')) {
    const m = (li.id || '').match(/^chat-messages-(\d+)-(\d+)$/);
    if (!m) continue;
    const channelId = m[1];
    const messageId = m[2];

    let authorId = null;
    const mainAvatar = li.querySelector('img[class*="avatar_"]');
    if (mainAvatar) {
      const mm = (mainAvatar.currentSrc || mainAvatar.src || '').match(/\/avatars\/(\d+)\//);
      if (mm) authorId = mm[1];
    }
    if (!authorId) {
      // Grouped follow-up messages have no avatar of their own and belong to
      // the same author as the previous message in the list.
      authorId = lastAuthorId;
    }
    if (!authorId) {
      const av = li.querySelector('img[src*="/avatars/"]');
      if (av) {
        const mm = (av.src || '').match(/\/avatars\/(\d+)\//);
        if (mm) authorId = mm[1];
      }
    }
    if (mainAvatar && authorId) lastAuthorId = authorId;

    const imgs = [];
    for (const img of li.querySelectorAll('img')) {
      const src = img.currentSrc || img.src || '';
      if (!src.startsWith('http')) continue;
      let pathname = '';
      try { pathname = new URL(src).pathname || ''; } catch (e) { continue; }
      // Only real Discord message attachments. This skips avatars, emoji,
      // stickers, role icons and Discord's inline SVG emoji icons (e.g. the
      // light-bulb icon next to "Add to Favorites").
      if (!pathname.startsWith('/attachments/')) continue;
      if (src.includes('/avatars/') || src.includes('/emojis/') ||
          src.includes('/stickers/') || src.includes('/role-icons/')) continue;
      const w = img.naturalWidth || 0;
      const h = img.naturalHeight || 0;
      // Discord inserts the message before the attachment finishes loading.
      // Only accept a fully loaded raster image, never a placeholder/dummy,
      // so the spawn is not downloaded too early or from the wrong element.
      if (!img.complete || w <= 0 || h <= 0) continue;
      if (w < 80 || h < 80) continue;   // tiny image, not spawn artwork
      imgs.push({src: src, alt: img.alt || '', width: w, height: h, loaded: true});
    }

    const buttons = [];
    for (const b of li.querySelectorAll('button')) {
      buttons.push({
        text: clean(b.innerText),
        disabled: !!(b.disabled || b.getAttribute('aria-disabled') === 'true')
      });
    }

    result.push({
      channelId: channelId,
      messageId: messageId,
      authorId: authorId,
      imgs: imgs,
      buttons: buttons,
      text: clean(li.innerText).slice(0, 500)
    });
  }
  return result;
}
"""


def live_url(page: Page) -> str:
    """Always ask the page itself; Playwright's cached .url can lag while we sleep."""
    try:
        return page.evaluate("() => location.href") or ""
    except Exception:
        return ""


def get_discord_page(browser: Browser) -> Optional[Page]:
    for ctx in browser.contexts:
        for pg in ctx.pages:
            try:
                if "discord.com" in live_url(pg):
                    return pg
            except Exception:
                continue
    return None


def discord_ready(page: Page) -> bool:
    try:
        return bool(
            page.evaluate(
                """(ch) => {
                    const ed = document.querySelector(
                        'div[role="textbox"][data-slate-editor="true"][aria-label^="Message #"]');
                    return !!ed && location.href.includes(ch);
                }""",
                CHANNEL_ID,
            )
        )
    except Exception:
        return False


def open_discord_channel(page: Page) -> None:
    """Make sure the Discord page is on the target channel and loaded."""
    if not CHANNEL_ID or not GUILD_ID or not CHANNEL_URL:
        raise RuntimeError(
            "Discord channel is not configured. Run 'python ddx_lens_auto.py --setup' "
            "and paste in the channel ID/URL and server ID."
        )
    log.info("Waiting for Discord to finish loading...")
    deadline = time.time() + 45
    while time.time() < deadline:
        try:
            if "discord.com" in live_url(page) and (page.evaluate("document.body ? document.body.innerText.length : 0") or 0) > 50:
                break
        except Exception:
            pass
        time.sleep(1.0)
    else:
        raise RuntimeError("Discord did not finish loading in time.")

    if CHANNEL_ID not in live_url(page) or not discord_ready(page):
        log.info("Opening channel %s ...", CHANNEL_ID)
        try:
            page.goto(CHANNEL_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            log.warning("Direct channel navigation failed (%s); trying sidebar clicks.", exc)

        deadline = time.time() + 30
        while time.time() < deadline and not discord_ready(page):
            # Fallback: click through guild icon -> channel item in the sidebar.
            try:
                page.evaluate(
                    """(args) => {
                        const guild = document.querySelector(`[data-list-item-id="guildsnav___${args.guild}"]`);
                        const channel = document.querySelector(`[data-list-item-id="channels___${args.channel}"]`);
                        if (channel) channel.click();
                        else if (guild) guild.click();
                    }""",
                    {"guild": GUILD_ID, "channel": CHANNEL_ID},
                )
            except Exception:
                pass
            time.sleep(1.0)

    if not discord_ready(page):
        raise RuntimeError(
            "Discord is not on the configured channel or the message box was not found."
        )
    log.info("Discord channel %s is ready.", CHANNEL_ID)


def fetch_image_from_discord(page: Page, src: str) -> bytes:
    """Download an image using Discord's own page context (avoids CDN auth issues)."""
    try:
        b64 = page.evaluate(
            """async (src) => {
                const r = await fetch(src);
                if (!r.ok) throw new Error('HTTP ' + r.status);
                const buf = new Uint8Array(await r.arrayBuffer());
                let s = '';
                const chunk = 0x8000;
                for (let i = 0; i < buf.length; i += chunk) {
                    s += String.fromCharCode.apply(null, buf.subarray(i, i + chunk));
                }
                return btoa(s);
            }""",
            src,
        )
        return base64.b64decode(b64)
    except Exception as exc:
        log.debug("Page fetch failed (%s); falling back to requests.", exc)
        r = requests.get(src, timeout=30)
        r.raise_for_status()
        return r.content


class InvalidImageError(ValueError):
    """Downloaded attachment bytes are not a readable image (HTML/SVG/placeholder)."""


_EXT_BY_IMAGE_FORMAT = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
    "TIFF": ".tif",
}


def image_extension_from_bytes(data: bytes, src: str) -> str:
    """Validate the bytes with Pillow, returning the right file extension.

    Raises InvalidImageError for non-image payloads such as HTML error pages,
    SVG emoji icons or incomplete downloads, instead of silently saving them.
    """
    fmt = ""
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            probe.verify()
    except Exception as exc:
        raise InvalidImageError(
            f"Downloaded content is not a valid image "
            f"({len(data)} bytes; starts with {data[:24]!r})"
        ) from exc
    ext = _EXT_BY_IMAGE_FORMAT.get(fmt)
    if ext:
        return ext
    suffix = Path(urllib.parse.urlparse(src).path).suffix.lower()
    return suffix if suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff") else ".png"


def eligible_spawns(snapshot: list[dict[str, Any]], processed: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for msg in snapshot:
        if msg.get("authorId") != BOT_ID:
            continue
        if msg.get("messageId") in processed:
            continue
        if msg.get("channelId") != CHANNEL_ID:
            continue
        if not msg.get("imgs"):
            continue
        has_enabled_catch = any(
            "catch me" in (b.get("text") or "").lower() and not b.get("disabled")
            for b in msg.get("buttons", [])
        )
        if has_enabled_catch:
            out.append(msg)
    return out


# --------------------------------------------------------------------------
# Local artwork matching (pHash + dHash)
# --------------------------------------------------------------------------
def solve_with_local_image(
    image_path: Path,
    image_index: list[image_match.IndexEntry],
    tag: str = "",
) -> Optional[str]:
    """Identify a spawn from the precomputed wiki artwork fingerprints.

    Returns the countryball name only when both pHash and dHash agree on the
    same top candidate with a safe distance and margin.  Otherwise returns
    None so the caller can fall back to Google Lens.
    """
    if not image_index:
        return None
    try:
        fp = image_match.fingerprint(image_path)
        result = image_match.match_fingerprint(fp, image_index)
    except Exception as exc:
        log.warning("[ImageMatch] could not fingerprint %s: %s", image_path, exc)
        return None

    log.info(
        "[ImageMatch] pHash=%s dHash=%s best=%r pHash_dist=%s dHash_dist=%s "
        "margins=(%s,%s)",
        fp.get("phash"),
        fp.get("dhash"),
        result.name or (result.candidates[0].name if result.candidates else None),
        result.phash_distance,
        result.dhash_distance,
        result.phash_margin,
        result.dhash_margin,
    )
    for candidate in result.candidates[:3]:
        log.info(
            "[ImageMatch] candidate %r: pHash=%d dHash=%d colour=%.1f",
            candidate.name,
            candidate.phash_distance,
            candidate.dhash_distance,
            candidate.color_distance,
        )
    if result.confident and result.name:
        log.info(
            "[ImageMatch] confident match: %r (%s)", result.name, result.reason
        )
        return result.name

    log.warning(
        "[ImageMatch] not confident (%s); falling back to Google Lens.",
        result.reason,
    )
    return None


# --------------------------------------------------------------------------
# Google Lens / AI Overview step
# --------------------------------------------------------------------------
# Reads the full AI Overview card plus the first N words of the results page.
LENS_PAGE_JS = r"""
(args) => {
  const wordLimit = (args && args.words) || 100;
  const allowClick = !!(args && args.clickMore);
  const norm = (s) => (s || '')
      .replace(/\u00a0/g, ' ')
      .replace(/[\u200b-\u200d\u2060\ufeff]/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  const visible = (e) => !!(e && e.getClientRects().length);

  const bodyText = norm(document.body ? document.body.innerText : '');
  const firstWords = bodyText ? bodyText.split(' ').slice(0, wordLimit).join(' ') : '';

  // Find the visible "AI Overview" heading (leaf-most elements only).
  const headings = [...document.querySelectorAll(
      'h1, h2, h3, h4, strong, b, span, div, [role="heading"]')]
    .filter((e) => norm(e.innerText).toLowerCase() === 'ai overview' && visible(e))
    .filter((e) => ![...e.children].some(
      (c) => norm(c.innerText).toLowerCase() === 'ai overview'));

  let overviewEl = null;
  for (const h of headings) {
    const headingLen = norm(h.innerText).length;
    let firstWithText = null;
    let n = h.parentElement;
    for (let depth = 0; depth < 9 && n; depth++, n = n.parentElement) {
      if (n === document.body || n === document.documentElement) break;
      const len = norm(n.innerText).length;
      if (len <= headingLen + 10) continue;
      if (!firstWithText) firstWithText = n;
      if (len >= 80 && len <= 6000) { overviewEl = n; break; }
      if (len > 6000) break;
    }
    if (!overviewEl) overviewEl = firstWithText;
    if (overviewEl) break;
  }

  // Expand the answer if Google truncated it behind a "Show more" button.
  let clicked = false;
  if (overviewEl && allowClick) {
    for (const b of overviewEl.querySelectorAll('button, [role="button"]')) {
      const label = norm(b.innerText || b.getAttribute('aria-label') || '').toLowerCase();
      if ((label === 'show more' || label === 'show more results') && visible(b)) {
        b.click();
        clicked = true;
        break;
      }
    }
  }

  return {
    overviewFound: !!overviewEl,
    overviewText: overviewEl ? norm(overviewEl.innerText) : '',
    firstWords: firstWords,
    showMoreClicked: clicked,
    bodyWordCount: bodyText ? bodyText.split(' ').length : 0
  };
}
"""


LENS_EXTRACT_JS = r"""
() => {
  const norm = (s) => (s || '')
      .replace(/\u00a0/g, ' ')
      .replace(/[\u200b-\u200d\u2060\ufeff]/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  const bad = new Set(['ai overview', 'ai overviews', 'ai mode replied:', 'ai mode replied']);
  const visible = (e) => !!(e && e.getClientRects().length);
  const contentBolds = (container) => {
    if (!container) return [];
    return [...container.querySelectorAll('strong, b')].filter((e) => {
      const t = norm(e.innerText);
      const low = t.toLowerCase();
      return !!t && !bad.has(low) && visible(e) && !e.closest('button, [role="button"]');
    });
  };

  // Primary: find the visible "AI Overview" heading, then climb to the
  // smallest ancestor that also contains a bold run in the answer text.
  const allBold = [...document.querySelectorAll('strong, b')];
  const headings = allBold.filter((e) => norm(e.innerText).toLowerCase() === 'ai overview' && visible(e));
  for (const h of headings) {
    let n = h.parentElement;
    for (let depth = 0; depth < 7 && n; depth++, n = n.parentElement) {
      const txt = n.innerText || '';
      if (txt.length > 5000) break;  // climbed out of the AI Overview card
      const bolds = contentBolds(n);
      if (bolds.length) {
        return {
          ok: true,
          word: norm(bolds[0].innerText),
          how: 'heading-ancestor',
          containerText: norm(txt).slice(0, 1500)
        };
      }
    }
  }

  // Fallback: locate the text node "AI Overview" anywhere in the body.
  if (document.body) {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      if (norm(node.nodeValue).toLowerCase() === 'ai overview') {
        let n = node.parentElement;
        for (let depth = 0; depth < 7 && n; depth++, n = n.parentElement) {
          const txt = n.innerText || '';
          if (txt.length > 5000) break;
          const bolds = contentBolds(n);
          if (bolds.length) {
            return {
              ok: true,
              word: norm(bolds[0].innerText),
              how: 'text-walker',
              containerText: norm(txt).slice(0, 1500)
            };
          }
        }
      }
    }
  }

  // Fallback 2: Google sometimes styles bold text with CSS font-weight
  // instead of <strong>/<b>. Collect visible leaf elements weighted >= 600
  // inside the AI Overview card.
  const weightedBolds = (container) => {
    if (!container) return [];
    return [...container.querySelectorAll('span, div, em, mark')].filter((e) => {
      if (e.children.length) return false;
      const t = norm(e.innerText);
      if (!t || bad.has(t.toLowerCase())) return false;
      if (!visible(e) || e.closest('button, [role="button"]')) return false;
      const fw = parseInt(getComputedStyle(e).fontWeight, 10) || 400;
      return fw >= 600;
    });
  };
  for (const h of headings) {
    let n = h.parentElement;
    for (let depth = 0; depth < 7 && n; depth++, n = n.parentElement) {
      const txt = n.innerText || '';
      if (txt.length > 5000) break;
      const ws = weightedBolds(n);
      if (ws.length) {
        return {
          ok: true,
          word: norm(ws[0].innerText),
          how: 'weighted-leaf',
          containerText: norm(txt).slice(0, 1500)
        };
      }
    }
  }

  const bodyText = document.body ? norm(document.body.innerText) : '';
  return {
    ok: false,
    word: '',
    aiOverviewSeen: bodyText.includes('AI Overview'),
    bodySample: bodyText.slice(0, 500)
  };
}
"""


def get_lens_page(browser: Browser) -> Page:
    """Return a usable Chrome/Helium page, creating/navigating one if needed."""
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    for pg in ctx.pages:
        try:
            if live_url(pg).startswith("http"):
                return pg
        except Exception:
            continue
    for pg in ctx.pages:
        try:
            return pg
        except Exception:
            continue
    return ctx.new_page()


_WRAP_PAIRS = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("<", ">"),
)


def clean_bold_word(raw: str) -> str:
    """Normalise the bold text: collapse spaces and strip wrapping punctuation.

    Only matched wrappers are removed, so "(BSSR)" becomes "BSSR" while
    "Byelorussian Soviet Socialist Republic (BSSR)" keeps its parentheses.
    """
    s = (
        (raw or "")
        .replace("\u00a0", " ")
        .replace("\u2060", "")
        .replace("\ufeff", "")
    )
    s = re.sub(r"\s+", " ", s).strip()
    changed = True
    while changed:
        changed = False
        s2 = s.strip(" \t\r\n.,;:!?")
        # Balance an opening bracket whose closing half was not part of the
        # bold run (e.g. "(BSSR" or "Name (BSSR").
        for left, right in (("(", ")"), ("[", "]"), ("{", "}")):
            missing = s2.count(left) - s2.count(right)
            if missing > 0:
                s2 = s2 + right * missing
        for left, right in _WRAP_PAIRS:
            if len(s2) >= 2 and s2.startswith(left) and s2.endswith(right):
                s2 = s2[len(left) : -len(right)].strip()
        s2 = s2.lstrip(")]}»”’").rstrip("([{«“‘").strip()
        if s2 != s:
            s = s2
            changed = True
    return s


# --------------------------------------------------------------------------
# BallsDex countryball name list matching
# --------------------------------------------------------------------------
CountryballIndex = tuple[re.Pattern[str], dict[str, str]]


def _normalize_names_text(text: str) -> str:
    """Normalise text before countryball-name matching.

    Folds curly quotes/dashes and accents so e.g. "Côte d'Ivoire" still
    matches the wiki's "Cote d'Ivoire".
    """
    s = text or ""
    s = (
        s.replace("\u00a0", " ")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2212", "-")
    )
    s = re.sub(r"[\u200b-\u200d\u2060\ufeff]", "", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s


def load_countryball_names(path: Path = NAMES_PATH) -> list[str]:
    if not path.exists():
        raise RuntimeError(
            f"Countryball name list not found: {path}. Run: python update_countryballs.py"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Could not read {path}: {exc}") from exc
    raw = data.get("names", []) if isinstance(data, dict) else data
    names: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        name = re.sub(r"\s+", " ", html.unescape(str(item))).strip()
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    if not names:
        raise RuntimeError(
            f"No countryball names in {path}. Run: python update_countryballs.py"
        )
    return names


def build_countryball_index(names: list[str]) -> CountryballIndex:
    """Compile one regex matching any known countryball name (longest first)."""
    canonical: dict[str, str] = {}
    for name in names:
        clean = re.sub(r"\s+", " ", name).strip()
        key = re.sub(r"\s+", " ", _normalize_names_text(clean)).strip().casefold()
        if key and key not in canonical:
            canonical[key] = clean
    ordered = sorted(canonical.values(), key=lambda s: (-len(s), s.casefold()))
    parts = [r"\s+".join(re.escape(tok) for tok in name.split()) for name in ordered]
    if not parts:
        raise RuntimeError("Countryball name list is empty.")
    # Whole-word matching, case-insensitive, so e.g. "Chad" does not match
    # "Chadian" and "Niger" does not match "Nigeria". Because alternatives are
    # sorted longest-first, "South Sudan" beats "Sudan" at the same position.
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(" + "|".join(parts) + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern, canonical


def find_countryball_matches(
    text: str, index: CountryballIndex
) -> list[dict[str, Any]]:
    """Return every countryball-name hit in text order (first hit = answer)."""
    pattern, canonical = index
    normalized = _normalize_names_text(text)
    matches: list[dict[str, Any]] = []
    for m in pattern.finditer(normalized):
        key = re.sub(r"\s+", " ", m.group(1)).strip().casefold()
        name = canonical.get(key)
        if name:
            matches.append({"name": name, "start": m.start(), "end": m.end()})
    return matches


def _lens_debug_dump(page: Page, message_id: str) -> None:
    try:
        (LOG_DIR / f"lens_{message_id}.txt").write_text(
            page.evaluate("() => document.body ? document.body.innerText : ''"),
            encoding="utf-8",
        )
    except Exception:
        pass
    try:
        page.screenshot(path=str(LOG_DIR / f"lens_{message_id}_viewport.png"))
    except Exception:
        pass


def solve_with_lens(
    lens_page: Page,
    image_path: Path,
    countryball_index: CountryballIndex,
    tag: str = "test",
) -> str:
    """Open google.com in the Chrome/Helium Lens browser, run the Lens flow, and return the BallsDex
    countryball name found in the full AI Overview (or first 100 words of the
    search results). Falls back to the first bolded word only if no known
    countryball name shows up at all."""
    log.info("[Lens] opening google.com ...")
    try:
        lens_page.bring_to_front()
    except Exception:
        pass

    lens_page.goto(GOOGLE_URL, wait_until="domcontentloaded", timeout=30000)

    # Consent screens (rare on this profile, but cheap to handle).
    for label in ("Accept all", "I agree", "Accept"):
        try:
            btn = lens_page.get_by_role("button", name=label, exact=True)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                time.sleep(0.6)
                break
        except Exception:
            pass

    # Wait for the search bar's Lens button ("Search by image").
    try:
        lens_page.wait_for_selector(
            '[aria-label="Search by image"]', state="visible", timeout=15000
        )
    except PlaywrightTimeoutError:
        _lens_debug_dump(lens_page, tag)
        raise RuntimeError(
            f"Google home page did not show the Lens button (url={lens_page.url})"
        )

    log.info("[Lens] clicking 'Search by image' on the search bar ...")
    lens_page.locator('[aria-label="Search by image"]').first.click(timeout=5000)

    # The Lens dialog exposes a file input (upload) and listens for paste.
    try:
        lens_page.wait_for_selector("input[type=file]", state="attached", timeout=12000)
    except PlaywrightTimeoutError:
        _lens_debug_dump(lens_page, tag)
        raise RuntimeError("Google Lens upload dialog did not open.")

    log.info("[Lens] giving image %s to Lens ...", image_path.name)
    lens_page.locator("input[type=file]").first.set_input_files(str(image_path))

    # Wait for the results URL. Use evaluate() (a real protocol round-trip)
    # so Playwright keeps pumping page events while we wait.
    deadline = time.time() + LENS_LOAD_TIMEOUT
    next_note = 0.0
    while time.time() < deadline:
        try:
            url = lens_page.evaluate("() => location.href") or ""
        except Exception:
            url = ""
        if "google.com/sorry" in url:
            _lens_debug_dump(lens_page, tag)
            raise RuntimeError("Google is showing a CAPTCHA / 'unusual traffic' page.")
        if "vsrid=" in url or "udm=26" in url or "lens.google" in url:
            break
        if time.time() >= next_note:
            log.info("[Lens] waiting for results page... current url=%s", url[:100])
            next_note = time.time() + 5
        lens_page.wait_for_timeout(500)
    else:
        _lens_debug_dump(lens_page, tag)
        raise RuntimeError(f"Lens results page did not load (url={lens_page.url})")

    log.info(
        "[Lens] results page loaded; matching BallsDex names against AI Overview / first %d words ...",
        SEARCH_WORDS,
    )
    deadline = time.time() + LENS_RESULT_TIMEOUT
    last_info: dict[str, Any] = {}
    overview_text = ""
    first_words = ""
    chosen = ""
    source = ""
    matches: list[dict[str, Any]] = []
    clicked_more = False
    give_overview_until: Optional[float] = None

    while time.time() < deadline:
        try:
            info = (
                lens_page.evaluate(
                    LENS_PAGE_JS,
                    {"words": SEARCH_WORDS, "clickMore": not clicked_more},
                )
                or {}
            )
        except Exception as exc:
            log.debug("Lens evaluate error: %s", exc)
            info = {}

        if info.get("showMoreClicked"):
            clicked_more = True
            log.info("[Lens] expanded the AI Overview via its 'Show more' button ...")
            time.sleep(1.0)
            continue

        last_info = info
        overview_text = info.get("overviewText") or ""
        first_words = info.get("firstWords") or ""

        # 1) Preferred: scan the complete AI Overview answer for a known name.
        overview_matches = (
            find_countryball_matches(overview_text, countryball_index)
            if overview_text
            else []
        )
        if overview_matches:
            chosen = overview_matches[0]["name"]
            source = "ai_overview"
            matches = overview_matches
            break

        # 2) Otherwise: scan the first SEARCH_WORDS words of the results page.
        # If the AI Overview has not rendered yet, give it a few seconds to
        # appear first, since the full AI Overview is the preferred source.
        word_matches = (
            find_countryball_matches(first_words, countryball_index)
            if first_words
            else []
        )
        if word_matches:
            overview_ready = bool(info.get("overviewFound"))
            if not overview_ready:
                if give_overview_until is None:
                    give_overview_until = time.time() + OVERVIEW_GRACE
                overview_ready = time.time() >= give_overview_until
            if overview_ready:
                chosen = word_matches[0]["name"]
                source = "search_first_words"
                matches = word_matches
                break

        time.sleep(1.0)

    if chosen:
        where = (
            "the full AI Overview"
            if source == "ai_overview"
            else f"the first {SEARCH_WORDS} words of the search results"
        )
        others = [m["name"] for m in matches[1:]]
        log.info(
            "[Lens] AI Overview text (%d chars): %s",
            len(overview_text),
            overview_text[:700],
        )
        log.info(
            "[Lens] first %d words of results: %s", SEARCH_WORDS, first_words[:350]
        )
        log.info(
            "[Lens] matched countryball name %r from %s (%d name hit(s) in that text%s)",
            chosen,
            where,
            len(matches),
            f"; ignored later hits: {', '.join(others[:5])}" if others else "",
        )
    else:
        # 3) Last resort: the old first-bolded-text method.
        try:
            bold_info = lens_page.evaluate(LENS_EXTRACT_JS) or {}
        except Exception:
            bold_info = {}
        bold_word = (
            clean_bold_word(bold_info.get("word", "")) if bold_info.get("ok") else ""
        )
        if bold_word:
            chosen = bold_word
            source = "bold_fallback"
            log.warning(
                "[Lens] no known BallsDex name in the AI Overview or first %d words; "
                "falling back to the first bolded text %r",
                SEARCH_WORDS,
                chosen,
            )

    if not chosen:
        _lens_debug_dump(lens_page, tag)
        log.warning(
            "[Lens] could not identify a countryball. overviewFound=%s overview=%r first_words=%r",
            last_info.get("overviewFound"),
            overview_text[:200],
            first_words[:200],
        )
        raise RuntimeError(
            "Could not match a BallsDex countryball name in Google's AI Overview or results."
        )

    # Scroll the answer into view and save evidence.
    try:
        lens_page.evaluate(
            """() => {
                const h = [...document.querySelectorAll('strong, b, div, span')]
                    .find(e => (e.innerText || '').trim().toLowerCase() === 'ai overview');
                if (h) h.scrollIntoView({block: 'center'});
            }"""
        )
        time.sleep(0.8)
    except Exception:
        pass
    try:
        lens_page.screenshot(path=str(LOG_DIR / f"lens_{tag}_result.png"))
        evidence = [
            f"source: {source}",
            f"answer: {chosen}",
            "",
            f"=== AI Overview ({len(overview_text)} chars) ===",
            overview_text,
            "",
            f"=== first {SEARCH_WORDS} words of search results ===",
            first_words,
        ]
        (LOG_DIR / f"lens_{tag}_overview.txt").write_text(
            "\n".join(evidence) + "\n", encoding="utf-8"
        )
    except Exception:
        pass

    log.info("[Lens] resolved countryball name: %r (source=%s)", chosen, source)
    return chosen


# --------------------------------------------------------------------------
# Discord interaction steps
# --------------------------------------------------------------------------
def click_catch_me(page: Page, message_id: str) -> None:
    msg_li = page.locator(
        f'li[id="chat-messages-{CHANNEL_ID}-{message_id}"]'
    ).first
    btn = msg_li.get_by_role("button", name="Catch me", exact=True).first
    btn.scroll_into_view_if_needed(timeout=5000)
    time.sleep(0.2)
    try:
        if btn.is_disabled():
            raise RuntimeError("'Catch me' button is disabled (already caught/expired).")
    except PlaywrightError:
        pass
    log.info("[Discord] clicking 'Catch me' on message %s ...", message_id)
    btn.click(timeout=5000)


def _catch_dialog_field(dialog):
    """Find the answer text field inside BallsDex's Catch dialog."""
    selectors = (
        'input[placeholder="Your guess"]',
        'textarea[placeholder="Your guess"]',
        'input[aria-label*="Name of this"]',
        'textarea[aria-label*="Name of this"]',
        'input[type="text"]',
        'textarea',
        'input:not([type])',
        '[role="textbox"]',
    )
    for sel in selectors:
        loc = dialog.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc
        except PlaywrightError:
            continue
    return None


def _read_field_text(field) -> str:
    try:
        return field.input_value()
    except Exception:
        try:
            return field.inner_text()
        except Exception:
            return ""


def submit_catch_dialog(page: Page, answer: str) -> None:
    """Fill BallsDex's 'Catch this countryball!' modal and submit it.

    Clicking 'Catch me' opens a Discord modal with a text input. The normal
    message composer sits behind that modal's scrim, so the old approach of
    clicking the composer timed out. This waits for the modal, pastes the
    answer into its field and clicks Submit.
    """
    copy_text_to_clipboard(answer)
    dialog = page.locator('[role="dialog"]:visible').last
    try:
        dialog.wait_for(
            state="visible", timeout=int(CATCH_MODAL_TIMEOUT * 1000)
        )
    except PlaywrightError as exc:
        raise RuntimeError(
            "The Catch dialog did not open after clicking 'Catch me'."
        ) from exc

    field = _catch_dialog_field(dialog)
    if field is None:
        raise RuntimeError("The Catch dialog did not contain a text field.")

    field.click(timeout=3000)
    time.sleep(0.15)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.press("Control+V")
    time.sleep(0.25)

    typed = _read_field_text(field)
    if answer.lower() not in typed.lower():
        log.warning(
            "[Discord] clipboard paste into Catch dialog did not land (field=%r); filling directly.",
            typed[:80],
        )
        try:
            field.fill(answer)
        except Exception:
            page.keyboard.insert_text(answer)
        time.sleep(0.2)
        typed = _read_field_text(field)
    if answer.lower() not in typed.lower():
        raise RuntimeError(
            "Could not enter the answer into the Catch dialog "
            f"(field={typed[:80]!r})."
        )

    log.info(
        "[Discord] pasted %r into the Catch dialog; submitting ...", typed[:120]
    )
    submit = dialog.get_by_role("button", name="Submit", exact=True)
    clicked = False
    try:
        if (
            submit.count() > 0
            and submit.first.is_visible()
            and submit.first.is_enabled()
        ):
            submit.first.click(timeout=3000)
            clicked = True
    except PlaywrightError:
        clicked = False
    if not clicked:
        field.press("Enter")

    try:
        dialog.wait_for(state="hidden", timeout=5000)
    except PlaywrightError:
        raise RuntimeError(
            "The Catch dialog did not close after submitting the answer."
        )


def latest_bot_plain_message(page: Page) -> tuple[str, str]:
    """Return (message_id, text) of the newest bot message without an image."""
    try:
        snap = page.evaluate(DISCORD_SNAPSHOT_JS) or []
    except Exception:
        return "", ""
    for msg in reversed(snap):
        if msg.get("authorId") == BOT_ID and not msg.get("imgs"):
            return str(msg.get("messageId", "")), str(msg.get("text", ""))
    return "", ""


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------
def process_spawn(
    dpage: Page,
    hpage: Optional[Page],
    msg: dict[str, Any],
    state: dict[str, Any],
    cb_index: CountryballIndex,
    args: argparse.Namespace,
    image_index: Optional[list[image_match.IndexEntry]] = None,
) -> Optional[str]:
    msg_id = msg["messageId"]
    img = msg["imgs"][0]
    log.info("=" * 72)
    log.info("New image message from bot %s: id=%s", BOT_ID, msg_id)
    log.info("Message text: %s", msg.get("text", "")[:180])

    processed = state["processed"]
    processed[msg_id] = {"time": time.time(), "status": "started"}
    save_state(state)

    answer: Optional[str] = None
    try:
        # 1) Download the spawn artwork.
        raw = fetch_image_from_discord(dpage, img["src"])
        ext = image_extension_from_bytes(raw, img["src"])
        image_path = RECEIVED_DIR / f"{msg_id}{ext}"
        image_path.write_bytes(raw)
        _image_retry_counts.pop(msg_id, None)
        log.info("Image saved to %s (%d bytes).", image_path, len(raw))

        # 2) Identify locally first; Lens is only a fallback for new/unknown art.
        source = ""
        answer = solve_with_local_image(image_path, image_index or [], tag=msg_id)
        if answer:
            source = "local_image"
        else:
            if hpage is None:
                raise RuntimeError(
                    "Local artwork match was not confident and no Chrome/Helium "
                    "browser is configured for the Google Lens fallback. Run "
                    "'python ddx_lens_auto.py --setup' and paste in the Chrome or "
                    "Helium executable path."
                )
            answer = solve_with_lens(hpage, image_path, cb_index, tag=msg_id)
            source = "lens"
        processed[msg_id]["answer"] = answer
        processed[msg_id]["image"] = str(image_path)
        processed[msg_id]["source"] = source
        save_state(state)

        # 3) Go back to Discord, click Catch me, paste, Enter.
        if args.dry_run:
            copy_text_to_clipboard(answer)
            log.info("[dry-run] Would click 'Catch me', paste %r and press Enter.", answer)
            processed[msg_id]["status"] = "dry-run"
            save_state(state)
            return answer

        try:
            dpage.bring_to_front()
        except Exception:
            pass
        time.sleep(CATCH_DELAY)
        last_plain_id, _ = latest_bot_plain_message(dpage)
        click_catch_me(dpage, msg_id)
        submit_catch_dialog(dpage, answer)
        reply = ""
        reply_deadline = time.time() + 6
        while time.time() < reply_deadline:
            time.sleep(0.5)
            rid, rtext = latest_bot_plain_message(dpage)
            if rid and rid != last_plain_id:
                reply = rtext
                break
        if reply:
            log.info("[Discord] bot reply: %s", reply[:300])
        processed[msg_id]["status"] = "submitted"
        processed[msg_id]["reply"] = reply[:300]
        save_state(state)
        log.info("Submitted answer %r for message %s.", answer, msg_id)
        return answer

    except (InvalidImageError, requests.RequestException) as exc:
        # The attachment or CDN response was not a usable image (for example
        # the message was detected before its attachment finished loading, or
        # the CDN returned a transient error). Forget the message so the next
        # poll retries instead of losing the spawn.
        attempts = _image_retry_counts.get(msg_id, 0) + 1
        if attempts < IMAGE_RETRY_LIMIT:
            _image_retry_counts[msg_id] = attempts
            processed.pop(msg_id, None)
            save_state(state)
            log.warning(
                "Image for message %s was not usable yet (%s: %s); retrying next poll (%d/%d).",
                msg_id,
                type(exc).__name__,
                exc,
                attempts,
                IMAGE_RETRY_LIMIT,
            )
            return None
        _image_retry_counts.pop(msg_id, None)
        processed[msg_id]["status"] = "error"
        processed[msg_id]["error"] = f"{type(exc).__name__}: {exc}"
        save_state(state)
        log.exception(
            "Failed to get a valid image for message %s after %d attempts: %s",
            msg_id,
            attempts,
            exc,
        )
        return None

    except Exception as exc:
        processed[msg_id]["status"] = "error"
        processed[msg_id]["error"] = f"{type(exc).__name__}: {exc}"
        save_state(state)
        log.exception("Failed to process message %s: %s", msg_id, exc)
        if answer is None and hpage is not None:
            try:
                _lens_debug_dump(hpage, f"{msg_id}_error")
            except Exception:
                pass
        return answer


def run(args: argparse.Namespace) -> int:
    setup_logging()
    if not args.test_image:
        configure_from_user(args, require_channel=not bool(args.test_lens))

    state = load_state()
    if args.reset_state:
        state = {"processed": {}}
        save_state(state)
        log.info("Cleared processed-message state.")

    pruned = prune_received_images(RECEIVED_KEEP_LIMIT, state)
    if pruned:
        log.info(
            "Pruned %d old downloaded image(s) from received/; keeping newest %d.",
            len(pruned),
            RECEIVED_KEEP_LIMIT,
        )

    names = load_countryball_names()
    cb_index = build_countryball_index(names)
    log.info(
        "Loaded %d BallsDex countryball names from %s.", len(names), NAMES_PATH.name
    )
    image_index = image_match.load_index(HASHES_PATH)
    if image_index:
        log.info(
            "Loaded %d artwork fingerprints from %s (local matching enabled).",
            len(image_index),
            HASHES_PATH.name,
        )
    else:
        log.warning(
            "No artwork fingerprints found at %s; every spawn will use Google Lens. "
            "Run: python update_countryballs.py",
            HASHES_PATH,
        )

    if args.test_image:
        image_path = Path(args.test_image).resolve()
        if not image_index:
            raise RuntimeError(
                f"No artwork fingerprints at {HASHES_PATH}; run: python update_countryballs.py"
            )
        try:
            fp = image_match.fingerprint(image_path)
            result = image_match.match_fingerprint(fp, image_index)
        except Exception as exc:
            log.error("Could not fingerprint %s: %s", image_path, exc)
            return 1
        print(f"Image: {image_path}")
        print(f"pHash: {fp['phash']}  dHash: {fp['dhash']}")
        print(
            "Best: "
            f"{result.name or (result.candidates[0].name if result.candidates else None)!r} "
            f"confident={result.confident} reason={result.reason}"
        )
        print(
            f"pHash distance={result.phash_distance} margin={result.phash_margin}; "
            f"dHash distance={result.dhash_distance} margin={result.dhash_margin}"
        )
        for candidate in result.candidates[:5]:
            print(
                f"  {candidate.name}: pHash={candidate.phash_distance} "
                f"dHash={candidate.dhash_distance} colour={candidate.color_distance:.1f}"
            )
        return 0 if result.confident else 1

    tag = args.test_lens
    if tag:
        ensure_lens_browser_debugging()
        with sync_playwright() as pw:
            hb = connect_browser(pw, LENS_DEBUG_PORT)
            hpage = get_lens_page(hb)
            try:
                word = solve_with_lens(
                    hpage, Path(tag).resolve(), cb_index, tag="local_test"
                )
                copy_text_to_clipboard(word)
                log.info(
                    "TEST RESULT: countryball name = %r (also copied to clipboard)", word
                )
                return 0
            finally:
                hb.close()

    log.info(
        "Starting BallsDex auto-catcher. Channel=%s Guild=%s Bot=%s",
        CHANNEL_ID,
        GUILD_ID,
        BOT_ID,
    )
    log.info("Mode: %s", "DRY RUN" if args.dry_run else "LIVE")

    ensure_discord_debugging()
    lens_browser_available = LENS_BROWSER_EXE.is_file()
    if lens_browser_available:
        ensure_lens_browser_debugging()
    else:
        log.warning(
            "Chrome/Helium is not configured; local matching will still work, but the "
            "Google Lens fallback will be unavailable. Run --setup to add it."
        )

    with sync_playwright() as pw:
        db = connect_browser(pw, DISCORD_DEBUG_PORT)
        hb: Optional[Browser] = None
        hpage: Optional[Page] = None
        try:
            dpage = get_discord_page(db)
            if dpage is None:
                raise RuntimeError("No Discord page found via CDP.")
            if lens_browser_available:
                hb = connect_browser(pw, LENS_DEBUG_PORT)
                hpage = get_lens_page(hb)
            open_discord_channel(dpage)

            if args.once:
                deadline = time.time() + args.timeout
            else:
                deadline = float("inf")

            processed_count = 0
            next_announce = time.time() + 30
            log.info("Watching for spawns... (Ctrl+C to stop)")

            while time.time() < deadline:
                try:
                    snapshot = dpage.evaluate(DISCORD_SNAPSHOT_JS) or []
                except Exception as exc:
                    log.warning("Discord snapshot failed (%s); reconnecting...", exc)
                    try:
                        db.close()
                    except Exception:
                        pass
                    time.sleep(2)
                    db = connect_browser(pw, DISCORD_DEBUG_PORT)
                    dpage = get_discord_page(db)
                    if dpage is None:
                        raise RuntimeError("Discord page disappeared.")
                    open_discord_channel(dpage)
                    continue

                pending = eligible_spawns(snapshot, state["processed"])
                if pending:
                    # Oldest eligible spawn first.
                    msg = pending[0]
                    result = process_spawn(
                        dpage, hpage, msg, state, cb_index, args, image_index
                    )
                    pruned = prune_received_images(RECEIVED_KEEP_LIMIT, state)
                    if pruned:
                        log.info(
                            "Pruned %d old downloaded image(s) from received/; keeping newest %d.",
                            len(pruned),
                            RECEIVED_KEEP_LIMIT,
                        )
                    if result is None and msg["messageId"] not in state["processed"]:
                        # Image was not usable yet; retry on the next poll
                        # without counting this as a processed spawn.
                        time.sleep(POLL_INTERVAL)
                        continue
                    processed_count += 1
                    if args.once and processed_count >= 1:
                        return 0
                else:
                    if time.time() >= next_announce:
                        log.info(
                            "Still watching... (%d bot messages on screen, %d processed so far)",
                            sum(1 for m in snapshot if m.get("authorId") == BOT_ID),
                            len(state["processed"]),
                        )
                        next_announce = time.time() + 60
                    time.sleep(POLL_INTERVAL)

            if args.once and processed_count == 0:
                log.info("No pending spawn appeared within %s seconds.", args.timeout)
                return 2
            return 0
        finally:
            try:
                db.close()
            except Exception:
                pass
            try:
                if hb is not None:
                    hb.close()
            except Exception:
                pass


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Auto-catch BallsDex spawns using local artwork hashes (Lens fallback)."
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="process at most one pending spawn, then exit",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="seconds to wait for a spawn in --once mode (default 30)",
    )
    p.add_argument(
        "--test-image",
        metavar="IMAGE",
        help="only run the local pHash/dHash matcher on an image and print candidates",
    )
    p.add_argument(
        "--test-lens",
        metavar="IMAGE",
        help="only run the Chrome/Helium + Google Lens step on a local image and print the word",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="run detection and Lens but do not click/paste in Discord",
    )
    p.add_argument(
        "--reset-state",
        action="store_true",
        help="clear the processed-message list stored in state.json",
    )
    p.add_argument(
        "--setup",
        action="store_true",
        help="prompt for channel/guild/bot/browser settings and save them to config.json",
    )
    p.add_argument(
        "--channel-id",
        metavar="ID_OR_URL",
        help="Discord channel ID or full channel URL (saved to config.json)",
    )
    p.add_argument(
        "--guild-id",
        metavar="ID",
        help="Discord server/guild ID (saved to config.json)",
    )
    p.add_argument(
        "--bot-id",
        metavar="ID",
        help=f"BallsDex bot ID (default {DEFAULT_BOT_ID})",
    )
    p.add_argument(
        "--browser-exe",
        "--helium-exe",
        dest="browser_exe",
        metavar="PATH",
        help="path to Chrome or Helium chrome.exe (saved to config.json)",
    )
    return p.parse_args(argv)


if __name__ == "__main__":
    try:
        raise SystemExit(run(parse_args()))
    except KeyboardInterrupt:
        log.info("Stopped by user.")
        raise SystemExit(130)
