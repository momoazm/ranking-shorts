"""Autonomous orchestrator for #5->#1 RANKING Shorts built from real YouTube clips.

Pipeline (each step = one tool, cwd = project root):
  rank_topic -> find_ranking_clips -> rank_clips -> build_ranking_video -> build_captions
  -> deliver (email / export / youtube).

Auto-picks a trending topic, pulls candidate clips via yt-dlp (no API quota), the LLM ranks the
best 5 with commentary, then they're trimmed, captioned with a countdown overlay, narrated, and
delivered. Same safety/daily-cap conventions as autopost.py.

Usage:
    python tools/rank_autopost.py [--no-upload] [--niche "..."] [--platforms youtube,instagram,tiktok,email]
        [--privacy public] [--max-videos 6] [--keep-tmp]
"""
import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from _common import emit, load_env, log_ig_post

import content_types
import daily_tests

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".tmp"
PY = sys.executable

TOPIC = ".tmp/rank_topic.json"
CANDS = ".tmp/rank_candidates.json"
RANKED = ".tmp/ranked.json"
FINAL = ".tmp/final.mp4"
REVIEW_MANIFEST = ".tmp/review_manifest.json"
RANK_STORY = ".tmp/rank_story.json"
CAPMETA = ".tmp/captions_meta.json"
DAILY_COUNT = ".tmp/daily_count.json"
FORMAT_STATE = "state/format_experiment.json"
# Genre-aware caption CORE (R3): the generic ranking CORE (#ranking #top5 #countdown
# #funnyfails #fails) fills Instagram's 5-hashtag cap BEFORE any sharktank story tag on a
# pitch-show post. build_captions.py takes this via --core; when it is not passed the
# generic CORE keeps its historic behaviour for the streamer/ranking genres.
SHARKTANK_CORE = "sharktank startup investment business pitch"

# Every network- or media-heavy child must have a bounded wall-clock budget.  Without this,
# yt-dlp or a public host can leave the Actions job "in progress" until the workflow's much
# larger job timeout, which looks like a silent upload stall and blocks the next scheduled run.
TOOL_TIMEOUTS = {
    "rank_topic.py": 120,
    "find_streamer_clips.py": 240,
    "find_sharktank_parts.py": 300,
    "find_ranking_clips.py": 240,
    "find_worldcup_clips.py": 240,
    "rank_clips.py": 180,
    "refine_title.py": 120,
    "build_music.py": 120,
    "fetch_trending_music.py": 180,
    "build_ranking_video.py": 900,
    # A full-episode source is ~10 min of video instead of a 15s Short: the download budget
    # itself can be 600s, so the wrapper ceiling must clear that plus render + overlay burn.
    "build_clip.py": 1500,
    "prepare_upload_media.py": 240,
    "build_captions.py": 180,
    "host_public.py": 240,
    "upload_youtube.py": 360,
    # Instagram's first transcode can fail and self-retry for minutes; upload_instagram polls
    # 420s by default, so this ceiling must clear that poll plus the create-call backoff.
    "upload_instagram.py": 780,
    "upload_tiktok.py": 360,
    "email_video.py": 300,
    "export_local.py": 180,
}


def run_tool_safe(name, args, timeout=None):
    """Run one tool and return (json_or_None, error_or_None).

    `timeout` overrides TOOL_TIMEOUTS for callers on a shared budget (the Shark Tank batch
    must be able to stop one slow part from eating the whole run's wall clock).
    """
    if not timeout:
        timeout = TOOL_TIMEOUTS.get(name, 300)
    try:
        proc = subprocess.run([PY, f"tools/{name}", *args], cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"{name} timed out after {timeout}s"
    out = (proc.stdout or "").strip()
    data = None
    if out:
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            i, j = out.find("{"), out.rfind("}")
            if i != -1 and j > i:
                try:
                    data = json.loads(out[i:j + 1])
                except json.JSONDecodeError:
                    data = None
    if data is None:
        return None, f"{name} did not return JSON (exit {proc.returncode}). stderr:\n{(proc.stderr or '')[-500:]}"
    if proc.returncode != 0 or "error" in data:
        msg = data.get("error", out[-300:])
        # Surface the tool's stderr tail: download route logs ([download] ...) live
        # there and were previously discarded, leaving only a masked final error.
        stderr_tail = (proc.stderr or "").strip()[-1500:]
        if stderr_tail:
            print(f"[{name} stderr]\n{stderr_tail}", file=sys.stderr, flush=True)
            msg += " | stderr tail: " + stderr_tail[-600:]
        if data.get("reasons"):                       # surface per-item diagnostics (e.g. why clips failed)
            msg += " | reasons: " + "; ".join(str(r) for r in data["reasons"][:5])
        return data, f"{name} failed: {msg}"
    return data, None


def run_tool(name, args):
    data, err = run_tool_safe(name, args)
    if err:
        raise RuntimeError(err)
    return data


def load_json(path):
    try:
        with open(ROOT / path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def _is_streamer_source_starvation(error):
    """Recognize a failed build caused by too few downloadable streamer clips."""
    text = str(error or "").lower()
    return "usable clips" in text and "need >=5" in text


def _is_streamer_clip_download_failure(error):
    """Recognize a standalone source fetch failure without masking render/config errors."""
    text = str(error or "").lower()
    return "build_clip.py failed: download failed" in text or "yt-dlp" in text and "download" in text


# Titles that get the post itself removed: a 2026-09-20 live run proved YouTube pulls
# the upload within minutes (and Instagram refuses processing) when the title frames
# real-person violence ("assaults granny"). Screen BEFORE spending render/upload budget.
# Narrow by design: gaming hyperbole (kill feed, "I'm dead", knife/gun props) is NOT here.
UNSAFE_TITLE_RE = re.compile(
    r"\b(?:assault(?:s|ed|ing)?|murder(?:s|ed|ing)?|rape[sd]?|kidnap(?:s|ped|ping)?|"
    r"tortur(?:e|ed|ing)|suicid(?:e|al)|behead(?:s|ed|ing)?|strangl(?:e|es|ed|ing)?|"
    r"molest(?:s|ed|ing)?|stab(?:b)?(?:s|ed|ing)?|lynch(?:es|ed|ing)?|massacre[sd]?|"
    r"abduct(?:s|ed|ing)?|porn|hentai|nude|naked|erotic|bestiality|sex\s*tape)\b",
    re.IGNORECASE,
)


def _title_flag(text):
    m = UNSAFE_TITLE_RE.search(str(text or ""))
    return m.group(0).lower() if m else None


# Short show tag for the posted title. The tag rides in the PART LABEL (appended after
# clean_title), so it no longer eats the hook's 62-char budget -- but it still shares the
# 100-char YouTube title with the hook and the "(Part i/N)" label, so keep it <=14 chars:
# 62 hook + 16 label + 14 tag stays under the cap, and the unknown-channel fallback below
# truncates to the same 14. The full channel name still lands in the description.
SHOW_TAG_BY_HANDLE = {
    "sharktankglobal": "Shark Tank",
    "dragonsdenglobal": "Dragons' Den",
    "sharktankaustralia": "Shark Tank AU",
    "dragonsdencanada": "Dragons Den CA",
}


def show_tag(entry):
    """Brand the title with the show, short enough to leave the hook intact."""
    feed = str((entry or {}).get("source_feed") or "")
    handle = feed.split("/@")[-1].split("/")[0].lower() if "/@" in feed else ""
    tag = SHOW_TAG_BY_HANDLE.get(handle)
    if tag:
        return tag
    channel = str((entry or {}).get("channel") or "Shark Tank").strip()
    return channel if len(channel) <= 14 else channel[:14].rstrip()


def _words(text):
    return set(re.findall(r"[a-z0-9']+", str(text or "").lower()))


def source_hook(entry):
    """Pick the hook segment out of a '|'-separated source title.

    Pitch feeds publish the segments in both orders -- "Hook | Show | Show" (Shark Tank
    Global, Dragons' Den) and "Show | Hook" (Shark Tank Australia). clean_title() keeps
    only the FIRST segment and only appends the second when it contains a digit, so on the
    second shape it returns the bare show name and the hook is lost entirely (run
    37117676301 burned "Shark Tank Australia (Part 1/8) | Shark Tank AU" with no hook).
    Segments that are nothing but the show/channel name are dropped, then the longest
    remaining segment -- the descriptive hook -- wins.
    """
    raw = str((entry or {}).get("source_title") or "")
    if not raw:
        # entry["title"] already carries "(Part i/N)"; the label is appended again later.
        raw = re.sub(r"\s*\(Part \d+/\d+\)\s*$", "", str((entry or {}).get("title") or ""))
    segs = [re.sub(r"\s+", " ", s).strip() for s in raw.split("|") if s.strip()]
    if len(segs) < 2:
        return raw.strip()
    show = _words((entry or {}).get("channel")) | _words(show_tag(entry))
    kept = [s for s in segs if _words(s) and not _words(s) <= show]
    hook = max(kept or segs, key=len)
    if len(hook) > 62:
        # clean_title would word-cut at 62, which can strand a clause ("...Only A"). Prefer a
        # real sentence stop inside the window so the card ends on a whole thought.
        stops = [m.end() for m in re.finditer(r"[.!?…][\"'”’)]?\s+", hook)]
        clause = max((s for s in stops if 36 <= s <= 76), default=0)
        hook = hook[:clause].rstrip() if clause else hook[:62].rsplit(" ", 1)[0].strip()
    return hook


def _no_source_payload(source, requested_genre, detail, candidate_count=None, policy="streamer-only"):
    payload = {"status": "no_source", "content_policy": policy,
               "source_mode": source, "requested_genre": requested_genre,
               "detail": str(detail)}
    if candidate_count is not None:
        payload["candidate_count"] = int(candidate_count)
    return payload


# Kept as the old name so any caller/log grep that looks for it still resolves.
_streamer_no_source_payload = _no_source_payload


HISTORY = "state/used_clips.json"


def record_used(ranked_path, selected_format="ranking", posted=None):
    """Remember only sources that actually went into this format's video.

    Standalone records the entry that was ACTUALLY posted (rank fallback / Shark-Tank
    video retry), never a blind rank-#1 lookup -- otherwise the posted part would be
    re-offered by the finder on the next run while an unposted rank-#1 is burned.
    """
    if selected_format == "standalone" and posted and posted.get("id"):
        entries = [posted]
    else:
        ranked = load_json(ranked_path)
        entries = (ranked or {}).get("entries", [])
        if selected_format == "standalone":
            entries = [e for e in entries if e.get("rank") == 1][:1]
    ids = [e.get("id") for e in entries if e and e.get("id")]
    record_used_ids(ids)


def record_used_ids(ids):
    """Append one or more source ids to the shared ledger (used by the Shark Tank batch).

    Called IMMEDIATELY after each successful part publish, not once at the end of the run:
    a later part's failure must never roll back an earlier part's success.
    """
    ids = [str(i) for i in (ids or []) if i]
    if not ids:
        return
    prev = (load_json(HISTORY) or {}).get("used", [])
    merged = list(dict.fromkeys(list(prev) + ids))[-1000:]   # most recent 1000, de-duped
    (ROOT / "state").mkdir(exist_ok=True)
    with open(ROOT / HISTORY, "w", encoding="utf-8") as f:
        json.dump({"used": merged}, f)


# --- Shark Tank batch state ---------------------------------------------------------------
# The ledger above and the in-progress queue used to live ONLY in the Actions cache, whose
# post-step is success-gated: a run that posted a part and then failed Instagram rolled both
# files back, so the same part retried forever (Part 2/8 failed 5+ times on 2026-10-20/21).
# These files are committed by the workflow's always() step and are the authoritative copy.
SHARKTANK_ATTEMPTS = "state/sharktank_attempts.json"
SHARKTANK_DAILY = "state/sharktank_daily.json"
SHARKTANK_ATTEMPT_WINDOW_SEC = 7 * 24 * 3600   # a strike lapses after a week
SHARKTANK_DEAD_STRIKES = 3                     # 3 failed attempts -> skip this part for now
SHARKTANK_ATTEMPT_RETENTION_SEC = 30 * 24 * 3600


def _env_float(name, default):
    try:
        raw = os.environ.get(name)
        return float(raw) if raw not in (None, "") else float(default)
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    try:
        raw = os.environ.get(name)
        return int(float(raw)) if raw not in (None, "") else int(default)
    except (TypeError, ValueError):
        return int(default)


def _atomic_json(path, data):
    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=True)
    os.replace(temp, target)


def load_part_attempts(path=None):
    data = load_json(path or SHARKTANK_ATTEMPTS) or {}
    parts = data.get("parts") if isinstance(data, dict) else {}
    return parts if isinstance(parts, dict) else {}


def part_strikes(part_id, attempts=None, now=None):
    """Strikes still inside the demotion window (0 when healthy or expired)."""
    record = (attempts if attempts is not None else load_part_attempts()).get(part_id)
    if not isinstance(record, dict):
        return 0
    try:
        count = int(record.get("count") or 0)
        last = float(record.get("last_at") or 0)
    except (TypeError, ValueError):
        return 0
    if (now if now is not None else time.time()) - last > SHARKTANK_ATTEMPT_WINDOW_SEC:
        return 0
    return count


def record_part_attempt(part_id, ok=False, reason=None, path=None):
    """Record a per-PART strike (never a whole-episode strike); success clears it.

    A part that keeps failing (bad slice, renderer hiccup) is skipped for the run instead of
    blocking the rest of the episode. It is never deleted, and the strike lapses in 7 days.
    """
    if not part_id:
        return
    target = path or SHARKTANK_ATTEMPTS
    try:
        parts = dict(load_part_attempts(target))
        now = time.time()
        if ok:
            parts.pop(part_id, None)
        else:
            current = parts.get(part_id) if isinstance(parts.get(part_id), dict) else {}
            try:
                previous = int(current.get("count") or 0)
                last = float(current.get("last_at") or 0)
            except (TypeError, ValueError):
                previous, last = 0, 0.0
            if now - last > SHARKTANK_ATTEMPT_WINDOW_SEC:
                previous = 0
            parts[part_id] = {"count": previous + 1, "last_at": now,
                              "reason": str(reason or "")[:200]}
        cutoff = now - SHARKTANK_ATTEMPT_RETENTION_SEC
        parts = {pid: rec for pid, rec in parts.items()
                 if isinstance(rec, dict) and float(rec.get("last_at") or 0) >= cutoff}
        _atomic_json(target, {"parts": parts})
    except Exception as exc:        # pragma: no cover - defensive
        print(f"::warning::could not record shark tank part attempt: {exc}", file=sys.stderr)


def recent_post_times(hours=24):
    data = load_json(SHARKTANK_DAILY) or {}
    cutoff = time.time() - hours * 3600
    out = []
    for value in (data.get("posts") if isinstance(data, dict) else []) or []:
        try:
            stamp = float(value)
        except (TypeError, ValueError):
            continue
        if stamp >= cutoff:
            out.append(stamp)
    return out


def record_post_time():
    times = recent_post_times(24) + [time.time()]
    _atomic_json(SHARKTANK_DAILY, {"posts": sorted(times)[-400:]})


def sharktank_daily_max():
    """Max parts per rolling 24h (2026-12-27 pacing: 30 posts/2.4d, 11/30 zero-view).

    Default 6/day (2026-12-30 rule: 3 genres x 2 posts/day; the workflow
    cron already has 6 slots and the >=3h gap below is unchanged, so posts
    stay spaced). SHARKTANK_DAILY_MAX=4 reverts to the 2026-12-27 pacing
    instantly if zero-view rate climbs. Reversible config, no code edit.
    """
    return max(1, _env_int("SHARKTANK_DAILY_MAX", 6))


def sharktank_min_gap_sec():
    """Min seconds between two published parts (default 3h; 0 disables spacing)."""
    return max(0.0, _env_float("SHARKTANK_MIN_GAP_SEC", 3 * 3600.0))


def pacing_decision(now, post_times, daily_max=None, min_gap_sec=None):
    """Pure pacing gate -> (allowed, reason, next_eligible_epoch_or_None, used_24h).

    Cap is rolling-24h (matches state/sharktank_daily.json); spacing is measured
    from the most recent publish, including one earlier in the same run, so a
    batch can no longer burst 4 parts in minutes. reason: ok|daily_cap|spacing.
    """
    daily_max = sharktank_daily_max() if daily_max is None else int(daily_max)
    min_gap_sec = sharktank_min_gap_sec() if min_gap_sec is None else float(min_gap_sec)
    recent = sorted(t for t in (post_times or []) if now - 24 * 3600 <= t <= now + 60)
    if len(recent) >= daily_max:
        return False, "daily_cap", recent[0] + 24 * 3600, len(recent)
    if min_gap_sec > 0 and recent and now - recent[-1] < min_gap_sec:
        return False, "spacing", recent[-1] + min_gap_sec, len(recent)
    return True, "ok", None, len(recent)


# --- Dedupe guard (2026-12-27: duplicate Part 9 posted, 0 views) -----------------
# The published ledger is state/used_clips.json; a part id is "<video_id>#<index>",
# so id == part_id+source. Check BOTH the raw id and the reconstructed key so a
# finder id-format drift cannot re-offer a live part.
def load_used_ids(path=None):
    data = load_json(path or HISTORY) or {}
    used = data.get("used") if isinstance(data, dict) else []
    return {str(u) for u in (used or []) if u}


def part_dedupe_keys(part):
    keys = set()
    if part.get("id"):
        keys.add(str(part["id"]))
    if part.get("video_id") and part.get("part_index") is not None:
        keys.add(f"{part['video_id']}#{part['part_index']}")
    return keys


def is_already_published(part, used_ids=None):
    used = load_used_ids() if used_ids is None else {str(u) for u in used_ids}
    return bool(part_dedupe_keys(part) & used)


# --- Hook A/B by part parity (2026-12-27) ----------------------------------------
# Odd part = A "superlative" first-frame hook; even part = B control (existing
# title_part hook). BOTH arms get the verdict/deal-math lower-third (final 5s,
# build_clip --verdict-text) and the arguable caption prompt, so the only
# difference measured is the hook style. Variant is logged per post
# (log_context.hook_variant + batch record) for zero-rate/median/comments.
# RANKING_HOOK_AB=off restores the legacy hook with no verdict/prompt.
_MONEY_RE = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KMB]|million|billion|thousand)?", re.I)
_PCT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")
_SUPERLATIVES = ("WORST PITCH EVER?", "CRAZIEST ASK EVER?", "BOLDEST PITCH EVER?",
                 "RISKIEST DEAL EVER?")
_CAPTION_PROMPTS = ("Would you take this deal, or walk away?",
                    "Team founder or team sharks?",
                    "What % would YOU give up for this money?",
                    "Deal or no deal - and why?")


def _money_value(text):
    m = _MONEY_RE.search(str(text or ""))
    if not m:
        return None, None
    value = float(m.group(1).replace(",", ""))
    mult = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6,
            "b": 1e9, "billion": 1e9}.get((m.group(2) or "").lower(), 1.0)
    return value * mult, m.group(0).replace(" ", "").upper()


def _fmt_money(value):
    if value >= 1e6:
        return f"${value / 1e6:.2f}".rstrip("0").rstrip(".") + "M"
    if value >= 1e3:
        return f"${value / 1e3:.0f}K"
    return f"${value:.0f}"


def choose_hook_variant(part):
    """'superlative_a' (odd part) | 'control_b' (even) | 'legacy' (A/B off)."""
    if os.environ.get("RANKING_HOOK_AB", "on").strip().lower() in ("off", "0", "false"):
        return "legacy"
    try:
        index = int(part.get("part_index") or 1)
    except (TypeError, ValueError):
        index = 1
    return "superlative_a" if index % 2 == 1 else "control_b"


def superlative_hook(part, title="", hook=""):
    """Deterministic question-form superlative; money/pct stakes when present."""
    text = f"{title} {hook}"
    _value, money = _money_value(text)
    pct = _PCT_RE.search(text)
    if money and pct:
        return f"{money} FOR {pct.group(1)}%?!"[:32]
    if money:
        return f"{money} FOR THIS?!"[:32]
    try:
        index = int(part.get("part_index") or 1)
    except (TypeError, ValueError):
        index = 1
    return _SUPERLATIVES[(index // 2) % len(_SUPERLATIVES)]


def verdict_text(part, title="", hook=""):
    """Final-5s lower-third: deal-math when the ask is parseable, else verdict Q.

    Never asserts an outcome we do not know (deal/no-deal is the viewer's call).
    """
    text = f"{title} {hook}"
    value, money = _money_value(text)
    pct = _PCT_RE.search(text)
    if value and pct and float(pct.group(1)) > 0:
        valuation = value / (float(pct.group(1)) / 100.0)
        return f"ASK {money} FOR {pct.group(1)}% = {_fmt_money(valuation)} VALUATION"
    if money:
        return f"THE ASK: {money} - DEAL OR NO DEAL?"
    return "VERDICT TIME: DEAL OR NO DEAL?"


def caption_prompt(part):
    try:
        index = int(part.get("part_index") or 1)
    except (TypeError, ValueError):
        index = 1
    return _CAPTION_PROMPTS[(index - 1) % len(_CAPTION_PROMPTS)]


def tts_verdict_enabled():
    """TTS verdict line is flagged OFF by default (RANKING_TTS_VERDICT=1 enables).

    Infra exists (edge-tts in requirements + tools/generate_voiceover.py --text,
    free/keyless) and build_clip can duck-mix it over the final 5s, but a spoken
    line over live pitch dialogue is a creative risk to audition in a no-upload
    run first, not to ship blind on the scheduled path.
    """
    # AI-label gate (2026-12-28): realistic AI voiceover needs Instagram's
    # AI label or the post is recommendation-ineligible; whether Buffer/API
    # can set the label is UNVERIFIED. TTS therefore needs BOTH flags, and
    # RANKING_TTS_AI_LABEL_VERIFIED must stay unset until that route is
    # proven in a no-upload/manual check. Do not enable for a daily test.
    return (os.environ.get("RANKING_TTS_VERDICT", "0").strip().lower() in ("1", "on", "true")
            and os.environ.get("RANKING_TTS_AI_LABEL_VERIFIED", "0").strip().lower()
            in ("1", "on", "true"))


# --- Daily feature tests (2026-12-28, tools/daily_tests.py) -------------------
# One feature per Cairo day (Dec 29-Jan 4 calendar) on test slots, shipped
# stack on champion/control slots (pattern T C C T). Kill switches:
# DAILY_TESTS_ENABLED / _FEATURE / _DISABLED / _ARM_PCT (repo Variables).
# Tagging: treatment block in log_context + batch record + append-only
# state/experiment_ledger.jsonl on publish/ambiguous-adopt.
def daily_treatment(part, now=None):
    """Treatment for this part: slot = parts already published today (Cairo),
    so a failed publish never consumes a slot and arms interleave by day."""
    now = time.time() if now is None else now
    data = load_json(SHARKTANK_DAILY) or {}
    post_times = []
    for value in (data.get("posts") if isinstance(data, dict) else []) or []:
        try:
            post_times.append(float(value))
        except (TypeError, ValueError):
            continue
    slot = daily_tests.slot_index_for(post_times, now)
    return daily_tests.resolve_treatment(
        os.environ, now, slot, source_id=part.get("video_id"),
        part_key=part.get("id"))


def append_experiment_ledger(record, delivery_status, buffer_post_id=None):
    """Ledger row for a published/adopted part. Never raises: a ledger
    failure must not fail or duplicate a publish (warn loudly instead)."""
    try:
        treatment = record.get("treatment") or {}
        row = daily_tests.ledger_row(
            treatment,
            buffer_post_id=buffer_post_id,
            delivery_status=delivery_status,
            published_at=(None if delivery_status == "ambiguous_adopted"
                          else record.get("published_at")),
            source_id=record.get("video_id"),
            source_title=record.get("title"),
            part_id=record.get("id"),
            part_index=record.get("part_index"),
            part_total=record.get("part_total"),
            duration_sec=record.get("duration_sec"),
            co_treatments={
                "layout": record.get("layout"),
                "layout_reason": record.get("layout_reason"),
                "hook_variant": record.get("hook_variant"),
                "overlay_lang": record.get("overlay_lang"),
                # 3-genre rotation tagging (2026-12-30): content_type is
                # the type that ACTUALLY rendered; intended_type +
                # fallback_reason keep fallback slots out of a genre's
                # mature sample for the daily replacement decision.
                "content_type": (record.get("tag") or {}).get("content_type"),
                "intended_type": (record.get("tag") or {}).get("intended_type"),
                "variant": (record.get("tag") or {}).get("variant"),
                "fallback_reason": (record.get("tag") or {}).get("fallback_reason"),
                "claim_key": (record.get("tag") or {}).get("claim_key"),
                # GUESS_THE_ASK audit fields (None on other genres): which
                # letter was correct, so answer-position bias is measurable.
                "guess_correct_letter": (record.get("guess") or {}).get(
                    "correct_letter"),
                "guess_ask": (record.get("guess") or {}).get("ask_str"),
                "cliffhanger_assigned": None,
                "cliffhanger_applied": None,
                "caption_prompt_id": None,
                "hashtag_set": SHARKTANK_TAGS,
                "tts_verdict": bool(record.get("tts_verdict")),
                "stakes_hook_applied": None,
                "caption_style": None,
            },
            render={
                "banner_hook": record.get("banner_hook"),
                "verdict_text": record.get("verdict_text"),
                "caption_prompt": record.get("caption_prompt"),
                "guess_options": (record.get("guess") or {}).get("options"),
                "content_type": (record.get("tag") or {}).get("content_type"),
                "intended_type": (record.get("tag") or {}).get("intended_type"),
                "variant": (record.get("tag") or {}).get("variant"),
                "daily_feature": record.get("daily_feature"),
                "daily_feature_applied": record.get("daily_feature_applied"),
                "daily_feature_skipped": record.get("daily_feature_skipped"),
                "daily_detail": record.get("daily_detail"),
            },
            manual_run=os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
        daily_tests.append_ledger(row, root=ROOT)
        return row
    except Exception as exc:
        print(f"::warning::experiment ledger append failed: {exc}", file=sys.stderr)
        return None


def group_parts_by_video(entries, attempts=None, now=None, dead=SHARKTANK_DEAD_STRIKES):
    """Order the candidate pool into [(video_id, [part entries])] for the batch poster.

    Parts of one upload stay together and in play order; uploads keep the finder's ordering
    (in-progress first, then newest). Parts with `dead` strikes are set aside (not deleted)
    so one bad slice cannot stall the rest of the episode.
    """
    attempts = attempts if attempts is not None else load_part_attempts()
    groups, order = {}, []
    for entry in entries or []:
        if entry.get("content_type") != "sharktank_part":
            continue
        video_id = entry.get("video_id")
        if not video_id or not entry.get("id"):
            continue
        if video_id not in groups:
            groups[video_id] = []
            order.append(video_id)
        groups[video_id].append(entry)
    planned = []
    for video_id in order:
        parts = sorted(groups[video_id],
                       key=lambda e: (e.get("part_index") or 0, e.get("rank") or 0))
        alive = [p for p in parts if part_strikes(p["id"], attempts, now) < dead]
        if alive:
            planned.append((video_id, alive))
    return planned


# --- One finished mp4 -> every platform ---------------------------------------------------
def _is_transcode_failure(text):
    """True when Instagram rejected the URL instead of the pixels.

    Zernio/IG surface this as `progressive_video_not_ready`, `MediaInfoExtractionException`
    ("media info extraction failed") or a bare "could not be processed". Those are download
    problems on the host, so re-hosting the SAME mp4 is the fix; a codec problem cannot reach
    here because prepare_upload_media.py already re-encoded to H.264/AAC.
    """
    low = str(text or "").lower()
    return any(marker in low for marker in (
        "progressive_video_not_ready", "mediainfoextraction", "media info extraction",
        "could not be processed", "not ready for posting", "transcod"))


def _host_video(video_path, exclude=None):
    """Host one file and prove it serves bytes; returns (url, provider, error)."""
    args = ["--video", video_path]
    if exclude:
        args += ["--exclude", exclude]
    data, err = run_tool_safe("host_public.py", args)
    url = (data or {}).get("url")
    if err or not url:
        return None, None, (err or "host_public returned no url")
    return url, (data or {}).get("provider"), None


def deliver_media(video_path, meta, title, platforms, required_platforms, *,
                  privacy="public", tiktok_privacy=None, ib_line="",
                  log_style=None, log_experiment=False, log_context=None,
                  ig_poll_timeout=None, captions_meta=CAPMETA):
    """Publish one finished mp4 and return (delivery, published).

    The file is hosted once for every URL-based platform (the old flow hosted separately for
    YouTube and Instagram, doubling the failure points). Instagram gets ONE retry on a
    DIFFERENT host when its transcoder rejects the URL: every failing part of the 2026-10-20
    episode came from `tmpfiles.org`, while the parts hosted on catbox published fine, so the
    host -- not the render -- is the thing to change.
    """
    delivery = {}
    published = False
    host_url = host_provider = host_error = None
    # Public hosting only for YouTube now: Instagram uploads local bytes
    # directly to Buffer (host failures must not block IG delivery).
    if "youtube" in platforms:
        host_url, host_provider, host_error = _host_video(video_path)
        if host_url:
            delivery["host"] = {"url": host_url, "provider": host_provider}

    if "youtube" in platforms:
        yt = meta.get("youtube") or {}
        if host_error:
            delivery["youtube"] = {"skipped": host_error.splitlines()[0][:140]}
        else:
            m, err = run_tool_safe("upload_youtube.py", [
                "--video-url", host_url,
                "--title", yt.get("title", title),
                "--description", yt.get("description", ""),
                "--tags", ",".join(yt.get("tags", []) or ["shorts"]),
                "--privacy", privacy, "--confirm"])
            ok = not err and (m or {}).get("status") in {"uploaded", "already_published"}
            delivery["youtube"] = (
                {"skipped": err.splitlines()[0][:140],
                 "diagnostics": {k: m.get(k) for k in
                                 ("post_id", "retry_attempted", "ambiguous", "platform_status", "poll_error")
                                 if (m or {}).get(k) not in (None, "", {})}}
                if err else {"url": m.get("url")})
            published = published or ok

    if "instagram" in platforms:
        ig = meta.get("instagram") or {}
        attempts = []
        for attempt in (1, 2):
            ig_args = ["--video-file", video_path,
                       "--caption", ig.get("caption", title), "--confirm"]
            if ig_poll_timeout:
                ig_args += ["--poll-timeout", str(int(ig_poll_timeout))]
            m, err = run_tool_safe("upload_instagram.py", ig_args)
            ok = not err and (m or {}).get("status") in {"uploaded", "already_published"}
            attempts.append({
                "attempt": attempt, "provider": "buffer-direct", "ok": bool(ok),
                "error": (err or "").splitlines()[0][:180] if err else None,
                "post_id": (m or {}).get("post_id") or (m or {}).get("media_id"),
            })
            if ok:
                entry = {"media_id": (m or {}).get("post_id") or (m or {}).get("media_id"),
                         "provider": "buffer-direct"}
                if len(attempts) > 1:
                    entry["attempts"] = attempts
                delivery["instagram"] = entry
                published = True
                if log_style:
                    post_id = entry["media_id"]
                    if post_id:
                        context = {"source": "rank_autopost"}
                        context.update(log_context or {})
                        log_ig_post(post_id, style=log_style, experiment=log_experiment,
                                    context=context)
                break
            # One retry with a fresh Buffer asset on transcode-type rejects;
            # never retry ambiguous/account-level (duplicate/account risk).
            if attempt == 2 or not _is_transcode_failure(err) or \
                    (m or {}).get("ambiguous") or (m or {}).get("account_level"):
                entry = {"skipped": (err or "upload_instagram failed").splitlines()[0][:140],
                         "provider": "buffer-direct",
                         "diagnostics": {k: m.get(k) for k in
                                         ("post_id", "retry_attempted", "ambiguous", "platform_status", "poll_error")
                                         if (m or {}).get(k) not in (None, "", {})}}
                if len(attempts) > 1:
                    entry["attempts"] = attempts
                delivery["instagram"] = entry
                break
            print("::warning::Instagram/Buffer rejected direct upload "
                  f"({str(err).splitlines()[0][:120]}); retrying once with fresh asset",
                  file=sys.stderr)

    if "tiktok" in platforms:
        tt = meta.get("tiktok") or {}
        tt_privacy = tiktok_privacy or ("PUBLIC_TO_EVERYONE" if privacy == "public" else "SELF_ONLY")
        m, err = run_tool_safe("upload_tiktok.py", [
            "--video", video_path,
            "--title", " ".join(x for x in (tt.get("caption", title), ib_line) if x),
            "--privacy", tt_privacy, "--confirm"])
        ok = not err and (m or {}).get("status") in {"uploaded", "already_published"}
        delivery["tiktok"] = ({"skipped": err.splitlines()[0][:140]}
                              if err else {"publish_id": m.get("publish_id")})
        published = published or ok

    if "email" in platforms:
        m, err = run_tool_safe("email_video.py", ["--video", video_path,
                                                  "--captions-meta", captions_meta,
                                                  "--subject", f"Ranking Short: {title}"])
        delivery["email"] = {"skipped": err.splitlines()[0][:140]} if err else {"sent_to": m.get("to")}
    if "export" in platforms:
        m, err = run_tool_safe("export_local.py", ["--video", video_path,
                                                  "--captions-meta", captions_meta,
                                                  "--title", title])
        delivery["export"] = {"error": err.splitlines()[0][:140]} if err else {"folder": m.get("folder")}
    return delivery, published


def _required_failures(delivery, platforms, required_platforms):
    """Required destinations that did not publish (drives partial_upload + exit code)."""
    failures = []
    for platform in sorted(set(required_platforms) & set(platforms)):
        entry = (delivery or {}).get(platform) or {}
        if entry.get("skipped") or entry.get("error"):
            failures.append({"platform": platform,
                             "detail": entry.get("skipped") or entry.get("error"),
                             "ambiguous": bool((entry.get("diagnostics") or {}).get("ambiguous"))})
    return failures


# --- Shark Tank batch poster --------------------------------------------------------------
# One scheduled run posts a BATCH of the remaining parts instead of exactly one: the channel
# has ~8 parts per episode and 6 slots/day, so single-part runs left whole episodes unfinished
# for days while the account looked healthy.
SHARKTANK_BATCH_RESULT = ".tmp/sharktank_batch.json"
SHARKTANK_SCRATCH = ".tmp/sharktank"
SHARKTANK_TAGS = ["sharktank", "sharktankus", "startup", "investment", "shorts"]


def _rel(path):
    """Repo-relative POSIX path for tools (they resolve it against ROOT themselves)."""
    try:
        return Path(path).resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _part_scratch(part):
    video_id = re.sub(r"[^A-Za-z0-9_-]+", "_", str(part.get("video_id") or "video"))
    index = int(part.get("part_index") or 0)
    return ROOT / SHARKTANK_SCRATCH / f"{video_id}_p{index:02d}"


def build_meta_for(title, description, tag_seed, story_path=RANK_STORY, out_path=CAPMETA,
                   core=None):
    """Write one story JSON and let build_captions.py render the per-platform captions."""
    tags = [w for w in "".join(c if c.isalnum() else " " for c in str(title).lower()).split()
            if len(w) > 3]
    target = ROOT / story_path
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8") as handle:
        # No generic filler appended (viral/fyp-style tags hurt classification per 2026
        # research); title words + seeds + build_captions' curated core are the tag pool.
        json.dump({"title": title, "description": description,
                   "tags": (tags + list(tag_seed))[:15]}, handle)
    caption_args = ["--story", story_path, "--out", out_path]
    if core:
        caption_args += ["--core", core]
    _data, err = run_tool_safe("build_captions.py", caption_args)
    return load_json(out_path) or {}, err


def _record_video_download_failure(video_id):
    """Demote a bot-walled upload in the finder's durable queue (never delete its parts)."""
    if not video_id:
        return
    try:
        from find_sharktank_parts import record_download_failure
        record_download_failure(video_id, path=os.environ.get("SHARKTANK_INPROGRESS"))
    except Exception as exc:
        print(f"::warning::could not record shark tank download failure: {exc}", file=sys.stderr)


# --- hybrid layout routing (2026-12-25, ported from clipping-auto) ----------
# Tracked/full-bleed crop stays default; designed bands (whole frame, text
# above/below) only for wide scenes. Ranking has no speaker tracker, so wide
# detection is: explicit focus_mode/layout on the entry, wide-scene title
# keywords, else a deterministic 1-in-5 A/B cohort (same pattern as the
# ranked-format control) so bands can be judged on retention vs crop.
# RANKING_LAYOUT_MODE: auto (default) | off (never bands) | always (test).
_WIDE_KEYWORDS = ("all the sharks", "every shark", "all five sharks",
                  "whole room", "everyone reacts", "group reaction",
                  "the reveal", "big reveal", "full pitch", "entire pitch")


def choose_layout(entry):
    """Return (fit, reason): fit for build_clip.py --fit."""
    mode = os.environ.get("RANKING_LAYOUT_MODE", "auto").strip().lower()
    if mode == "off":
        return "crop", "layout-off"
    if mode == "always":
        return "bands", "layout-always"
    if str(entry.get("focus_mode") or entry.get("layout") or "").lower() in ("wide", "bands"):
        return "bands", "wide-flag"
    title = str(entry.get("source_title") or entry.get("title") or "").lower()
    if any(k in title for k in _WIDE_KEYWORDS):
        return "bands", "wide-keyword"
    key = f"{entry.get('video_id') or entry.get('id') or title}#{entry.get('part_index') or ''}"
    if int(hashlib.md5(key.encode()).hexdigest(), 16) % 5 == 4:
        return "bands", "ab-cohort-1in5"
    return "crop", "default-crop"


def _publish_one_part(part, src, args, platforms, required_platforms, build_timeout=600,
                      tag=None):
    """Transcribe -> title -> build -> prepare -> captions -> publish ONE part.

    Never raises: every failure returns a record so the batch can move on to the next part.
    """
    part_id = part.get("id")
    scratch = _part_scratch(part)
    scratch.mkdir(parents=True, exist_ok=True)
    video_path = scratch / "part.mp4"
    start = float(part.get("start") or 0.0)
    duration = min(float(part.get("duration") or 58.0), 59.0)
    source_title = (part.get("source_title") or part.get("title") or "Shark Tank").strip()
    tag = tag or content_types.tag_block(
        content_types.SHARK_VERDICT, content_types.SHARK_VERDICT)
    record = {"id": part_id, "video_id": part.get("video_id"), "tag": tag,
              "part_index": part.get("part_index"), "part_total": part.get("part_total"),
              "title": source_title}

    # 1) Word timings for the burned captions. A Groq outage degrades to the hook banner; it
    #    never fails the part (a missing caption beats a missing post).
    words_path = scratch / "words.json"
    _w, words_err = run_tool_safe("transcribe_segment.py", [
        "--source", str(src), "--start", f"{start:.3f}", "--duration", f"{duration:.3f}",
        "--out", _rel(words_path)], timeout=300)
    words = None if words_err else _rel(words_path)
    if words_err:
        print(f"::warning::{part_id}: no word timings "
              f"({str(words_err).splitlines()[0][:120]}); banner-only render", file=sys.stderr)

    # 2) Curiosity-gap post title + short banner hook. No "(Part i/N)" in either: the format
    #    that wins on this show is a hook, and the part number belongs in the description.
    title_data = {}
    if words:
        title_out = scratch / "title.json"
        tdata, terr = run_tool_safe("title_part.py", [
            "--transcript", words, "--source-title", source_title,
            "--part", str(part.get("part_index") or 1),
            "--total", str(part.get("part_total") or 1),
            "--out", _rel(title_out)], timeout=180)
        if terr:
            print(f"::warning::{part_id}: title generation failed "
                  f"({str(terr).splitlines()[0][:120]}); using the source hook", file=sys.stderr)
        else:
            title_data = tdata or {}
    post_title = str(title_data.get("title") or "").strip()
    hook = str(title_data.get("hook") or "").strip()
    if not post_title:
        post_title = source_hook(part) or source_title
    hook = hook or post_title
    # Hook A/B (parity): A replaces the first-frame banner with a superlative
    # question; B keeps the title_part hook. Verdict lower-third + caption
    # prompt apply to both arms; legacy (A/B off) keeps the old render exactly.
    hook_variant = choose_hook_variant(part)
    banner_hook = (superlative_hook(part, post_title, hook)
                   if hook_variant == "superlative_a" else hook)
    verdict = "" if hook_variant == "legacy" else verdict_text(part, post_title, hook)
    prompt = "" if hook_variant == "legacy" else caption_prompt(part)
    print(f"[hook] {part_id}: variant={hook_variant} banner={banner_hook!r} "
          f"verdict={verdict!r}", file=sys.stderr)

    # GUESS_THE_ASK genre (2026-12-31): intended slot renders THIS Shark
    # part as a guess game. The ask is parsed from the real title/hook;
    # options derive deterministically from it (content_types.guess_overlay).
    # Unparseable ask or kill switch -> honest SHARK_VERDICT fallback tagged
    # intended_type=GUESS_THE_ASK + fallback_reason; the amount is never
    # fabricated. On a guess render the banner masks the amount and the
    # post title / source title are masked too, so the caption cannot spoil
    # the answer before the final-5s reveal. (Word captions/audio still say
    # the ask when the founder speaks it - that is the footage, not a leak
    # in our overlays.)
    guess_plan = None
    if tag.get("intended_type") == content_types.GUESS_THE_ASK:
        guess_plan, guess_why = content_types.guess_overlay(
            post_title, hook,
            seed_key=f"{part.get('video_id')}|{part_id}|{part.get('part_index')}",
            env=os.environ)
        if guess_plan:
            banner_hook = guess_plan["banner_hook"]
            verdict = guess_plan["verdict_text"]
            prompt = guess_plan["caption_prompt"]
            hook_variant = "guess_the_ask"
            post_title = content_types.mask_money(post_title)
            source_title = content_types.mask_money(source_title)
            hook = content_types.mask_money(hook)
            tag = content_types.tag_block(
                content_types.GUESS_THE_ASK, content_types.GUESS_THE_ASK,
                variant=guess_plan["variant"],
                claim_key=tag.get("claim_key"))
            record["guess"] = {
                "options": [f"{o['letter']} {o['amount_str']}"
                            for o in guess_plan["options"]],
                "correct_letter": guess_plan["correct_letter"],
                "ask_str": guess_plan["ask_str"],
                "pct_str": guess_plan["pct_str"],
                "ask_basis": guess_plan["ask_basis"],
            }
        else:
            tag = content_types.tag_block(
                content_types.GUESS_THE_ASK, content_types.SHARK_VERDICT,
                fallback_reason=guess_why or "ask_unparseable",
                claim_key=tag.get("claim_key"))
        record["tag"] = tag
        print(f"[guess] {part_id}: applied={bool(guess_plan)} "
              f"tag={tag.get('content_type')} "
              f"fallback={tag.get('fallback_reason')}", file=sys.stderr)

    # Daily test assignment + render plan. Control/champion arm = shipped
    # stack untouched. A test feature that cannot apply safely (unparsed
    # ask, spoiler guard, no sourced outcome...) posts control and logs
    # daily_feature_skipped -- it never blocks or degrades the part.
    treatment = daily_treatment(part)
    daily_feature = treatment.get("feature_id")
    daily_applied, daily_skipped, daily_detail = False, None, {}
    render_duration = duration
    extra_build_args = []
    suppress_verdict = False
    overlay_lang = "en"
    arabic_banner_text = ""
    outcome_entry = None
    if guess_plan and treatment.get("arm") == "test":
        # One variable at a time: a GUESS_THE_ASK render already owns the
        # banner/scoreboard/stamp/verdict/caption-prompt surfaces, so the
        # daily feature is skipped (and logged) on guess slots rather than
        # stacking a second overlay experiment on the new genre. Fallback
        # slots (actual SHARK_VERDICT) keep the daily test as normal.
        daily_skipped = "guess_the_ask_genre_precedence"
    elif treatment.get("arm") == "test" and treatment.get("feature_rendered"):
        feat = treatment["feature_rendered"]
        if feat == "st_send_caption":
            if daily_tests.parse_ask(f"{post_title} {hook}")[0]:
                daily_applied = True  # caption stage below
            else:
                daily_skipped = "unparsed_ask"
        elif feat == "st_reaction_open":
            plan, why = daily_tests.reaction_open_plan(duration, post_title, hook)
            if plan:
                daily_applied, daily_detail = True, plan
                render_duration = plan["body_sec"]
                extra_build_args += [
                    "--reaction-open-sec", str(plan["opener_sec"]),
                    "--reaction-tail-start",
                    f"{start + duration - plan['opener_sec']:.3f}"]
            else:
                daily_skipped = why
        elif feat == "st_scoreboard":
            cells = daily_tests.scoreboard_cells(post_title, hook)
            daily_applied, daily_detail = True, {"cells": cells}
            suppress_verdict = True  # scoreboard replaces final-5s verdict
            extra_build_args += ["--scoreboard-cells", json.dumps(cells)]
        elif feat == "st_arabic_verdict":
            # Caption layer always; burned-in Arabic only after font QA.
            daily_applied = True
            overlay_lang = "ar+en"
            _cap, arabic_banner_text, _prompt = daily_tests.arabic_caption(
                "", part.get("part_index"))
            if os.environ.get("RANKING_ARABIC_FONT_VERIFIED", "0") == "1":
                extra_build_args += ["--arabic-banner", arabic_banner_text]
                daily_detail = {"arabic_overlay": True}
            else:
                daily_detail = {"arabic_overlay": False,
                                "arabic_overlay_skipped": "font_unverified"}
        elif feat == "st_over_under":
            stamp, reason = daily_tests.over_under_stamp(post_title, hook)
            if stamp:
                daily_applied = True
                daily_detail = {"stamp": stamp, "stamp_reason": reason}
                extra_build_args += ["--stamp-text", f"{stamp} - {reason}"]
                prompt = f"I stamped this {stamp}. What did I get wrong?"
            else:
                daily_skipped = reason
        elif feat == "st_short_cut":
            word_list = []
            if words:
                try:
                    payload = json.loads((ROOT / words).read_text(encoding="utf-8"))
                    word_list = payload.get("words") if isinstance(payload, dict) else payload
                except (OSError, json.JSONDecodeError):
                    word_list = []
            plan, why = daily_tests.short_cut_plan(word_list, duration)
            if plan:
                daily_applied, daily_detail = True, plan
                extra_build_args += ["--keep-segments", json.dumps(plan["keep"])]
            else:
                daily_skipped = f"short_cut_skipped:{why}"
        elif feat == "st_outcome_card":
            outcomes = []
            try:
                outcomes = json.loads((ROOT / "config" / "outcomes.json")
                                      .read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                outcomes = []
            outcome_entry, why = daily_tests.outcome_for(
                outcomes, source_title, part.get("part_index"),
                part.get("part_total"))
            if outcome_entry:
                daily_applied = True
                daily_detail = {"outcome_source": outcome_entry.get("source"),
                                "outcome_checked": outcome_entry.get("checked")}
                suppress_verdict = True
                extra_build_args += ["--outcome-text",
                                     f"WHERE ARE THEY NOW? {outcome_entry['text']}"]
            else:
                daily_skipped = why
    print(f"[daily-test] {part_id}: feature={daily_feature} "
          f"arm={treatment.get('arm')} slot={treatment.get('slot_index')} "
          f"applied={daily_applied} skipped={daily_skipped}", file=sys.stderr)

    # 3) Render: full-bleed 9:16 crop by default; bands for wide/A-B cohort
    #    (choose_layout). Kinetic banner + word captions either way. One source
    #    download is reused for every part via --source-file (fetch_source.py ran once).
    layout_fit, layout_reason = choose_layout(part)
    print(f"[layout] {part_id}: fit={layout_fit} ({layout_reason})", file=sys.stderr)
    # Optional TTS verdict (flagged off by default): edge-tts via the existing
    # generate_voiceover.py; any failure degrades to the text lower-third only.
    voiceover_path = None
    if verdict and tts_verdict_enabled():
        vo_out = scratch / "verdict.mp3"
        _vo, vo_err = run_tool_safe("generate_voiceover.py", [
            "--text", verdict.replace("=", "equals").title() + ". Deal or no deal?",
            "--engine", "edge", "--out", _rel(vo_out)], timeout=120)
        if vo_err or not vo_out.is_file():
            print(f"::warning::{part_id}: TTS verdict failed "
                  f"({str(vo_err)[:120]}); text lower-third only", file=sys.stderr)
        else:
            voiceover_path = _rel(vo_out)
    build_args = [
        "--url", part.get("url") or "", "--source-file", str(src),
        "--title", banner_hook, "--start", f"{start:.3f}",
        "--max-secs", f"{render_duration:.3f}",
        "--handle", "@itsmomoclips", "--style", "kinetic", "--fit", layout_fit,
        "--cta-text", (guess_plan["cta_text"] if guess_plan
                       else "FOLLOW FOR MORE DEALS"),
        "--out", _rel(video_path)]
    if verdict and not suppress_verdict:
        build_args += ["--verdict-text", verdict, "--verdict-dur", "5"]
    if guess_plan:
        # Existing build_clip surfaces only: scoreboard strip carries the
        # A/B/C options -> comment prompt -> answer; stamp marks the game.
        build_args += ["--scoreboard-cells",
                       json.dumps(guess_plan["scoreboard_cells"]),
                       "--stamp-text", guess_plan["stamp_text"]]
    build_args += extra_build_args
    if voiceover_path:
        build_args += ["--voiceover-file", voiceover_path,
                       "--voiceover-at", f"{max(0.0, duration - 5.0):.3f}"]
    if words:
        build_args += ["--captions", "words", "--words", words]
    else:
        build_args += ["--captions", "off"]
    build, build_err = run_tool_safe("build_clip.py", build_args, timeout=build_timeout)
    if build_err:
        return {**record, "title": post_title, "status": "build_failed",
                "error": str(build_err)[:300]}

    # 4) One delivery encode, so every platform gets the same verified H.264/AAC artifact.
    media, media_err = run_tool_safe("prepare_upload_media.py",
                                     ["--input", _rel(video_path), "--output", _rel(video_path)],
                                     timeout=300)
    if media_err or not (media or {}).get("contract", {}).get("valid"):
        return {**record, "title": post_title, "status": "media_invalid",
                "error": str(media_err or "prepare_upload_media returned no valid contract")[:300]}

    # 5) Captions: the part number and the full-episode link live in the DESCRIPTION.
    part_label = part.get("part_label") or f"(Part {part.get('part_index')}/{part.get('part_total')})"
    description = f"{source_title}\n\n{part_label} of the pitch. Full episode: {part.get('url') or ''}"
    story_path = _rel(scratch / "story.json")
    out_path = _rel(scratch / "captions.json")
    meta, cap_err = build_meta_for(post_title, description, SHARKTANK_TAGS,
                                   story_path=story_path, out_path=out_path,
                                   core=SHARKTANK_CORE)
    if cap_err:
        print(f"::warning::{part_id}: caption build failed ({str(cap_err)[:120]})", file=sys.stderr)
    base_caption = (meta.get("instagram") or {}).get("caption") or description
    if daily_applied and daily_feature == "st_send_caption":
        # Day 1: searchable headline + named send recipient replaces the
        # template caption (prompt + hashtags carried inside).
        sent = daily_tests.send_caption(base_caption, post_title, hook,
                                        part.get("part_index"), prompt)
        if sent:
            meta.setdefault("instagram", {})["caption"] = sent
        else:
            daily_applied, daily_skipped = False, "unparsed_ask"
    elif daily_applied and daily_feature == "st_arabic_verdict":
        cap, _banner, _ar_prompt = daily_tests.arabic_caption(
            base_caption, part.get("part_index"))
        meta.setdefault("instagram", {})["caption"] = cap
        if prompt and prompt not in cap:
            meta["instagram"]["caption"] = f"{cap}\n\n{prompt}"
    else:
        if prompt:
            # Arguable prompt ENDS the Instagram caption (after hashtags) to
            # invite comments; build_captions puts hashtags last.
            if prompt not in base_caption:
                meta.setdefault("instagram", {})["caption"] = \
                    f"{base_caption}\n\n{prompt}"
        if daily_applied and daily_feature == "st_outcome_card" and outcome_entry:
            recap = (f"Save this ranking: {verdict or 'deal or no deal?'} | "
                     f"Part {part.get('part_index')} - full ranking in profile")
            meta.setdefault("instagram", {})["caption"] = \
                f"{meta['instagram'].get('caption') or base_caption}\n\n{recap}"

    # 6) Publish.
    delivery, published = deliver_media(
        _rel(video_path), meta, post_title, platforms, required_platforms,
        privacy=args.privacy, tiktok_privacy=args.tiktok_privacy,
        log_style=f"sharktank-part{part.get('part_index')}",
        log_context={"format": "standalone", "content_policy": "sharktank-only",
                     "content_type": tag.get("content_type"),
                     "intended_type": tag.get("intended_type"),
                     "variant": tag.get("variant"),
                     "fallback_reason": tag.get("fallback_reason"),
                     "claim_key": tag.get("claim_key"),
                     "guess": record.get("guess"),
                     "title_signal_score": part.get("signal_score"),
                     "duration_sec": (media.get("contract") or {}).get("duration_sec"),
                     "style": "kinetic", "layout": build.get("layout") or layout_fit,
                     "layout_reason": layout_reason,
                     "caption_words": build.get("caption_word_count"),
                     "hook_variant": hook_variant, "banner_hook": banner_hook,
                     "verdict_text": verdict or None,
                     "tts_verdict": bool(voiceover_path),
                     "caption_prompt": prompt or None,
                     "daily_test": daily_feature,
                     "daily_test_arm": treatment.get("arm"),
                     "daily_feature_applied": daily_applied,
                     "daily_feature_skipped": daily_skipped,
                     "treatment": treatment,
                     "part_id": part_id, "video_id": part.get("video_id"),
                     "part": f"{part.get('part_index')}/{part.get('part_total')}"},
        ig_poll_timeout=_env_int("SHARKTANK_IG_POLL_TIMEOUT", 900),
        captions_meta=out_path)
    failures = _required_failures(delivery, platforms, required_platforms)
    status = ("published" if published and not failures
              else "partial_upload" if published else "delivery_failed")
    return {**record, "status": status, "title": post_title, "hook": hook,
            "hook_variant": hook_variant, "banner_hook": banner_hook,
            "verdict_text": verdict or None, "caption_prompt": prompt or None,
            "tts_verdict": bool(voiceover_path),
            "title_provider": title_data.get("provider") or "source",
            "style": build.get("style"), "fit": build.get("fit"),
            "layout": build.get("layout") or layout_fit, "layout_reason": layout_reason,
            "tag": {**tag, "layout": build.get("layout") or layout_fit},
            "guess": record.get("guess"),
            "caption_word_count": build.get("caption_word_count"),
            "treatment": treatment, "daily_test": daily_feature,
            "daily_test_arm": treatment.get("arm"),
            "daily_feature_applied": daily_applied,
            "daily_feature_skipped": daily_skipped,
            "daily_detail": daily_detail, "overlay_lang": overlay_lang,
            "duration_sec": build.get("duration_sec"), "byte_size": build.get("byte_size"),
            "video": _rel(video_path), "delivery": delivery,
            "required_delivery_failures": failures}


def _is_account_level_failure(detail):
    """True when Meta will reject every remaining part identically (token,
    permission, or publishing-quota failure) -- stop instead of striking parts."""
    low = str(detail or "").lower()
    return any(marker in low for marker in (
        "ig_access_token/ig_user_id not configured", "access token",
        "session has expired", "does not have permission", "publishing quota",
        "publishing limit", "code=190", "code=10", "code=200", "subcode=2207042"))


def _publish_podcast_one(candidate, claim_key, intended, args, platforms,
                         required_platforms, build_timeout=900):
    """Render + publish ONE claimed PODCAST_MONEY segment.

    The claim was already written by content_types.claim_next_podcast BEFORE
    this is called (anti-duplicate before creating). Reuses the exact Shark
    part machinery: fetch_source -> transcribe_segment (word captions) ->
    build_clip kinetic/crop with verdict card (--verdict-text, final 5s) +
    speaker stamp (--stamp-text) -> prepare_upload_media -> build_meta_for
    -> deliver_media. English only (validated in content_types). Returns a
    record with the same shape _publish_one_part returns, so the batch
    publish/ambiguous/failure bookkeeping is shared. Never raises for
    expected failures.
    """
    overlay = content_types.podcast_overlay(candidate)
    tag = content_types.tag_block(intended, content_types.PODCAST_MONEY,
                                  layout=overlay["layout"],
                                  variant=overlay["variant"],
                                  claim_key=claim_key)
    start = float(candidate["start_sec"])
    duration = float(candidate["duration_sec"])
    record = {"id": candidate.get("id"), "video_id": candidate.get("video_id"),
              "part_index": None, "part_total": None, "tag": tag,
              "title": candidate.get("source_title"),
              "treatment": daily_tests.resolve_treatment(
                  os.environ, time.time(),
                  daily_tests.slot_index_for(recent_post_times(24 * 7),
                                             time.time()),
                  source_id=candidate.get("video_id"),
                  part_key=candidate.get("id"))}
    scratch = ROOT / SHARKTANK_SCRATCH / f"podcast_{candidate.get('id')}"
    scratch.mkdir(parents=True, exist_ok=True)
    src_path = scratch / "source.mp4"
    data, err = run_tool_safe("fetch_source.py", [
        "--url", candidate.get("url") or "", "--out", _rel(src_path),
        "--max-height", "720", "--download-deadline", "660",
        "--download-attempt-timeout", "120"], timeout=900)
    src = (data or {}).get("path") if not err else None
    if not src:
        return {**record, "status": "source_failed",
                "error": str(err or "podcast source download failed")[:300]}
    words_path = scratch / "words.json"
    _w, words_err = run_tool_safe("transcribe_segment.py", [
        "--source", str(src), "--start", f"{start:.3f}",
        "--duration", f"{duration:.3f}", "--out", _rel(words_path)],
        timeout=300)
    words = None if words_err else _rel(words_path)
    video_path = scratch / "part.mp4"
    build_args = [
        "--url", candidate.get("url") or "", "--source-file", str(src),
        "--title", overlay["banner_hook"], "--start", f"{start:.3f}",
        "--max-secs", f"{duration:.3f}", "--handle", "@itsmomoclips",
        "--style", "kinetic", "--fit", overlay["layout"],
        "--cta-text", overlay["cta_text"],
        "--verdict-text", overlay["verdict_text"], "--verdict-dur", "5",
        "--stamp-text", overlay["stamp_text"], "--out", _rel(video_path)]
    build_args += (["--captions", "words", "--words", words] if words
                   else ["--captions", "off"])
    build, build_err = run_tool_safe("build_clip.py", build_args,
                                     timeout=build_timeout)
    if build_err:
        return {**record, "status": "build_failed",
                "error": str(build_err)[:300]}
    media, media_err = run_tool_safe("prepare_upload_media.py", [
        "--input", _rel(video_path), "--output", _rel(video_path)],
        timeout=300)
    if media_err or not (media or {}).get("contract", {}).get("valid"):
        return {**record, "status": "media_invalid",
                "error": str(media_err or "no valid media contract")[:300]}
    description = (f"{candidate.get('source_title')}\n\n"
                   f"Speaker: {candidate.get('speaker')}. "
                   f"Source: {candidate.get('source_credit')} "
                   f"{candidate.get('url') or ''}")
    story_path = _rel(scratch / "story.json")
    out_path = _rel(scratch / "captions.json")
    meta, cap_err = build_meta_for(overlay["banner_hook"].title(), description,
                                   overlay["hashtags"], story_path=story_path,
                                   out_path=out_path,
                                   core=overlay["caption_core"])
    base_caption = (meta.get("instagram") or {}).get("caption") or description
    if overlay["caption_prompt"] not in base_caption:
        meta.setdefault("instagram", {})["caption"] = (
            f"{base_caption}\n\n{overlay['caption_prompt']}")
    delivery, published = deliver_media(
        _rel(video_path), meta, overlay["banner_hook"].title(), platforms,
        required_platforms, privacy=args.privacy,
        tiktok_privacy=args.tiktok_privacy, log_style="podcast-money",
        log_context={"format": "standalone", "content_policy": "podcast-money",
                     "content_type": tag["content_type"],
                     "intended_type": tag["intended_type"],
                     "layout": build.get("layout") or overlay["layout"],
                     "variant": tag["variant"], "claim_key": claim_key,
                     "banner_hook": overlay["banner_hook"],
                     "verdict_text": overlay["verdict_text"],
                     "caption_prompt": overlay["caption_prompt"],
                     "treatment": record["treatment"],
                     "part_id": candidate.get("id"),
                     "video_id": candidate.get("video_id")},
        ig_poll_timeout=_env_int("SHARKTANK_IG_POLL_TIMEOUT", 900),
        captions_meta=out_path)
    failures = _required_failures(delivery, platforms, required_platforms)
    status = ("published" if published and not failures
              else "partial_upload" if published else "delivery_failed")
    return {**record, "status": status,
            "tag": {**tag, "layout": build.get("layout") or overlay["layout"]},
            "banner_hook": overlay["banner_hook"],
            "verdict_text": overlay["verdict_text"],
            "caption_prompt": overlay["caption_prompt"],
            "hook_variant": None, "overlay_lang": "en",
            "daily_test": record["treatment"].get("feature_id"),
            "daily_test_arm": record["treatment"].get("arm"),
            "daily_feature_applied": False, "daily_feature_skipped": None,
            "daily_detail": {}, "duration_sec": build.get("duration_sec"),
            "layout": build.get("layout") or overlay["layout"],
            "layout_reason": "podcast-speaker-crop",
            "video": _rel(video_path), "delivery": delivery,
            "required_delivery_failures": failures}



def run_sharktank_batch(pool, args, platforms, required_platforms, topic):
    """Post a batch of the remaining parts (one source download, then part after part).

    Ordering is the finder's (in-progress episode first); a part with 3 strikes is skipped
    without being deleted, so one bad slice cannot hold the episode. The ledger write happens
    immediately after each successful publish: a later part's failure must never roll an
    earlier part back (the success-gated Actions cache did exactly that and reposted Part 2/8
    for days).
    """
    started = time.time()
    deadline_sec = max(60.0, _env_float("SHARKTANK_BATCH_DEADLINE_SEC", 3300.0)
                       if args.batch_deadline_sec is None else float(args.batch_deadline_sec))
    deadline = started + deadline_sec
    daily_max = sharktank_daily_max()
    min_gap_sec = sharktank_min_gap_sec()
    post_times = recent_post_times(24)
    allowed, pacing_reason, next_eligible, used_24h = pacing_decision(
        time.time(), post_times, daily_max, min_gap_sec)
    budget = max(0, daily_max - used_24h) if allowed else 0
    wanted = int(args.parts_per_run or 0)
    if wanted > 0:
        budget = min(budget, wanted)
    groups = group_parts_by_video(pool)
    # Dedupe guard: a part already in the published ledger is never re-planned,
    # even if the finder re-offers it (duplicate Part 9, 2026-12-27).
    used_ids = load_used_ids()
    candidates = [(video_id, part) for video_id, parts in groups for part in parts]
    skipped_dedupe = [{"id": part.get("id"), "video_id": video_id,
                       "status": "skipped_dedupe"}
                      for video_id, part in candidates
                      if is_already_published(part, used_ids)]
    if skipped_dedupe:
        print(f"::warning::dedupe guard skipped {len(skipped_dedupe)} already-published "
              f"part(s): {[d['id'] for d in skipped_dedupe]}", file=sys.stderr)
    candidates = [(v, part) for v, part in candidates
                  if not is_already_published(part, used_ids)]
    plan = candidates[:budget]

    # Parts the planner set aside for strikes are reported, not silently dropped: the run's
    # artifact must show exactly which part is on probation and why it did not post.
    alive_ids = {p.get("id") for _video, parts in groups for p in parts}
    skipped_strikes = [
        {"id": entry.get("id"), "video_id": entry.get("video_id"),
         "status": "skipped_strikes", "strikes": part_strikes(entry.get("id"))}
        for entry in pool
        if entry.get("content_type") == "sharktank_part" and entry.get("id")
        and entry["id"] not in alive_ids]

    batch = {
        "status": "batch", "format": "standalone", "source_mode": "sharktank",
        "content_policy": "sharktank-only", "video": topic.get("video"),
        "parts_per_run": wanted, "planned": len(plan), "results": [],
        "skipped_strikes": skipped_strikes,
        "skipped_dedupe": skipped_dedupe,
        "daily_max": daily_max, "daily_budget_left": budget,
        "min_gap_sec": min_gap_sec, "pacing_reason": pacing_reason,
        "next_eligible_at": next_eligible, "posts_last_24h": used_24h,
        "post_gap_sec": float(args.part_gap_sec or 0.0), "batch_deadline_sec": deadline_sec,
        "delivery": {}, "elapsed_sec": 0.0,
    }
    # --- 3-genre rotation: 3 genres x 2/day = 6 slots -------------------
    # One intended genre per publish slot, inside the SAME pacing budget
    # (cap 6/day rolling 24h, >=3h gap; pacing_decision above already
    # gated this run). Active from 2026-12-31: SHARK_VERDICT, BEAST_GUESS,
    # GUESS_THE_ASK (PODCAST_MONEY dormant - code/queue kept, out of the
    # rotation; its branch below only runs if explicitly reactivated via
    # RANKING_ACTIVE_GENRES / override with a filled queue).
    # GUESS_THE_ASK renders the Shark part below as a guess game; the
    # actual-vs-fallback decision happens in _publish_one_part once the
    # real ask is parsed from the part's title/hook. BEAST_GUESS has no
    # source pool in this repo yet -> honest Shark fallback, tagged
    # intended_type + fallback_reason (never as the intended genre).
    slot = daily_tests.slot_index_for(post_times, time.time())
    intended = content_types.intended_type(os.environ, time.time(), slot)
    fallback_reason = None
    batch["intended_type"] = intended
    batch["content_slot"] = slot
    batch["active_genres"] = list(content_types.active_genres(os.environ))
    if intended == content_types.PODCAST_MONEY and budget > 0:
        candidate, claim_key, why = content_types.claim_next_podcast(
            ROOT, os.environ, used_ids=used_ids)
        if candidate:
            # Claim already written BEFORE download/render. Publish, then
            # the SAME bookkeeping as a Shark part; pacing (>=3h) means
            # one publish per run either way.
            try:
                record = _publish_podcast_one(
                    candidate, claim_key, intended, args, platforms,
                    required_platforms,
                    build_timeout=min(900, max(180, int(deadline - time.time()))))
            except Exception as exc:
                record = {"id": candidate.get("id"),
                          "video_id": candidate.get("video_id"),
                          "status": "error", "tag": content_types.tag_block(
                              intended, content_types.PODCAST_MONEY,
                              claim_key=claim_key),
                          "error": f"{type(exc).__name__}: {exc}"[:300]}
            batch["results"].append(record)
            ig_diag = (((record.get("delivery") or {}).get("instagram") or {})
                       .get("diagnostics") or {})
            media_id = ((record.get("delivery") or {}).get("instagram")
                        or {}).get("media_id")
            if record.get("status") in {"published", "partial_upload"}:
                record_used_ids([claim_key])
                record_post_time()
                content_types.mark_claim(ROOT, claim_key, "published",
                                         buffer_post_id=media_id)
                append_experiment_ledger(record, "published",
                                         buffer_post_id=media_id)
                batch.update({"published": 1, "status": "uploaded"})
            elif ig_diag.get("ambiguous"):
                record_used_ids([claim_key])
                record_post_time()
                content_types.mark_claim(ROOT, claim_key, "ambiguous_adopted",
                                         buffer_post_id=ig_diag.get("post_id"))
                record["status"] = "ambiguous_adopted"
                append_experiment_ledger(record, "ambiguous_adopted",
                                         buffer_post_id=ig_diag.get("post_id"))
                batch.update({"published": 1, "status": "uploaded"})
            else:
                # Definitive failure: release the claim for a later retry.
                content_types.mark_claim(ROOT, claim_key, "failed")
                batch.update({"published": 0, "status": "delivery_failed",
                              "podcast_error": record.get("error")})
            batch["elapsed_sec"] = round(time.time() - started, 1)
            _atomic_json(SHARKTANK_BATCH_RESULT, batch)
            return batch
        fallback_reason = why or "podcast_unavailable"
    elif intended == content_types.BEAST_GUESS:
        fallback_reason = "no_beast_source_in_ranking_shorts"
    elif intended == content_types.GUESS_THE_ASK:
        fallback_reason = None  # decided per-part in _publish_one_part
    elif intended != content_types.SHARK_VERDICT:
        fallback_reason = f"no_renderer_for_genre:{intended}"
    batch["fallback_reason"] = fallback_reason

    if not plan:
        batch["status"] = ("daily_budget_exhausted" if pacing_reason == "daily_cap"
                           else "spacing_hold" if pacing_reason == "spacing"
                           else "daily_budget_exhausted" if budget <= 0 else "no_parts")
        batch["elapsed_sec"] = round(time.time() - started, 1)
        _atomic_json(SHARKTANK_BATCH_RESULT, batch)
        return batch

    sources, failed_videos = {}, set()
    published_count, last_video, last_record = 0, None, None
    for video_id, part in plan:
        part_id = part.get("id")
        # Re-check both guards at publish time: an earlier part in THIS run (or a
        # concurrent run's ledger commit) may have consumed the slot/part since
        # planning. Spacing/cap block = stop, never sleep hours inside a run.
        if is_already_published(part):
            batch["results"].append({"id": part_id, "video_id": video_id,
                                     "status": "skipped_dedupe"})
            continue
        ok_now, reason_now, next_now, _used_now = pacing_decision(
            time.time(), recent_post_times(24), daily_max, min_gap_sec)
        if not ok_now:
            batch["results"].append({"id": part_id, "video_id": video_id,
                                     "status": f"skipped_{reason_now}",
                                     "next_eligible_at": next_now})
            batch["pacing_reason"] = reason_now
            batch["next_eligible_at"] = next_now
            break
        if video_id in failed_videos:
            batch["results"].append({"id": part_id, "video_id": video_id,
                                     "status": "source_failed"})
            continue
        if time.time() + 120 > deadline:
            batch["results"].append({"id": part_id, "video_id": video_id,
                                     "status": "skipped_deadline"})
            continue
        # Claim BEFORE creating (download/render) for the anchor too:
        # an overlapping segment already claimed/published is skipped,
        # never re-created. Definitive failures below mark it "failed"
        # (reclaimable); published/ambiguous are terminal.
        _start = float(part.get("start") or 0.0)
        _dur = min(float(part.get("duration") or 58.0), 59.0)
        # Claim BEFORE creating, under the intended genre for GUESS_THE_ASK
        # slots (the segment is reserved for the guess render; overlap
        # blocking is type-agnostic, so the same segment can never later
        # post as SHARK_VERDICT either).
        claim_type = (content_types.GUESS_THE_ASK
                      if intended == content_types.GUESS_THE_ASK
                      else content_types.SHARK_VERDICT)
        claim_key, claim_block = content_types.claim_segment(
            ROOT, claim_type, video_id, _start, _start + _dur,
            used_ids=load_used_ids())
        if not claim_key:
            batch["results"].append({"id": part_id, "video_id": video_id,
                                     "status": "skipped_claim",
                                     "claim_block": claim_block})
            continue
        # Provisional tag: _publish_one_part finalizes actual type +
        # fallback_reason for GUESS_THE_ASK once the ask is parsed.
        part_tag = content_types.tag_block(
            intended, claim_type,
            fallback_reason=fallback_reason, claim_key=claim_key)
        gap = float(args.part_gap_sec or 0.0)
        if published_count and gap > 0 and time.time() + gap + 120 <= deadline:
            time.sleep(gap)

        src = sources.get(video_id)
        if src is None:
            (ROOT / SHARKTANK_SCRATCH).mkdir(parents=True, exist_ok=True)
            src_path = ROOT / SHARKTANK_SCRATCH / f"source_{video_id}.mp4"
            data, err = run_tool_safe("fetch_source.py", [
                "--url", part.get("url") or "", "--out", _rel(src_path),
                "--max-height", "720", "--download-deadline", "660",
                "--download-attempt-timeout", "120"],
                timeout=min(900, max(180, int(deadline - time.time()))))
            src = (data or {}).get("path") if not err else None
            if not src:
                content_types.mark_claim(ROOT, claim_key, "failed")
                failed_videos.add(video_id)
                _record_video_download_failure(video_id)
                batch["results"].append({"id": part_id, "video_id": video_id,
                                         "status": "source_failed",
                                         "error": str(err or "source download failed")[:300]})
                continue
            sources[video_id] = src

        remaining = max(180, int(deadline - time.time()))
        try:
            record = _publish_one_part(part, src, args, platforms, required_platforms,
                                       build_timeout=min(900, remaining),
                                       tag=part_tag)
        except Exception as exc:      # one broken part must never abort the batch
            record = {"id": part_id, "video_id": video_id, "status": "error",
                      "tag": part_tag,
                      "error": f"{type(exc).__name__}: {exc}"[:300]}
        batch["results"].append(record)
        if intended == content_types.GUESS_THE_ASK:
            # Surface the per-part actual/fallback decision at batch level.
            batch["fallback_reason"] = (record.get("tag") or {}).get(
                "fallback_reason")
            batch["actual_type"] = (record.get("tag") or {}).get(
                "content_type")
        if record.get("status") in {"published", "partial_upload"}:
            published_count += 1
            # Durability: commit the part the moment it is live, before the next render.
            record_used_ids([part_id])
            record_used_ids([claim_key])
            content_types.mark_claim(
                ROOT, claim_key, "published",
                buffer_post_id=((record.get("delivery") or {})
                                .get("instagram") or {}).get("media_id"))
            record_part_attempt(part_id, ok=True)
            record_post_time()
            append_experiment_ledger(
                record, "published",
                buffer_post_id=((record.get("delivery") or {})
                                .get("instagram") or {}).get("media_id"))
            last_video = record.get("video")
            last_record = record
            batch["delivery"].setdefault("instagram", []).append(
                {"part": record.get("part_index"),
                 "media_id": ((record.get("delivery") or {}).get("instagram") or {}).get("media_id")})
        else:
            # Delivery failures carry their detail in required_delivery_failures;
            # record["error"] alone left the ledger saying only "delivery_failed"
            # while Meta's real error died with the run artifact.
            detail = "; ".join(
                f"{f.get('platform')}: {f.get('detail')}"
                for f in (record.get("required_delivery_failures") or [])
                if isinstance(f, dict))
            ig_diag = (((record.get("delivery") or {}).get("instagram") or {})
                       .get("diagnostics") or {})
            if ig_diag.get("account_level") or _is_account_level_failure(detail):
                # Token/permission/quota failure: every remaining part fails the
                # same way. Stop the batch; do not strike this part for it.
                batch["stopped_reason"] = (detail or record.get("status") or "")[:300]
                if ig_diag.get("ambiguous"):
                    record_used_ids([claim_key])
                    content_types.mark_claim(ROOT, claim_key,
                                             "ambiguous_adopted",
                                             buffer_post_id=ig_diag.get("post_id"))
                else:
                    content_types.mark_claim(ROOT, claim_key, "failed")
                break
            if ig_diag.get("ambiguous"):
                # Buffer post may still land (900s poll, still 'sending'). ADOPT-OR-SKIP
                # (2026-12-27): ledger the part as published and count it against
                # cap/spacing, never repost it -- retrying an ambiguous part is how
                # duplicate Part 9 happened. Trade-off: if it truly never lands, that
                # one part is skipped; a duplicate costs more (zero-view + spam signal).
                # No strike either way.
                print(f"::warning::{part_id}: ambiguous Buffer delivery, adopting as "
                      f"published (no repost): {detail[:160]}", file=sys.stderr)
                record_used_ids([part_id])
                record_used_ids([claim_key])
                content_types.mark_claim(ROOT, claim_key, "ambiguous_adopted",
                                         buffer_post_id=ig_diag.get("post_id"))
                record_part_attempt(part_id, ok=True)
                record_post_time()
                published_count += 1
                record["status"] = "ambiguous_adopted"
                record["ambiguous_adopted"] = True
                append_experiment_ledger(record, "ambiguous_adopted",
                                         buffer_post_id=ig_diag.get("post_id"))
                if ig_diag.get("post_id"):
                    try:
                        # Full treatment block (was hook_variant only): an
                        # adopted post must be scoreable/excludable, not a
                        # tagging hole.
                        log_ig_post(ig_diag["post_id"],
                                    style=f"sharktank-part{part.get('part_index')}",
                                    context={"source": "rank_autopost",
                                             "ambiguous_adopted": True,
                                             "part_id": part_id,
                                             "video_id": video_id,
                                             "hook_variant": record.get("hook_variant"),
                                             "layout": record.get("layout"),
                                             "layout_reason": record.get("layout_reason"),
                                             "verdict_text": record.get("verdict_text"),
                                             "caption_prompt": record.get("caption_prompt"),
                                             "daily_test": record.get("daily_test"),
                                             "daily_test_arm": record.get("daily_test_arm"),
                                             "content_type": (record.get("tag") or {}).get("content_type"),
                                             "intended_type": (record.get("tag") or {}).get("intended_type"),
                                             "variant": (record.get("tag") or {}).get("variant"),
                                             "fallback_reason": (record.get("tag") or {}).get("fallback_reason"),
                                             "claim_key": claim_key,
                                             "treatment": record.get("treatment")})
                    except Exception as exc:
                        print(f"::warning::could not log adopted post: {exc}",
                              file=sys.stderr)
                last_video = record.get("video") or last_video
                last_record = record
            else:
                content_types.mark_claim(ROOT, claim_key, "failed")
                record_part_attempt(part_id, ok=False,
                                    reason=record.get("error") or detail
                                    or record.get("status"))

    failures = [r for r in batch["results"]
                if r.get("status") in {"build_failed", "media_invalid", "delivery_failed",
                                       "error", "source_failed"}]
    required = [f for r in batch["results"] for f in (r.get("required_delivery_failures") or [])]
    batch.update({
        "published": published_count,
        "failed": len(failures),
        "skipped": sum(1 for r in batch["results"] if str(r.get("status", "")).startswith("skipped")),
        "required_delivery_failures": required,
        "status": ("partial_upload" if published_count and required
                   else "uploaded" if published_count
                   else "delivery_failed" if failures
                   else "no_parts_posted"),
        "elapsed_sec": round(time.time() - started, 1),
    })

    # The workflow validates/uploads .tmp/final.mp4: keep the LAST posted part there.
    if last_video:
        final_source = ROOT / last_video
        if final_source.is_file():
            (ROOT / ".tmp").mkdir(exist_ok=True)
            shutil.copyfile(final_source, ROOT / FINAL)
            batch["final"] = FINAL
            batch["last_part"] = {"id": (last_record or {}).get("id"),
                                  "title": (last_record or {}).get("title")}
    if published_count:
        _drought_reset()
        if not args.keep_tmp:
            shutil.rmtree(ROOT / SHARKTANK_SCRATCH, ignore_errors=True)
    _atomic_json(SHARKTANK_BATCH_RESULT, batch)
    return batch


def daily_used():
    d = load_json(DAILY_COUNT) or {}
    return d.get("count", 0) if d.get("date") == date.today().isoformat() else 0


def daily_increment():
    with open(ROOT / DAILY_COUNT, "w", encoding="utf-8") as f:
        json.dump({"date": date.today().isoformat(), "count": daily_used() + 1}, f)


# --- Drought tracking (R1, 2026-10: ~20 consecutive green "no_source" runs, zero posts) ------
# A scheduled no-post must stay green (NO_SOURCE_OK contract), so a dead pipeline is invisible
# in Actions. This counter lives in its own state file (restored/persisted with state/ by the
# workflow) and the VISIBILITY comes from a WhatsApp alert, never from turning CI red.
DROUGHT_STATE = "state/drought.json"
DROUGHT_ALERT_STREAK = 3            # consecutive no_source runs before alerting
DROUGHT_ALERT_COOLDOWN_SEC = 24 * 3600   # at most one alert per day


def _drought_save(state):
    (ROOT / "state").mkdir(parents=True, exist_ok=True)
    with open(ROOT / DROUGHT_STATE, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=True)


def _drought_reset():
    """A confirmed upload breaks the consecutive no_source streak."""
    try:
        _drought_save({"streak": 0, "last_upload_at": time.time()})
    except OSError as exc:
        print(f"::warning::drought reset failed: {exc}", file=sys.stderr)


def _send_drought_alert(text):
    """WhatsApp alert via tools/send_whatsapp.py. True only on a confirmed send.

    Never raises, and never prints the CallMeBot request URL: httpx embeds the full URL
    (phone + apikey query params) in its exception text, so only a redacted, truncated
    tail of the child's output may reach the log.
    """
    try:
        proc = subprocess.run([PY, "tools/send_whatsapp.py", "--text", text], cwd=str(ROOT),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=60)
    except Exception as exc:
        print(f"::warning::drought alert could not run: {exc}", file=sys.stderr)
        return False
    out = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
    if proc.returncode == 0 and '"sent"' in (proc.stdout or ""):
        return True
    reason = re.sub(r"(phone|apikey)=[^&\s]+", r"\1=<redacted>", out)
    reason = re.sub(r'"phone"\s*:\s*"[^"]*"', '"phone":"<redacted>"', reason)
    print(f"::warning::drought alert failed (exit {proc.returncode}): {reason[:200]}",
          file=sys.stderr)
    return False


def _drought_tick(detail, alert=True):
    """Count one more consecutive no_source run; WhatsApp when the streak is a real drought.

    Best-effort by design: every failure is a ::warning:: and the green no_source payload is
    still emitted. `alert` is False for --no-upload QA runs so they never message Moemen.
    """
    try:
        state = load_json(DROUGHT_STATE)
        if not isinstance(state, dict):
            state = {}
        try:
            last_alert = float(state.get("last_alert_at") or 0)
        except (TypeError, ValueError):
            last_alert = 0.0
        now = time.time()
        streak = int(state.get("streak") or 0) + 1
        state.update({"streak": streak, "last_no_source_at": now})
        _drought_save(state)
        if not alert or streak < DROUGHT_ALERT_STREAK:
            return
        if now - last_alert < DROUGHT_ALERT_COOLDOWN_SEC:
            return
        tail = re.sub(r"\s+", " ", str(detail or "")).strip()[-400:]
        text = (f"ranking-shorts drought: {streak} consecutive no_source runs with no post. "
                f"Latest detail: {tail}")
        if _send_drought_alert(text):
            state["last_alert_at"] = now
            _drought_save(state)
    except Exception as exc:
        print(f"::warning::drought tracking failed: {exc}", file=sys.stderr)


def _emit_no_source(payload, alert=True):
    """Green no-post result: record the drought first, then emit unchanged."""
    _drought_tick(str((payload or {}).get("detail") or ""), alert=alert)
    emit(payload)


def choose_format(requested, no_upload=False):
    """Choose the streamer presentation while preserving a small ranked control cohort.

    Public competitor evidence favors standalone clips for discovery, but the existing account's
    countdown has a valid retention hypothesis.  Auto mode therefore runs standalone by default
    and reserves every fifth *real* post for ranking until measured analytics are written into the
    state ledger.  A future winner field can switch the auto cohort without changing the workflow.
    Dry runs never advance the cohort counter.
    """
    requested = (requested or "auto").strip().lower()
    if requested not in {"auto", "standalone", "ranking"}:
        raise ValueError(f"unknown format: {requested}")
    state = load_json(FORMAT_STATE) or {"run_index": 0, "winner": None, "runs": []}
    if not isinstance(state, dict):
        state = {"run_index": 0, "winner": None, "runs": []}
    winner = state.get("winner") if state.get("winner") in {"standalone", "ranking"} else None
    pending = state.get("pending_format") if state.get("pending_format") in {"standalone", "ranking"} else None
    if requested == "auto" and pending:
        # A failed build/delivery keeps its selected format so the retry does not silently turn
        # a planned ranked control into a standalone post (or vice versa).
        selected = pending
    elif requested != "auto":
        selected = requested
    elif winner:
        selected = winner
    else:
        try:
            run_index = max(0, int(state.get("run_index", 0)))
        except (TypeError, ValueError):
            run_index = 0
        selected = "ranking" if run_index % 5 == 4 else "standalone"
    if not no_upload:
        try:
            prior_index = max(0, int(state.get("run_index", 0) or 0))
        except (TypeError, ValueError):
            prior_index = 0
        # Reserve the current cohort index, but do not advance it until a real upload is
        # confirmed. Failed/no-source runs must not consume the every-fifth-post ranking slot.
        state["pending_format"] = selected
        state.setdefault("runs", []).append({"index": prior_index,
                                               "requested": requested,
                                               "selected": selected,
                                               "status": "selected"})
        state["runs"] = state["runs"][-40:]
    return selected, state


def save_format_state(state, selected, status="built"):
    state = dict(state or {})
    runs = list(state.get("runs") or [])
    if runs:
        runs[-1] = {**runs[-1], "selected": selected, "status": status}
        if status in {"uploaded", "partial_upload"} and not runs[-1].get("counted"):
            try:
                run_index = max(0, int(state.get("run_index", 0) or 0))
            except (TypeError, ValueError):
                run_index = 0
            state["run_index"] = run_index + 1
            runs[-1]["counted"] = True
            state.pop("pending_format", None)
    state["runs"] = runs[-40:]
    path = ROOT / FORMAT_STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--format", choices=["auto", "standalone", "ranking"], default="auto",
                    help="Streamer presentation. Auto defaults to standalone and keeps a 1-in-5 ranked control.")
    ap.add_argument("--niche", default="funny videos / fails / funny moments")
    # The main workflow forces the dedicated streamer genre; football has its own isolated
    # workflows and MrBeast sourcing belongs to clipping-auto.
    ap.add_argument("--force-genre", default="fails",
                    choices=["", "fails", "cats", "babies", "dogs", "streamer", "worldcup", "sharktank"],
                    help="Lock every video to one genre instead of letting the topic model rotate. "
                         "'sharktank' chops the newest long-form upload into sequential parts.")
    ap.add_argument("--search", default=None, help="Override the Tenor search query")
    ap.add_argument("--platforms", default="youtube,instagram,tiktok,email")
    ap.add_argument("--required-platforms",
                    default=os.environ.get("REQUIRED_PLATFORMS", "youtube,instagram"),
                    help="Comma-separated destinations that must publish or the run fails. "
                         "Email and TikTok stay optional until their credentials are configured.")
    ap.add_argument("--tiktok-privacy", default=None,
                    choices=["SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR",
                             "PUBLIC_TO_EVERYONE"],
                    help="TikTok privacy (defaults to PUBLIC_TO_EVERYONE for public runs, "
                         "SELF_ONLY otherwise).")
    ap.add_argument("--privacy", default="public", choices=["public", "unlisted", "private"])
    ap.add_argument("--music", default=None,
                    help="Explicitly rights-cleared bed path; standalone stays original-audio by default")
    ap.add_argument("--music-query", default="trending tiktok background music 2026",
                    help="Deprecated compatibility flag; network music fetching is disabled")
    ap.add_argument("--with-music", action="store_true",
                    help="Use the locally generated rights-safe bed for a ranking control")
    ap.add_argument("--per-clip", type=float, default=24.0,
                    help="Max seconds shown per clip; longer clips show their END (the payoff)")
    ap.add_argument("--max-videos", type=int, default=int(os.environ.get("MAX_DAILY_VIDEOS", "6")))
    # Shark Tank batch: pacing caps this at SHARKTANK_DAILY_MAX=6 per
    # rolling 24h with SHARKTANK_MIN_GAP_SEC=10800 (3h) between publishes, so in
    # practice one part posts per slot and later slots that day hold. `0` = every
    # remaining part the pacing budget allows.
    ap.add_argument("--parts-per-run", type=int,
                    default=_env_int("SHARKTANK_PARTS_PER_RUN", 4),
                    help="Shark Tank: parts to post in ONE run (0 = all pacing allows).")
    ap.add_argument("--part-gap-sec", type=float,
                    default=_env_float("SHARKTANK_PART_GAP_SEC", 45.0),
                    help="Shark Tank: seconds between two published parts.")
    ap.add_argument("--batch-deadline-sec", type=float, default=None,
                    help="Shark Tank: wall-clock budget for the whole batch "
                         "(default SHARKTANK_BATCH_DEADLINE_SEC or 3300s).")
    ap.add_argument("--keep-tmp", action="store_true")
    args = ap.parse_args()

    TMP.mkdir(exist_ok=True)
    platforms = [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
    required_platforms = {p.strip().lower() for p in args.required_platforms.split(",") if p.strip()}
    # Auto-enable Instagram when its credentials are configured. The cloud workflow's --platforms
    # line can't be edited without the 'workflow' OAuth scope, so instead of relying on it we detect
    # Meta Graph creds (written to API.env from repo secrets) and add the platform here. Harmless when
    # not publishing -- the instagram delivery branch below is gated on `publishing`.
    load_env()
    source = os.environ.get("RANKING_SOURCE", "").strip().lower()
    if source not in {"reddit", "youtube", "streamer", "sharktank"}:
        source = "youtube" if os.environ.get("NO_REDDIT_SOURCES") == "1" else "reddit"
    # A sequential chop is always a standalone part: the 1-in-5 ranked control cohort is a
    # streamer-format experiment and must never consume a part of a multi-part video.
    sharktank_run = source == "sharktank" or args.force_genre == "sharktank"
    format_request = "standalone" if sharktank_run else args.format
    selected_format, format_state = choose_format(format_request, no_upload=args.no_upload)
    if "instagram" not in platforms and os.environ.get("IG_ACCESS_TOKEN") and os.environ.get("IG_USER_ID"):
        platforms.append("instagram")
    t0 = time.time()
    publishing = not args.no_upload
    # The old per-run MAX_DAILY_VIDEOS gate is a streamer/ranking control. The chop account is
    # paced by its own rolling 24h budget (state/sharktank_daily.json, 4/24h + 3h spacing):
    # a fixed per-run cap of 6 would stop the batch after its first slot of the day.
    if publishing and not sharktank_run:
        if daily_used() >= args.max_videos:
            print(json.dumps({"status": "skipped_daily_cap", "used_today": daily_used(),
                              "max_videos": args.max_videos}, indent=2))
            return

    # 1) figure out the genre (forced, or let the model pick) -> 2) for worldcup, PROBE which angle
    # (fan/match/streamer) is actually sourceable BEFORE committing to a title -- supply per angle
    # varies a lot on Reddit, so locking the angle blind (the old flow) kept silently dropping the
    # World Cup theme because the chosen angle often turned out unsourceable after the fact.
    if args.force_genre == "worldcup":
        topic = {"genre": "worldcup"}   # defer the actual title/angle LLM call until angle is known
    elif args.force_genre == "sharktank" or source == "sharktank":
        # Chopping a long source is deterministic: the part's own title (source title + "Part
        # i/N") comes from the finder, so no LLM topic/title call is needed or wanted here.
        topic = {"genre": "sharktank"}
    elif args.force_genre == "streamer" or source == "streamer":
        # Streamer mode is a dedicated source pool. Do not let the generic funny/fails finder or
        # its fallback rescue turn this account back into a mixed ranking feed.
        topic = run_tool("rank_topic.py", ["--niche", args.niche,
                                            "--force-genre", "streamer", "--out", TOPIC])
    elif args.force_genre:
        topic = run_tool("rank_topic.py", ["--niche", args.niche, "--force-genre", args.force_genre, "--out", TOPIC])
    else:
        topic = run_tool("rank_topic.py", ["--niche", args.niche, "--out", TOPIC])

    requested_genre = topic.get("genre")
    fallback_reason = None
    account_streamer_only = source == "streamer" or args.force_genre == "streamer"
    if account_streamer_only and requested_genre != "streamer":
        raise RuntimeError("Streamer-only account received a non-streamer topic; refusing to publish.")
    account_sharktank_only = source == "sharktank" or args.force_genre == "sharktank"
    if account_sharktank_only and requested_genre != "sharktank":
        raise RuntimeError("Shark-Tank-only account received a non-sharktank topic; refusing to publish.")

    if topic.get("genre") == "sharktank":
        # One official feed, newest upload first, already split into ordered parts. The finder
        # skips every part recorded in the shared clip history, so consecutive runs walk a video
        # from part 1 to part N and then move to the next upload.
        _f, ferr = run_tool_safe("find_sharktank_parts.py",
                                 # A batch needs the rest of the episode in one pool, plus a
                                 # second upload as a fallback if the front one is bot-walled.
                                 ["--history", HISTORY, "--max", "30", "--max-videos", "2",
                                  "--out", CANDS])
        if not ferr and not ((_f or {}).get("candidates") or []):
            ferr = "find_sharktank_parts.py returned no unposted parts"
        if ferr:
            # Same contract as streamer mode: an exhausted/walled source on a scheduled or
            # no-upload run is an honest green no-post, never a red Actions failure.
            if os.environ.get("NO_SOURCE_OK") == "1":
                payload = _no_source_payload(source, requested_genre, ferr, policy="sharktank-only")
                if _f and isinstance(_f, dict) and _f.get("count") is not None:
                    payload["candidate_count"] = _f["count"]
                _emit_no_source(payload, alert=publishing)
                return
            raise RuntimeError(f"shark tank source failed: {ferr}")
        first_part = ((_f or {}).get("candidates") or [{}])[0]
        topic["title"] = first_part.get("title") or topic.get("title") or "Shark Tank"
        topic["video"] = (_f or {}).get("video")
    elif topic.get("genre") == "streamer":
        _f, ferr = run_tool_safe("find_streamer_clips.py",
                                 ["--max", "30", "--history", HISTORY, "--out", CANDS])
        if ferr:
            # A scheduled slot with no source is an honest no-op: do not turn a temporary
            # YouTube search shortage into a red Actions run, and never rescue it with generic
            # fails/football clips because this account is streamer-only.
            if os.environ.get("NO_SOURCE_OK") == "1":
                payload = {"status": "no_source", "content_policy": "streamer-only",
                           "source_mode": source, "requested_genre": requested_genre,
                           "detail": ferr}
                if _f and isinstance(_f, dict) and _f.get("count") is not None:
                    payload["candidate_count"] = _f["count"]
                _emit_no_source(payload, alert=publishing)
                return
            raise RuntimeError(f"streamer source failed: {ferr}")
    elif topic.get("genre") == "worldcup":
        # Three angles now. fan/match share ONE football source pool; "streamer" (FaZe/
        # Marlon etc. at the World Cup) has its OWN pool -- those clips aren't on the football feeds.
        # Randomize which pool we try first so streamer videos get a fair share across runs instead of
        # the abundant match angle always winning. Each probe leaves CANDS holding its own pool, so on
        # the break CANDS already matches the chosen angle for the ranking step below.
        groups = [("football", ["match", "fan"]), ("streamer", ["streamer"])]
        # On GitHub-hosted (datacenter-IP) runners Reddit's v.redd.it CDN 403-blocks every
        # download path (probed 2026-07-03: plain IP, WARP proxy, direct DASH files -- all
        # blocked; only YouTube works, via YTDLP_PROXY/WARP). NO_REDDIT_SOURCES=1 restricts
        # sourcing to the YouTube streamer pool so cloud runs never pick clips they can't
        # actually download. Unset it (or set a residential YTDLP_PROXY) to restore Reddit.
        no_reddit = os.environ.get("NO_REDDIT_SOURCES") == "1"
        if no_reddit:
            groups = [g for g in groups if g[0] == "streamer"]
        random.shuffle(groups)   # match stays before fan within the football group (more abundant)
        chosen_angle = None
        for pool, cand_angles in groups:
            if pool == "streamer":
                # Streamer clips come from YouTube search (on-theme + well-titled). If YouTube is
                # blocked/empty, fall back to the Reddit streamer subs before giving up on the angle.
                _f, ferr = run_tool_safe("find_streamer_clips.py", ["--max", "30", "--out", CANDS])
                if ferr and not no_reddit:
                    _f, ferr = run_tool_safe("find_ranking_clips.py",
                                             ["--genre", "worldcup", "--angle", "streamer", "--max", "30", "--out", CANDS])
            else:
                _f, ferr = run_tool_safe("find_ranking_clips.py",
                                         ["--genre", "worldcup", "--max", "30", "--out", CANDS])
            if ferr:
                continue   # this pool didn't source -- try the other group
            for cand_angle in cand_angles:
                probe, perr = run_tool_safe("rank_clips.py", ["--candidates", CANDS, "--classify-angle", cand_angle])
                if not perr and probe.get("count", 0) >= 5:
                    chosen_angle = cand_angle
                    break
            if chosen_angle:
                break
        if not chosen_angle and no_reddit:
            # Cloud rescue: the streamer pool starved (it did twice on 2026-07-05 -> 2 failed
            # runs, 2 missed uploads). Reddit is unreachable here, but the single-clip finder's
            # YouTube pool (goals / streamers / viral moments, week window, news+language
            # filtered) downloads fine through WARP -- use it for a "mixed" World Cup countdown.
            _f, ferr = run_tool_safe("find_worldcup_clips.py",
                                     ["--window", "week", "--max", "30", "--max-dur", "240",
                                      "--history", HISTORY, "--out", CANDS])
            if not ferr and (_f or {}).get("count", 0) >= 5:
                chosen_angle = "mixed"
            elif not ferr:
                ferr = f"YouTube mixed rescue pool too thin ({(_f or {}).get('count', 0)} candidates, need >=5)"
        if not chosen_angle and not no_reddit:
            # No pure angle cleared 5 -> stay on-theme with a "mixed" World Cup video (needs only >=5
            # total candidates, which find_ranking_clips guarantees). Re-source the football pool fresh
            # so CANDS definitely holds it for the ranking step, whichever group ran last above.
            _f, ferr = run_tool_safe("find_ranking_clips.py", ["--genre", "worldcup", "--max", "30", "--out", CANDS])
            if not ferr:
                chosen_angle = "mixed"
        if chosen_angle:
            topic = run_tool("rank_topic.py", ["--niche", args.niche, "--force-genre", "worldcup",
                                                "--force-angle", chosen_angle, "--out", TOPIC])
        else:
            fallback_reason = f"worldcup: {ferr or 'no angle could source >=5 clips'}"
    else:
        find_args = ["--out", CANDS, "--source", source]
        if args.search:
            find_args += ["--search", args.search]
        elif topic.get("genre"):
            find_args += ["--genre", topic["genre"]]
        _f, ferr = run_tool_safe("find_ranking_clips.py", find_args)
        if ferr and not args.search and topic.get("genre") != "fails":
            fallback_reason = f"find_ranking_clips({requested_genre}): {ferr}"
        elif ferr:
            raise RuntimeError(ferr)

    # The generic-"fails" rescue pool is Reddit-sourced; under NO_REDDIT_SOURCES those
    # downloads are guaranteed 403s, so fail the run loudly instead of building a dud pool.
    no_reddit_rescue = os.environ.get("NO_REDDIT_SOURCES") == "1"

    if fallback_reason:
        if no_reddit_rescue:
            raise RuntimeError(f"{fallback_reason} (and the Reddit 'fails' rescue pool is "
                               "disabled by NO_REDDIT_SOURCES on this runner)")
        # couldn't source/fit the requested theme -> regenerate a generic "fails" topic to match
        print(f"::warning::{fallback_reason}", file=sys.stderr)
        run_tool("find_ranking_clips.py", ["--genre", "fails", "--source", source, "--out", CANDS])
        topic = run_tool("rank_topic.py", ["--niche", args.niche, "--force-genre", "fails", "--out", TOPIC])

    if topic.get("genre") == "sharktank":
        # Parts arrive already ordered and already titled. An LLM rank/refine pass would either
        # reorder them (breaking part 1 -> N) or rewrite the "Part i/N" label off the title, so
        # the whole pool is written straight to RANKED in order and the shared standalone path
        # below posts the first entry that downloads. Writing EVERY candidate (not just
        # pool[0]) is what lets that walk fall through to the next distinct video_id when the
        # chosen video is bot-walled -- one failed download must not burn the whole slot.
        cand_data = load_json(CANDS) or {}
        pool = cand_data.get("candidates") or []
        if not pool:
            raise RuntimeError("shark tank candidates disappeared before the build step")
        entries = []
        for index, cand in enumerate(pool, start=1):
            entry = dict(cand)
            entry["rank"] = index
            entries.append(entry)
        TMP.mkdir(exist_ok=True)
        with open(ROOT / RANKED, "w", encoding="utf-8") as handle:
            json.dump({"source": "youtube", "genre": "sharktank",
                       "content_policy": "sharktank-only", "entries": entries},
                      handle, indent=2, ensure_ascii=False)
    else:
        _r, rerr = run_tool_safe("rank_clips.py", ["--candidates", CANDS, "--topic", TOPIC, "--out", RANKED])
        if rerr and topic.get("genre") != "fails" and not no_reddit_rescue:
            # last-resort safety net (e.g. re-classification flake right after the probe confirmed
            # enough candidates) -- drop the theme for this run rather than crash
            fallback_reason = fallback_reason or f"rank_clips({requested_genre}): {rerr}"
            print(f"::warning::{fallback_reason}", file=sys.stderr)
            run_tool("find_ranking_clips.py", ["--genre", "fails", "--source", source, "--out", CANDS])
            topic = run_tool("rank_topic.py", ["--niche", args.niche, "--force-genre", "fails", "--out", TOPIC])
            run_tool("rank_clips.py", ["--candidates", CANDS, "--topic", TOPIC, "--out", RANKED])
        elif rerr:
            raise RuntimeError(rerr)

        # 3.5) Refine the title based on what clips were actually selected (not the pre-made topic title)
        # This makes the title specific/catchy and ensures the video is cohesive.
        REFINED_TITLE_FILE = ".tmp/refined_title.json"
        refined_title_data, title_err = run_tool_safe("refine_title.py", ["--ranked", RANKED, "--out", REFINED_TITLE_FILE])
        if not title_err and refined_title_data:
            refined_title = refined_title_data.get("title", "").strip()
            if refined_title:
                topic["title"] = refined_title
                topic["hook"] = refined_title_data.get("hook", topic.get("hook", refined_title))
        else:
            # Fall back to original topic title if refinement fails
            print(f"::warning::Title refinement failed: {title_err or 'no data'}; using original title", file=sys.stderr)

    # 3.9) Shark Tank batch: post the REMAINING PARTS of the front episode, not just one. The
    #      old flow broke out of the loop after the first successful build, so an 8-part
    #      episode took 8 scheduled slots (and a single failing part could stall all of them).
    #      --no-upload deliberately keeps the single-part QA path below; it renders the same
    #      kinetic/crop/captions format, so the QA still proves the real output.
    if topic.get("genre") == "sharktank" and publishing and selected_format == "standalone":
        pool = (load_json(RANKED) or {}).get("entries") or []
        batch = run_sharktank_batch(pool, args, platforms, required_platforms, topic)
        save_format_state(format_state, selected_format, status=batch.get("status", "built"))
        if batch.get("published"):
            bv, bverr = run_tool_safe("update_best_videos.py", [])
            batch["delivery"]["best_videos"] = (
                {"error": bverr.splitlines()[0][:140]} if bverr else
                {p: (bv.get("platforms", {}).get(p, {}).get("most_successful_video") or {}).get("url")
                 for p in ("youtube", "instagram")})
        with open(ROOT / REVIEW_MANIFEST, "w", encoding="utf-8") as handle:
            json.dump({
                "status": batch.get("status"), "account": "@itsmomoclips",
                "format": "standalone", "content_policy": "sharktank-only",
                "batch_result": SHARKTANK_BATCH_RESULT, "planned": batch.get("planned"),
                "published": batch.get("published"), "results": batch.get("results"),
                "quality_contract": {"vertical": "1080x1920", "max_duration_sec": 59,
                                     "audio_required": True, "video_codec": "h264",
                                     "audio_codec": "aac", "pixel_format": "yuv420p",
                                     "faststart": True, "sharktank_only": True},
                "delivery_contract": {"required": sorted(required_platforms),
                                      "retry_is_provider_side": True,
                                      "no_delete_without_analytics": True},
            }, handle, indent=2, ensure_ascii=True)
        emit(batch)
        _req = batch.get("required_delivery_failures") or []
        if _req and not (batch.get("published") and all(f.get("ambiguous") for f in _req)):
            raise SystemExit(1)
        return

    # 4) audio policy -> 5) build the video. Standalone streamer clips keep original audio and
    # use one source moment; ranked controls keep the #5->#1 countdown and a generated bed.
    # Both paths use the same strict streamer candidate/ranking gate above.
    # Ranking controls get a locally generated bed; standalone streamer clips keep the original
    # source audio. Never download or pitch-shift a third-party track as a Content-ID workaround.
    GENERATED_BED = ROOT / ".tmp" / "audio" / "momo_pulse.mp3"
    music_path = args.music
    music_error = None
    if selected_format == "ranking" and not music_path:
        if GENERATED_BED.is_file():
            music_path = str(GENERATED_BED)
        else:
            music_error = "generated bed missing; workflow audio-generation step should run before ranking build"
    elif selected_format == "standalone" and args.with_music and not music_path:
        music_error = "standalone mode keeps original clip audio; --with-music applies only to ranking controls"

    posted = None
    if selected_format == "standalone":
        ranked_data = load_json(RANKED) or {}
        ranked_entries = ranked_data.get("entries") or []
        # A bot-walled #1 source must not red the whole run while #2-#5 are valid:
        # walk the ranked entries in order and post the first one that downloads.
        # Only download failures fall through; renderer/config errors still raise
        # immediately, and an entirely walled pool still fails loudly below.
        ordered = sorted(ranked_entries, key=lambda e: e.get("rank") or 999)

        def _verified_source(entry):
            """Both standalone sources must prove a bounded, policy-matched download contract."""
            if not (entry.get("url") and entry.get("title")):
                return False
            if entry.get("content_type") == "sharktank_part":
                # An ordered slice of ONE official long-form upload: the slice boundaries are
                # the whole contract, so they must be present before any render spend, and the
                # slice itself must clear prepare_upload_media's strict `duration < 60` gate
                # (an exact-60.0s part would fail the upload step after the render).
                return (entry.get("content_policy") == "sharktank-only"
                        and entry.get("video_id")
                        and entry.get("start") is not None
                        and isinstance(entry.get("duration"), (int, float))
                        and 0 < float(entry["duration"]) < 60)
            return (entry.get("content_type") == "streamer_clip"
                    and entry.get("content_policy") == "streamer-only"
                    and entry.get("streamer_identity"))

        verified = [entry for entry in ordered if _verified_source(entry)]
        if not verified:
            raise RuntimeError("Standalone mode could not identify a verified ranked source")
        build, build_err, failures = None, None, []
        blacklisted_videos = set()
        for entry in verified:
            if (entry.get("content_type") == "sharktank_part"
                    and entry.get("video_id") in blacklisted_videos):
                # Every part of a chop shares ONE source download: once that video_id failed,
                # its remaining parts are guaranteed to fail identically (and each retry would
                # burn the full download budget). Skip them without spending another attempt.
                failures.append(f"rank #{entry.get('rank')}: video "
                                f"{entry.get('video_id')} already failed to download")
                continue
            flag = _title_flag(entry.get("title"))
            if flag:
                # Proven takedown trigger (2026-09-20): skip BEFORE render/upload spend.
                print(f"::warning::rank #{entry.get('rank')} skipped: title flags safety "
                      f"screen ({flag})", file=sys.stderr)
                failures.append(f"rank #{entry.get('rank')}: title safety screen ({flag})")
                continue
            if entry.get("content_type") == "sharktank_part":
                # Sequential chop of a full episode: seek to this part's window, keep the label
                # that clean_title would otherwise strip, and give the downloader a budget that
                # fits ~10 minutes of video instead of a 15s Short (1080p is the ceiling -- a
                # 16:9 source fitted into 9:16 never uses more than the output width). The show
                # rides in the PART LABEL, not a title prefix: clean_title() keeps only the first
                # "|" segment (dropping "| Shark Tank US | Shark Tank Global") and hard-cuts at 62
                # chars, so ANY prefix eats the hook's tail -- run 37117223221 lost "Dragons" from
                # "…Impresses the Dragons". The label is appended AFTER cleaning, so the full hook,
                # the part number and the show all survive together.
                # Same competitor format the batch publishes: a --no-upload run must QA the
                # REAL output. In kinetic mode the title IS the persistent hook banner, so the
                # part label is deliberately not burned in -- it belongs in the description.
                layout_fit, layout_reason = choose_layout(entry)
                print(f"[layout] standalone: fit={layout_fit} ({layout_reason})",
                      file=sys.stderr)
                build_args = ["--url", entry["url"],
                              "--title", source_hook(entry),
                              "--handle", "@itsmomoclips",
                              "--style", "kinetic", "--fit", layout_fit, "--captions", "words",
                              "--start", str(entry.get("start") or 0.0),
                              "--max-secs", str(min(float(entry.get("duration") or 58.0), 59.0)),
                              "--download-deadline", "660",
                              "--download-attempt-timeout", "120",
                              "--max-height", "720",
                              "--cta-text", "FOLLOW FOR MORE DEALS",
                              "--out", FINAL]
            else:
                build_args = ["--url", entry["url"], "--title", entry["title"],
                              "--handle", "@itsmomoclips", "--badge", "MOMOCLIPS / STREAMER CLIP",
                              "--source-handle", entry.get("streamer_identity") or entry.get("channel") or "",
                              # The live winners hold attention for roughly 20-24 seconds on average;
                              # a standalone control should finish the payoff before the 58s countdown
                              # ceiling. Ranking controls keep their separate 58s budget below.
                              "--max-secs", "45", "--cta-text", "FOLLOW FOR MORE STREAMER MOMENTS",
                              "--out", FINAL]
            # Standalone mode intentionally keeps source audio as the creative signal. An explicitly
            # requested --music still works for controlled tests, but auto mode does not add a bed.
            if args.music:
                build_args += ["--music", args.music]
            build, build_err = run_tool_safe("build_clip.py", build_args)
            if not build_err:
                posted = entry
                if entry.get("rank") != 1:
                    print(f"::warning::rank #{entry.get('rank')} posted after higher-ranked "
                          f"source(s) failed to download", file=sys.stderr)
                break
            if not _is_streamer_clip_download_failure(build_err):
                raise RuntimeError(build_err)
            failures.append(f"rank #{entry.get('rank')}: {build_err}")
            build = None
            if entry.get("content_type") == "sharktank_part":
                # R2 slot burn: blacklist the WHOLE video and let the walk fall through to
                # the next distinct video_id in the pool instead of losing the slot to one
                # bot-walled upload.
                blacklisted_videos.add(entry.get("video_id"))
                # Persist the strike too: a chop that ALREADY STARTED and keeps failing to
                # download is demoted in the next run instead of holding the front slot,
                # while the per-run blacklist above already covers the rest of this run.
                # Strikes are inert for an upload that has never posted a part (its priority
                # is the "brand-new" group regardless), so this only ever affects chops that
                # have started. A chop is never deleted for having strikes -- it is demoted,
                # and each strike lapses on its own after the 7-day window (they are keyed
                # to that window rather than cleared by a later successful download).
                # Lazy import so the finder's feed tooling is only pulled in when it matters;
                # overridable so tests never write fixture strikes into the repo's real queue.
                try:
                    from find_sharktank_parts import record_download_failure
                    # None resolves to the repo's own queue file (ROOT-anchored, so the
                    # cwd cannot lose the strike); the env override lets tests aim it at
                    # scratch instead of the repo's real queue.
                    record_download_failure(entry.get("video_id"),
                                            path=os.environ.get("SHARKTANK_INPROGRESS"))
                except Exception as exc:
                    print(f"::warning::could not record shark tank download failure: {exc}",
                          file=sys.stderr)
                print(f"::warning::shark tank video {entry.get('video_id')} failed to "
                      f"download; trying the next distinct video in the pool",
                      file=sys.stderr)
        else:
            # Message keeps the "build_clip.py failed: download failed" shape so the
            # NO_SOURCE_OK escape hatch below still recognizes an all-walled pool
            # (a fully screen-skipped pool is likewise a clean no-post for scheduled runs).
            # Set build_err instead of raising here: raising jumps straight past that
            # hatch, which reds every scheduled run whose whole candidate pool is
            # bot-walled (proven 2026-10-02, run 36979089034: NO_SOURCE_OK=1 yet red).
            screened = sum(1 for f in failures if "title safety screen" in f)
            build = None
            build_err = (
                f"build_clip.py failed: download failed for all {len(verified)} verified "
                f"standalone candidates ({screened} skipped by title safety screen): "
                f"{'; '.join(failures)}")
            print(f"::warning::standalone source pool exhausted: {build_err[:180]}",
                  file=sys.stderr)
    else:
        build_args = ["--ranked", RANKED, "--max-total", "58", "--per-clip", str(args.per_clip),
                      "--title", topic["title"], "--out", FINAL]
        if topic.get("genre") == "streamer":
            # A streamer ranking is always a real #5 -> #1 countdown, never a silently shortened
            # Top-3/Top-4 after a download or normalization failure.
            build_args += ["--min-clips", "5"]
        if music_path:
            build_args += ["--music", music_path]
        build, build_err = run_tool_safe("build_ranking_video.py", build_args)
    if build_err:
        # The source finder can return valid metadata while YouTube blocks every media download
        # route a few seconds later. Scheduled/no-upload diagnostics should report that as an
        # honest no-post, not a red Actions failure. Never use this escape hatch for a real
        # non-sourced build or for unrelated renderer bugs. Shark-Tank chops share the contract:
        # one part failing to download must not red a scheduled run either.
        if (os.environ.get("NO_SOURCE_OK") == "1"
                and topic.get("genre") in {"streamer", "sharktank"}
                and (_is_streamer_source_starvation(build_err)
                     or (selected_format == "standalone" and _is_streamer_clip_download_failure(build_err)))):
            candidate_data = load_json(CANDS)
            payload = _no_source_payload(
                source, requested_genre, build_err,
                len(candidate_data.get("candidates", [])) if isinstance(candidate_data, dict) else None,
                policy=("sharktank-only" if topic.get("genre") == "sharktank" else "streamer-only"),
            )
            payload["format"] = selected_format
            _emit_no_source(payload, alert=publishing)
            return
        raise RuntimeError(build_err)
    if not isinstance(build, dict):
        raise RuntimeError("build_ranking_video.py returned no build result")

    # Instagram rejected the two latest ranking posts with an explicit "re-export as MP4
    # (H.264 video, AAC audio)" error. Do one final, in-place delivery encode after the creative
    # renderer and before hosting so every platform receives the same verified artifact.
    media, media_err = run_tool_safe(
        "prepare_upload_media.py", ["--input", FINAL, "--output", FINAL])
    if media_err:
        raise RuntimeError(media_err)
    if not media or not (media.get("contract") or {}).get("valid"):
        raise RuntimeError("prepare_upload_media.py returned no valid media contract")

    # 5) per-platform captions/hashtags (write a tiny story-like file for build_captions)
    title = (build.get("title") or topic["title"]) if selected_format == "standalone" else topic["title"]
    if selected_format == "standalone":
        # Credit/description must follow the ACTUALLY posted entry (rank fallback above),
        # not a blind rank-#1 lookup. Both are screen-checked: entry titles were screened
        # in the loop; the refined final title gets screened here with fallback.
        standalone_entry = posted or {}
        title_flag = _title_flag(title)
        if title_flag:
            safe_fallback = (posted or {}).get("title") or ""
            if _title_flag(safe_fallback):
                raise RuntimeError(f"no safe standalone title (final + source both flag: {title_flag})")
            print(f"::warning::final title flags safety screen ({title_flag}); "
                  f"falling back to source title", file=sys.stderr)
            title = safe_fallback
        description = standalone_entry.get("title") or title
        if standalone_entry.get("content_type") == "sharktank_part":
            # Seed tags describe the show and the business angle, not the streamer pool.
            tag_seed = ["sharktank", "sharktankus", "startup", "investment", "shorts"]
        else:
            tag_seed = ["streamer", "streamerclips", "liveclip", "shorts"]
    else:
        description = topic.get("hook", title)
        tag_seed = ["ranking", "top5", "countdown", "shorts"]
    meta, cap_err = build_meta_for(
        title, description, tag_seed,
        core=SHARKTANK_CORE if topic.get("genre") == "sharktank" else None)
    if cap_err:
        print(f"::warning::captions failed ({cap_err}); using the plain title", file=sys.stderr)

    source_entry = None
    if selected_format == "standalone":
        # The actually posted entry (rank fallback above), never a blind rank-#1 lookup.
        source_entry = posted

    # Credit the source creator on standalone streamer posts -- mirrors the 2026-08-26
    # clip_autopost.build_meta change ('IB: @handle', channel-name fallback): IB line on
    # every posted text plus the source link in the YouTube description. Softens copyright
    # claims and routes the creator's audience to the channel.
    ib_line, src_url = "", ""
    if selected_format == "standalone" and source_entry:
        src_handle = (source_entry.get("handle") or "").strip().lstrip("@")
        src_name = (source_entry.get("channel") or source_entry.get("uploader") or "").strip()
        ib_line = f"IB: @{src_handle}" if src_handle else (f"IB: {src_name}" if src_name else "")
        src_url = (source_entry.get("url") or "").strip()
        yt_credit = "\n".join(x for x in (ib_line, src_url) if x)
        yt_desc = (meta.get("youtube") or {}).get("description") or ""
        if yt_credit and yt_desc:
            meta.setdefault("youtube", {})["description"] = f"{yt_desc}\n\n{yt_credit}"
        ig_caption = (meta.get("instagram") or {}).get("caption") or ""
        if ib_line and ig_caption:
            meta.setdefault("instagram", {})["caption"] = f"{ig_caption}\n\n{ib_line}"
    result = {"status": "built", "title": title, "final": FINAL,
              "byte_size": build.get("byte_size"), "duration_sec": build.get("duration_sec"),
              "media_contract": media.get("contract"),
              "entries": build.get("entries"), "elapsed_sec": round(time.time() - t0, 1),
              "format": selected_format,
              "format_requested": args.format,
              "format_experiment": {"default": "standalone", "ranked_control_every": 5},
              "source_entry": source_entry,
              "source_mode": source,
              "requested_genre": requested_genre, "used_genre": topic.get("genre"),
              "content_policy": ("sharktank-only" if topic.get("genre") == "sharktank"
                                 else ("streamer-only" if topic.get("genre") == "streamer" else None)),
              "fallback_reason": fallback_reason, "delivery": {},
              "audio": {
                  "profile": build.get("audio_profile") or "original_audio_only",
                  "music": os.path.basename(music_path) if music_path else None,
                  "music_volume": build.get("music_volume", 0.0),
                  "rights_policy": (
                      "generated_only" if music_path and music_path == str(GENERATED_BED)
                      else ("explicit_path_requires_license" if music_path else "original_audio_only")
                  ),
                  "warning": music_error,
              }}

    with open(ROOT / REVIEW_MANIFEST, "w", encoding="utf-8") as handle:
        json.dump({
            "status": "built", "account": "@itsmomoclips", "format": selected_format,
            "content_policy": result["content_policy"], "title": title,
            "duration_sec": result["duration_sec"], "byte_size": result["byte_size"],
            "source_entry": source_entry,
            "quality_contract": {"vertical": "1080x1920", "max_duration_sec": 59,
                                 "audio_required": True, "video_codec": "h264",
                                 "audio_codec": "aac", "pixel_format": "yuv420p",
                                 "faststart": True, "streamer_only": True},
            "audio_policy": result["audio"],
            "delivery_contract": {"required": sorted(required_platforms),
                                   "retry_is_provider_side": True,
                                   "no_delete_without_analytics": True},
        }, handle, indent=2, ensure_ascii=True)

    # 6) deliver. One host, one artifact, every platform. Instagram gets a re-host retry when
    # its transcoder rejects the URL (deliver_media) -- the failure mode that lost Part 2/8.
    published = False
    if publishing:
        result["delivery"], published = deliver_media(
            FINAL, meta, title, platforms, required_platforms,
            privacy=args.privacy, tiktok_privacy=args.tiktok_privacy, ib_line=ib_line,
            log_style=(("sharktank-" if topic.get("genre") == "sharktank" else "streamer-")
                       + selected_format),
            log_experiment=(args.format == "auto" and selected_format == "ranking"),
            log_context={"format": selected_format,
                         "content_policy": result.get("content_policy") or "streamer-only",
                         "title_signal_score": (source_entry or {}).get("signal_score"),
                         "duration_sec": (media.get("contract") or {}).get("duration_sec"),
                         "audio": result.get("audio"),
                         "hook_variant": ("sharktank_part" if topic.get("genre") == "sharktank"
                                          else "streamer_payoff_first")})
    elif "export" in platforms:
        result["delivery"], _ = deliver_media(FINAL, meta, title, ["export"],
                                              required_platforms, privacy=args.privacy)

    # A workflow must never look green when one of its promised destinations failed.  Keep the
    # required set separate from the full platform list so optional integrations (currently
    # TikTok/email when their secrets are absent) can be reported without blocking YouTube and
    # Instagram.  If one platform did publish, consume the source once to avoid a duplicate on
    # the next poll; the non-zero exit still makes the partial delivery visible to Actions.
    required_failures = _required_failures(result["delivery"], platforms, required_platforms) \
        if publishing else []
    if required_failures:
        result["required_delivery_failures"] = required_failures

    # A failed build/upload must be retryable. The old code incremented the daily cap before
    # building and marked source clips used before delivery, so one transient LLM, host, or API
    # failure could make later scheduled runs appear to have "stopped" permanently.
    if published:
        result["status"] = "partial_upload" if required_failures else "uploaded"
        daily_increment()
        record_used(RANKED, selected_format, posted=posted)
        _drought_reset()
    elif required_failures:
        result["status"] = "delivery_failed"

    if publishing:
        save_format_state(format_state, selected_format, status=result.get("status", "built"))

    # Refresh the most-successful-video store (state/best_videos.json) with fresh
    # analytics -- best effort, never fails the run (2026-08-24 analytics review).
    if publishing:
        bv, bverr = run_tool_safe("update_best_videos.py", [])
        result["delivery"]["best_videos"] = (
            {"error": bverr.splitlines()[0][:140]} if bverr else
            {p: (bv.get("platforms", {}).get(p, {}).get("most_successful_video") or {}).get("url")
             for p in ("youtube", "instagram")})

    # No-upload runs are the workflow's media-QA mode: keep the finished MP4 until the
    # upload-artifact step can collect it. Real publishing runs may still clean scratch files.
    if not args.keep_tmp and publishing:
        # Wipe the downloaded source clips + intermediates so disk doesn't fill up run to run.
        shutil.rmtree(ROOT / ".tmp" / "rank", ignore_errors=True)
        for p in (CANDS, RANKED, RANK_STORY, FINAL, CAPMETA, ".tmp/music.mp3", ".tmp/email_small.mp4"):
            try:
                (ROOT / p).unlink()
            except (OSError, IsADirectoryError):
                pass

    emit(result)   # ASCII-safe on Windows cp1252 (titles can contain non-cp1252 chars)
    if required_failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
