#!/usr/bin/env python3
"""
image_match.py
--------------
Local BallsDex artwork matching.

The wiki spawn artwork is fingerprinted once (see update_countryballs.py), then
each new spawn is compared against that index before falling back to Google
Lens.  The primary descriptors are 64-bit perceptual hashes:

  * pHash - DCT-based, robust to scaling and compression
  * dHash - gradient-based, cheap and very accurate on this artwork

A small average-colour grid is stored as well for diagnostics/ties, but the
hashes are what decide the match.  The design intentionally requires the two
hashes to agree on the same top candidate, with a safe distance and a margin
over the runner-up; otherwise the caller should use Lens.
"""

from __future__ import annotations

import io
import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

import numpy as np
from PIL import Image, ImageOps

ImageSource = Union[str, Path, bytes]

PHASH_SIZE = 8
PHASH_INPUT_SIZE = 32
DHASH_SIZE = 8
GRID_SIZE = 4
INDEX_VERSION = 1
INDEX_ALGORITHM = "phash64+dhash64+grid4"

# Conservative acceptance thresholds.  The real spawn samples used to tune
# these had pHash distances of 0-11 (margins 7-19) and dHash distances of
# 0-3 (margins 6-19).  If a new/compressed image falls outside these bounds,
# Lens is the safer fallback.
DEFAULT_PHASH_MAX_DISTANCE = 14
DEFAULT_PHASH_MIN_MARGIN = 4
DEFAULT_DHASH_MAX_DISTANCE = 8
DEFAULT_DHASH_MIN_MARGIN = 4


def _open_rgb(source: ImageSource) -> Image.Image:
    """Open an image, honour EXIF orientation, and composite transparency on white."""
    if isinstance(source, (bytes, bytearray)):
        raw = io.BytesIO(bytes(source))
        im = Image.open(raw)
    else:
        im = Image.open(source)
    try:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGBA")
        background = Image.new("RGBA", im.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, im).convert("RGB")
    finally:
        try:
            im.close()
        except Exception:
            pass


@lru_cache(maxsize=4)
def _dct_matrix(size: int) -> np.ndarray:
    """Orthonormal DCT-II matrix used by the pHash implementation."""
    rows = []
    for k in range(size):
        scale = math.sqrt(1.0 / size) if k == 0 else math.sqrt(2.0 / size)
        rows.append(
            [
                scale * math.cos(math.pi * (2 * x + 1) * k / (2 * size))
                for x in range(size)
            ]
        )
    return np.asarray(rows, dtype=np.float64)


def phash64(source: ImageSource) -> int:
    """Return a 64-bit DCT perceptual hash (hex-friendly integer)."""
    im = _open_rgb(source).convert("L").resize(
        (PHASH_INPUT_SIZE, PHASH_INPUT_SIZE), Image.Resampling.LANCZOS
    )
    pixels = np.asarray(im, dtype=np.float64)
    matrix = _dct_matrix(PHASH_INPUT_SIZE)
    coefficients = matrix @ pixels @ matrix.T
    low = coefficients[:PHASH_SIZE, :PHASH_SIZE]
    median = float(np.median(low))
    bits = (low > median).reshape(-1)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return value


def dhash64(source: ImageSource) -> int:
    """Return a 64-bit difference hash."""
    im = _open_rgb(source).convert("L").resize(
        (DHASH_SIZE + 1, DHASH_SIZE), Image.Resampling.LANCZOS
    )
    pixels = np.asarray(im, dtype=np.int16)
    bits = (pixels[:, 1:] > pixels[:, :-1]).reshape(-1)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return value


def color_grid(source: ImageSource, grid: int = GRID_SIZE) -> tuple[float, ...]:
    """Average RGB of each cell in a square grid, after compositing on white."""
    im = _open_rgb(source).resize((64, 64), Image.Resampling.LANCZOS)
    pixels = np.asarray(im, dtype=np.float64)
    values: list[float] = []
    for row in range(grid):
        y0 = int(row * pixels.shape[0] / grid)
        y1 = int((row + 1) * pixels.shape[0] / grid)
        for col in range(grid):
            x0 = int(col * pixels.shape[1] / grid)
            x1 = int((col + 1) * pixels.shape[1] / grid)
            cell = pixels[y0:y1, x0:x1].reshape(-1, 3).mean(axis=0)
            values.extend(round(float(v), 2) for v in cell)
    return tuple(values)


def average_rgb(source: ImageSource) -> tuple[float, float, float]:
    """Global average colour after compositing on white (diagnostic only)."""
    im = _open_rgb(source).resize((64, 64), Image.Resampling.LANCZOS)
    pixels = np.asarray(im, dtype=np.float64).reshape(-1, 3).mean(axis=0)
    return tuple(round(float(v), 2) for v in pixels)


def fingerprint(source: ImageSource) -> dict[str, Any]:
    """Compute all descriptors for one image."""
    return {
        "phash": f"{phash64(source):016x}",
        "dhash": f"{dhash64(source):016x}",
        "avg": list(average_rgb(source)),
        "grid": list(color_grid(source)),
    }


def hamming64(a: int, b: int) -> int:
    return int((a ^ b).bit_count())


@dataclass(frozen=True)
class IndexEntry:
    name: str
    slug: str
    image: str
    phash: int
    dhash: int
    avg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    grid: tuple[float, ...] = ()


@dataclass
class Candidate:
    name: str
    phash_distance: int
    dhash_distance: int
    color_distance: float


@dataclass
class MatchResult:
    name: Optional[str]
    confident: bool
    reason: str
    phash_distance: Optional[int] = None
    dhash_distance: Optional[int] = None
    phash_margin: Optional[int] = None
    dhash_margin: Optional[int] = None
    runner_up: Optional[str] = None
    candidates: list[Candidate] = field(default_factory=list)


def load_index(path: Union[str, Path]) -> list[IndexEntry]:
    """Load countryball_hashes.json, returning an empty list if absent/invalid."""
    p = Path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = data.get("items", []) if isinstance(data, dict) else data
    entries: list[IndexEntry] = []
    for item in items or []:
        try:
            entries.append(
                IndexEntry(
                    name=str(item["name"]),
                    slug=str(item.get("slug", "")),
                    image=str(item.get("image", "")),
                    phash=int(str(item["phash"]), 16),
                    dhash=int(str(item["dhash"]), 16),
                    avg=tuple(float(v) for v in item.get("avg", [0, 0, 0])[:3]),
                    grid=tuple(float(v) for v in item.get("grid", [])),
                )
            )
        except Exception:
            continue
    return entries


def _color_distance(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    return math.sqrt(sum((float(a[i]) - float(b[i])) ** 2 for i in range(n)))


def match_fingerprint(
    fp: dict[str, Any],
    entries: Sequence[IndexEntry],
    *,
    phash_max_distance: int = DEFAULT_PHASH_MAX_DISTANCE,
    phash_min_margin: int = DEFAULT_PHASH_MIN_MARGIN,
    dhash_max_distance: int = DEFAULT_DHASH_MAX_DISTANCE,
    dhash_min_margin: int = DEFAULT_DHASH_MIN_MARGIN,
) -> MatchResult:
    """Find the best artwork match and decide whether it is safe to submit.

    Both hashes must agree on the same top name, each must be within its
    distance limit, and each must beat its runner-up by a margin.  Anything
    else returns ``confident=False`` so the caller can fall back to Lens.
    """
    if not entries:
        return MatchResult(None, False, "image index is empty")

    try:
        query_phash = int(str(fp["phash"]), 16)
        query_dhash = int(str(fp["dhash"]), 16)
    except Exception:
        return MatchResult(None, False, "query fingerprint is invalid")
    query_grid = [float(v) for v in fp.get("grid", [])]

    phash_rows = sorted(
        ((hamming64(query_phash, e.phash), e) for e in entries),
        key=lambda item: item[0],
    )
    dhash_rows = sorted(
        ((hamming64(query_dhash, e.dhash), e) for e in entries),
        key=lambda item: item[0],
    )

    phash_best_d, phash_best = phash_rows[0]
    dhash_best_d, dhash_best = dhash_rows[0]
    phash_second_d = next(
        (d for d, e in phash_rows if e.name != phash_best.name), phash_best_d
    )
    dhash_second_d = next(
        (d for d, e in dhash_rows if e.name != dhash_best.name), dhash_best_d
    )
    phash_margin = phash_second_d - phash_best_d
    dhash_margin = dhash_second_d - dhash_best_d

    # Build a small ranked list for logging.  Rank by the sum of the two
    # distances, then by pHash distance.
    by_name: dict[str, Candidate] = {}
    phash_by_name = {e.name: d for d, e in phash_rows}
    dhash_by_name = {e.name: d for d, e in dhash_rows}
    for e in entries:
        candidate = Candidate(
            name=e.name,
            phash_distance=phash_by_name.get(e.name, 999),
            dhash_distance=dhash_by_name.get(e.name, 999),
            color_distance=_color_distance(query_grid, e.grid),
        )
        by_name[e.name] = candidate
    ranked = sorted(
        by_name.values(),
        key=lambda c: (c.phash_distance + c.dhash_distance, c.phash_distance),
    )

    same_top = phash_best.name == dhash_best.name
    distance_ok = (
        phash_best_d <= phash_max_distance and dhash_best_d <= dhash_max_distance
    )
    margin_ok = (
        phash_margin >= phash_min_margin and dhash_margin >= dhash_min_margin
    )

    if same_top and distance_ok and margin_ok:
        return MatchResult(
            name=phash_best.name,
            confident=True,
            reason="pHash and dHash agree with a safe margin",
            phash_distance=phash_best_d,
            dhash_distance=dhash_best_d,
            phash_margin=phash_margin,
            dhash_margin=dhash_margin,
            runner_up=ranked[1].name if len(ranked) > 1 else None,
            candidates=ranked[:5],
        )

    if not same_top:
        reason = (
            f"hash disagreement: pHash says {phash_best.name!r}, "
            f"dHash says {dhash_best.name!r}"
        )
    elif not distance_ok:
        reason = (
            f"distance too large (pHash {phash_best_d} > {phash_max_distance} "
            f"or dHash {dhash_best_d} > {dhash_max_distance})"
        )
    else:
        reason = (
            f"margin too small (pHash {phash_margin} < {phash_min_margin} "
            f"or dHash {dhash_margin} < {dhash_min_margin})"
        )
    return MatchResult(
        name=phash_best.name if same_top else None,
        confident=False,
        reason=reason,
        phash_distance=phash_best_d,
        dhash_distance=dhash_best_d,
        phash_margin=phash_margin,
        dhash_margin=dhash_margin,
        runner_up=ranked[1].name if len(ranked) > 1 else None,
        candidates=ranked[:5],
    )


def match_image(
    source: ImageSource,
    entries: Sequence[IndexEntry],
    **kwargs: Any,
) -> MatchResult:
    return match_fingerprint(fingerprint(source), entries, **kwargs)
