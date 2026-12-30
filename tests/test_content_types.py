"""Offline tests for tools/content_types.py (GUESS_THE_ASK 2026-12-31).

Run in repo after push: python -m pytest tests/test_content_types.py
Pure stdlib + tmp dirs; no network, no media, no posting.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import content_types as ct  # noqa: E402

# 2026-12-31 12:00 Cairo (UTC+2) as epoch
NOON = 1798704000.0


def candidate(**over):
    base = {
        "id": "pm-1", "video_id": "vid123", "url": "https://youtu.be/vid123",
        "source_title": "Founder Podcast", "speaker": "Jane Founder",
        "start_sec": 100.0, "duration_sec": 34.0,
        "hook": "HE LOST $2M BEFORE MAKING $1", "money_number": "$2M",
        "verdict": "VERDICT: PAINFUL BUT HONEST",
        "self_contained": True, "source_credit": "Founder Podcast",
    }
    base.update(over)
    return base


class Rotation(unittest.TestCase):
    def test_full_day_counts(self):
        # 2026-12-30 rule: 3 genres x 2 posts/day = 6 slots.
        types = [ct.intended_type({}, NOON, slot) for slot in range(6)]
        for genre in ct.TYPES:
            self.assertEqual(types.count(genre), 2, genre)
        self.assertEqual(types[:3], types[3:])  # interleaved A,B,C,A,B,C

    def test_active_genres_override(self):
        env = {"RANKING_ACTIVE_GENRES": "SHARK_VERDICT,PODCAST_MONEY,NEW_GENRE"}
        types = [ct.intended_type(env, NOON, slot) for slot in range(6)]
        self.assertEqual(types.count("NEW_GENRE"), 2)
        bad = {"RANKING_ACTIVE_GENRES": "ONLY_ONE"}
        self.assertEqual(ct.active_genres(bad), ct.TYPES)

    def test_guess_active_podcast_dormant(self):
        self.assertEqual(ct.TYPES, (ct.SHARK_VERDICT, ct.BEAST_GUESS,
                                    ct.GUESS_THE_ASK))
        self.assertNotIn(ct.PODCAST_MONEY, ct.TYPES)
        self.assertIn(ct.PODCAST_MONEY, ct.KNOWN_TYPES)
        self.assertEqual(ct.BASE_PATTERN.count(ct.GUESS_THE_ASK), 2)
        self.assertNotIn(ct.PODCAST_MONEY, ct.BASE_PATTERN)

    def test_active_genres_validation(self):
        for bad in ("SHARK_VERDICT,BEAST_GUESS",                       # only 2
                    "SHARK_VERDICT,SHARK_VERDICT,GUESS_THE_ASK",      # dup
                    "SHARK_VERDICT,BEAST_GUESS,BAD-GENRE",            # token
                    "SHARK_VERDICT,BEAST_GUESS,9LIVES"):              # token
            env = {"RANKING_ACTIVE_GENRES": bad}
            self.assertEqual(ct.active_genres(env), ct.TYPES, bad)
        env = {"RANKING_ACTIVE_GENRES": "shark_verdict,beast_guess,guess_the_ask"}
        self.assertEqual(ct.active_genres(env), ct.TYPES)

    def test_kill_switch_and_override(self):
        self.assertEqual(ct.intended_type(
            {"RANKING_CONTENT_TYPES": "off"}, NOON, 3), ct.SHARK_VERDICT)
        self.assertEqual(ct.intended_type(
            {"RANKING_CONTENT_TYPE_OVERRIDE": "PODCAST_MONEY"}, NOON, 0),
            ct.PODCAST_MONEY)  # dormant but override-able for QA
        self.assertEqual(ct.intended_type(
            {"RANKING_CONTENT_TYPE_OVERRIDE": "GUESS_THE_ASK"}, NOON, 0),
            ct.GUESS_THE_ASK)

    def test_tag_block_honest_fallback(self):
        tag = ct.tag_block(ct.PODCAST_MONEY, ct.SHARK_VERDICT,
                           layout="bands", fallback_reason="podcast_queue_empty")
        self.assertEqual(tag["content_type"], ct.SHARK_VERDICT)
        self.assertEqual(tag["intended_type"], ct.PODCAST_MONEY)
        self.assertEqual(tag["layout"], "bands")
        self.assertTrue(tag["variant"])


class Claims(unittest.TestCase):
    def test_claim_blocks_overlap_and_reclaim_after_failure(self):
        with tempfile.TemporaryDirectory() as root:
            key, block = ct.claim_segment(root, ct.PODCAST_MONEY, "v1", 10, 44)
            self.assertTrue(key)
            self.assertIsNone(block)
            key2, block2 = ct.claim_segment(root, ct.PODCAST_MONEY, "v1", 40, 70)
            self.assertIsNone(key2)          # overlapping shift is blocked
            self.assertIn("overlaps_claim", block2)
            ct.mark_claim(root, key, "failed")
            key3, _ = ct.claim_segment(root, ct.PODCAST_MONEY, "v1", 10, 44)
            self.assertEqual(key3, key)      # definitive failure is reclaimable
            ct.mark_claim(root, key, "published", buffer_post_id="buf1")
            key4, _ = ct.claim_segment(root, ct.PODCAST_MONEY, "v1", 10, 44)
            self.assertIsNone(key4)          # published is terminal


class PodcastValidation(unittest.TestCase):
    def test_valid_candidate_and_overlay(self):
        ok, reasons = ct.validate_podcast_candidate(candidate())
        self.assertTrue(ok, reasons)
        overlay = ct.podcast_overlay(candidate())
        self.assertLessEqual(len(overlay["verdict_text"]), 64)
        self.assertEqual(overlay["layout"], "crop")

    def test_rejections(self):
        for over in ({"duration_sec": 90}, {"self_contained": False},
                     {"hook": "A NICE CHAT", "money_number": "",
                      "verdict": "VERDICT: FINE"},
                     {"hook": "x" * 80}):
            ok, _ = ct.validate_podcast_candidate(candidate(**over))
            self.assertFalse(ok, over)

    def test_empty_queue_reason(self):
        with tempfile.TemporaryDirectory() as root:
            cand, key, reason = ct.claim_next_podcast(root, {})
            self.assertIsNone(cand)
            self.assertEqual(reason, "podcast_queue_empty")
        cand, key, reason = ct.claim_next_podcast(
            ".", {"RANKING_PODCAST_MONEY": "off"})
        self.assertEqual(reason, "podcast_kill_switch")


class GenreReplacement(unittest.TestCase):
    def rows(self, genre, views, age_h=96, n=3):
        return [{"content_type": genre, "published_at": NOON - age_h * 3600,
                 "views": views, "likes": views // 20, "comments": 1}
                for _ in range(n)]

    def test_insufficient_data_when_genre_only_fell_back(self):
        # Only Shark actuals exist (Beast/podcast fell back): no swap.
        decision = ct.daily_genre_replacement(
            ct.TYPES, self.rows(ct.SHARK_VERDICT, 500),
            [{"genre": "NEW_GENRE", "researched": True,
              "source_ready": True, "evidence": "trend notes"}], NOON)
        self.assertEqual(decision["action"], "keep")
        self.assertEqual(decision["reason"], "insufficient_data")

    def test_immature_rows_excluded(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.GUESS_THE_ASK, 100, age_h=10))
        decision = ct.daily_genre_replacement(
            ct.TYPES, rows,
            [{"genre": "NEW_GENRE", "researched": True,
              "source_ready": True, "evidence": "trend notes"}], NOON)
        self.assertEqual(decision["reason"], "insufficient_data")
        self.assertIn(ct.GUESS_THE_ASK, decision["thin_genres"])

    def test_replace_least_with_researched_challenger(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.GUESS_THE_ASK, 100))
        decision = ct.daily_genre_replacement(
            ct.TYPES, rows,
            [{"genre": "UNRESEARCHED", "researched": False,
              "source_ready": True, "evidence": "x"},
             {"genre": "NO_EVIDENCE", "researched": True,
              "source_ready": True},
             {"genre": "GUESS_THE_ASK", "researched": True,
              "source_ready": True, "evidence": "promoted record",
              "status": "promoted_to_active_2026-12-31"},
             {"genre": "NEW_GENRE", "researched": True,
              "source_ready": True, "evidence": "trend notes",
              "replaces": ct.GUESS_THE_ASK}], NOON)
        self.assertEqual(decision["action"], "replace")
        self.assertEqual(decision["out_genre"], ct.GUESS_THE_ASK)
        self.assertEqual(decision["in_genre"], "NEW_GENRE")
        self.assertEqual(decision["replaces_hint"], ct.GUESS_THE_ASK)
        self.assertEqual(len(decision["new_active"]), 3)

    def test_no_challenger_keeps_genres(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.GUESS_THE_ASK, 100))
        decision = ct.daily_genre_replacement(ct.TYPES, rows, [], NOON)
        self.assertEqual(decision["reason"], "no_researched_challenger")
        # Researched + source-ready but no evidence is not a challenger.
        decision = ct.daily_genre_replacement(
            ct.TYPES, rows,
            [{"genre": "NEW_GENRE", "researched": True,
              "source_ready": True}], NOON)
        self.assertEqual(decision["reason"], "no_researched_challenger")


class GuessTheAsk(unittest.TestCase):
    def test_parse_ask_shapes(self):
        ask = ct.parse_ask("Entrepreneur Asks For $500K For 10% | Shark Tank")
        self.assertEqual(ask["value"], 500000)
        self.assertEqual(ask["ask_str"], "$500K")
        self.assertEqual(ask["pct_str"], "10")
        self.assertEqual(ask["basis"], "money_for_pct")
        ask = ct.parse_ask("She is asking for $250,000 for 15% of the company")
        self.assertEqual(ask["value"], 250000)
        self.assertEqual(ask["pct_str"], "15")
        ask = ct.parse_ask("Seeking $1.2 million investment")
        self.assertEqual(ask["value"], 1200000)
        self.assertIsNone(ask["pct_str"])

    def test_parse_ask_rejects_non_ask_money(self):
        # Sales / valuation / counter-offer money is not an ask.
        self.assertIsNone(ct.parse_ask("They made $2M in sales last year"))
        self.assertIsNone(ct.parse_ask("A $10M valuation shocks the Sharks"))
        self.assertIsNone(ct.parse_ask("No numbers in this pitch at all"))
        self.assertIsNone(ct.parse_ask("Asking for $500 for 50%"))  # too small

    def test_options_one_real_two_decoys_deterministic(self):
        opts = ct.guess_options(500000, seed_key="vid|part1|1")
        self.assertEqual([o["letter"] for o in opts], ["A", "B", "C"])
        correct = [o for o in opts if o["is_correct"]]
        self.assertEqual(len(correct), 1)
        self.assertEqual(correct[0]["value"], 500000)
        values = [o["value"] for o in opts]
        self.assertEqual(len(set(values)), 3)
        self.assertEqual(opts, ct.guess_options(500000, seed_key="vid|part1|1"))

    def test_correct_letter_varies_by_seed(self):
        letters = {next(o["letter"] for o in
                        ct.guess_options(500000, seed_key=f"seed{i}")
                        if o["is_correct"]) for i in range(30)}
        self.assertGreater(len(letters), 1)

    def test_overlay_masks_and_reveals(self):
        plan, why = ct.guess_overlay(
            "Founder asks for $500K for 10%", "A bold pitch",
            seed_key="vid|part1|1", env={})
        self.assertIsNone(why)
        self.assertIn("$???", plan["banner_hook"])
        self.assertNotIn("500", plan["banner_hook"])
        self.assertIn("10%", plan["banner_hook"])
        options_line = plan["scoreboard_cells"][0][1]
        for opt in plan["options"]:
            self.assertIn(f"{opt['letter']} {opt['amount_str']}", options_line)
        self.assertIn("COMMENT A, B OR C", plan["scoreboard_cells"][1][1])
        reveal = plan["scoreboard_cells"][2][1]
        self.assertIn(plan["correct_letter"], reveal)
        self.assertIn("$500K", reveal)
        self.assertLessEqual(len(plan["verdict_text"]), 64)
        self.assertIn("$500K", plan["verdict_text"])
        self.assertIn("comment A", plan["caption_prompt"])
        self.assertEqual(plan["variant"], "guess_the_ask_v1")
        for cell in plan["scoreboard_cells"]:
            self.assertLessEqual(len(cell[1]), 72)

    def test_overlay_fallbacks(self):
        plan, why = ct.guess_overlay("A nice pitch", "no numbers", env={})
        self.assertIsNone(plan)
        self.assertEqual(why, "ask_unparseable")
        plan, why = ct.guess_overlay(
            "Asks for $500K for 10%", "",
            env={"RANKING_GUESS_THE_ASK": "off"})
        self.assertIsNone(plan)
        self.assertEqual(why, "guess_the_ask_kill_switch")

    def test_mask_money(self):
        self.assertEqual(
            ct.mask_money("Asks for $500K for 10% after $2M sales"),
            "Asks for $??? for 10% after $??? sales")

    def test_guess_claim_blocks_shark_overlap(self):
        with tempfile.TemporaryDirectory() as root:
            key, _ = ct.claim_segment(root, ct.GUESS_THE_ASK, "v1", 10, 68)
            self.assertTrue(key)
            key2, block = ct.claim_segment(
                root, ct.SHARK_VERDICT, "v1", 20, 78)
            self.assertIsNone(key2)
            self.assertIn("overlaps_claim", block)

    def test_tag_block_guess(self):
        tag = ct.tag_block(ct.GUESS_THE_ASK, ct.GUESS_THE_ASK, layout="bands")
        self.assertEqual(tag["variant"], "guess_the_ask_v1")
        tag = ct.tag_block(ct.GUESS_THE_ASK, ct.SHARK_VERDICT,
                           fallback_reason="ask_unparseable")
        self.assertEqual(tag["content_type"], ct.SHARK_VERDICT)
        self.assertEqual(tag["intended_type"], ct.GUESS_THE_ASK)


class ConfigAndWiring(unittest.TestCase):
    ROOT = os.path.join(os.path.dirname(__file__), "..")

    def test_genre_rotation_config(self):
        import json
        with open(os.path.join(self.ROOT, "config", "genre_rotation.json"),
                  encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["active_genres"], list(ct.TYPES))
        self.assertNotIn(ct.PODCAST_MONEY, cfg["active_genres"])
        entry = cfg["challenger_queue"][0]
        self.assertEqual(entry["genre"], ct.GUESS_THE_ASK)
        self.assertTrue(entry["researched"] and entry["source_ready"])
        self.assertTrue(entry["evidence"])
        self.assertIn("insufficient_data", cfg["honest_state_2026-12-31"])

    def test_experiments_mirror(self):
        import json
        with open(os.path.join(self.ROOT, "config", "experiments.json"),
                  encoding="utf-8") as fh:
            cfg = json.load(fh)["content_types"]
        self.assertEqual(cfg["types"], list(ct.TYPES))
        self.assertEqual(cfg["base_pattern"], list(ct.BASE_PATTERN))
        self.assertIn("RANKING_GUESS_THE_ASK=off", cfg["kill_switches"])

    def test_rank_autopost_wiring(self):
        with open(os.path.join(self.ROOT, "tools", "rank_autopost.py"),
                  encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("content_types.guess_overlay", src)
        self.assertIn("--scoreboard-cells", src)
        self.assertIn("guess_the_ask_genre_precedence", src)
        self.assertIn("no_beast_source_in_ranking_shorts", src)


if __name__ == "__main__":
    unittest.main()
