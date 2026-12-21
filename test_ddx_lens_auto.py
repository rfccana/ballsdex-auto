#!/usr/bin/env python3
"""Offline checks for the countryball name matcher and helpers.

Run:  python -m unittest -v test_ddx_lens_auto
"""

from __future__ import annotations

import argparse
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

import ddx_lens_auto as m
import image_match

NAMES = m.load_countryball_names()
INDEX = m.build_countryball_index(NAMES)


def names_in(text: str) -> list[str]:
    return [hit["name"] for hit in m.find_countryball_matches(text, INDEX)]


class CountryballNameListTests(unittest.TestCase):
    def test_list_has_all_scraped_names(self) -> None:
        self.assertGreaterEqual(len(NAMES), 360)
        self.assertEqual(len(NAMES), len(set(n.casefold() for n in NAMES)))
        for expected in (
            "Byelorussian Soviet Socialist Republic",
            "Honduras",
            "Gabon",
            "Cote d'Ivoire",
            "Kievan Rus'",
        ):
            self.assertIn(expected, NAMES)
        self.assertFalse(any("&#" in n or "&amp;" in n for n in NAMES))

    def test_ai_overview_text_picks_first_name(self) -> None:
        text = (
            "AI Overview This countryball illustration appears to depict the "
            "Byelorussian Soviet Socialist Republic (BSSR)—specifically matching "
            "the spawn artwork used in BallsDex (drawn by fireforev). BallsDex Wiki "
            "- Miraheze Byelorussian Soviet Socialist Republic - BallsDex Wiki "
            "BallsDex Byelorussian Soviet Socialist Republic - BallsDex BallsDex "
            "Wiki - Miraheze Belarus - BallsDex Wiki DeviantArt Belarusball by "
            "alternative-energy on DeviantArt Key details visible in the artwork "
            "include: Flag & emblem: Red-and-green horizontal stripes. You can "
            "check out its stats, card art, and credits on the BallsDex "
            "Byelorussian SSR page. AI can make mistakes, so double-check responses"
        )
        hits = names_in(text)
        self.assertEqual(
            hits[0],
            "Byelorussian Soviet Socialist Republic",
            f"all hits: {hits}",
        )
        self.assertIn("Belarus", hits)

    def test_search_results_first_words_picks_first_name(self) -> None:
        text = (
            "Skip to main content Accessibility help Translate All Exact matches "
            "Visual matches Feedback Search Results AI Overview This countryball "
            "illustration appears to depict the Byelorussian Soviet Socialist "
            "Republic (BSSR)—specifically matching the spawn artwork used in "
            "BallsDex. BallsDex Wiki - Miraheze Byelorussian Soviet Socialist "
            "Republic - BallsDex Wiki"
        )
        self.assertEqual(names_in(text)[0], "Byelorussian Soviet Socialist Republic")

    def test_other_countryballs(self) -> None:
        self.assertEqual(
            names_in("AI Overview This is the Honduras countryball spawn art.")[0],
            "Honduras",
        )
        self.assertEqual(
            names_in("The image shows Gabon from the game BallsDex.")[0], "Gabon"
        )

    def test_longest_name_wins_at_same_position(self) -> None:
        cases = {
            "South Sudan and Sudan": ["South Sudan", "Sudan"],
            "Nigeria and Niger": ["Nigeria", "Niger"],
            "Papua New Guinea": ["Papua New Guinea"],
            "Guinea-Bissau": ["Guinea-Bissau"],
            "Mali Empire": ["Mali Empire"],
            "Mali": ["Mali"],
            "DR Congo": ["DR Congo"],
            "Northern Ireland": ["Northern Ireland"],
            "South Korea": ["South Korea"],
            "French Empire": ["French Empire"],
            "Kingdom of Two Sicilies": ["Kingdom of Two Sicilies"],
            "United Kingdoms of Sweden and Norway": [
                "United Kingdoms of Sweden and Norway"
            ],
            "Sao Tome and Principe": ["Sao Tome and Principe"],
            "St. Vincent and the Grenadines": ["St. Vincent and the Grenadines"],
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(names_in(text), expected)

    def test_accents_and_curly_quotes(self) -> None:
        self.assertEqual(names_in("Côte d’Ivoire"), ["Cote d'Ivoire"])
        self.assertEqual(names_in("cote d'ivoire"), ["Cote d'Ivoire"])
        self.assertEqual(names_in("Kievan Rus’"), ["Kievan Rus'"])
        self.assertEqual(names_in("Timor–Leste"), ["Timor-Leste"])

    def test_whole_word_boundaries(self) -> None:
        self.assertEqual(names_in("Chadian troops in Georgian territory"), [])
        self.assertEqual(names_in("Nigerian cuisine"), [])
        self.assertEqual(names_in("Chad"), ["Chad"])
        self.assertEqual(names_in("Georgia"), ["Georgia"])

    def test_empty_text(self) -> None:
        self.assertEqual(names_in(""), [])
        self.assertEqual(m.find_countryball_matches("", INDEX), [])


class ImageDownloadValidationTests(unittest.TestCase):
    def _make(self, fmt: str) -> bytes:
        buf = io.BytesIO()
        mode = "RGB" if fmt == "JPEG" else "RGBA"
        Image.new(mode, (120, 100), (200, 30, 40)).save(buf, fmt)
        return buf.getvalue()

    def test_valid_formats_return_extensions(self) -> None:
        cases = {
            "PNG": ".png",
            "JPEG": ".jpg",
            "WEBP": ".webp",
            "GIF": ".gif",
            "BMP": ".bmp",
        }
        for fmt, expected in cases.items():
            with self.subTest(fmt=fmt):
                data = self._make(fmt)
                self.assertEqual(
                    m.image_extension_from_bytes(
                        data, "https://media.discordapp.net/attachments/1/2/file.bin"
                    ),
                    expected,
                )

    def test_non_image_payloads_are_rejected(self) -> None:
        svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 36 36">'
            b'<path fill="#FFD983" d="M0 0h36v36H0z"/></svg>'
        )
        for bad in (svg, b"<html>error</html>", b"", b"\x89PNG\r\n\x1a\n"):
            with self.subTest(prefix=bad[:12]):
                with self.assertRaises(m.InvalidImageError):
                    m.image_extension_from_bytes(
                        bad, "https://cdn.discordapp.com/assets/emoji.svg"
                    )

    def test_invalid_image_download_is_retried_not_lost(self) -> None:
        state = {"processed": {}}
        msg = {
            "messageId": "111",
            "imgs": [{"src": "https://media.discordapp.net/attachments/1/2/x.png"}],
            "text": "",
        }
        args = argparse.Namespace(dry_run=True)
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 36 36"></svg>'
        m._image_retry_counts.clear()
        try:
            with mock.patch.object(
                m, "fetch_image_from_discord", return_value=svg
            ), mock.patch.object(m, "save_state"), self.assertLogs(
                m.log, level="WARNING"
            ):
                result = m.process_spawn(None, None, msg, state, ({}, {}), args)
            self.assertIsNone(result)
            self.assertNotIn("111", state["processed"])
            self.assertEqual(m._image_retry_counts.get("111"), 1)
        finally:
            m._image_retry_counts.clear()


class SetupConfigTests(unittest.TestCase):
    def test_parse_channel_reference(self) -> None:
        self.assertEqual(
            m.parse_channel_reference(
                "https://discord.com/channels/111111111111111111/222222222222222222"
            ),
            ("111111111111111111", "222222222222222222"),
        )
        self.assertEqual(m.parse_channel_reference("222222222222222222"), ("", "222222222222222222"))
        self.assertEqual(
            m.parse_channel_reference("111111111111111111/222222222222222222"),
            ("111111111111111111", "222222222222222222"),
        )

    def test_first_run_prompts_and_saves_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            args = argparse.Namespace(
                setup=False,
                channel_id=None,
                guild_id=None,
                bot_id=None,
                browser_exe=None,
                test_lens=None,
            )
            with mock.patch.object(m, "CONFIG_PATH", cfg_path), mock.patch.object(
                m, "save_config"
            ) as save, mock.patch.object(m, "apply_config") as apply, mock.patch(
                "builtins.input",
                side_effect=[
                    "https://discord.com/channels/111111111111111111/222222222222222222",
                    "",
                    "",
                ],
            ):
                cfg = m.configure_from_user(args, require_channel=True)
            self.assertEqual(cfg["channel_id"], "222222222222222222")
            self.assertEqual(cfg["guild_id"], "111111111111111111")
            self.assertEqual(cfg["bot_id"], m.DEFAULT_BOT_ID)
            save.assert_called_once_with(cfg)
            apply.assert_called_once_with(cfg)

    def test_lens_browser_names(self) -> None:
        self.assertEqual(
            m.lens_browser_name(Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")),
            "Chrome",
        )
        self.assertEqual(
            m.lens_browser_name(Path(r"C:\Users\me\AppData\Local\Helium\Application\chrome.exe")),
            "Helium",
        )

    def test_legacy_helium_config_key_is_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                '{"channel_id": "222", "guild_id": "111", "helium_exe": "C:/Helium/chrome.exe"}',
                encoding="utf-8",
            )
            with mock.patch.object(m, "CONFIG_PATH", cfg_path):
                cfg = m.load_config()
            self.assertEqual(cfg["lens_browser_exe"], "C:/Helium/chrome.exe")
            self.assertEqual(cfg["channel_id"], "222")
            self.assertEqual(cfg["guild_id"], "111")


class LensBrowserLaunchTests(unittest.TestCase):
    def test_chrome_launch_uses_dedicated_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "Google" / "Chrome" / "Application" / "chrome.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            profile = Path(td) / "chrome_lens_profile"
            with mock.patch.object(m, "LENS_BROWSER_EXE", exe), mock.patch.object(
                m, "CHROME_LENS_PROFILE_DIR", profile
            ), mock.patch.object(
                m, "cdp_alive", side_effect=[False, True]
            ), mock.patch.object(m, "time") as fake_time, mock.patch.object(
                m, "_kill_chrome_profile_processes"
            ) as kill_profile, mock.patch.object(
                m, "_launch_detached"
            ) as launch:
                fake_time.time.return_value = 0.0
                m.ensure_lens_browser_debugging()
            kill_profile.assert_called_once_with(profile)
            launch_args = launch.call_args.args[0]
            self.assertIn(f"--remote-debugging-port={m.LENS_DEBUG_PORT}", launch_args)
            self.assertIn(f"--user-data-dir={profile}", launch_args)
            self.assertTrue(profile.is_dir())

    def test_helium_launch_keeps_existing_profile_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "Helium" / "Application" / "chrome.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            with mock.patch.object(m, "LENS_BROWSER_EXE", exe), mock.patch.object(
                m, "cdp_alive", side_effect=[False, True]
            ), mock.patch.object(m, "time") as fake_time, mock.patch.object(
                m, "kill_processes_named_or_in"
            ) as kill_helium, mock.patch.object(
                m, "_launch_detached"
            ) as launch:
                fake_time.time.return_value = 0.0
                m.ensure_lens_browser_debugging()
            kill_helium.assert_called_once()
            launch_args = launch.call_args.args[0]
            self.assertIn(f"--remote-debugging-port={m.LENS_DEBUG_PORT}", launch_args)
            self.assertFalse(any(arg.startswith("--user-data-dir=") for arg in launch_args))


class LegacyHelperTests(unittest.TestCase):
    def test_clean_bold_word(self) -> None:
        self.assertEqual(m.clean_bold_word("(BSSR)"), "BSSR")
        self.assertEqual(m.clean_bold_word("(BSSR"), "BSSR")
        self.assertEqual(
            m.clean_bold_word("Byelorussian Soviet Socialist Republic (BSSR)"),
            "Byelorussian Soviet Socialist Republic (BSSR)",
        )
        self.assertEqual(
            m.clean_bold_word("Byelorussian Soviet Socialist Republic (BSSR"),
            "Byelorussian Soviet Socialist Republic (BSSR)",
        )
        self.assertEqual(m.clean_bold_word("  BallsDex. "), "BallsDex")

    def test_search_words_constant(self) -> None:
        self.assertEqual(m.SEARCH_WORDS, 100)

    def test_eligible_spawns(self) -> None:
        base = {
            "channelId": m.CHANNEL_ID,
            "authorId": m.BOT_ID,
            "imgs": [{"src": "https://cdn.discordapp.com/attachments/1/2/x.png"}],
            "buttons": [{"text": "Catch me", "disabled": False}],
        }
        enabled = dict(base, messageId="1")
        disabled = dict(base, messageId="2", buttons=[{"text": "Catch me", "disabled": True}])
        no_image = dict(base, messageId="3", imgs=[])
        other_author = dict(base, messageId="4", authorId="123")
        other_channel = dict(base, messageId="5", channelId="999")
        already = dict(base, messageId="6")
        snapshot = [enabled, disabled, no_image, other_author, other_channel, already]
        got = m.eligible_spawns(snapshot, {"6": {"status": "done"}})
        self.assertEqual([g["messageId"] for g in got], ["1"])


class ReceivedImageRetentionTests(unittest.TestCase):
    def test_prunes_only_old_received_images(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            received = Path(td)
            paths = []
            for i in range(35):
                p = received / f"msg_{i:02d}.png"
                p.write_bytes(b"x")
                import os

                os.utime(p, (i, i))
                paths.append(p)
            newest = paths[-1]
            oldest = paths[0]
            state = {
                "processed": {
                    "old": {"image": str(oldest)},
                    "new": {"image": str(newest)},
                }
            }
            with mock.patch.object(m, "RECEIVED_DIR", received), mock.patch.object(
                m, "save_state"
            ) as save:
                removed = m.prune_received_images(30, state)
            self.assertEqual(len(removed), 5)
            self.assertFalse(oldest.exists())
            self.assertTrue(newest.exists())
            self.assertEqual(len(list(received.glob("*.png"))), 30)
            self.assertNotIn("image", state["processed"]["old"])
            self.assertEqual(state["processed"]["new"]["image"], str(newest))
            save.assert_called_once()


class ImageMatchTests(unittest.TestCase):
    def _png(self, draw_fn) -> bytes:
        im = Image.new("RGBA", (160, 120), (255, 255, 255, 0))
        draw_fn(im)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    def _left_right(self, im: Image.Image) -> None:
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, 79, 119), fill=(220, 20, 30, 255))
        d.rectangle((80, 0, 159, 119), fill=(20, 60, 220, 255))
        d.ellipse((55, 35, 105, 85), fill=(250, 230, 40, 255))

    def _top_bottom(self, im: Image.Image) -> None:
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, 159, 59), fill=(20, 160, 70, 255))
        d.rectangle((0, 60, 159, 119), fill=(240, 240, 240, 255))
        d.rectangle((60, 30, 100, 90), fill=(30, 30, 30, 255))

    def test_fingerprint_is_stable_across_resize_and_jpeg(self) -> None:
        raw = self._png(self._left_right)
        fp = image_match.fingerprint(raw)
        self.assertEqual(len(fp["phash"]), 16)
        self.assertEqual(len(fp["dhash"]), 16)
        self.assertEqual(len(fp["avg"]), 3)
        self.assertEqual(len(fp["grid"]), 4 * 4 * 3)

        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        im = im.resize((320, 240))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=80)
        fp2 = image_match.fingerprint(buf.getvalue())
        p_dist = image_match.hamming64(
            int(fp["phash"], 16), int(fp2["phash"], 16)
        )
        d_dist = image_match.hamming64(
            int(fp["dhash"], 16), int(fp2["dhash"], 16)
        )
        self.assertLessEqual(p_dist, 6)
        self.assertLessEqual(d_dist, 4)

    def test_match_requires_both_hashes_and_a_margin(self) -> None:
        fp_a = image_match.fingerprint(self._png(self._left_right))
        fp_b = image_match.fingerprint(self._png(self._top_bottom))

        def entry(name: str, fp: dict) -> image_match.IndexEntry:
            return image_match.IndexEntry(
                name=name,
                slug=name.lower(),
                image=f"{name}.png",
                phash=int(fp["phash"], 16),
                dhash=int(fp["dhash"], 16),
                avg=tuple(fp["avg"]),
                grid=tuple(fp["grid"]),
            )

        entries = [entry("Alpha", fp_a), entry("Beta", fp_b)]
        result = image_match.match_fingerprint(fp_a, entries)
        self.assertTrue(result.confident)
        self.assertEqual(result.name, "Alpha")
        self.assertGreaterEqual(result.phash_margin, 4)
        self.assertGreaterEqual(result.dhash_margin, 4)

        # Two entries with the same artwork must not be guessed.
        ambiguous = [entry("Alpha", fp_a), entry("Clone", fp_a)]
        result2 = image_match.match_fingerprint(fp_a, ambiguous)
        self.assertFalse(result2.confident)
        self.assertIn("margin", result2.reason)

        # A query with no confident match should be rejected.
        empty = image_match.match_fingerprint(fp_a, [])
        self.assertFalse(empty.confident)

    def test_shipped_hash_index_matches_its_own_artwork(self) -> None:
        if not m.HASHES_PATH.exists():
            self.skipTest("countryball_hashes.json not built yet")
        index = image_match.load_index(m.HASHES_PATH)
        self.assertGreaterEqual(len(index), 360)
        self.assertEqual(len(index), len({e.name for e in index}))
        first = index[0]
        image_path = m.ROOT / first.image
        if not image_path.exists():
            self.skipTest(f"artwork file missing: {image_path}")
        result = image_match.match_image(image_path, index)
        self.assertTrue(result.confident)
        self.assertEqual(result.name, first.name)

    def test_local_solver_returns_none_for_unknown_art(self) -> None:
        if not m.HASHES_PATH.exists():
            self.skipTest("countryball_hashes.json not built yet")
        index = image_match.load_index(m.HASHES_PATH)
        # A plain white image is not BallsDex artwork; it must fall back to
        # Lens instead of confidently naming a random countryball.
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "blank.png"
            Image.new("RGBA", (160, 120), (255, 255, 255, 255)).save(path)
            self.assertIsNone(m.solve_with_local_image(path, index, "test"))

    def test_process_spawn_uses_local_match_without_lens(self) -> None:
        if not m.HASHES_PATH.exists():
            self.skipTest("countryball_hashes.json not built yet")
        index = image_match.load_index(m.HASHES_PATH)
        first = index[0]
        image_path = m.ROOT / first.image
        if not image_path.exists():
            self.skipTest(f"artwork file missing: {image_path}")
        raw = image_path.read_bytes()
        state = {"processed": {}}
        msg = {
            "messageId": "local-test-1",
            "imgs": [{"src": "https://media.discordapp.net/attachments/1/2/x.webp"}],
            "text": "",
        }
        args = argparse.Namespace(dry_run=True)
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(
                m, "fetch_image_from_discord", return_value=raw
            ), mock.patch.object(m, "RECEIVED_DIR", Path(td)), mock.patch.object(
                m, "save_state"
            ), mock.patch.object(
                m, "copy_text_to_clipboard"
            ), mock.patch.object(
                m, "solve_with_lens", side_effect=AssertionError("Lens must not run")
            ):
                answer = m.process_spawn(
                    None, None, msg, state, ({}, {}), args, index
                )
        self.assertEqual(answer, first.name)
        self.assertEqual(state["processed"]["local-test-1"]["source"], "local_image")
        self.assertEqual(state["processed"]["local-test-1"]["status"], "dry-run")


if __name__ == "__main__":
    unittest.main(verbosity=2)
