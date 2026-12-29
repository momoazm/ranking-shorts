# ranking-shorts

An automated pipeline that produces faceless vertical "ranking" videos — Top-N / #5→#1 countdown Shorts and Reels — end to end: sourcing, screening, ranking, rendering, captions and publishing, with no manual editing step.

## How it works

1. **Source** — candidate clips are found and downloaded with `yt-dlp` (`tools/find_ranking_clips.py`, `tools/fetch_source.py`), with deduplication against a used-clip history so nothing posts twice.
2. **Screen** — titles/channels pass deterministic blocklists plus an LLM relevance screen (`tools/_common.py`, `tools/_llm.py`); news/analysis and off-topic content is filtered out before anything is rendered.
3. **Rank** — clips are scored and ordered into a countdown (`tools/rank_clips.py`, `tools/rank_topic.py`), with a generated playbook/script for the voiceover and on-screen text.
4. **Render** — vertical 9:16 assembly with `ffmpeg`: reframing/crop, character overlays, ranking graphics, thumbnails and branded intros (`tools/build_ranking_video.py`, `tools/assemble_video.py`).
5. **Captions & audio** — speech is transcribed locally with faster-whisper and aligned into burned-in captions (`tools/transcribe_segment.py`, `tools/align_captions.py`, `tools/build_captions.py`); voiceover uses free Edge-TTS.
6. **Publish** — scheduled GitHub Actions workflows upload the finished videos and record state/ledgers back to the repo, so every run is auditable (`tools/rank_autopost.py`, `tools/upload_instagram.py`).

AI calls go through a free-tier fallback chain (Groq → Cerebras → Gemini → Mistral → OpenRouter), so the pipeline keeps running when any single provider rate-limits — the same pattern extracted into [free-llm-router](https://github.com/momoazm/free-llm-router).

## Tech stack

Python, `ffmpeg`, `yt-dlp`, faster-whisper, Edge-TTS, Playwright (thumbnails/reports), GitHub Actions for scheduling. Dependencies are pinned in [`requirements.txt`](requirements.txt).

## Running it

The pipeline is designed to run unattended in GitHub Actions; all credentials are provided as Actions secrets and reconstructed at runtime — no keys or tokens are committed (see `.gitignore`). Locally:

```bash
git clone https://github.com/momoazm/ranking-shorts.git
cd ranking-shorts
pip install -r requirements.txt
python tools/daily_tests.py   # offline sanity checks
```

Operational rules and format notes live in [`ranking-shorts.md`](ranking-shorts.md).

## Project structure

```
tools/         Pipeline stages: sourcing, screening, ranking, render, upload
config/        Channel and format configuration
assets/        Backgrounds, characters and brand assets
state/         Run ledgers and used-clip history (committed by CI)
tests/         Offline tests for pipeline helpers
.github/       Scheduled publishing workflows
```

## Status

Active — this is the core MOMO short-form content engine, running on a daily schedule. Companion pipeline: [clipping-auto](https://github.com/momoazm/clipping-auto).
