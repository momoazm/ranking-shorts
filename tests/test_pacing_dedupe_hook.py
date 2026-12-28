"""Pacing / dedupe / hook-A/B guards (2026-12-27 staged improvements).

Context: 30 posts in 2.4 days, 11/30 zero-view, duplicate Part 9. These tests
pin: max 4 parts per rolling 24h, >=3h between publishes (incl. intra-run),
never repost a part already in the published ledger, ambiguous Buffer delivery
is adopt-or-skip (ledgered, never reposted), and the parity hook A/B with
verdict lower-third + arguable caption prompt. Offline; network edges stubbed.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_clip  # noqa: E402
import rank_autopost  # noqa: E402


def part(vid, index, total=8):
    return {
        "id": f"{vid}#{index}", "video_id": vid, "part_index": index,
        "part_total": total, "title": f"A Crazy Pitch (Part {index}/{total})",
        "source_title": "A Crazy Pitch | Shark Tank US",
        "part_label": f"(Part {index}/{total})",
        "start": (index - 1) * 58.7, "duration": 58.7,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "content_type": "sharktank_part", "content_policy": "sharktank-only",
    }


class PacingDecisionTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def test_defaults_are_4_per_day_and_3h_gap(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHARKTANK_DAILY_MAX", None)
            os.environ.pop("SHARKTANK_MIN_GAP_SEC", None)
            self.assertEqual(rank_autopost.sharktank_daily_max(), 4)
            self.assertEqual(rank_autopost.sharktank_min_gap_sec(), 10800.0)

    def test_env_override_reversible(self):
        with mock.patch.dict(os.environ, {"SHARKTANK_DAILY_MAX": "15",
                                          "SHARKTANK_MIN_GAP_SEC": "0"}):
            self.assertEqual(rank_autopost.sharktank_daily_max(), 15)
            self.assertEqual(rank_autopost.sharktank_min_gap_sec(), 0.0)

    def test_daily_cap_blocks_at_4_in_24h(self):
        times = [self.NOW - h * 3600 for h in (20, 15, 10, 4)]
        ok, reason, nxt, used = rank_autopost.pacing_decision(self.NOW, times, 4, 10800)
        self.assertFalse(ok)
        self.assertEqual((reason, used), ("daily_cap", 4))
        self.assertEqual(nxt, times[0] + 24 * 3600)

    def test_old_posts_outside_24h_do_not_count(self):
        times = [self.NOW - 25 * 3600] * 10
        ok, reason, _n, used = rank_autopost.pacing_decision(self.NOW, times, 4, 10800)
        self.assertTrue(ok)
        self.assertEqual(used, 0)

    def test_spacing_blocks_under_3h_and_allows_at_3h(self):
        ok, reason, nxt, _ = rank_autopost.pacing_decision(
            self.NOW, [self.NOW - 3600], 4, 10800)
        self.assertFalse(ok)
        self.assertEqual(reason, "spacing")
        self.assertEqual(nxt, self.NOW - 3600 + 10800)
        ok, reason, _n, _ = rank_autopost.pacing_decision(
            self.NOW, [self.NOW - 10800], 4, 10800)
        self.assertTrue(ok, reason)

    def test_spacing_zero_disables(self):
        ok, _r, _n, _ = rank_autopost.pacing_decision(self.NOW, [self.NOW - 60], 4, 0)
        self.assertTrue(ok)


class DedupeTest(unittest.TestCase):
    def test_part_id_and_source_key_both_match(self):
        p = part("VID", 9)
        self.assertTrue(rank_autopost.is_already_published(p, {"VID#9"}))
        self.assertFalse(rank_autopost.is_already_published(p, {"VID#8", "OTHER#9"}))
        drifted = {**p, "id": "sharktank:VID:9"}  # finder id-format drift
        self.assertTrue(rank_autopost.is_already_published(drifted, {"VID#9"}))


class HookSelectionTest(unittest.TestCase):
    def test_parity_ab_and_kill_switch(self):
        with mock.patch.dict(os.environ, {"RANKING_HOOK_AB": "on"}):
            self.assertEqual(rank_autopost.choose_hook_variant(part("V", 1)), "superlative_a")
            self.assertEqual(rank_autopost.choose_hook_variant(part("V", 2)), "control_b")
            self.assertEqual(rank_autopost.choose_hook_variant(part("V", 9)), "superlative_a")
        with mock.patch.dict(os.environ, {"RANKING_HOOK_AB": "off"}):
            self.assertEqual(rank_autopost.choose_hook_variant(part("V", 1)), "legacy")

    def test_superlative_uses_stakes_and_is_question(self):
        hook = rank_autopost.superlative_hook(
            part("V", 1), "He Asked For $150,000 For 10% Of His Company.", "HE ASKED $150K")
        self.assertIn("$150,000", hook)
        self.assertIn("10%", hook)
        plain = rank_autopost.superlative_hook(part("V", 3), "A Pitch.", "THE PITCH")
        self.assertTrue(plain.endswith("?"))
        self.assertIn("EVER", plain)

    def test_verdict_deal_math(self):
        v = rank_autopost.verdict_text(part("V", 1), "Asking $150K for 10% equity.", "")
        self.assertIn("$1.5M VALUATION", v)
        self.assertEqual(rank_autopost.verdict_text(part("V", 1), "A pitch.", ""),
                         "VERDICT TIME: DEAL OR NO DEAL?")

    def test_caption_prompt_rotates_and_asks(self):
        prompts = {rank_autopost.caption_prompt(part("V", i)) for i in range(1, 9)}
        self.assertGreater(len(prompts), 1)
        self.assertTrue(all("?" in p for p in prompts))

    def test_tts_flagged_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RANKING_TTS_VERDICT", None)
            self.assertFalse(rank_autopost.tts_verdict_enabled())
        # AI-label gate (2026-12-28): TTS flag alone no longer enables --
        # realistic AI voiceover needs Instagram's AI label and the
        # Buffer/API label route is unverified.
        with mock.patch.dict(os.environ, {"RANKING_TTS_VERDICT": "1"}):
            os.environ.pop("RANKING_TTS_AI_LABEL_VERIFIED", None)
            self.assertFalse(rank_autopost.tts_verdict_enabled())
        with mock.patch.dict(os.environ, {"RANKING_TTS_VERDICT": "1",
                                          "RANKING_TTS_AI_LABEL_VERIFIED": "1"}):
            self.assertTrue(rank_autopost.tts_verdict_enabled())


class VerdictOverlayTest(unittest.TestCase):
    def test_verdict_lower_third_final_5s(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        out = os.path.join(tmp, "overlay.ass")
        build_clip.build_kinetic_ass(
            "WORST PITCH EVER?", "@itsmomoclips", 58.0, out, words=None,
            cta_dur=2.2, cta_text="FOLLOW FOR MORE DEALS", theme={},
            verdict_text="ASK $150K FOR 10% = $1.5M VALUATION", verdict_dur=5.0)
        ass = Path(out).read_text(encoding="utf-8")
        self.assertIn("Style: Verdict", ass)
        verdict_lines = [ln for ln in ass.splitlines() if ",Verdict," in ln]
        self.assertEqual(len(verdict_lines), 1)
        self.assertIn("0:00:53.00", verdict_lines[0])  # starts at total-5
        self.assertIn("$1.5M VALUATION", verdict_lines[0])

    def test_voiceover_filter_delays_and_ducks(self):
        chain = build_clip.voiceover_filter(1, 53.0)
        self.assertIn("adelay=53000|53000", chain)
        self.assertIn("sidechaincompress", chain)
        self.assertTrue(chain.endswith("[a]"))


class BatchGuardTest(unittest.TestCase):
    """End-to-end batch: spacing stops intra-run bursts, dedupe skips live
    parts, ambiguous delivery adopts (ledgered) instead of reposting."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.final_part = os.path.join(self.tmp, "part.mp4")
        Path(self.final_part).write_bytes(b"mp4")
        for name, fname in (("SHARKTANK_ATTEMPTS", "attempts.json"),
                            ("SHARKTANK_DAILY", "daily.json"),
                            ("HISTORY", "used.json"),
                            ("SHARKTANK_BATCH_RESULT", "batch.json"),
                            ("SHARKTANK_SCRATCH", "scratch"),
                            ("FINAL", "final.mp4")):
            patcher = mock.patch.object(rank_autopost, name, os.path.join(self.tmp, fname))
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (mock.patch.object(rank_autopost, "_drought_reset", lambda: None),
                        mock.patch.object(rank_autopost.time, "sleep", lambda *_a, **_k: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.built = []
        pub = mock.patch.object(rank_autopost, "_publish_one_part",
                                side_effect=self._fake_publish)
        pub.start()
        self.addCleanup(pub.stop)
        tool = mock.patch.object(rank_autopost, "run_tool_safe", side_effect=self._fake_tool)
        tool.start()
        self.addCleanup(tool.stop)

    def _fake_tool(self, name, args, timeout=None):
        return {"path": os.path.join(self.tmp, "source.mp4")}, None

    def _fake_publish(self, entry, src, args, platforms, required, build_timeout=600):
        self.built.append(entry["id"])
        return {"id": entry["id"], "video_id": entry["video_id"],
                "part_index": entry["part_index"], "status": "published",
                "title": "T", "video": self.final_part, "hook_variant": "control_b",
                "delivery": {"instagram": {"media_id": "m-" + entry["id"]}},
                "required_delivery_failures": []}

    def _run(self, pool, parts=4):
        args = argparse.Namespace(parts_per_run=parts, part_gap_sec=0.0,
                                  batch_deadline_sec=600.0, privacy="public",
                                  tiktok_privacy=None, keep_tmp=True)
        return rank_autopost.run_sharktank_batch(
            pool, args, ["instagram"], {"instagram"}, {"video": {"id": "V"}})

    def _used(self):
        path = Path(rank_autopost.HISTORY)
        return json.loads(path.read_text())["used"] if path.is_file() else []

    def test_spacing_stops_second_part_in_same_run(self):
        with mock.patch.dict(os.environ, {"SHARKTANK_MIN_GAP_SEC": "10800",
                                          "SHARKTANK_DAILY_MAX": "4"}):
            batch = self._run([part("V", 1), part("V", 2), part("V", 3)])
        self.assertEqual(self.built, ["V#1"], "no burst: part 2 must wait 3h")
        self.assertEqual(batch["published"], 1)
        self.assertIn("skipped_spacing", [r["status"] for r in batch["results"]])
        self.assertIsNotNone(batch["next_eligible_at"])

    def test_spacing_hold_when_last_post_recent(self):
        Path(rank_autopost.SHARKTANK_DAILY).write_text(
            json.dumps({"posts": [time.time() - 600]}))
        with mock.patch.dict(os.environ, {"SHARKTANK_MIN_GAP_SEC": "10800"}):
            batch = self._run([part("V", 1)])
        self.assertEqual(batch["status"], "spacing_hold")
        self.assertEqual(self.built, [])

    def test_daily_cap_4_exhausted(self):
        Path(rank_autopost.SHARKTANK_DAILY).write_text(
            json.dumps({"posts": [time.time() - h * 3600 for h in (20, 15, 10, 4)]}))
        with mock.patch.dict(os.environ, {"SHARKTANK_DAILY_MAX": "4",
                                          "SHARKTANK_MIN_GAP_SEC": "0"}):
            batch = self._run([part("V", 1)])
        self.assertEqual(batch["status"], "daily_budget_exhausted")
        self.assertEqual(self.built, [])

    def test_dedupe_never_reposts_published_part(self):
        Path(rank_autopost.HISTORY).write_text(json.dumps({"used": ["V#9"]}))
        with mock.patch.dict(os.environ, {"SHARKTANK_MIN_GAP_SEC": "0"}):
            batch = self._run([part("V", 9), part("V", 10)])
        self.assertEqual(self.built, ["V#10"])
        self.assertEqual([d["id"] for d in batch["skipped_dedupe"]], ["V#9"])

    def test_ambiguous_adopted_and_ledgered_not_reposted(self):
        def ambiguous(entry, *a, **k):
            self.built.append(entry["id"])
            return {"id": entry["id"], "video_id": entry["video_id"],
                    "part_index": entry["part_index"], "status": "delivery_failed",
                    "title": "T", "video": self.final_part,
                    "hook_variant": "superlative_a",
                    "delivery": {"instagram": {"skipped": "poll timeout",
                                               "diagnostics": {"ambiguous": True,
                                                               "post_id": "buf-1"}}},
                    "required_delivery_failures": [
                        {"platform": "instagram", "detail": "poll timeout",
                         "ambiguous": True}]}
        with mock.patch.object(rank_autopost, "_publish_one_part", side_effect=ambiguous), \
                mock.patch.object(rank_autopost, "log_ig_post") as log_post, \
                mock.patch.dict(os.environ, {"SHARKTANK_MIN_GAP_SEC": "0"}):
            batch = self._run([part("V", 9)], parts=1)
        self.assertEqual(self._used(), ["V#9"], "adopted part must enter the ledger")
        self.assertEqual(batch["results"][0]["status"], "ambiguous_adopted")
        self.assertEqual(batch["published"], 1)
        daily = json.loads(Path(rank_autopost.SHARKTANK_DAILY).read_text())
        self.assertEqual(len(daily["posts"]), 1, "adopted post counts vs cap/spacing")
        log_post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
