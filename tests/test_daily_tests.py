"""Daily feature tests Dec29-Jan4 (2026-12-28): assignment, kill switches,
Day1-3 render wiring, Day4-7 hooks, ledger tagging. Offline; edges stubbed.
"""

import argparse
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_clip  # noqa: E402
import daily_tests as dt  # noqa: E402
import rank_autopost  # noqa: E402


def cairo_epoch(date_str, hour=12):
    return datetime.fromisoformat(f"{date_str}T{hour:02d}:00:00").replace(
        tzinfo=dt.CAIRO).timestamp()


class CalendarAssignmentTest(unittest.TestCase):
    def test_calendar_dec29_jan4(self):
        expect = {"2026-12-29": "st_send_caption", "2026-12-30": "st_reaction_open",
                  "2026-12-31": "st_scoreboard", "2027-01-01": "st_arabic_verdict",
                  "2027-01-02": "st_over_under", "2027-01-03": "st_short_cut",
                  "2027-01-04": "st_outcome_card"}
        for date, feat in expect.items():
            t = dt.resolve_treatment({}, cairo_epoch(date), 0, "vid", "vid#1")
            self.assertEqual(t["feature_id"], feat, date)
            self.assertEqual(t["experiment_date"], date)
        # Outside the calendar: champion only, no surprise feature.
        t = dt.resolve_treatment({}, cairo_epoch("2027-01-05"), 0, "vid", "vid#1")
        self.assertIsNone(t["feature_id"])
        self.assertEqual(t["arm"], "champion")

    def test_slot_pattern_tcct(self):
        arms = [dt.resolve_treatment({}, cairo_epoch("2026-12-29"), slot,
                                     "vid", f"vid#{slot}")["arm"]
                for slot in range(4)]
        self.assertEqual(arms, ["test", "champion", "champion", "test"])

    def test_deterministic_bucket_and_treatment(self):
        a = dt.resolve_treatment({}, cairo_epoch("2026-12-30"), 0, "vid", "vid#3")
        b = dt.resolve_treatment({}, cairo_epoch("2026-12-30"), 0, "vid", "vid#3")
        self.assertEqual(a, b)
        self.assertTrue(0 <= a["bucket"] <= 99)

    def test_slot_index_counts_cairo_today_only(self):
        now = cairo_epoch("2026-12-30", 20)
        times = [cairo_epoch("2026-12-30", 8), cairo_epoch("2026-12-29", 23),
                 cairo_epoch("2026-12-30", 14)]
        self.assertEqual(dt.slot_index_for(times, now), 2)


class KillSwitchTest(unittest.TestCase):
    NOW = cairo_epoch("2026-12-29")

    def test_master_kill(self):
        t = dt.resolve_treatment({"DAILY_TESTS_ENABLED": "0"}, self.NOW, 0, "v", "v#1")
        self.assertEqual((t["arm"], t["kill_switch"]), ("champion", "DAILY_TESTS_ENABLED"))
        self.assertEqual(t["feature_id"], "st_send_caption")  # tagging survives
        self.assertIsNone(t["feature_rendered"])

    def test_disabled_list_and_alias_spelling(self):
        t = dt.resolve_treatment({"DAILY_TEST_DISABLED_FEATURES": "st_send_caption"},
                                 self.NOW, 0, "v", "v#1")
        self.assertEqual(t["arm"], "champion")
        self.assertEqual(t["kill_switch"], "DAILY_TESTS_DISABLED")

    def test_feature_override(self):
        t = dt.resolve_treatment({"DAILY_TESTS_FEATURE": "st_scoreboard"},
                                 self.NOW, 0, "v", "v#1")
        self.assertEqual((t["feature_id"], t["arm"], t["assignment"]),
                         ("st_scoreboard", "test", "override"))

    def test_unknown_override_never_renders(self):
        t = dt.resolve_treatment({"DAILY_TESTS_FEATURE": "nope"}, self.NOW, 0, "v", "v#1")
        self.assertEqual((t["arm"], t["kill_switch"]), ("champion", "unknown_feature"))

    def test_precedence_master_over_override(self):
        t = dt.resolve_treatment({"DAILY_TESTS_ENABLED": "0",
                                  "DAILY_TESTS_FEATURE": "st_scoreboard"},
                                 self.NOW, 0, "v", "v#1")
        self.assertEqual(t["kill_switch"], "DAILY_TESTS_ENABLED")

    def test_arm_pct_zero_and_hundred(self):
        t0 = dt.resolve_treatment({"DAILY_TESTS_ARM_PCT": "0"}, self.NOW, 0, "v", "v#1")
        t100 = dt.resolve_treatment({"DAILY_TESTS_ARM_PCT": "100"}, self.NOW, 1, "v", "v#1")
        self.assertEqual(t0["arm"], "champion")
        self.assertEqual(t100["arm"], "test")


class FeatureContentTest(unittest.TestCase):
    def test_send_caption(self):
        cap = dt.send_caption("template #sharktank #business #startup",
                              "$150K for 10% of a curly-hair brand", "", 1,
                              "Would you take this deal, or walk away?")
        self.assertIn("Shark Tank pitch: $150K for 10%", cap)
        self.assertIn("Send this to", cap)
        self.assertNotIn("#business", cap)
        self.assertIsNone(dt.send_caption("x", "no numbers here", "", 1, "p"))

    def test_reaction_plan_and_spoiler_guard(self):
        plan, why = dt.reaction_open_plan(58.7, "Crazy pitch", "")
        self.assertIsNone(why)
        self.assertLessEqual(plan["total_sec"], 59.0)
        self.assertAlmostEqual(plan["body_sec"], 57.8)
        plan, why = dt.reaction_open_plan(58.7, "They got a deal!", "")
        self.assertIsNone(plan)
        self.assertEqual(why, "spoiler_guard_deal_words")

    def test_scoreboard_never_invents_numbers(self):
        cells = dict((round(f, 2), t) for f, t in dt.scoreboard_cells("Pitch", ""))
        self.assertIn("ASK —", cells[0.08])
        cells = dt.scoreboard_cells("$150K for 10%", "")
        self.assertIn("$1.5M", cells[1][1])
        self.assertIn("VERDICT ?", cells[1][1])

    def test_arabic_and_stamp_and_outcome(self):
        cap, banner, prompt = dt.arabic_caption("English line", 1)
        self.assertIn("English line", cap)
        self.assertTrue(banner and prompt)
        self.assertEqual(dt.over_under_stamp("$150K for 10%", "")[0], "ROBBED?")
        self.assertEqual(dt.over_under_stamp("$1M for 10%", "")[0], "OVERRATED")
        self.assertIsNone(dt.over_under_stamp("no ask", "")[0])
        outcomes = [{"match": "curly", "text": "Still selling", "source": "x",
                     "checked": "2026-12-28"}]
        self.assertIsNone(dt.outcome_for(outcomes, "Curly Hair", 2, 8)[0])
        self.assertIsNotNone(dt.outcome_for(outcomes, "Curly Hair", 8, 8)[0])
        self.assertIsNone(dt.outcome_for([{"match": "curly", "text": "t"}],
                                         "Curly", 1, 1)[0])

    def test_short_cut_plan_and_remap(self):
        words, t = [], 0.0
        for i in range(60):
            words.append({"word": f"w{i}", "start": t, "end": t + 0.4})
            t += 0.45
            if i % 6 == 5:
                t += 3.5  # pauses
        plan, why = dt.short_cut_plan(words, 58.0)
        self.assertIsNone(why, plan)
        self.assertLessEqual(plan["total_sec"], 35.0)
        self.assertGreaterEqual(plan["total_sec"], 20.0)
        remapped = dt.remap_words(words, plan["keep"])
        self.assertTrue(all(w["end"] <= plan["total_sec"] + 0.1 for w in remapped))
        self.assertIsNone(dt.short_cut_plan([], 58.0)[0])
        self.assertIsNone(dt.short_cut_plan(words, 30.0)[0])

    def test_ledger_row_schema_and_append(self):
        treatment = dt.resolve_treatment({}, cairo_epoch("2026-12-29"), 0, "v", "v#1")
        row = dt.ledger_row(treatment, buffer_post_id="buf1",
                            delivery_status="ambiguous_adopted", part_id="v#1")
        self.assertEqual(row["buffer_post_id"], "buf1")
        self.assertIsNone(row["ig_media_id"])  # never conflated
        self.assertIsNone(row["ig_permalink"])
        with tempfile.TemporaryDirectory() as tmp:
            path = dt.append_ledger(row, root=tmp)
            lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(json.loads(lines[0])["treatment"]["feature_id"],
                             "st_send_caption")


class AssOverlayTest(unittest.TestCase):
    def test_daily_overlays_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.ass")
            build_clip.build_kinetic_ass(
                "WORST PITCH EVER?", "@itsmomoclips", 58, out,
                verdict_text="", scoreboard_cells=dt.scoreboard_cells("$150K for 10%", ""),
                stamp_text="OVERRATED - $1.5M VALUATION",
                outcome_text="WHERE ARE THEY NOW? STILL SELLING",
                rewind_label="REWIND: THE PITCH", rewind_at=1.2)
            ass = Path(out).read_text(encoding="utf-8")
            for marker in ("Scoreboard", "VERDICT ?", "Stamp", "OVERRATED",
                           "Outcome", "WHERE ARE THEY NOW", "Rewind"):
                self.assertIn(marker, ass)

    def test_no_overlays_no_daily_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.ass")
            build_clip.build_kinetic_ass("HOOK", "@itsmomoclips", 58, out)
            ass = Path(out).read_text(encoding="utf-8")
            self.assertNotIn(",Scoreboard,", ass)
            self.assertNotIn(",Stamp,", ass)


def _part(index=1):
    return {"id": f"vid#{index}", "video_id": "vid", "part_index": index,
            "part_total": 8, "title": "Curly pitch (Part 1/8)",
            "source_title": "Curly Hair Pitch $150K for 10% | Shark Tank US",
            "part_label": f"(Part {index}/8)", "start": 0.0, "duration": 58.7,
            "url": "https://www.youtube.com/watch?v=vid",
            "content_type": "sharktank_part"}


class PublishWiringTest(unittest.TestCase):
    """_publish_one_part with stubbed tools/delivery: Day1-3 + control."""

    def _run(self, env):
        captured = {}

        def fake_tool(name, args, timeout=None):
            captured.setdefault(name, []).append(args)
            if name == "transcribe_segment.py":
                return None, "no words in test"
            if name == "build_clip.py":
                return {"layout": "crop", "style": "kinetic", "fit": "crop",
                        "caption_word_count": 0, "duration_sec": 58.0,
                        "byte_size": 1}, None
            if name == "prepare_upload_media.py":
                return {"contract": {"valid": True, "duration_sec": 58.0}}, None
            return {}, None

        def fake_meta(title, description, tags, story_path=None, out_path=None,
                      core=None):
            return {"instagram": {"caption": "template #sharktank #business"}}, None

        def fake_deliver(video, meta, title, platforms, required, **kw):
            captured["meta"] = meta
            captured["log_context"] = kw.get("log_context")
            return {"instagram": {"media_id": "buf1"}}, True

        args = argparse.Namespace(privacy="public", tiktok_privacy=None)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(rank_autopost, "run_tool_safe", side_effect=fake_tool), \
                mock.patch.object(rank_autopost, "build_meta_for", side_effect=fake_meta), \
                mock.patch.object(rank_autopost, "deliver_media", side_effect=fake_deliver), \
                mock.patch.object(rank_autopost, "daily_treatment",
                                  side_effect=lambda part: dt.resolve_treatment(
                                      os.environ, cairo_epoch(
                                          env.pop("_date", "2026-12-29")),
                                      int(env.pop("_slot", "0")),
                                      part.get("video_id"), part.get("id"))):
            record = rank_autopost._publish_one_part(
                _part(), "src.mp4", args, ["instagram"], ["instagram"])
        captured["record"] = record
        captured["build_args"] = captured["build_clip.py"][0]
        return captured

    def test_day1_send_caption_test_arm(self):
        c = self._run({"_date": "2026-12-29", "_slot": "0"})
        self.assertEqual(c["record"]["daily_test"], "st_send_caption")
        self.assertEqual(c["record"]["daily_test_arm"], "test")
        self.assertTrue(c["record"]["daily_feature_applied"])
        caption = c["meta"]["instagram"]["caption"]
        self.assertIn("Shark Tank pitch: $150K for 10%", caption)
        self.assertIn("Send this to", caption)
        self.assertIn("treatment", c["log_context"])

    def test_day3_scoreboard_suppresses_verdict(self):
        c = self._run({"_date": "2026-12-31", "_slot": "0"})
        self.assertEqual(c["record"]["daily_test"], "st_scoreboard")
        self.assertTrue(c["record"]["daily_feature_applied"])
        self.assertIn("--scoreboard-cells", c["build_args"])
        self.assertNotIn("--verdict-text", c["build_args"])

    def test_day2_reaction_open_args(self):
        c = self._run({"_date": "2026-12-30", "_slot": "3"})
        self.assertEqual(c["record"]["daily_test_arm"], "test")
        self.assertIn("--reaction-open-sec", c["build_args"])
        self.assertIn("--reaction-tail-start", c["build_args"])

    def test_control_arm_is_shipped_stack(self):
        c = self._run({"_date": "2026-12-31", "_slot": "1"})
        self.assertEqual(c["record"]["daily_test_arm"], "champion")
        self.assertNotIn("--scoreboard-cells", c["build_args"])
        self.assertIn("--verdict-text", c["build_args"])

    def test_tts_double_gate(self):
        with mock.patch.dict(os.environ, {"RANKING_TTS_VERDICT": "1"}):
            os.environ.pop("RANKING_TTS_AI_LABEL_VERIFIED", None)
            self.assertFalse(rank_autopost.tts_verdict_enabled())


if __name__ == "__main__":
    unittest.main()
