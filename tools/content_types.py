"""3-type rotation + anti-duplicate claims for @itsmomoclips (ranking-shorts).

Pure stdlib, no network, no repo imports, so it can be unit-tested offline
and dropped into tools/ next to daily_tests.py.

Types:
  SHARK_VERDICT  anchor   - existing Shark Tank part + verdict lower-third
  BEAST_GUESS    anchor   - MrBeast guess/blind-rank. NOTE: this repo has no
                            MrBeast source today (main() is sharktank-only;
                            MrBeast sourcing lives in clipping-auto), so an
                            intended BEAST_GUESS slot falls back to the Shark
                            anchor and is tagged honestly until a Beast pool
                            is added here. It is never tagged BEAST_GUESS
                            unless Beast footage actually rendered.
  GUESS_THE_ASK  active   - Shark part as a guess game (2026-12-31, replaces
                            PODCAST_MONEY in the active 3): banner masks the
                            ask ("GUESS THE ASK: $??? FOR 10%"), scoreboard
                            strip shows A/B/C amount options, caption asks
                            for a comment before the reveal, final-5s
                            verdict card reveals the real ask. Options are
                            derived deterministically from the REAL parsed
                            ask (one true amount + two labelled guess
                            decoys); an unparseable ask falls back to
                            SHARK_VERDICT tagged fallback_reason, never a
                            fabricated amount.
  PODCAST_MONEY  dormant  - curated business-podcast segment code + queue
                            stay in the repo but OUT of the active rotation
                            (queue empty, 0 actual posts on 2026-12-31).
                            Reactivate only via RANKING_ACTIVE_GENRES with
                            a filled, verified queue.

Rotation (2026-12-30 rule, supersedes the staged 2/1/1 plan): 3 active
genres x 2 posts/day = 6 slots/day, interleaved (A, B, C, A, B, C) and
rotated left by (Cairo date ordinal % 3) so each genre leads one day in
three. Cap 6/day rolling 24h with >=3h gap is enforced by
rank_autopost.pacing_decision (the workflow cron already has 6 slots);
SHARKTANK_DAILY_MAX=4 reverts volume instantly without a code edit.
Active genres default to TYPES and can be replaced via
RANKING_ACTIVE_GENRES=GENRE_A,GENRE_B,GENRE_C (exactly 3 distinct).
Daily replacement: daily_genre_replacement() judges ONLY mature (>=72h)
posts whose ACTUAL content_type is the genre (fallback posts never count
for the intended genre), by median views + engagement; the least genre is
replaced only when every active genre has enough mature actual samples
AND a researched, source-ready challenger is queued. Otherwise it is an
honest no-op (insufficient_data / no_researched_challenger) - this module
never fabricates a trending genre or metrics; research supplies the
challenger queue (config/genre_rotation.json) before any swap.

Kill switches (env / repo Variables):
  RANKING_CONTENT_TYPES=off   -> every slot intended SHARK_VERDICT (legacy
                                 behaviour; tagging still records the type)
  RANKING_GUESS_THE_ASK=off   -> GUESS_THE_ASK slots fall back to anchor,
                                 tagged fallback_reason=guess_the_ask_kill_switch
  RANKING_PODCAST_MONEY=off   -> PODCAST_MONEY slots fall back to anchor
  RANKING_CONTENT_TYPE_OVERRIDE=SHARK_VERDICT|BEAST_GUESS|GUESS_THE_ASK|PODCAST_MONEY
                              -> force intended type (manual rounds / QA)

Anti-duplicate: claim BEFORE creating anything. claim_segment() writes
state/content_claims.json atomically and refuses when the same source has an
overlapping [start, end] segment already claimed/published/ambiguous, or the
claim key is in the caller's used-id set (state/used_clips.json). A definitive
build/delivery failure marks the claim "failed" (reclaimable, attempts kept);
published / ambiguous_adopted are terminal and block forever. The workflow
must commit state/content_claims.json (see README) or claims are lost
between runs.

English only: candidate hook/verdict/prompt text containing Arabic-script
characters is rejected at validation time.
"""

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover - tzdata missing
    CAIRO = timezone(timedelta(hours=2), "Africa/Cairo")

SHARK_VERDICT = "SHARK_VERDICT"
BEAST_GUESS = "BEAST_GUESS"
GUESS_THE_ASK = "GUESS_THE_ASK"
PODCAST_MONEY = "PODCAST_MONEY"
# TYPES is the DEFAULT ACTIVE rotation (3 genres x 2/day). PODCAST_MONEY is
# dormant: known + override-able, but never in the default active set.
TYPES = (SHARK_VERDICT, BEAST_GUESS, GUESS_THE_ASK)
DORMANT_TYPES = (PODCAST_MONEY,)
KNOWN_TYPES = TYPES + DORMANT_TYPES

BASE_PATTERN = (SHARK_VERDICT, BEAST_GUESS, GUESS_THE_ASK,
                SHARK_VERDICT, BEAST_GUESS, GUESS_THE_ASK)
POSTS_PER_GENRE_PER_DAY = 2
GENRES_PER_DAY = 3
DAILY_SLOTS = GENRES_PER_DAY * POSTS_PER_GENRE_PER_DAY  # 6
MATURE_AGE_SEC = 72 * 3600
MIN_MATURE_PER_GENRE = 3
CLAIMS_PATH = "state/content_claims.json"
QUEUE_PATH = "config/podcast_money_queue.json"

# Layout/variant defaults per type. layout must stay a build_clip.py --fit
# value (crop|bands|fit|wide); choose_layout() may still override Shark
# layout for wide scenes, and the ACTUAL layout is what gets tagged.
TYPE_DEFAULTS = {
    SHARK_VERDICT: {"layout": "crop", "variant": "shark_verdict_v1"},
    BEAST_GUESS: {"layout": "crop", "variant": "beast_guess_v1"},
    GUESS_THE_ASK: {"layout": "crop", "variant": "guess_the_ask_v1"},
    PODCAST_MONEY: {"layout": "crop", "variant": "podcast_money_v1"},
}

_GENRE_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,40}$")

_ARABIC_RE = re.compile("[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]")
_MONEY_RE = re.compile(
    r"\$\s?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:[KMB]|million|billion|thousand)?\b"
    r"|[0-9]+(?:\.[0-9]+)?\s*%", re.I)
_REVERSAL_WORDS = ("lost", "broke", "bankrupt", "fired", "quit", "debt",
                   "failed", "turned down", "rejected", "walked away",
                   "almost", "secret", "nobody", "mistake", "regret")
_TERMINAL = ("claimed", "published", "ambiguous_adopted")


def _env(env, name):
    return str((env or {}).get(name) or "").strip()


def _off(env, name):
    return _env(env, name).lower() in ("0", "off", "false", "no")


def cairo_date(now_epoch):
    return datetime.fromtimestamp(float(now_epoch), tz=CAIRO).date()


def valid_genre_token(genre):
    return bool(_GENRE_TOKEN_RE.match(str(genre or "")))


def active_genres(env):
    """3 active genres: RANKING_ACTIVE_GENRES override or the default TYPES.

    Invalid override (not exactly 3 distinct UPPER_SNAKE tokens) falls back
    to TYPES rather than breaking the daily run. A dormant genre
    (PODCAST_MONEY) may be reactivated explicitly this way; a token with no
    renderer falls back per-slot tagged no_renderer_for_genre:<GENRE>.
    NOTE: a stale repo Variable naming the old trio would override the new
    default - check RANKING_ACTIVE_GENRES at push/manual-round time.
    """
    raw = _env(env, "RANKING_ACTIVE_GENRES")
    if raw:
        genres = tuple(g.strip().upper() for g in raw.split(",") if g.strip())
        if (len(genres) == GENRES_PER_DAY
                and len(set(genres)) == GENRES_PER_DAY
                and all(valid_genre_token(g) for g in genres)):
            return genres
    return TYPES


def daily_pattern(env, now_epoch):
    """6-slot pattern: each active genre twice, interleaved, lead rotates."""
    genres = active_genres(env)
    shift = cairo_date(now_epoch).toordinal() % GENRES_PER_DAY
    lead = genres[shift:] + genres[:shift]
    return lead + lead


def intended_type(env, now_epoch, slot_index):
    """Intended content type for the next publish slot. Pure; never raises."""
    if _off(env, "RANKING_CONTENT_TYPES"):
        return SHARK_VERDICT
    override = _env(env, "RANKING_CONTENT_TYPE_OVERRIDE").upper()
    if override in KNOWN_TYPES or override in active_genres(env):
        return override
    slot = max(0, int(slot_index or 0))
    pattern = daily_pattern(env, now_epoch)
    return pattern[slot % len(pattern)]


# --- Daily genre replacement (research-first, mature tagged data only) -------

def _median(values):
    vals = sorted(values)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def genre_scores(active, metric_rows, now_epoch,
                 mature_age_sec=MATURE_AGE_SEC):
    """Per-genre mature medians from ACTUAL-tagged metric rows.

    metric_rows: dicts with content_type (actual rendered type),
    published_at (epoch), views, likes, comments. Rows younger than
    mature_age_sec, rows whose actual type is not an active genre
    (fallback posts are tagged with the anchor type, so they can never
    inflate the intended genre), and rows without numeric views are
    excluded. score = median(views + 20*(likes+comments)) so engagement
    counts beside views without swamping them; median_views and
    median_engagement_rate are reported separately for the audit.
    """
    now = float(now_epoch)
    by_genre = {g: [] for g in active}
    for row in metric_rows or []:
        genre = str((row or {}).get("content_type") or "").upper()
        if genre not in by_genre:
            continue
        try:
            published = float(row.get("published_at"))
            views = float(row.get("views"))
            likes = float(row.get("likes") or 0)
            comments = float(row.get("comments") or 0)
        except (TypeError, ValueError):
            continue
        if now - published < mature_age_sec:
            continue
        by_genre[genre].append((views, likes, comments))
    scores = {}
    for genre, rows in by_genre.items():
        scores[genre] = {
            "mature_posts": len(rows),
            "median_views": _median([r[0] for r in rows]),
            "median_engagement_rate": _median(
                [(r[1] + r[2]) / r[0] if r[0] > 0 else 0.0 for r in rows]),
            "score": _median([r[0] + 20.0 * (r[1] + r[2]) for r in rows]),
        }
    return scores


def daily_genre_replacement(active, metric_rows, challengers, now_epoch,
                            min_mature=MIN_MATURE_PER_GENRE):
    """Decide today's genre swap. Pure; never fabricates data or genres.

    Returns dict: action=replace|keep, reason, scores, and on replace
    out_genre/in_genre/new_active. A swap requires: every active genre
    has >= min_mature mature ACTUAL-tagged posts (a genre that only ever
    fell back to the anchor is insufficient_data, not least-performing),
    and the first challenger is researched + source_ready + not active,
    with a valid genre token and non-empty research evidence. Entries
    already promoted/dormant/retired (e.g. the GUESS_THE_ASK queue record
    kept for provenance after its 2026-12-31 promotion) are skipped, so a
    stale queue record can never re-enter without fresh research. A
    challenger's "replaces" field is reported as replaces_hint only; the
    out genre is always the mature-median least performer here. (The
    2026-12-31 GUESS_THE_ASK swap was a source-readiness decision made by
    the coordinator while this function read insufficient_data - it is NOT
    a metric win and this function does not claim one.)
    The caller (daily research/audit) applies new_active via
    RANKING_ACTIVE_GENRES / config/genre_rotation.json and logs it.
    """
    active = tuple(str(g).upper() for g in (active or TYPES))
    scores = genre_scores(active, metric_rows, now_epoch)
    thin = [g for g in active if scores[g]["mature_posts"] < min_mature]
    if thin:
        return {"action": "keep", "reason": "insufficient_data",
                "thin_genres": thin, "scores": scores, "active": list(active)}
    challenger = None
    replaces_hint = None
    for cand in challengers or []:
        genre = str((cand or {}).get("genre") or "").strip().upper()
        status = str((cand or {}).get("status") or "").strip().lower()
        if (valid_genre_token(genre) and genre not in active
                and not status.startswith(("promoted", "dormant", "retired"))
                and cand.get("researched") is True
                and cand.get("source_ready") is True
                and str(cand.get("evidence") or "").strip()):
            challenger = genre
            hint = str(cand.get("replaces") or "").strip().upper()
            replaces_hint = hint if hint in active else None
            break
    if not challenger:
        return {"action": "keep", "reason": "no_researched_challenger",
                "scores": scores, "active": list(active)}
    out_genre = min(active, key=lambda g: scores[g]["score"])
    new_active = [challenger if g == out_genre else g for g in active]
    return {"action": "replace", "reason": "least_performing_mature_median",
            "out_genre": out_genre, "in_genre": challenger,
            "replaces_hint": replaces_hint,
            "new_active": new_active, "scores": scores,
            "active": list(active)}


def podcast_enabled(env):
    return not _off(env, "RANKING_CONTENT_TYPES") and \
        not _off(env, "RANKING_PODCAST_MONEY")


def guess_enabled(env):
    return not _off(env, "RANKING_CONTENT_TYPES") and \
        not _off(env, "RANKING_GUESS_THE_ASK")


def tag_block(intended, actual, layout=None, variant=None,
              fallback_reason=None, claim_key=None):
    """Tag dict merged into ledger co_treatments + ig_post_log context.

    content_type is always the type that ACTUALLY rendered; intended_type
    preserves what the rotation wanted, so fallback days never inflate a
    challenger type's sample in the weekly median/ER comparison.
    """
    defaults = TYPE_DEFAULTS.get(actual, {})
    return {
        "content_type": actual,
        "intended_type": intended,
        "layout": layout or defaults.get("layout"),
        "variant": variant or defaults.get("variant"),
        "fallback_reason": fallback_reason,
        "claim_key": claim_key,
    }


# --- Anti-duplicate claim registry -------------------------------------------

def claim_key(content_type, source_id, start_sec, end_sec):
    raw = f"{content_type}|{source_id}|{float(start_sec):.1f}|{float(end_sec):.1f}"
    digest = hashlib.sha256(raw.encode()).hexdigest()[:12]
    return f"{content_type}:{source_id}:{float(start_sec):.0f}-{float(end_sec):.0f}:{digest}"


def load_claims(root="."):
    path = os.path.join(str(root), CLAIMS_PATH)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {"claims": {}}
    if not isinstance(data, dict) or not isinstance(data.get("claims"), dict):
        return {"claims": {}}
    return data


def _save_claims(data, root="."):
    path = os.path.join(str(root), CLAIMS_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)  # atomic: a crash never leaves a torn registry
    return path


def find_blocking_claim(claims, source_id, start_sec, end_sec):
    """Existing terminal claim overlapping this segment of the same source."""
    for key, entry in (claims.get("claims") or {}).items():
        if entry.get("status") not in _TERMINAL:
            continue
        if str(entry.get("source_id")) != str(source_id):
            continue
        try:
            other_start = float(entry.get("start_sec"))
            other_end = float(entry.get("end_sec"))
        except (TypeError, ValueError):
            continue
        if float(start_sec) < other_end and other_start < float(end_sec):
            return key
    return None


def claim_segment(root, content_type, source_id, start_sec, end_sec,
                  used_ids=None, now=None):
    """Claim a segment BEFORE download/render. Returns (key, None) on success
    or (None, reason) when blocked. Caller must not create media on a block.
    """
    key = claim_key(content_type, source_id, start_sec, end_sec)
    if used_ids and key in {str(u) for u in used_ids}:
        return None, "already_in_used_clips"
    data = load_claims(root)
    blocking = find_blocking_claim(data, source_id, start_sec, end_sec)
    if blocking:
        return None, f"overlaps_claim:{blocking}"
    previous = (data["claims"].get(key) or {})
    data["claims"][key] = {
        "content_type": content_type,
        "source_id": str(source_id),
        "start_sec": float(start_sec),
        "end_sec": float(end_sec),
        "status": "claimed",
        "attempts": int(previous.get("attempts") or 0) + 1,
        "claimed_at": float(now if now is not None else time.time()),
        "published_at": previous.get("published_at"),
        "buffer_post_id": previous.get("buffer_post_id"),
    }
    _save_claims(data, root)
    return key, None


def mark_claim(root, key, status, buffer_post_id=None, now=None):
    """status: published | ambiguous_adopted | failed. Never raises."""
    if not key:
        return False
    try:
        data = load_claims(root)
        entry = data["claims"].get(key)
        if entry is None:
            return False
        entry["status"] = status
        if status in ("published", "ambiguous_adopted"):
            entry["published_at"] = float(now if now is not None else time.time())
        if buffer_post_id:
            entry["buffer_post_id"] = buffer_post_id
        _save_claims(data, root)
        return True
    except Exception:
        return False


# --- GUESS_THE_ASK (active from 2026-12-31) -----------------------------------
# Guess game over the existing Shark pool: the banner masks the ask, the
# scoreboard strip carries A/B/C amount options, the caption asks for a
# comment before the reveal, and the final-5s verdict card reveals the real
# ask. Honesty rules: the true option is the REAL parsed ask; the two decoys
# are presented only as guess options (never claimed as facts); an ask that
# cannot be parsed defensibly returns None so the caller falls back to
# SHARK_VERDICT tagged fallback_reason=ask_unparseable. A bare money number
# (sales, valuation, a Shark's counter-offer) is NOT an ask: parsing requires
# the "$X for Y%" ask shape or an ask keyword next to the amount.

_ASK_MONEY = (r"\$\s?[0-9][0-9,]*(?:\.[0-9]+)?\s*"
              r"(?:K|M|B|million|billion|thousand)?")
_ASK_FOR_PCT_RE = re.compile(
    r"(" + _ASK_MONEY + r")\s+for\s+([0-9]+(?:\.[0-9]+)?)\s*(?:%|percent\b)",
    re.I)
_ASK_MONEY_RE = re.compile(_ASK_MONEY, re.I)
_ASK_KEYWORDS = ("ask", "asking", "asks", "seeking", "seeks", "want", "wants",
                 "raising", "raise", "investment of", "looking for")
_ASK_MIN_VALUE = 1000.0
_ASK_MAX_VALUE = 50_000_000.0


def _money_value_of(token):
    m = re.match(r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
                 r"(K|M|B|million|billion|thousand)?", str(token or ""), re.I)
    if not m:
        return None
    mult = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6,
            "b": 1e9, "billion": 1e9}.get((m.group(2) or "").lower(), 1.0)
    return float(m.group(1).replace(",", "")) * mult


def fmt_money(value):
    """$500K / $1.25M / $750 display form (same shape as rank_autopost)."""
    value = float(value)
    if value >= 1e6:
        return f"${value / 1e6:.2f}".rstrip("0").rstrip(".") + "M"
    if value >= 1e3:
        text = f"${value / 1e3:.1f}".rstrip("0").rstrip(".")
        return text + "K"
    return f"${value:.0f}"


def parse_ask(text):
    """Real ask from title/hook text, or None. Never invents a number.

    Returns {value, ask_str, pct_str|None, basis} where basis is
    "money_for_pct" ("$500K for 10%") or "ask_keyword" ("asking for $250K").
    """
    blob = str(text or "")
    m = _ASK_FOR_PCT_RE.search(blob)
    if m:
        value = _money_value_of(m.group(1))
        pct = float(m.group(2))
        if value and _ASK_MIN_VALUE <= value <= _ASK_MAX_VALUE \
                and 0 < pct <= 100:
            return {"value": value, "ask_str": fmt_money(value),
                    "pct_str": m.group(2), "basis": "money_for_pct"}
        return None
    for match in _ASK_MONEY_RE.finditer(blob):
        before = blob[max(0, match.start() - 32):match.start()].lower()
        after = blob[match.end():match.end() + 16].lower()
        if not (any(k in before for k in _ASK_KEYWORDS)
                or after.strip().startswith(("investment", "ask"))):
            continue
        value = _money_value_of(match.group(0))
        if not value or not _ASK_MIN_VALUE <= value <= _ASK_MAX_VALUE:
            continue
        pct_match = re.search(r"for\s+([0-9]+(?:\.[0-9]+)?)\s*(?:%|percent\b)",
                              blob[match.end():match.end() + 40], re.I)
        pct_str = None
        if pct_match and 0 < float(pct_match.group(1)) <= 100:
            pct_str = pct_match.group(1)
        return {"value": value, "ask_str": fmt_money(value),
                "pct_str": pct_str, "basis": "ask_keyword"}
    return None


def mask_money(text):
    """Replace every $ amount with $??? so titles/captions cannot spoil
    the guess. Percentages stay (they are part of the banner hook)."""
    return _ASK_MONEY_RE.sub("$???", str(text or ""))


def _nice_amount(value):
    """Round a decoy to 2 significant figures ($166.5K -> $170K)."""
    if value <= 0:
        return value
    import math
    step = 10 ** (math.floor(math.log10(value)) - 1)
    return round(value / step) * step


def guess_options(ask_value, seed_key=""):
    """A/B/C options: the real ask + two deterministic decoys, shuffled.

    Decoys are half/double the real ask (nice-rounded), so they are always
    plausible for the pitch's scale. Order is a deterministic permutation
    keyed by seed_key (video/part), so the correct letter is not always B
    and the same part always renders the same options.
    """
    real = float(ask_value)
    decoys = None
    for low_f, high_f in ((0.5, 2.0), (0.4, 2.5), (0.6, 1.7)):
        low, high = _nice_amount(real * low_f), _nice_amount(real * high_f)
        if low != real and high != real and low != high and low > 0:
            decoys = (low, high)
            break
    if decoys is None:  # pragma: no cover - defensive, factors above cover it
        decoys = (real * 0.5, real * 2.0)
    amounts = [(decoys[0], False), (real, True), (decoys[1], False)]
    digest = hashlib.sha256(str(seed_key or "").encode()).hexdigest()
    order = [(0, 1, 2), (0, 2, 1), (1, 0, 2),
             (1, 2, 0), (2, 0, 1), (2, 1, 0)][int(digest[:8], 16) % 6]
    options = []
    for i, idx in enumerate(order):
        value, is_correct = amounts[idx]
        options.append({"letter": "ABC"[i], "value": value,
                        "amount_str": fmt_money(value),
                        "is_correct": is_correct})
    return options


def guess_overlay(title, hook, seed_key="", env=None):
    """(plan, None) or (None, fallback_reason) for one Shark part.

    plan carries every overlay string the renderer needs, all English and
    within build_clip caps (banner persistent, scoreboard cells <=72 chars,
    verdict <=64, stamp, CTA <=26). The banner masks the amount; only the
    final scoreboard cell + verdict card reveal it.
    """
    if not guess_enabled(env or {}):
        return None, "guess_the_ask_kill_switch"
    ask = parse_ask(f"{title or ''} {hook or ''}")
    if not ask:
        return None, "ask_unparseable"
    options = guess_options(ask["value"], seed_key=seed_key)
    correct = next(o for o in options if o["is_correct"])
    pct = ask["pct_str"]
    banner = (f"GUESS THE ASK: $??? FOR {pct}%!" if pct
              else "GUESS THE ASK: $???!")
    options_line = " | ".join(f"{o['letter']} {o['amount_str']}"
                               for o in options)
    reveal = f"ANSWER {correct['letter']}: {ask['ask_str']}"
    verdict = (f"REVEAL: {correct['letter']} = {ask['ask_str']}"
               + (f" FOR {pct}%" if pct else "") + " - GOT IT?")
    caption_prompt = (
        "Guess the ask before the reveal: comment "
        + ", ".join(f"{o['letter']} ({o['amount_str']})" for o in options)
        + ". Which one is real?")
    plan = {
        "banner_hook": banner[:64],
        "scoreboard_cells": [[0.0, options_line[:72]],
                             [0.45, "COMMENT A, B OR C"],
                             [0.90, reveal[:72]]],
        "stamp_text": "GUESS!",
        "verdict_text": verdict[:64],
        "cta_text": "FOLLOW FOR MORE ASKS",
        "caption_prompt": caption_prompt,
        "layout": "crop",
        "variant": "guess_the_ask_v1",
        "ask_value": ask["value"],
        "ask_str": ask["ask_str"],
        "pct_str": pct,
        "ask_basis": ask["basis"],
        "options": options,
        "correct_letter": correct["letter"],
    }
    for field in ("banner_hook", "verdict_text", "caption_prompt"):
        if _ARABIC_RE.search(plan[field]):  # pragma: no cover - generated EN
            return None, "non_english_overlay"
    return plan, None


# --- PODCAST_MONEY candidates (DORMANT from 2026-12-31) -----------------------
# Curated queue only (config/podcast_money_queue.json). No automatic channel
# scraping: a human/agent must have verified the segment is self-contained
# (money number or reversal understandable with zero prior context), which
# is also the originality/rights gate. Empty queue -> anchor fallback.

def validate_podcast_candidate(candidate):
    """Returns (ok, [reasons]). All text fields English-only, overlay-sized."""
    c = candidate or {}
    reasons = []
    for field in ("id", "video_id", "url", "source_title", "speaker",
                  "hook", "verdict", "source_credit"):
        if not str(c.get(field) or "").strip():
            reasons.append(f"missing:{field}")
    try:
        start = float(c.get("start_sec"))
        duration = float(c.get("duration_sec"))
        if start < 0:
            reasons.append("start_negative")
        if not 20.0 <= duration <= 50.0:
            reasons.append("duration_outside_20_50s")
    except (TypeError, ValueError):
        reasons.append("start_or_duration_not_numeric")
    if c.get("self_contained") is not True:
        reasons.append("not_marked_self_contained")
    hook = str(c.get("hook") or "")
    verdict = str(c.get("verdict") or "")
    blob = f"{hook} {verdict} {c.get('money_number') or ''} {c.get('reversal') or ''}"
    if not _MONEY_RE.search(blob) and not any(
            w in blob.lower() for w in _REVERSAL_WORDS):
        reasons.append("no_money_number_or_reversal")
    if len(hook) > 64:
        reasons.append("hook_over_64_chars")
    if len(verdict) > 64:
        reasons.append("verdict_over_64_chars")
    for field in ("hook", "verdict", "caption_prompt"):
        if _ARABIC_RE.search(str(c.get(field) or "")):
            reasons.append(f"arabic_text:{field}")
    return (not reasons), reasons


def load_queue(root="."):
    path = os.path.join(str(root), QUEUE_PATH)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return []
    rows = data.get("candidates") if isinstance(data, dict) else data
    return [r for r in (rows or []) if isinstance(r, dict)]


def podcast_overlay(candidate):
    """Overlay/caption spec for one validated candidate (English only).

    Hook banner = money number/reversal in first 2s; verdict card rides the
    existing build_clip --verdict-text lower-third (final 5s, <=64 chars);
    stamp = speaker credit so the source is named on screen.
    """
    c = candidate or {}
    verdict = str(c.get("verdict") or "").strip()
    if verdict and not verdict.upper().startswith("VERDICT"):
        verdict = f"VERDICT: {verdict}"
    return {
        "banner_hook": str(c.get("hook") or "").strip().upper()[:64],
        "verdict_text": verdict[:64],
        "stamp_text": f"{c.get('speaker', '')} - {c.get('source_title', '')}"[:64],
        "caption_prompt": str(c.get("caption_prompt") or
                              "Would you have done the same?"),
        "cta_text": "FOLLOW FOR MORE MONEY CLIPS",
        "layout": "crop",            # speaker-track crop; bands only if wide
        "variant": "podcast_money_v1",
        "hashtags": ["podcast", "business", "money", "startup", "shorts"],
        "caption_core": "business podcast money startup founder",
    }


def claim_next_podcast(root, env, used_ids=None, now=None):
    """Select + claim the first valid unclaimed candidate, atomically enough
    for the single-runner workflow. Returns (candidate, key, None) or
    (None, None, reason). The claim is written before any media is created.
    """
    if not podcast_enabled(env):
        return None, None, "podcast_kill_switch"
    queue = load_queue(root)
    if not queue:
        return None, None, "podcast_queue_empty"
    skipped = []
    for candidate in queue:
        ok, reasons = validate_podcast_candidate(candidate)
        if not ok:
            skipped.append(f"{candidate.get('id')}:{'/'.join(reasons)}")
            continue
        start = float(candidate["start_sec"])
        end = start + float(candidate["duration_sec"])
        key, block = claim_segment(root, PODCAST_MONEY,
                                   candidate["video_id"], start, end,
                                   used_ids=used_ids, now=now)
        if key:
            return candidate, key, None
        skipped.append(f"{candidate.get('id')}:{block}")
    return None, None, "no_unclaimed_candidate:" + ";".join(skipped[:5])
