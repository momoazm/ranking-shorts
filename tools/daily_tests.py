"""Shared daily feature-test framework (pure, agent-free, no network).

First batch: Shark Tank ranking clips (@itsmomoclips, ranking-shorts),
2026-12-29 .. 2027-01-04, one feature per day vs same-day champion/control
posts. Design: hidden_files/daily-tests-2026-12-28/{framework,research-shark-tank}.md
in the weekly-instagram-growth-updates goal. This module is written to be
duplicated verbatim into clipping-auto later (same field names both repos);
repo-specific rendering stays in rank_autopost.py / build_clip.py.

Rules implemented here:
- Experiment date = Africa/Cairo calendar date at publish time.
- Within-day split for ranking (<=4/day): slot pattern T C C T
  (test, champion, champion, test) by publish order that Cairo day.
  A failed publish does not consume a slot (caller derives slot_index from
  already-published post times); a published / ambiguous-adopted post does.
- Kill switches (env, repo Variables; both spellings accepted, the
  DAILY_TESTS_* spelling wins): DAILY_TESTS_ENABLED / DAILY_TEST_ENABLED,
  DAILY_TESTS_FEATURE / DAILY_TEST_FEATURE (override today's feature),
  DAILY_TESTS_DISABLED / DAILY_TEST_DISABLED_FEATURES (comma list),
  DAILY_TESTS_ARM_PCT / DAILY_TEST_ARM_PCT (0-100 test-arm share override).
  Precedence: master kill > disabled list > feature override > calendar.
  Kill switches change rendering only, never tagging.
- TTS is NOT a daily-test feature and must stay off: realistic AI voiceover
  needs Instagram's AI label and the Buffer/API label route is unverified
  (research-shark-tank.md section 2). Nothing here enables it.

All functions are pure: env is passed in as a mapping, "now" as an epoch.
"""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover - tzdata missing: Cairo is UTC+2 year-round since 2023 DST reintroduction is Apr-Oct (+3); fallback is approximate and only affects date boundary
    CAIRO = timezone(timedelta(hours=2), "Africa/Cairo")

ACCOUNT = "@itsmomoclips"
REPO = "ranking-shorts"
CHAMPION_ID = "champion-2026-12-27"
SCHEMA_VERSION = 1

# feature_id -> (version, hypothesis). feature_id is stable forever; a changed
# hypothesis is a new version, never a silent edit.
FEATURES = {
    "st_send_caption": (1, "named send recipient + searchable keyword first line "
                           "earns sends/search discovery vs template caption"),
    "st_reaction_open": (1, "harshest-reaction cold open + rewind holds watch "
                            "time vs chronological part"),
    "st_scoreboard": (1, "persistent deal-math scoreboard filling live beats "
                         "final-5s-only verdict lower-third"),
    "st_arabic_verdict": (1, "Arabic verdict/commentary layer reaches the "
                             "Egyptian Shark Tank audience English-only misses"),
    "st_over_under": (1, "early debatable OVERRATED/UNDERRATED/ROBBED stamp + "
                         "ask-for-the-correction earns comments"),
    "st_short_cut": (1, "25-35s silence-trimmed cut completes/loops more than "
                        "the ~56s part"),
    "st_outcome_card": (1, "sourced where-are-they-now outcome card + save "
                           "recap earns saves/sends"),
}

# Explicit calendar (Africa/Cairo dates). Outside these dates there is no
# calendar feature: every post is champion unless DAILY_TESTS_FEATURE
# overrides. Deliberately not a weekday rotation yet -- batch 1 is one
# screen per feature; the Sunday weekly job generates later calendars.
CALENDAR = {
    "2026-12-29": "st_send_caption",
    "2026-12-30": "st_reaction_open",
    "2026-12-31": "st_scoreboard",
    # 2027-01-01: st_arabic_verdict cancelled 2026-12-28 (English only);
    # champion/control day, no Arabic captions on any account.
    "2027-01-02": "st_over_under",
    "2027-01-03": "st_short_cut",
    "2027-01-04": "st_outcome_card",
}

# ranking <=4/day: 2 test / 2 champion, interleaved. Prefix rule for fewer
# posts (a 1-post day is test-only and flagged control_missing).
SLOT_PATTERN = ("test", "champion", "champion", "test")

LEDGER_PATH = "state/experiment_ledger.jsonl"


def _env(env, *names):
    for name in names:
        value = (env or {}).get(name)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def experiment_date(now_epoch):
    """Africa/Cairo calendar date (YYYY-MM-DD) for an epoch timestamp."""
    return datetime.fromtimestamp(float(now_epoch), tz=CAIRO).date().isoformat()


def slot_index_for(post_times, now_epoch):
    """Publish-order slot today = posts already published on this Cairo date.

    post_times: epoch list from the pacing ledger. Failed publishes never
    record a post time, so they never consume a slot.
    """
    today = experiment_date(now_epoch)
    return sum(1 for t in (post_times or [])
               if experiment_date(t) == today and float(t) <= float(now_epoch) + 60)


def bucket(experiment_id, account, source_id, part_key):
    """Deterministic 0-99 bucket, always logged (audit / ARM_PCT assignment)."""
    key = f"{experiment_id}|{account}|{source_id or ''}|{part_key or ''}"
    return int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100


def resolve_treatment(env, now_epoch, slot_index, source_id="", part_key="",
                      account=ACCOUNT):
    """Today's treatment block for one post. Pure; never raises on bad env.

    Returns the framework section-2 block plus kill_switch / control_missing.
    arm is "test" or "champion" (champion = the control arm: today's
    shipped stack -- hook A/B, verdict lower-third, arguable prompt, pacing).
    """
    env = env or {}
    exp_date = experiment_date(now_epoch)
    weekday = datetime.fromtimestamp(float(now_epoch), tz=CAIRO).strftime("%a").lower()
    iso = datetime.fromtimestamp(float(now_epoch), tz=CAIRO).date().isocalendar()
    week_id = f"{iso[0]}-W{iso[1]:02d}"
    slot = max(0, int(slot_index or 0))

    calendar_feature = CALENDAR.get(exp_date)
    override = _env(env, "DAILY_TESTS_FEATURE", "DAILY_TEST_FEATURE")
    disabled = {s.strip() for s in _env(
        env, "DAILY_TESTS_DISABLED", "DAILY_TEST_DISABLED_FEATURES").split(",") if s.strip()}
    enabled_raw = _env(env, "DAILY_TESTS_ENABLED", "DAILY_TEST_ENABLED").lower()
    master_off = enabled_raw in ("0", "off", "false", "no")

    feature = override or calendar_feature
    kill_switch = None
    if feature == "st_arabic_verdict":
        # English-only rule (2026-12-28): Arabic verdict never renders,
        # even via DAILY_TESTS_FEATURE override.
        kill_switch = "english_only_no_arabic"
    if kill_switch:
        pass
    elif master_off:
        kill_switch = "DAILY_TESTS_ENABLED"
    elif feature and feature in disabled:
        kill_switch = "DAILY_TESTS_DISABLED"
    elif feature and feature not in FEATURES:
        # Unknown override (typo / future feature): never render it, tag why.
        kill_switch = "unknown_feature"
    if kill_switch:
        feature_rendered = None
    else:
        feature_rendered = feature

    experiment_id = (f"{week_id}-{account.lstrip('@')}-{feature}"
                     if feature else f"{week_id}-{account.lstrip('@')}-champion")
    b = bucket(experiment_id, account, source_id, part_key)

    arm_pct_raw = _env(env, "DAILY_TESTS_ARM_PCT", "DAILY_TEST_ARM_PCT")
    if feature_rendered is None:
        arm, assignment = "champion", "slot-pattern"
    elif arm_pct_raw:
        try:
            pct = max(0, min(100, int(float(arm_pct_raw))))
        except ValueError:
            pct = 50
        arm = "test" if b < pct else "champion"
        assignment = "arm-pct"
    else:
        arm = SLOT_PATTERN[slot % len(SLOT_PATTERN)]
        assignment = "override" if override else "slot-pattern"

    version = FEATURES[feature][0] if feature in FEATURES else None
    return {
        "experiment_id": experiment_id,
        "feature_id": feature,               # calendar/override feature (control rows carry it too)
        "feature_rendered": feature_rendered if arm == "test" else None,
        "feature_version": version,
        "arm": arm,                          # test | champion (control)
        "champion_id": CHAMPION_ID,
        "experiment_date": exp_date,
        "week_id": week_id,
        "weekday": weekday,
        "slot_index": slot,
        "assignment": assignment,
        "bucket": b,
        "kill_switch": kill_switch,
        # A day that ends with only slot 0 published has no control; the
        # weekly reader flags it. Per-row we can only say slot 0 is test.
        "control_missing": bool(arm == "test" and slot == 0 and assignment == "arm-pct"
                                and arm_pct_raw and _safe_pct(arm_pct_raw) >= 100),
    }


def _safe_pct(raw):
    try:
        return max(0, min(100, int(float(raw))))
    except (TypeError, ValueError):
        return 50


def is_test(treatment, feature_id):
    return bool(treatment and treatment.get("arm") == "test"
                and treatment.get("feature_rendered") == feature_id)


# --- Day 1: st_send_caption -------------------------------------------------
_SEND_RECIPIENTS = (
    "Send this to the friend who would overpay for this",
    "Send this to a founder who needs to hear this",
    "Send this to someone who would take this deal",
    "Send this to the friend who always backs the wrong pitch",
)
_MONEY_RE = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KMB]|million|billion|thousand)?", re.I)
_PCT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")


def parse_ask(text):
    """(money_str, pct_str, valuation_float_or_None) from title/hook text.

    Never invents numbers: unparseable pieces come back None.
    """
    text = str(text or "")
    m = _MONEY_RE.search(text)
    pct = _PCT_RE.search(text)
    money = m.group(0).replace(" ", "").upper() if m else None
    pct_s = pct.group(1) if pct else None
    valuation = None
    if m and pct_s and float(pct_s) > 0:
        value = float(m.group(1).replace(",", ""))
        mult = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6,
                "b": 1e9, "billion": 1e9}.get((m.group(2) or "").lower(), 1.0)
        valuation = value * mult / (float(pct_s) / 100.0)
    return money, pct_s, valuation


def fmt_money(value):
    if value is None:
        return None
    if value >= 1e6:
        return f"${value / 1e6:.2f}".rstrip("0").rstrip(".") + "M"
    if value >= 1e3:
        return f"${value / 1e3:.0f}K"
    return f"${value:.0f}"


def send_caption(base_caption, title, hook, part_index, prompt):
    """Day-1 test caption, or None to fall back to the control caption.

    Line 1 searchable/specific with digits, line 2 one named send recipient,
    then the shipped arguable prompt; hashtags from the control caption are
    kept (<=5) but generic #business/#investment are dropped when a more
    specific tag is present. One CTA leads (send); prompt follows.
    """
    money, pct, _val = parse_ask(f"{title} {hook}")
    if not money:
        return None  # unparsed ask -> control caption (research Day 1)
    ask = f"{money} for {pct}% " if pct else f"{money} "
    headline = f"Shark Tank pitch: {ask}— deal or walk away?"
    recipient = _SEND_RECIPIENTS[(int(part_index or 1) - 1) % len(_SEND_RECIPIENTS)]
    tags = re.findall(r"#\w+", base_caption or "")
    specific = [t for t in tags if t.lower() not in ("#business", "#investment")]
    tags = (specific or tags)[:5]
    lines = [headline, recipient + " 👀"]
    if prompt:
        lines.append(prompt)
    if tags:
        lines.append(" ".join(tags))
    return "\n".join(lines)


# --- Day 2: st_reaction_open ------------------------------------------------
_DEAL_WORDS = ("deal", "offer", "invest", "i'm in", "im in", "yes!", "accept")


def reaction_open_plan(duration_sec, title, hook, opener_sec=1.2, cap_sec=59.0):
    """Plan the reaction-first re-edit, or (None, reason) to post control.

    Prepend the last `opener_sec` (usually the verdict/reaction), then play
    the part through so it lands again in context. Total stays under the
    <60s media contract: if opener+part would exceed cap, the body is
    shortened from the end by the excess only (those seconds are the opener,
    already seen). Spoiler guard: titles/hooks signalling a deal are
    skipped -- opening on "I'm in" kills the unresolved binary. This is a
    heuristic; the no-upload QA render is the real check.
    """
    dur = float(duration_sec or 0)
    if dur < 12:
        return None, "too_short"
    text = f"{title} {hook}".lower()
    if any(w in text for w in _DEAL_WORDS):
        return None, "spoiler_guard_deal_words"
    body = dur
    truncated = 0.0
    if opener_sec + body > cap_sec:
        truncated = opener_sec + body - cap_sec
        body = cap_sec - opener_sec
    return {"opener_sec": opener_sec, "body_sec": round(body, 3),
            "total_sec": round(opener_sec + body, 3),
            "body_truncated_sec": round(truncated, 3),
            "rewind_label": "REWIND: THE PITCH"}, None


# --- Day 3: st_scoreboard ---------------------------------------------------
def scoreboard_cells(title, hook):
    """Persistent scoreboard cells [(fraction_of_duration, text), ...].

    Criterion frame 1, cells pop in at fixed fractions (transcript timing
    for deal-math is not reliably available), verdict stays "?" until the
    final cell. Unknown numbers show an em dash, never invented figures.
    """
    money, pct, valuation = parse_ask(f"{title} {hook}")
    ask = f"{money}/{pct}%" if money and pct else (money or "—")
    val = fmt_money(valuation) or "—"
    return [
        (0.0, "WOULD YOU PAY THIS VALUATION?"),
        (0.08, f"ASK {ask} | VAL {val} | VERDICT ?"),
        (0.50, f"ASK {ask} | VAL {val} | SHARKS ?/5"),
        (0.97, f"ASK {ask} | VAL {val} | DEAL OR OUT?"),
    ]


# --- Day 4: st_arabic_verdict (hook: caption layer; overlay gated) ----------
# Fixed, reviewed-once templates (Egyptian colloquial prompts). Do NOT
# machine-translate per post. Arabic burned-in overlay additionally needs
# an Arabic-shaping font verified in a no-upload QA render (Anton has no
# Arabic glyphs); rank_autopost only passes it when
# RANKING_ARABIC_FONT_VERIFIED=1, otherwise caption-only + logged skip.
ARABIC_BANNERS = ("أغلى عرض في تاريخ البرنامج؟", "صفقة ولا نصب؟",
                  "تدفع الرقم ده؟", "الشاركس هيوافقوا؟")
ARABIC_PROMPTS = ("تدفع ولا تمشي؟", "إنت مع المؤسس ولا مع الشاركس؟",
                  "تدي كام في المية مقابل الفلوس دي؟")


def arabic_caption(base_caption, part_index):
    """English searchable first line retained + Arabic verdict prompt."""
    idx = (int(part_index or 1) - 1)
    banner = ARABIC_BANNERS[idx % len(ARABIC_BANNERS)]
    prompt = ARABIC_PROMPTS[idx % len(ARABIC_PROMPTS)]
    return f"{banner}\n{base_caption}\n\n{prompt}", banner, prompt


# --- Day 5: st_over_under ---------------------------------------------------
def over_under_stamp(title, hook):
    """Rule-based stamp (never random, never asserts an unknown outcome).

    (stamp, reason) or (None, reason). High valuation with no sales signal
    in the text -> OVERRATED; small ask -> UNDERRATED only as a valuation
    judgment, phrased so the ending cannot contradict it.
    """
    money, pct, valuation = parse_ask(f"{title} {hook}")
    if not money or valuation is None:
        return None, "unparsed_ask"
    if valuation >= 2_000_000:
        return "OVERRATED", f"{fmt_money(valuation)} valuation"
    if valuation <= 500_000:
        return "UNDERRATED", f"only {fmt_money(valuation)} valuation"
    return "ROBBED?", f"{money} for {pct}% = {fmt_money(valuation)}"


# --- Day 6: st_short_cut ----------------------------------------------------
def short_cut_plan(words, duration_sec, target_max=35.0, floor_sec=20.0):
    """Transcript-gap keep-segments plan, or (None, reason) to post control.

    words: [{word,start,end}, ...] relative to the part. Cuts the largest
    inter-word gaps (pauses/dead air) until <= target_max, never below
    floor_sec, never cutting the first 3s (the ask) or last 4s (verdict
    beat). Returns {keep: [[s,e],...], total_sec, cut_sec}.
    """
    dur = float(duration_sec or 0)
    ws = sorted((w for w in (words or [])
                 if isinstance(w, dict) and w.get("start") is not None
                 and w.get("end") is not None),
                key=lambda w: float(w["start"]))
    if dur <= target_max:
        return None, "already_short"
    if len(ws) < 10:
        return None, "no_word_timings"
    gaps = []
    for a, b in zip(ws, ws[1:]):
        gap_start, gap_end = float(a["end"]), float(b["start"])
        if gap_end - gap_start >= 0.45 and gap_start >= 3.0 and gap_end <= dur - 4.0:
            gaps.append((gap_end - gap_start, gap_start, gap_end))
    gaps.sort(reverse=True)
    cuts, total = [], dur
    for gap_len, gs, ge in gaps:
        if total <= target_max:
            break
        # Keep a breath: cut the middle of the pause, not all of it.
        cut = min(gap_len - 0.25, total - max(target_max, floor_sec))
        if cut <= 0.1:
            continue
        cuts.append((gs + 0.12, gs + 0.12 + cut))
        total -= cut
    if total > target_max or total < floor_sec or not cuts:
        return None, "cannot_reach_target_safely"
    keep, cursor = [], 0.0
    for cs, ce in sorted(cuts):
        if cs > cursor:
            keep.append([round(cursor, 3), round(cs, 3)])
        cursor = max(cursor, ce)
    if cursor < dur:
        keep.append([round(cursor, 3), round(dur, 3)])
    return {"keep": keep, "total_sec": round(total, 3),
            "cut_sec": round(dur - total, 3), "cuts": len(cuts)}, None


def remap_words(words, keep, offset=0.0):
    """Shift word timings onto a keep-segments timeline (+ optional offset,
    e.g. a reaction opener prepended before the body). Words inside cut
    regions are dropped."""
    out = []
    # cumulative kept duration before each segment
    starts, acc = [], 0.0
    for s, e in keep:
        starts.append(acc)
        acc += e - s
    for w in words or []:
        if not isinstance(w, dict) or w.get("start") is None:
            continue
        ws, we = float(w["start"]), float(w.get("end") or w["start"])
        for (s, e), base in zip(keep, starts):
            if s - 0.05 <= ws < e:
                out.append({**w, "start": round(offset + base + (ws - s), 3),
                            "end": round(offset + base + min(we, e) - s, 3)})
                break
    return out


# --- Day 7: st_outcome_card (hook: inert without sourced data) --------------
def outcome_for(outcomes, source_title, part_index, part_total):
    """Curated outcome lookup. Only final part / single-part pitches, only
    entries with text + source + checked date. Anything else -> control.
    No live scraping, no generated facts."""
    try:
        if int(part_total or 1) > 1 and int(part_index or 1) < int(part_total):
            return None, "not_final_part"
    except (TypeError, ValueError):
        return None, "bad_part_numbers"
    title = str(source_title or "").lower()
    for entry in outcomes or []:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("match") or "").lower()
        if key and key in title and entry.get("text") and entry.get("source") \
                and entry.get("checked"):
            return entry, None
    return None, "no_sourced_outcome"


# --- Ledger -----------------------------------------------------------------
def ledger_row(treatment, *, buffer_post_id=None, ig_media_id=None,
               ig_shortcode=None, ig_permalink=None, delivery_status="published",
               published_at=None, source_id=None, source_title=None,
               part_id=None, part_index=None, part_total=None,
               duration_sec=None, co_treatments=None, render=None,
               manual_run=False):
    """One append-only experiment_ledger.jsonl row (framework section 3).

    buffer_post_id / ig_media_id / shortcode / permalink are split, never
    conflated: the Buffer upload result's id is logged as buffer_post_id
    (its identity as an IG media id is unverified), the rest stay null
    until a permalink match fills them via a superseding row.
    """
    return {
        "row_id": uuid.uuid4().hex,
        "schema_version": SCHEMA_VERSION,
        "repo": REPO,
        "account": ACCOUNT,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "buffer_post_id": buffer_post_id,
        "ig_media_id": ig_media_id,
        "ig_shortcode": ig_shortcode,
        "ig_permalink": ig_permalink,
        "published_at": published_at,
        "delivery_status": delivery_status,
        "platforms": ["instagram"],
        "source_id": source_id,
        "source_title": source_title,
        "part_id": part_id,
        "part_index": part_index,
        "part_total": part_total,
        "duration_sec": duration_sec,
        "treatment": treatment,
        "co_treatments": co_treatments or {},
        "render": render or {},
        "manual_run": bool(manual_run),
    }


def append_ledger(row, root="."):
    """Append one row to state/experiment_ledger.jsonl. Returns the path.
    Caller wraps in try/except: ledger failure must never fail a publish."""
    path = os.path.join(str(root), LEDGER_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path
