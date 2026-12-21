#!/usr/bin/env python3
"""
update_countryballs.py
----------------------
Scrapes the BallsDex wiki and refreshes the local data used by
ddx_lens_auto.py:

  * countryball_names.json  - all countryball names
  * wiki_images/            - the spawn artwork for each countryball
  * countryball_hashes.json - pHash/dHash/colour fingerprints of that artwork

Usage:
  python update_countryballs.py              # names + artwork + fingerprints
  python update_countryballs.py --names-only # only refresh the name list

Re-run this whenever BallsDex adds new countryballs or changes artwork.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image

import image_match

ROOT = Path(__file__).resolve().parent
NAMES_PATH = ROOT / "countryball_names.json"
HASHES_PATH = ROOT / "countryball_hashes.json"
WIKI_IMAGES_DIR = ROOT / "wiki_images"
WIKI_URL = "https://ballsdex.com/wiki/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

PLATE_RE = re.compile(
    r'<a\s+class="plate-btn"\s+href="([^"]+)"\s+data-ball="(\d+)"[^>]*>(.*?)</a>',
    re.S,
)
TITLE_RE = re.compile(r'<p class="title">(.*?)</p>', re.S)
IMG_RE = re.compile(r'<img\s+src="([^"]+)"', re.S)


def slugify(name: str) -> str:
    """Stable, filesystem-safe slug for a countryball name."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "countryball"


def scrape_countryball_plates(url: str = WIKI_URL) -> list[dict[str, str]]:
    """Return name, href, ball id and artwork URL for every wiki plate."""
    resp = requests.get(url, timeout=30, headers=HEADERS)
    resp.raise_for_status()
    plates: list[dict[str, str]] = []
    seen: set[str] = set()
    for href, ball_id, body in PLATE_RE.findall(resp.text):
        title = TITLE_RE.search(body)
        if not title:
            continue
        name = re.sub(r"<[^>]+>", "", title.group(1))
        name = re.sub(r"\s+", " ", html.unescape(name)).strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        img = IMG_RE.search(body)
        if not img:
            continue
        plates.append(
            {
                "name": name,
                "href": href,
                "ball_id": ball_id,
                "image_url": urljoin(url, html.unescape(img.group(1))),
            }
        )
    if not plates:
        raise RuntimeError(
            f"No countryball plates found at {url} (did the page layout change?)"
        )
    return plates


def _download_bytes(url: str, attempts: int = 3) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(
                url,
                timeout=45,
                headers={**HEADERS, "Referer": WIKI_URL},
            )
            resp.raise_for_status()
            data = resp.content
            with Image.open(io.BytesIO(data)) as probe:
                probe.verify()
            return data
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                import time

                time.sleep(0.4 * attempt)
    raise RuntimeError(f"could not download {url}: {last_exc}")


def _image_suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in (".webp", ".png", ".jpg", ".jpeg", ".gif"):
        return suffix
    return ".webp"


def build_hashes(
    plates: list[dict[str, str]],
    *,
    workers: int = 8,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Download artwork and compute fingerprints.

    Returns (items, errors).  Existing valid files are reused, so rerunning
    this script only downloads missing/new artwork.
    """
    WIKI_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    # Remember which source URL produced each cached image.  The wiki uses
    # content-addressed image URLs, so a changed URL means the artwork changed
    # and the local file must be replaced even though the slug is the same.
    old_urls: dict[str, str] = {}
    if HASHES_PATH.exists():
        try:
            old_payload = json.loads(HASHES_PATH.read_text(encoding="utf-8"))
            for old in old_payload.get("items", []):
                if old.get("name") and old.get("source_url"):
                    old_urls[str(old["name"])] = str(old["source_url"])
        except Exception:
            old_urls = {}

    slug_counts: dict[str, int] = {}
    prepared: list[dict[str, Any]] = []
    for plate in plates:
        base = slugify(plate["name"])
        slug_counts[base] = slug_counts.get(base, 0) + 1
        slug = base
        if slug_counts[base] > 1:
            slug = f"{base}-{plate['ball_id']}"
        suffix = _image_suffix(plate["image_url"])
        path = WIKI_IMAGES_DIR / f"{slug}{suffix}"
        prepared.append({**plate, "slug": slug, "path": path})

    def valid_image(path: Path) -> bool:
        try:
            with Image.open(path) as probe:
                probe.verify()
            return True
        except Exception:
            return False

    def work(item: dict[str, Any]) -> dict[str, Any]:
        path: Path = item["path"]
        stale_url = old_urls.get(item["name"]) != item["image_url"]
        if not path.exists() or path.stat().st_size == 0 or stale_url or not valid_image(path):
            data = _download_bytes(item["image_url"])
            path.write_bytes(data)
        # Re-validate cached files too; a previous interrupted download may
        # have left an empty/truncated file.
        with Image.open(path) as probe:
            probe.verify()
        fp = image_match.fingerprint(path)
        return {
            "name": item["name"],
            "slug": item["slug"],
            "image": str(path.relative_to(ROOT)).replace("\\", "/"),
            "source_url": item["image_url"],
            **fp,
        }

    items: list[dict[str, Any]] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(work, item): item for item in prepared}
        done = 0
        for future in as_completed(futures):
            item = futures[future]
            done += 1
            try:
                items.append(future.result())
            except Exception as exc:
                errors.append(f"{item['name']}: {exc}")
                print(f"  [{done}/{len(prepared)}] FAILED {item['name']}: {exc}")
            else:
                if done % 25 == 0 or done == len(prepared):
                    print(f"  [{done}/{len(prepared)}] fingerprinted")
    items.sort(key=lambda item: item["name"].casefold())
    return items, errors


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        description="Refresh BallsDex countryball names and artwork fingerprints."
    )
    parser.add_argument(
        "--names-only",
        action="store_true",
        help="only scrape names; do not download artwork or rebuild hashes",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="parallel artwork downloads (default 8)",
    )
    args = parser.parse_args(argv)

    plates = scrape_countryball_plates()
    names = [plate["name"] for plate in plates]
    payload = {
        "source": WIKI_URL,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(names),
        "names": names,
    }
    NAMES_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Saved {len(names)} countryball names to {NAMES_PATH}")
    print("First 5:", ", ".join(names[:5]))
    print("Last 5:", ", ".join(names[-5:]))

    if args.names_only:
        return 0

    print(f"Refreshing artwork in {WIKI_IMAGES_DIR} ...")
    items, errors = build_hashes(plates, workers=args.workers)
    if errors:
        print(f"WARNING: {len(errors)} artwork download(s) failed:", file=sys.stderr)
        for err in errors[:10]:
            print(f"  - {err}", file=sys.stderr)
        if len(items) < max(1, int(len(plates) * 0.9)):
            raise RuntimeError(
                f"Only {len(items)}/{len(plates)} artwork images were available; "
                "refusing to write an incomplete hash index."
            )

    hash_payload = {
        "source": WIKI_URL,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "version": image_match.INDEX_VERSION,
        "algorithm": image_match.INDEX_ALGORITHM,
        "count": len(items),
        "items": items,
    }
    HASHES_PATH.write_text(
        json.dumps(hash_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(
        f"Saved {len(items)} artwork fingerprints to {HASHES_PATH} "
        f"({HASHES_PATH.stat().st_size / 1024:.0f} KB)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
