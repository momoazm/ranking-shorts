"""Offline tests for tools/content_types.py (staged 2026-12-30).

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

    def test_kill_switch_and_override(self):
        self.assertEqual(ct.intended_type(
            {"RANKING_CONTENT_TYPES": "off"}, NOON, 3), ct.SHARK_VERDICT)
        self.assertEqual(ct.intended_type(
            {"RANKING_CONTENT_TYPE_OVERRIDE": "PODCAST_MONEY"}, NOON, 0),
            ct.PODCAST_MONEY)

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


if __name__ == "__main__":
    unittest.main()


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
              "source_ready": True}], NOON)
        self.assertEqual(decision["action"], "keep")
        self.assertEqual(decision["reason"], "insufficient_data")

    def test_immature_rows_excluded(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.PODCAST_MONEY, 100, age_h=10))
        decision = ct.daily_genre_replacement(
            ct.TYPES, rows,
            [{"genre": "NEW_GENRE", "researched": True,
              "source_ready": True}], NOON)
        self.assertEqual(decision["reason"], "insufficient_data")
        self.assertIn(ct.PODCAST_MONEY, decision["thin_genres"])

    def test_replace_least_with_researched_challenger(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.PODCAST_MONEY, 100))
        decision = ct.daily_genre_replacement(
            ct.TYPES, rows,
            [{"genre": "UNRESEARCHED", "researched": False,
              "source_ready": True},
             {"genre": "NEW_GENRE", "researched": True,
              "source_ready": True}], NOON)
        self.assertEqual(decision["action"], "replace")
        self.assertEqual(decision["out_genre"], ct.PODCAST_MONEY)
        self.assertEqual(decision["in_genre"], "NEW_GENRE")
        self.assertEqual(len(decision["new_active"]), 3)

    def test_no_challenger_keeps_genres(self):
        rows = (self.rows(ct.SHARK_VERDICT, 500)
                + self.rows(ct.BEAST_GUESS, 900)
                + self.rows(ct.PODCAST_MONEY, 100))
        decision = ct.daily_genre_replacement(ct.TYPES, rows, [], NOON)
        self.assertEqual(decision["reason"], "no_researched_challenger")
