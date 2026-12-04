from __future__ import annotations

"""
Mad Money daily pipeline.

Steps:
  1. Discover new Mad Money episodes on the CNBC YouTube channel
  2. Fetch transcripts (saved to data/output/)
  3. Analyze with Claude Haiku → structured JSON (sections + stocks)
  4. Update data/stock_sentiments.json
  5. Find matching podcast episode in RSS feed → build Overcast deep links
  6. Format HTML email
  7. Send via Gmail (smtp or mcp mode)

Usage:
    python pipeline.py [--max-episodes N] [--email-mode smtp|mcp] [--dry-run]

Environment variables:
    ANTHROPIC_API_KEY     required for Haiku analysis
    GMAIL_APP_PASSWORD    required for --email-mode smtp
    GMAIL_FROM            sender address (default: joelfsilverman@gmail.com)
    GMAIL_TO              recipient address (default: joelfsilverman@gmail.com)
"""

import argparse
import base64
import csv
import html as html_lib
import io
import json
from collections import Counter
import os
import re
import smtplib
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, date, timezone, timedelta
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote

import anthropic
import matplotlib
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
import requests
import yt_dlp

matplotlib.use('Agg')  # Use non-interactive backend for server/batch use

from db import (
    init_db,
    upsert_episode,
    upsert_mention,
    upsert_stock,
    upsert_daily_prices,
    build_analytics_json,
    replace_ticker_reviews,
    get_unemailed_reviews,
    mark_reviews_emailed,
    get_all_reviews,
    record_earnings_detection,
    pending_earnings,
    save_earnings_summary,
    record_earnings_failure,
    get_unemailed_earnings,
    mark_earnings_emailed,
)

# ── Paths ──────────────────────────────────────────────────────────────────────
ROOT = Path(__file__).parent.parent


def _load_dotenv() -> None:
    """Load .env file from project root into os.environ (no third-party deps)."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv()
import re

# Ensure SQLite DB is initialized on first run
init_db()
import subprocess

DATA_DIR = ROOT / "data"
OUTPUT_DIR = DATA_DIR / "transcripts"
SUMMARIES_DIR = DATA_DIR / "summaries"
EMAIL_PREVIEW_DIR = DATA_DIR / "email_previews"
DOCS_DIR = ROOT / "docs"
TICKER_DATA_DIR = DOCS_DIR / "data"
SENTIMENTS_FILE = DATA_DIR / "stock_sentiments.json"
PROCESSED_FILE = DATA_DIR / "processed_episodes.json"
OVERCAST_CACHE_FILE = DATA_DIR / "overcast_episode_ids.json"
RULES_FILE = ROOT / "prompts" / "mad_money_rules.md"

CNBC_CHANNEL_ID = "UCrp_UI8XtuYfpiqluWLD7Lw"
MAD_MONEY_RSS = "https://feeds.simplecast.com/TkQfZXMD"
OVERCAST_PODCAST_URL = "https://overcast.fm/itunes147247199/"
GITHUB_PAGES_BASE = "https://jf-silverman.github.io/analyzing-stock-calls"

# Personal config — email recipients, holdings, and the brother's ticker set — lives in a
# gitignored file so none of it sits in this public repo. See config/holdings.example.json
# for the shape; copy it to config/holdings.local.json and fill in real values. The file
# must exist in each worktree that runs the pipeline (primary + the main/cron worktree).
CONFIG_DIR = ROOT / "config"
HOLDINGS_CONFIG = CONFIG_DIR / "holdings.local.json"


def _load_holdings_config() -> dict:
    """Read personal config from the gitignored holdings.local.json. Email addresses fall
    back to the GMAIL_FROM/GMAIL_TO env vars; the lists fall back to empty — so a checkout
    without the file still imports and runs, it just won't highlight holdings or email the
    extra recipient."""
    import os
    cfg = {}
    try:
        cfg = json.loads(HOLDINGS_CONFIG.read_text())
    except FileNotFoundError:
        print(f"  ⚠ {HOLDINGS_CONFIG.name} not found — holdings/recipients empty. "
              f"Copy config/holdings.example.json → config/holdings.local.json.")
    except (json.JSONDecodeError, OSError) as e:
        print(f"  ⚠ could not read {HOLDINGS_CONFIG}: {e}")
    gmail_to = cfg.get("gmail_to") or os.environ.get("GMAIL_TO")
    return {
        "gmail_from": cfg.get("gmail_from") or os.environ.get("GMAIL_FROM") or gmail_to,
        "gmail_to": gmail_to,
        "user_holdings": set(cfg.get("user_holdings", [])),
        "brother_to": cfg.get("brother_to"),
        "brother_tickers": set(cfg.get("brother_tickers", [])),
    }


_HOLDINGS_CFG = _load_holdings_config()
GMAIL_FROM = _HOLDINGS_CFG["gmail_from"]
GMAIL_TO = _HOLDINGS_CFG["gmail_to"]
GMAIL_SMTP = ("smtp.gmail.com", 587)

BROTHER_TO = _HOLDINGS_CFG["brother_to"]
BROTHER_TICKERS = _HOLDINGS_CFG["brother_tickers"]

# Companies that are private or recently IPO'd; skip Yahoo Finance price lookup
# ipo_date = None means still private; otherwise price data exists from that date onward
PRIVATE_COMPANIES: dict[str, dict] = {
    "ANT":  {"name": "Anthropic", "ipo_date": "2026-11-19"},
    "OPAI": {"name": "OpenAI",    "ipo_date": None},
    "SPCX": {"name": "SpaceX",   "ipo_date": "2026-06-12"},
    # Public in Korea long before this, but no US listing until the Nasdaq ADR
    # (2026-07-10). Cramer discussed the pending $29B raise on 2026-07-08, so that
    # mention has no US close — same shape as a pre-IPO row.
    "SKHY": {"name": "SK Hynix", "ipo_date": "2026-07-10"},
}


def _is_private(ticker: str, date_str: str) -> bool:
    """Return True if ticker had no public market on date_str."""
    info = PRIVATE_COMPANIES.get(ticker)
    if not info:
        return False
    if info["ipo_date"] is None:
        return True
    return date_str < info["ipo_date"]


def _ticker_display(ticker: str, date_str: str) -> str:
    """Wrap tickers with no public market yet in +...+, e.g. +OPAI+."""
    return f"+{ticker}+" if _is_private(ticker, date_str) else ticker

USER_HOLDINGS = _HOLDINGS_CFG["user_holdings"]

SENTIMENT_COLORS = {
    "strong_buy":        "#1a7f37",
    "buy":               "#2da44e",
    "mild_buy":          "#80e09a",
    "buy_on_pullback":   "#1f6feb",
    "wait_hold_neutral": "#8b949e",
    "caution_concern":   "#f0a030",
    "sell_avoid":        "#a00000",
}

# Canonical order (most bullish → most bearish)
SENTIMENT_ORDER = [
    "strong_buy", "buy", "mild_buy", "buy_on_pullback",
    "wait_hold_neutral", "caution_concern", "sell_avoid",
]

# Map legacy values to consolidated canonical values
_SENTIMENT_MAP = {
    "hold":      "wait_hold_neutral",
    "wait":      "wait_hold_neutral",
    "wait_hold": "wait_hold_neutral",
    "neutral": "wait_hold_neutral",
    "caution": "caution_concern",
    "concern": "caution_concern",
    "sell":    "sell_avoid",
    "avoid":   "sell_avoid",
}

def normalize_sentiment(s: str) -> str:
    """Map any legacy or raw sentiment string to a canonical value."""
    if not s:
        return "wait_hold_neutral"
    return _SENTIMENT_MAP.get(s, s)


# ── 1. Episode discovery ───────────────────────────────────────────────────────

def load_processed() -> list[dict]:
    if PROCESSED_FILE.exists():
        return json.loads(PROCESSED_FILE.read_text())
    return []


def save_processed(records: list[dict]) -> None:
    PROCESSED_FILE.write_text(json.dumps(records, indent=2))


def _date_from_title(title: str) -> str:
    """Parse upload date from CNBC titles like 'Mad Money 06/10/26 | Audio Only'."""
    m = re.search(r'(\d{2})/(\d{2})/(\d{2})', title)
    if m:
        month, day, year = m.groups()
        return f"20{year}-{month}-{day}"
    return ""


def _date_from_ydlp(video_id: str) -> str:
    """Fetch upload date via yt-dlp (requires unauthenticated YouTube access)."""
    opts = {"quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch?v={video_id}", download=False
        )
    raw = info.get("upload_date", "")
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"


def discover_new_episodes(max_n: int = 5) -> list[dict]:
    """Return up to max_n unprocessed Mad Money video dicts [{id, title, upload_date}]."""
    processed_ids = {r["video_id"] for r in load_processed()}

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": 200,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(
            f"https://www.youtube.com/channel/{CNBC_CHANNEL_ID}/videos",
            download=False,
        )

    episodes = []
    for entry in result.get("entries", []):
        title = entry.get("title") or ""
        if "Mad Money" not in title:
            continue
        vid = entry.get("id")
        if vid in processed_ids:
            continue
        # Prefer upload_date from flat-extract; fall back to title parsing
        raw_date = entry.get("upload_date", "")
        if raw_date:
            upload_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
        else:
            upload_date = _date_from_title(title)
        episodes.append({"id": vid, "title": title, "upload_date": upload_date})
        if len(episodes) >= max_n:
            break

    return episodes


# ── 2. Transcript fetch ────────────────────────────────────────────────────────

def _fmt_ts(seconds: float) -> str:
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"[{h}:{m:02d}:{s:02d}]" if h else f"[{m}:{s:02d}]"


def _parse_json3(data: dict) -> str:
    """Convert YouTube JSON3 caption data to timestamp-prefixed transcript text."""
    lines, prev = [], None
    for event in data.get('events', []):
        if 'segs' not in event:
            continue
        secs = event['tStartMs'] / 1000.0
        text = ''.join(seg.get('utf8', '') for seg in event['segs']).replace('\n', ' ').strip()
        if text and text != prev:
            lines.append(f'{_fmt_ts(secs)} {text}')
            prev = text
    return '\n'.join(lines)


def _parse_vtt(vtt: str) -> str:
    """Convert WebVTT captions to timestamp-prefixed transcript text, deduplicating the sliding window."""
    lines, prev_text = [], None
    for block in re.split(r'\n\n+', vtt.strip()):
        if '-->' not in block:
            continue
        blines = block.strip().split('\n')
        ts_line = next((l for l in blines if '-->' in l), None)
        if not ts_line:
            continue
        start_raw = ts_line.split('-->')[0].strip().split()[0]
        try:
            h, m, s = start_raw.split(':')
            secs = int(h) * 3600 + int(m) * 60 + float(s)
        except ValueError:
            continue
        text_lines = [l for l in blines
                      if '-->' not in l and l.strip() and not re.match(r'^\d+$', l.strip())]
        text = re.sub(r'<[^>]+>', '', ' '.join(text_lines)).strip()
        if text and text != prev_text:
            lines.append(f'{_fmt_ts(secs)} {text}')
            prev_text = text
    return '\n'.join(lines)


def fetch_transcript(video_id: str, upload_date: str = "") -> tuple[str, list, str]:
    """Returns (date_str, [], transcript_text). Skips download if file exists."""
    date_str = upload_date or _date_from_ydlp(video_id)
    out_path = OUTPUT_DIR / f"{date_str}_transcript.txt"

    if out_path.exists():
        print(f"  Transcript already on disk: {out_path.name}")
        return date_str, [], out_path.read_text()

    cookie_file = os.environ.get("YOUTUBE_COOKIE_FILE")
    browser     = os.environ.get("YOUTUBE_COOKIES_FROM_BROWSER")
    opts = {'quiet': True, 'no_warnings': True}
    if cookie_file:
        opts['cookiefile'] = cookie_file
    elif browser:
        opts['cookiesfrombrowser'] = (browser,)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f'https://www.youtube.com/watch?v={video_id}', download=False, process=False)

    en_caps = (info or {}).get('automatic_captions', {}).get('en', [])
    if not en_caps:
        raise ValueError(f'No English auto-captions for {video_id}')
    # Prefer the native English ASR track over a machine-translation of a
    # foreign-language track. YouTube lists both under 'en': the native
    # auto-captions, plus one "translate to English" entry per source language
    # whose URL carries tlang=en (e.g. lang=ar&tlang=en — a translation *from
    # Arabic*). A translated-from-another-language transcript is near-useless for
    # stock extraction, so pick a track WITHOUT tlang first and only fall back to
    # a translated one if that's genuinely all YouTube offers.
    def _native(c: dict) -> bool:
        return 'tlang=' not in (c.get('url') or '')
    def _pick(ext: str) -> dict | None:
        return (next((c for c in en_caps if c.get('ext') == ext and _native(c)), None)
                or next((c for c in en_caps if c.get('ext') == ext), None))
    cap = _pick('json3') or _pick('vtt')
    if not cap:
        raise ValueError(f'No usable caption format for {video_id}')

    # YouTube's timedtext endpoint rate-limits by IP (HTTP 429). A lone throttle
    # used to sink the whole night, so retry a few times with growing backoff.
    # A sustained multi-minute throttle still won't clear mid-run — that needs a
    # later re-run — but this rescues the common brief spike. ~40s worst case.
    import time
    resp = None
    for i, wait in enumerate((0, 10, 30)):
        if wait:
            print(f"  Captions rate-limited (429) — retry {i}/2 in {wait}s…")
            time.sleep(wait)
        resp = requests.get(cap['url'], timeout=30)
        if resp.status_code != 429:
            break
    resp.raise_for_status()
    text = _parse_json3(resp.json()) if cap['ext'] == 'json3' else _parse_vtt(resp.text)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text)

    # Log upload vs. fetch timing to help track when transcripts become available
    yt_ts = (info or {}).get("timestamp") or (info or {}).get("release_timestamp")
    fetch_utc = datetime.now(tz=timezone.utc)
    timing_file = DATA_DIR / "transcript_timing.csv"
    write_header = not timing_file.exists()
    with open(timing_file, "a", newline="") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(["episode_date", "video_id", "yt_upload_utc", "pipeline_fetch_utc"])
        yt_upload_str = ""
        if yt_ts:
            yt_upload_utc = datetime.fromtimestamp(yt_ts, tz=timezone.utc)
            yt_upload_str = yt_upload_utc.strftime("%Y-%m-%d %H:%M")
            lag_hrs = (fetch_utc - yt_upload_utc).total_seconds() / 3600
            print(f"  YouTube upload: {yt_upload_str} UTC  |  fetch lag: {lag_hrs:.1f}h")
        else:
            print(f"  YouTube upload time not available in metadata")
        w.writerow([date_str, video_id, yt_upload_str, fetch_utc.strftime("%Y-%m-%d %H:%M")])

    return date_str, [], text


# ── 3. LLM analysis ────────────────────────────────────────────────────────────

# Model for episode analysis. Switched Haiku 4.5 → Sonnet 5 on 2026-09-11 after an A/B
# on 5 recent episodes (2026-08-31…09-10): in every ticker head-to-head where the two
# disagreed, Sonnet had the correct/current symbol and Haiku a wrong or garbled one
# (FREL→FRT, MRO→MPC, HNGR→HNGE, ????→CRWV/KALA, FBLK→FIVE, UACL→USAR), it fixed name
# garbles (Nitera→Natera, Proctor→Procter, Aptive→Aptiv), and it stayed inside the
# segment/sentiment enums where Haiku emitted invalid values (fantasy_stock_football_draft,
# off_the_charts, wait_hold) — at no API cost (runs on the subscription) and faster.
# Older episodes stay Haiku-analyzed (no backlog re-run), so analytics straddle this date.
# See README "Model selection". Used by both the CLI (subscription) and --backend api paths.
ANALYSIS_MODEL = "claude-sonnet-5"

# A stock-heavy episode emits ~30k chars of JSON. At 8192 the 2026-07-20 episode
# truncated mid-string ("Unterminated string ... char 28896") and the whole episode was
# skipped, so give the response real headroom — unused tokens cost nothing.
ANALYSIS_MAX_TOKENS = 32000


def analyze_with_haiku(date_str: str, transcript_text: str) -> dict:
    """Call the analysis model (ANALYSIS_MODEL) via the Anthropic API — the --backend api
    path. Named for history; ANALYSIS_MODEL is Sonnet 5 as of 2026-09-11. Returns a parsed
    analysis dict. The default nightly backend is claude-code (subscription); this API path
    is used only with --backend api and spends credits."""
    system_prompt = RULES_FILE.read_text()
    client = anthropic.Anthropic()

    message = client.messages.create(
        model=ANALYSIS_MODEL,
        max_tokens=ANALYSIS_MAX_TOKENS,
        system=system_prompt,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Episode date: {date_str}\n\n"
                    f"Transcript:\n{transcript_text}"
                ),
            }
        ],
    )

    raw = message.content[0].text.strip()
    # Strip accidental markdown fences if model adds them
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    return json.loads(raw)


def _claude_bin() -> str:
    """Absolute path to the `claude` CLI.

    cron runs with a minimal PATH (/usr/bin:/bin), so a bare "claude" resolves fine in an
    interactive shell but raises FileNotFoundError under the nightly job. Resolve it here
    instead of relying on PATH.
    """
    import shutil, os

    found = shutil.which("claude")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/claude", "/usr/local/bin/claude",
                 os.path.expanduser("~/.local/bin/claude"),
                 os.path.expanduser("~/.claude/local/claude")):
        if os.path.exists(cand):
            return cand
    raise RuntimeError(
        "claude CLI not found on PATH or in the usual install locations. "
        "Install it, or run with --backend api to use Haiku API credits instead."
    )


_AUTH_ERROR_MARKERS = (
    "oauth session expired",
    "could not be refreshed",
    "not logged in",
    "failed to authenticate",
    "please run /login",
    "invalid api key",
    "authentication_error",
)


def _is_auth_error(msg: str) -> bool:
    """True if a claude CLI failure string is an auth problem (login needed).

    These do not recover on retry — the OAuth token only refreshes via an
    interactive `claude` sign-in — so callers fail fast and the failure email
    tells the operator exactly what to do instead of burning retries.
    """
    low = (msg or "").lower()
    return any(m in low for m in _AUTH_ERROR_MARKERS)


def analyze_with_claude_code(date_str: str, transcript_text: str) -> dict:
    """Analyze using the claude CLI (Claude Code subscription — no API credits).

    Flags mirror backfill.py: pin the model explicitly (without --model this inherits
    whatever the session default is), and strip tools/settings/MCP/hooks. This is a pure
    text-in JSON-out call, and the nightly run executes *inside the project directory* —
    without --setting-sources "" it would pick up CLAUDE.md, skills and hooks and behave
    unpredictably.
    """
    import subprocess, os, time

    user_message = f"Episode date: {date_str}\n\nTranscript:\n{transcript_text}"
    system_prompt = RULES_FILE.read_text()

    # ANTHROPIC_API_KEY forces the CLI onto the API path rather than the
    # claude.ai subscription login, causing "connectors disabled" errors.
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}

    argv = [
        _claude_bin(), "-p", user_message,
        "--system-prompt", system_prompt,
        "--model", ANALYSIS_MODEL,
        "--tools", "",
        "--setting-sources", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]

    # Retry transient failures: the claude CLI occasionally drops the connection
    # mid-response ("API Error: Connection closed mid-response") or returns truncated
    # JSON, which sank whole nights (2026-07-21, 2026-08-03).
    #
    # Auth failures are the exception: an expired OAuth session or a logged-out CLI
    # (2026-08-10: "OAuth session expired and could not be refreshed") cannot recover
    # by retrying — the token only refreshes via an interactive `claude` login. So we
    # break out of the retry loop immediately on an auth error, which both avoids
    # ~15s of pointless backoff and lets the failure email name the real fix sooner.
    max_attempts = 3
    last_err = ""
    for attempt in range(1, max_attempts + 1):
        try:
            result = subprocess.run(argv, capture_output=True, text=True,
                                    env=env, timeout=900)
        except subprocess.TimeoutExpired:
            last_err = "timed out after 900s"
        else:
            if result.returncode == 0:
                raw = result.stdout.strip()
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
                try:
                    return json.loads(raw)
                except json.JSONDecodeError as e:
                    last_err = f"invalid/truncated JSON ({e}); head: {raw[:200]}"
            else:
                # Report BOTH streams. `claude -p` writes its failure reason (usage
                # limit, auth expiry, model refusal) to *stdout*, so reporting only
                # stderr produced an empty explanation and a run that failed for no
                # visible reason.
                detail = "\n".join(filter(None, [
                    f"stderr: {result.stderr.strip()}" if result.stderr.strip() else "",
                    f"stdout: {result.stdout.strip()[:2000]}" if result.stdout.strip() else "",
                ])) or "(both stdout and stderr were empty)"
                last_err = f"rc={result.returncode}:\n{detail}"

        if _is_auth_error(last_err):
            print("    claude CLI not authenticated — run `claude` and sign in "
                  "(no retry: an expired OAuth session cannot refresh unattended)")
            raise RuntimeError(f"claude CLI not authenticated — {last_err}")

        if attempt < max_attempts:
            wait = 5 * attempt
            print(f"    claude CLI attempt {attempt}/{max_attempts} failed "
                  f"({last_err.splitlines()[0][:90]}); retrying in {wait}s…")
            time.sleep(wait)

    raise RuntimeError(f"claude CLI failed after {max_attempts} attempts — {last_err}")


# ── 4. Sentiment JSON update ───────────────────────────────────────────────────

def fetch_closing_price(ticker: str, date_str: str) -> float | None:
    """Return the closing price for ticker on date_str using Yahoo Finance. Returns None on any error."""
    try:
        dt = datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)
        p1 = int(dt.timestamp())
        p2 = p1 + 86400
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
               f"?interval=1d&period1={p1}&period2={p2}")
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        resp.raise_for_status()
        closes = resp.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        price = next((c for c in closes if c is not None), None)
        return round(price, 2) if price is not None else None
    except Exception:
        return None


def fetch_price_history(ticker: str, start: str | None = None, days: int = 180) -> list[dict]:
    """Fetch daily closing prices from Yahoo Finance, split-adjusted, oldest-first.

    Fetches from `start` (YYYY-MM-DD) when given, otherwise the past `days` days.
    Yahoo returns split-adjusted closes across the whole requested range, so a
    single full-range fetch is internally consistent through any split. That is
    why write_price_files OVERWRITES the shard from this rather than merging with
    older archived points: merging stitched pre-split prices onto post-split ones
    and produced fake overnight cliffs (CRWD's 4:1 split on 2026-01-05 showed as
    a -75% day, $453 -> $114). Returns [] on error.
    """
    try:
        end = datetime.now(timezone.utc)
        if start:
            start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            start_dt = end - timedelta(days=days)
        p1 = int(start_dt.timestamp())
        p2 = int(end.timestamp())
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
               f"?interval=1d&period1={p1}&period2={p2}")
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        resp.raise_for_status()
        result = resp.json()["chart"]["result"][0]
        timestamps = result.get("timestamp", [])
        closes = result["indicators"]["quote"][0]["close"]
        out = []
        for t, c in zip(timestamps, closes):
            if c is None:
                continue
            day = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
            out.append({"date": day, "close": round(c, 2)})
        return out
    except Exception:
        return []


def _load_price_archive(ticker: str) -> list[dict]:
    """Load accumulated daily prices from data/daily_prices/{TICKER}.json."""
    archive_dir = DATA_DIR / "daily_prices"
    path = archive_dir / f"{ticker}.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text())
    except Exception:
        return []


def _save_price_archive(ticker: str, prices: list[dict]) -> None:
    """Save accumulated daily prices to data/daily_prices/{TICKER}.json."""
    archive_dir = DATA_DIR / "daily_prices"
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / f"{ticker}.json"
    path.write_text(json.dumps(prices, separators=(",", ":")))


def _merge_prices(existing: list[dict], new: list[dict]) -> list[dict]:
    """Merge new prices into existing, avoiding duplicates by date. Returns sorted oldest-first."""
    by_date = {p["date"]: p for p in existing}
    by_date.update({p["date"]: p for p in new})
    return sorted(by_date.values(), key=lambda p: p["date"])


def write_price_files(stocks: dict, only: set[str] | None = None) -> None:
    """Write docs/data/{TICKER}_prices.json for active tickers and archive to data/daily_prices/.

    When only is None, fetches all public tickers mentioned in the last 180 days.
    When only is a set, fetches just those tickers (still skips private ones).
    Archives all fetched prices to data/daily_prices/{TICKER}.json for long-term history.
    """
    cutoff = (date.today() - timedelta(days=180)).isoformat()
    today  = date.today().isoformat()
    targets = []
    for ticker, entry in stocks.items():
        if only is not None and ticker not in only:
            continue
        if _is_private(ticker, today):
            continue
        if any(m.get("date", "") >= cutoff for m in entry.get("mentions", [])):
            targets.append(ticker)

    if not targets:
        return
    print(f"  Fetching daily price history for {len(targets)} ticker(s)…")
    for i, ticker in enumerate(targets, 1):
        # Fetch from ~2 weeks before this ticker's earliest mention through today,
        # in one split-adjusted call, and OVERWRITE. Fetching the full window
        # (rather than a rolling 180 days merged with an archive) keeps early-year
        # context as the calendar advances AND stays split-consistent — a split
        # re-scales all prior closes, and only a single fresh fetch reflects that.
        mdates = [m.get("date") for m in stocks[ticker].get("mentions", []) if m.get("date")]
        start = None
        if mdates:
            start = (date.fromisoformat(min(mdates)) - timedelta(days=14)).isoformat()
        hist = fetch_price_history(ticker, start=start)
        if hist:
            _save_price_archive(ticker, hist)       # archive = the clean full fetch
            upsert_daily_prices(ticker, hist)        # INSERT OR REPLACE rescales split rows
            (TICKER_DATA_DIR / f"{ticker}_prices.json").write_text(
                json.dumps(hist, separators=(",", ":"))
            )
        if i % 20 == 0:
            print(f"    {i}/{len(targets)} done")
        time.sleep(0.2)


def _clear_mentions_for_date(stocks: dict, date_str: str) -> set[str]:
    """Drop every mention for date_str from the in-memory JSON dict and from SQLite.

    Called before writing a fresh analysis so that re-processing a date *replaces*
    its mentions instead of layering new ones on top of the old ones.

    UNIQUE(episode_id, ticker, segment) only rejects an exact repeat, so without
    this a re-analysis that moves a call to a different segment — or names the same
    company under a different ticker — leaves both rows behind, and nothing about
    the result looks wrong. That is how 2026-07-08 came to hold the same Doncasters
    call as both DPC and '????', and six SK Hynix calls ended up under a bogus 'SK'
    carrying an unrelated company's closing price.

    Returns the tickers that lost mentions so their shards are rewritten even when
    the new analysis no longer mentions them at all.
    """
    from db import get_connection

    cleared: set[str] = set()
    for ticker, entry in stocks.items():
        mentions = entry.get("mentions", [])
        kept = [m for m in mentions if m.get("date") != date_str]
        if len(kept) != len(mentions):
            cleared.add(ticker)
            entry["mentions"] = kept

    conn = get_connection()
    conn.execute("""
        DELETE FROM mentions
        WHERE episode_id IN (SELECT id FROM episodes WHERE date = ?)
    """, (date_str,))
    conn.commit()
    conn.close()
    return cleared


def update_stock_sentiments(analysis: dict, video_id: str = "") -> None:
    if SENTIMENTS_FILE.exists():
        db = json.loads(SENTIMENTS_FILE.read_text())
    else:
        db = {
            "_schema": {
                "sentiment_values": list(SENTIMENT_COLORS.keys()),
                "segment_values": [
                    "opening_commentary", "caller_qa", "interview",
                    "in_depth_analysis", "lightning_round", "closing_commentary",
                ],
            },
            "stocks": {},
        }

    stocks = db.setdefault("stocks", {})
    episode_date = analysis["episode_date"]

    # Ensure episode row exists in DB (video_id may be filled in later by main loop)
    if video_id:
        is_fund = 1 if analysis.get("episode_type") == "fundamentals" else 0
        episode_id = upsert_episode(date=episode_date, video_id=video_id,
                                    is_fundamentals=is_fund)
    else:
        episode_id = None

    # Make re-processing a date idempotent. Guarded on a non-empty analysis so a
    # degraded result can never wipe good data — the caller already treats
    # sections-but-no-stocks as a failure, and this is the second line of defence.
    cleared: set[str] = set()
    if analysis.get("stocks"):
        cleared = _clear_mentions_for_date(stocks, episode_date)

    for stock in analysis.get("stocks", []):
        ticker = stock.get("ticker", "").upper()
        if not ticker:
            continue
        entry = stocks.setdefault(ticker, {
            "company": stock.get("company", ""),
            "mentions": [],
        })
        mention = {
            "date": episode_date,
            "sentiment": normalize_sentiment(stock.get("sentiment", "wait_hold_neutral")),
            "segment": stock.get("segment", ""),
            "note": stock.get("note", ""),
        }
        if "price_target" in stock:
            mention["price_target"] = stock["price_target"]
        if "price_level" in stock:
            mention["price_level"] = stock["price_level"]
        if not _is_private(ticker, episode_date):
            price = fetch_closing_price(ticker, episode_date)
            if price is not None:
                mention["closing_price"] = price
            # Throttle to avoid tripping Yahoo Finance rate limiting during bulk
            # backfill runs (~28 tickers/episode with no delay was hitting 429s
            # and burning the full 6s timeout on each failed call).
            time.sleep(0.15)
        entry["mentions"].append(mention)

        # Write to SQLite
        upsert_stock(
            ticker=ticker,
            # The established name wins over whatever the model called it tonight.
            # This was the other way round, so one bad guess in one episode
            # overwrote the DB's name for good: LRCX was stored as "Eli Lilly".
            # stock_sentiments.json is authoritative for company/sector/style, and
            # the DB should follow it rather than the other way round.
            company=entry.get("company") or stock.get("company", ""),
            sector=entry.get("sector"),
            style=entry.get("style"),
        )
        if episode_id:
            upsert_mention(
                episode_id=episode_id,
                ticker=ticker,
                sentiment=mention["sentiment"],
                segment=mention["segment"],
                closing_price=mention.get("closing_price"),
                note=mention.get("note", ""),
                date=episode_date,
            )

    SENTIMENTS_FILE.write_text(json.dumps(db, indent=2))

    # Write per-ticker shards for touched tickers + refresh index
    # `cleared` covers tickers this analysis dropped entirely — without it their
    # shards would keep advertising a mention the DB no longer has.
    touched = {s.get("ticker", "").upper() for s in analysis.get("stocks", []) if s.get("ticker")}
    touched |= cleared
    _write_ticker_shards(stocks, only=touched)
    write_price_files(stocks, only=touched)


def _write_ticker_shards(stocks: dict, only: set[str] | None = None) -> None:
    """Write docs/data/{TICKER}.json shards and refresh docs/data/index.json."""
    import bisect
    from db import get_connection
    TICKER_DATA_DIR.mkdir(parents=True, exist_ok=True)

    _BULLISH = {'strong_buy', 'buy', 'mild_buy', 'buy_on_pullback'}
    _BEARISH = {'sell_avoid', 'caution_concern'}

    conn = get_connection()
    cur = conn.cursor()

    # Latest closing price per ticker
    cur.execute("""
        SELECT ticker, close, date FROM daily_prices
        WHERE (ticker, date) IN (
            SELECT ticker, MAX(date) FROM daily_prices GROUP BY ticker
        )
    """)
    latest_prices = {r["ticker"]: {"price": r["close"], "date": r["date"]}
                     for r in cur.fetchall()}

    # Load mentions for pct_right_daily computation. Include closing_price IS
    # NULL rows too — a pre-IPO call made the day before a known IPO date (e.g.
    # SPCX calls made 6/11, IPO'd 6/12) has no closing_price of its own, but
    # enough was already known (target/expected open) to count as a real call.
    # Resolved below via _ticker_display's PRIVATE_COMPANIES ipo_date data.
    cur.execute("""
        SELECT ticker, date, sentiment, closing_price
        FROM mentions
        ORDER BY ticker, date
    """)
    m_by_ticker: dict = {}
    for r in cur.fetchall():
        t, dt, s, cp = r["ticker"], r["date"], r["sentiment"], r["closing_price"]
        if cp is None:
            info = PRIVATE_COMPANIES.get(t)
            if not info or not info.get("ipo_date"):
                continue  # no known IPO date to anchor a pre-listing call to
            day_before_ipo = (datetime.fromisoformat(info["ipo_date"]) - timedelta(days=1)).date().isoformat()
            if dt < day_before_ipo:
                continue  # too far ahead of the IPO to have a real price basis
            # cp resolved after daily prices are loaded, below
        m_by_ticker.setdefault(t, {}).setdefault(dt, {"price": cp, "sents": set()})
        m_by_ticker[t][dt]["sents"].add(s)

    # Load daily prices for all tickers
    cur.execute("SELECT ticker, date, close FROM daily_prices ORDER BY ticker, date")
    d_by_ticker: dict = {}
    for r in cur.fetchall():
        d_by_ticker.setdefault(r["ticker"], {})[r["date"]] = r["close"]
    d_sorted: dict = {t: sorted(dm.keys()) for t, dm in d_by_ticker.items()}

    conn.close()

    # Anchor any pre-IPO call's price to the first available daily close on
    # or after the call date (i.e. IPO day), since the call itself predates
    # the ticker having a real market price.
    for ticker, date_map in m_by_ticker.items():
        dates = d_sorted.get(ticker, [])
        if not dates:
            continue
        for dt, entry in list(date_map.items()):
            if entry["price"] is not None:
                continue
            idx = bisect.bisect_left(dates, dt)
            if idx < len(dates):
                entry["price"] = d_by_ticker[ticker][dates[idx]]
            else:
                del date_map[dt]

    # Small-sample threshold — matches the n_mentions >= 30 cutoff code/db.py
    # already uses for "small sample, treat with caution" hero sentences.
    SMALL_SAMPLE_N = 30

    # No minimum on tallied days — even a call whose window only runs a day
    # or two before the next mention still gets shown (flagged via
    # small_sample below 30 tallied days). Excluding thin windows would let
    # frequent call-changing quietly disappear from the stat rather than
    # being reflected in it. The only real floor is total >= 1 (a call with
    # zero subsequent trading days has nothing to divide).
    def _pack(total: int, right: int, calls: int | None = None) -> dict | None:
        if total < 1:
            return None
        out = {
            "pct": round(right / total * 100, 1),
            "n": total,
            "small_sample": total < SMALL_SAMPLE_N,
        }
        if calls is not None:
            out["calls"] = calls
        return out

    # For each ticker: walk call periods and tally right vs. wrong days,
    # split by call type (buy/sell), plus a separate fell/rose outcome split
    # for hold/wait calls (no right/wrong label — see notes/prediction-market-analysis.md).
    pct_right: dict = {}
    for ticker, date_map in m_by_ticker.items():
        daily = d_by_ticker.get(ticker, {})
        dates = d_sorted.get(ticker, [])
        if not dates:
            continue
        last_date = dates[-1]
        mention_dates = sorted(date_map.keys())
        buy_total = buy_right = buy_calls = 0
        sell_total = sell_right = sell_calls = 0
        hold_fell = hold_rose = hold_calls = 0
        for i, dt in enumerate(mention_dates):
            e = date_map[dt]
            sents = e["sents"]
            is_buy  = bool(sents & _BULLISH)
            is_sell = bool(sents & _BEARISH)
            call_price = e["price"]
            end_date = mention_dates[i + 1] if i + 1 < len(mention_dates) else last_date
            lo = bisect.bisect_right(dates, dt)
            hi = bisect.bisect_right(dates, end_date)
            window = dates[lo:hi]
            if is_buy:
                buy_calls += 1
                for d in window:
                    buy_total += 1
                    if daily[d] > call_price:
                        buy_right += 1
            elif is_sell:
                sell_calls += 1
                for d in window:
                    sell_total += 1
                    if daily[d] < call_price:
                        sell_right += 1
            elif "wait_hold_neutral" in {normalize_sentiment(s) for s in sents}:
                hold_calls += 1
                for d in window:
                    price = daily[d]
                    if price < call_price:
                        hold_fell += 1
                    elif price > call_price:
                        hold_rose += 1

        entry: dict = {}
        buy_stat = _pack(buy_total, buy_right, buy_calls)
        sell_stat = _pack(sell_total, sell_right, sell_calls)
        combined_stat = _pack(buy_total + sell_total, buy_right + sell_right, buy_calls + sell_calls)
        if buy_stat:
            entry["buy"] = buy_stat
        if sell_stat:
            entry["sell"] = sell_stat
        if combined_stat:
            entry["combined"] = combined_stat
        # Entry exists whenever there was at least one hold/wait call, even if
        # that call's window happened to have zero subsequent trading days
        # (e.g. it's the very last mention with no daily price after it) —
        # in that edge case fell_pct/rose_pct are None (rendered as N/A)
        # rather than a misleading 0%.
        hold_total = hold_fell + hold_rose
        if hold_calls >= 1:
            entry["hold_wait"] = {
                "fell_pct": round(hold_fell / hold_total * 100, 1) if hold_total else None,
                "rose_pct": round(hold_rose / hold_total * 100, 1) if hold_total else None,
                "n_fell": hold_fell,
                "n_rose": hold_rose,
                "calls": hold_calls,
                "small_sample": hold_total < SMALL_SAMPLE_N,
            }
        if entry:
            pct_right[ticker] = entry

    targets = only if only is not None else set(stocks.keys())
    for ticker in targets:
        if ticker in stocks and not is_unknown_ticker(ticker):
            lp = latest_prices.get(ticker)
            shard = {**stocks[ticker]}
            if lp:
                shard["price_latest"]      = lp["price"]
                shard["price_latest_date"] = lp["date"]
            pr = pct_right.get(ticker)
            if pr:
                combined = pr.get("combined")
                if combined:
                    # Kept for backward compatibility with existing front-end
                    # readers of the old combined-only fields.
                    shard["pct_right_daily"] = combined["pct"]
                    shard["n_right_days"]    = combined["n"]
                shard["days_right"] = pr
            (TICKER_DATA_DIR / f"{ticker}.json").write_text(json.dumps(shard))
    index = {}
    for t, e in stocks.items():
        if is_unknown_ticker(t):
            continue  # unidentified companies must not be searchable — see is_unknown_ticker
        mentions = e.get("mentions", [])
        dates_with_price = len({m.get("date") for m in mentions if m.get("closing_price") is not None})
        index[t] = {"name": e.get("company", ""), "count": len(mentions), "dates": dates_with_price}
    (TICKER_DATA_DIR / "index.json").write_text(json.dumps(index, separators=(",", ":")))
    _write_recent_json(stocks)
    _write_episodes_json()
    build_analytics_json(str(TICKER_DATA_DIR / "analytics.json"))


def _write_episodes_json() -> None:
    """Write the per-episode mention tables that back the site's Episodes tab.

    Two files, mirroring the per-ticker shard pattern:
      docs/data/episodes.json        — small index, loaded when the tab opens
      docs/data/episodes/{date}.json — one episode's full mention list, on demand

    The subdirectory matters: the stale-shard pruner globs TICKER_DATA_DIR/*.json
    non-recursively, so files under episodes/ are invisible to it. The top-level
    episodes.json is NOT, and must stay in the pruner's `reserved` set.

    Placeholder tickers ARE included here, unlike everywhere else on the site. They
    are excluded from search/recent because every unidentified company collapses into
    a single bogus entry — that can't happen in a per-episode table, where each row
    stands on its own date. Omitting them would make a "full mentions" view quietly
    incomplete, which is worse.
    """
    from db import get_connection
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT e.date, e.video_id, e.is_fundamentals,
               m.ticker, m.sentiment, m.segment, m.note, m.closing_price
        FROM mentions m
        JOIN episodes e ON e.id = m.episode_id
        ORDER BY e.date DESC, m.ticker
    """)
    rows = cur.fetchall()
    companies = {r["ticker"]: r["company"] for r in
                 conn.execute("SELECT ticker, company FROM stocks")}
    conn.close()

    episodes: dict[str, dict] = {}
    for r in rows:
        ep = episodes.setdefault(r["date"], {
            "date": r["date"], "video_id": r["video_id"] or "",
            "is_fundamentals": bool(r["is_fundamentals"]), "mentions": [],
        })
        ticker = r["ticker"]
        ep["mentions"].append({
            "ticker":        ticker,
            "company":       "" if is_unknown_ticker(ticker) else companies.get(ticker, ""),
            "unidentified":  is_unknown_ticker(ticker),
            "sentiment":     r["sentiment"],
            "segment":       r["segment"],
            "note":          r["note"] or "",
            "closing_price": r["closing_price"],
        })

    ep_dir = TICKER_DATA_DIR / "episodes"
    ep_dir.mkdir(parents=True, exist_ok=True)
    written = set()
    for d, ep in episodes.items():
        (ep_dir / f"{d}.json").write_text(json.dumps(ep, separators=(",", ":")))
        written.add(f"{d}.json")
    # Prune episode files whose mentions have all been deleted.
    for p in ep_dir.glob("*.json"):
        if p.name not in written:
            p.unlink()

    index = [{"date": e["date"], "video_id": e["video_id"],
              "n": len(e["mentions"]), "is_fundamentals": e["is_fundamentals"]}
             for e in sorted(episodes.values(), key=lambda x: x["date"], reverse=True)]
    (TICKER_DATA_DIR / "episodes.json").write_text(json.dumps(index, separators=(",", ":")))


def _write_recent_json(stocks: dict) -> None:
    """Write docs/data/recent.json with all mentions from the last 90 days."""
    cutoff = (date.today() - timedelta(days=90)).isoformat()
    _sent_rank = {s: i for i, s in enumerate(SENTIMENT_ORDER)}
    # Group all mentions by (ticker, date, segment)
    groups: dict[tuple, list[dict]] = {}
    for ticker, entry in stocks.items():
        if is_unknown_ticker(ticker):
            continue  # keep unidentified companies out of Recent Picks too
        total = len(entry.get("mentions", []))
        sector = entry.get("sector", "")
        style  = entry.get("style", "")
        for m in entry.get("mentions", []):
            if m.get("date", "") < cutoff:
                continue
            key = (ticker, m["date"], m.get("segment", ""))
            row = {"ticker": ticker, "company": entry.get("company", ""),
                   "sector": sector, "style": style, "total_mentions": total, **m}
            groups.setdefault(key, []).append(row)
    # Deduplicate: use mode sentiment; break ties by highest conviction (SENTIMENT_ORDER)
    mentions = []
    for rows in groups.values():
        if len(rows) == 1:
            mentions.append(rows[0])
            continue
        counts = Counter(r.get("sentiment", "") for r in rows)
        max_count = max(counts.values())
        modal_sents = {s for s, c in counts.items() if c == max_count}
        # Among modal sentiments, pick the one with highest conviction
        chosen_sent = min(modal_sents, key=lambda s: _sent_rank.get(s, 99))
        # Use the first row that has the chosen sentiment as the base row
        chosen_row = next(r for r in rows if r.get("sentiment") == chosen_sent)
        mentions.append(chosen_row)
    mentions.sort(key=lambda x: x["date"], reverse=True)
    out = {"generated": date.today().isoformat(), "mentions": mentions}
    (TICKER_DATA_DIR / "recent.json").write_text(json.dumps(out, separators=(",", ":")))


def _market_cap_category(market_cap: float | None) -> str:
    """Classify market cap into standard size categories."""
    if market_cap is None:
        return ""
    if market_cap >= 200_000_000_000:
        return "mega"
    if market_cap >= 10_000_000_000:
        return "large"
    if market_cap >= 2_000_000_000:
        return "mid"
    if market_cap >= 300_000_000:
        return "small"
    if market_cap >= 50_000_000:
        return "micro"
    return "nano"


def _fetch_ticker_metadata(tickers: list[str]) -> dict[str, dict]:
    """Fetch sector, industry, style, pe_ratio, market_cap for each ticker via yfinance.

    Uses 3 workers with a 0.5 s per-request sleep to stay well under Yahoo
    Finance's rate limit (~6 req/s vs the 8-worker burst that caused lockouts).
    """
    import time
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _one(ticker):
        time.sleep(0.5)   # throttle to avoid Yahoo Finance rate limits
        try:
            info = yf.Ticker(ticker).info
            sector   = info.get("sector")   or ""
            industry = info.get("industry") or ""
            pe       = info.get("trailingPE")
            mktcap   = info.get("marketCap")

            if pe is None or pe <= 0:
                style = ""
            elif pe > 30:
                style = "growth"
            elif pe < 12:
                style = "value"
            else:
                style = "blend"

            return ticker, {
                "sector":               sector,
                "industry":             industry,
                "style":                style,
                "pe_ratio":             round(pe, 2) if pe else None,
                "market_cap":           mktcap,
                "market_cap_category":  _market_cap_category(mktcap),
            }
        except Exception:
            return ticker, {
                "sector": "", "industry": "", "style": "",
                "pe_ratio": None, "market_cap": None, "market_cap_category": "",
            }

    result = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = {ex.submit(_one, t): t for t in tickers}
        for i, f in enumerate(as_completed(futures), 1):
            ticker, meta = f.result()
            result[ticker] = meta
            if i % 50 == 0:
                print(f"  {i}/{len(tickers)} tickers fetched…")
    return result


def fetch_all_sectors() -> None:
    """Batch-fetch sector/industry/style/pe_ratio/market_cap for tickers missing that data."""
    if not SENTIMENTS_FILE.exists():
        print("stock_sentiments.json not found.")
        return
    db = json.loads(SENTIMENTS_FILE.read_text())
    stocks = db.get("stocks", {})
    # Only target tickers that have no sector yet — avoids unnecessary rate-limiting
    # and prevents overwriting good data with empty strings on a rate-limited response.
    tickers = [t for t, v in stocks.items() if not v.get("sector")]
    if not tickers:
        print("All tickers already have sector data.")
        return
    print(f"Fetching metadata for {len(tickers)} tickers missing sector data…")
    metadata = _fetch_ticker_metadata(tickers)
    updated = 0
    for ticker, meta in metadata.items():
        if ticker not in stocks or not meta["sector"]:
            # Don't overwrite existing data with an empty result (e.g. rate limit hit)
            continue
        stocks[ticker]["sector"]              = meta["sector"]
        stocks[ticker]["industry"]            = meta["industry"]
        stocks[ticker]["style"]               = meta["style"]
        stocks[ticker]["pe_ratio"]            = meta["pe_ratio"]
        stocks[ticker]["market_cap"]          = meta["market_cap"]
        stocks[ticker]["market_cap_category"] = meta["market_cap_category"]
        updated += 1
        # Sync to SQLite
        upsert_stock(
            ticker=ticker,
            company=stocks[ticker].get("company", ""),
            sector=meta["sector"] or None,
            industry=meta["industry"] or None,
            style=meta["style"] or None,
            pe_ratio=meta["pe_ratio"],
            market_cap=meta["market_cap"],
            market_cap_category=meta["market_cap_category"] or None,
        )
    db["stocks"] = stocks
    SENTIMENTS_FILE.write_text(json.dumps(db, indent=2))
    _write_ticker_shards(stocks)
    print(f"Updated metadata for {updated}/{len(tickers)} tickers.")


def _sync_mentions_from_db(stocks: dict) -> None:
    """Overwrite mention lists in stocks dict with data pulled from the DB.

    The DB is the authoritative source for mention data after any manual
    correction (ticker rename, deletion, price fix).  stock_sentiments.json
    is authoritative only for ticker metadata (company, sector, style).
    """
    from db import get_connection
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT m.ticker, m.date, m.sentiment, m.segment, m.note, m.closing_price
        FROM mentions m
        JOIN episodes e ON e.id = m.episode_id
        WHERE e.is_fundamentals = 0
        ORDER BY m.ticker, m.date
    """)
    rows = cur.fetchall()
    cur.execute("SELECT ticker, company FROM stocks WHERE company != ''")
    db_companies = {r["ticker"]: r["company"] for r in cur.fetchall()}
    conn.close()

    db_mentions: dict[str, list] = {}
    for row in rows:
        ticker = row["ticker"]
        db_mentions.setdefault(ticker, []).append({
            "date":          row["date"],
            "sentiment":     row["sentiment"],
            "segment":       row["segment"],
            "note":          row["note"],
            "closing_price": row["closing_price"],
        })

    # Add stub entries for DB tickers not yet in JSON metadata. Take the company name
    # from the DB rather than defaulting to the ticker itself — otherwise a ticker that
    # first reaches the JSON via this path (e.g. one created by a manual correction) is
    # stuck showing its symbol as its name, and each worktree has its own copy of
    # stock_sentiments.json, so hand-fixing one doesn't fix the other.
    # Entries stubbed by an earlier run are repaired the same way: a company equal to its
    # own ticker is a leftover placeholder, never a real name, so adopt the DB's.
    for ticker in db_mentions:
        if ticker not in stocks:
            stocks[ticker] = {"company": db_companies.get(ticker, ticker),
                              "sector": "", "style": "", "mentions": []}
        elif stocks[ticker].get("company") == ticker and ticker in db_companies:
            stocks[ticker]["company"] = db_companies[ticker]

    # Overwrite mentions from DB; tickers removed from DB get empty lists (pruned below)
    for ticker in list(stocks):
        stocks[ticker]["mentions"] = db_mentions.get(ticker, [])

    # Prune tickers that have been fully deleted from the DB
    for ticker in [t for t, e in stocks.items() if not e.get("mentions")]:
        del stocks[ticker]


RECONCILE_MARKER = DATA_DIR / "last_reconcile.json"
RECONCILE_EVERY_DAYS = 14
_RECONCILE_TOL = 0.05   # snap a mention close to the daily close if off by >5%


def reconcile_mention_prices(tol: float = _RECONCILE_TOL) -> list[dict]:
    """Snap mention closing_price values to the authoritative split-adjusted daily close.

    BUG-015 (option 3): daily_prices is refetched split-adjusted each night, but a
    mention's stored closing_price is written once at ingest and never revisited, so
    a stock split leaves its triangles/backtest returns on stale pre-split prices.
    This treats daily_prices as source of truth and corrects any mention that has
    drifted >tol from the daily close on its own date. Returns the corrected rows.

    Does not fetch anything — it only reconciles the two stores we already have, so
    it is cheap enough to run on a schedule. Caller rebuilds shards afterward.
    """
    from db import get_connection
    conn = get_connection()
    drifted = conn.execute(
        """
        SELECT m.id AS mid, e.date AS d, m.ticker AS t,
               m.closing_price AS mp, dp.close AS dc
        FROM mentions m
        JOIN episodes e     ON e.id = m.episode_id
        JOIN daily_prices dp ON dp.ticker = m.ticker AND dp.date = e.date
        WHERE m.closing_price IS NOT NULL AND dp.close > 0
          AND ABS(m.closing_price - dp.close) / dp.close > ?
        """,
        (tol,),
    ).fetchall()
    fixed = []
    for r in drifted:
        conn.execute("UPDATE mentions SET closing_price=? WHERE id=?", (r["dc"], r["mid"]))
        fixed.append({"ticker": r["t"], "date": r["d"],
                      "old": r["mp"], "new": r["dc"]})
    if fixed:
        conn.commit()
    conn.close()
    return fixed


def _reconcile_due() -> bool:
    """True if the bi-weekly price reconciliation hasn't run in RECONCILE_EVERY_DAYS."""
    try:
        last = json.loads(RECONCILE_MARKER.read_text()).get("date", "")
        return (date.today() - date.fromisoformat(last)).days >= RECONCILE_EVERY_DAYS
    except Exception:
        return True   # never run / unreadable marker → due


def _mark_reconciled() -> None:
    RECONCILE_MARKER.write_text(json.dumps({"date": date.today().isoformat()}))


def rebuild_ticker_shards() -> None:
    """Rebuild all per-ticker shards, syncing mention data from the DB first.

    After any manual DB correction (ticker rename, deletion, closing-price fix)
    simply run --rebuild-shards and the shards will reflect the current DB state
    without needing to also hand-edit stock_sentiments.json.
    """
    if not SENTIMENTS_FILE.exists():
        print("stock_sentiments.json not found.")
        return
    db_json = json.loads(SENTIMENTS_FILE.read_text())
    stocks = db_json.get("stocks", {})

    # DB is authoritative for mention data — sync before building shards
    _sync_mentions_from_db(stocks)

    # Persist synced state back to stock_sentiments.json so it stays consistent.
    # indent=2 matches the other writers of this file (normal pipeline path) — keeps
    # the file stably pretty-printed instead of flip-flopping to minified on rebuild.
    SENTIMENTS_FILE.write_text(json.dumps(db_json, indent=2))

    _write_ticker_shards(stocks)

    # Delete shard files for tickers no longer in stocks (removed from DB or filtered out).
    # `reserved` must list every non-shard file in docs/data/ or it gets pruned here.
    reserved = {"index.json", "recent.json", "analytics.json",
                "backtest_by_ticker.json", "episodes.json"}
    # Placeholder tickers are deliberately not written as shards, so they must not count
    # as active either — otherwise their stale shards survive every prune.
    active = {t for t in stocks if not is_unknown_ticker(t)}
    removed = 0
    for p in TICKER_DATA_DIR.glob("*.json"):
        if p.name in reserved or p.name.endswith("_prices.json"):
            continue
        if p.stem not in active:
            p.unlink()
            removed += 1
    if removed:
        print(f"Removed {removed} stale shard(s).")

    # Regenerate the header's price-fallback file from current daily_prices (does not
    # re-fetch; run --refresh-prices first to pull fresh closes).
    _write_latest_prices_json()

    print(f"Wrote {len(stocks)} ticker shards + index.json to {TICKER_DATA_DIR}")


def update_all_prices() -> None:
    """Fetch/refresh price history files for all public tickers with recent mentions."""
    if not SENTIMENTS_FILE.exists():
        print("stock_sentiments.json not found.")
        return
    db = json.loads(SENTIMENTS_FILE.read_text())
    stocks = db.get("stocks", {})
    write_price_files(stocks)
    print(f"Done. Price files written to {TICKER_DATA_DIR}")


def _write_latest_prices_json() -> None:
    """Write docs/data/latest_prices.json = {TICKER: [close, 'YYYY-MM-DD']} from the
    most recent daily_prices row per ticker.

    The site header reads this as its price fallback: Yahoo's v8 endpoint sends no
    CORS headers, so the browser's live fetch is blocked and a card would otherwise
    show whatever close was last baked into its shard. One small file, regenerated
    nightly (and on --rebuild-shards), keeps every card's header current without
    rewriting ~900 shards each run. Its name ends in `_prices.json`, so the stale-
    shard pruner in _write_ticker_shards() already skips it."""
    from db import get_connection
    conn = get_connection()
    rows = conn.execute("""
        SELECT ticker, close, date FROM daily_prices
        WHERE (ticker, date) IN (
            SELECT ticker, MAX(date) FROM daily_prices GROUP BY ticker
        )
    """).fetchall()
    out = {r["ticker"]: [round(r["close"], 2), r["date"]] for r in rows}
    TICKER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    (TICKER_DATA_DIR / "latest_prices.json").write_text(
        json.dumps(out, separators=(",", ":")))
    print(f"  latest_prices.json written ({len(out)} tickers) → {TICKER_DATA_DIR}")


def refresh_latest_prices(chunk_size: int = 150) -> int:
    """Refresh the most-recent close for every ticker already in daily_prices (i.e.
    proven to exist on Yahoo), skipping placeholder and currently-private tickers.

    Batched via yfinance.download — Yahoo returns many tickers per HTTP request, so
    ~900 tickers costs only a handful of calls (far lighter than one v8 request each).
    Upserts each ticker's latest non-NaN close into daily_prices. Returns the number
    of tickers whose close was written. Call _write_latest_prices_json() afterward to
    publish the result to the site."""
    import yfinance as yf
    from db import get_connection
    conn = get_connection()
    today = date.today().isoformat()
    tickers = [r["ticker"] for r in
               conn.execute("SELECT DISTINCT ticker FROM daily_prices").fetchall()]
    tickers = [t for t in tickers
               if not is_unknown_ticker(t) and not _is_private(t, today)]
    if not tickers:
        return 0
    print(f"  Refreshing latest close for {len(tickers)} ticker(s) (batched)…")
    updated = 0
    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i:i + chunk_size]
        try:
            df = yf.download(chunk, period="5d", progress=False,
                             threads=True, auto_adjust=False)
        except Exception as e:
            print(f"    chunk {i // chunk_size + 1} failed: {e}")
            continue
        # Single-ticker downloads return flat columns; multi-ticker a column MultiIndex.
        closes = df["Close"] if "Close" in df.columns else df
        for t in chunk:
            try:
                s = (closes[t] if (hasattr(closes, "columns") and t in closes.columns)
                     else closes).dropna()
            except Exception:
                continue
            if s.empty:
                continue
            last_date = s.index[-1].strftime("%Y-%m-%d")
            last_close = round(float(s.iloc[-1]), 2)
            upsert_daily_prices(t, [{"date": last_date, "close": last_close}])
            updated += 1
        print(f"    {min(i + chunk_size, len(tickers))}/{len(tickers)}…")
    print(f"  Refreshed latest close for {updated} ticker(s)")
    return updated


def _update_db_closing_price(ticker: str, date: str, segment: str, price: float) -> None:
    """Update closing_price in the DB for a specific mention row."""
    from db import get_connection
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE mentions SET closing_price=? WHERE ticker=? AND date=? AND segment=?",
        (price, ticker, date, segment),
    )
    conn.commit()
    conn.close()


def backfill_prices(tickers: list[str] | None = None) -> None:
    """Fetch closing prices for mentions that are missing them.

    Args:
        tickers: if supplied, re-fetch prices for these specific tickers even
                 when a closing_price already exists.  Use this after a manual
                 ticker correction in the DB so the old (wrong-ticker) price is
                 replaced with the correct one.
                 Example: --backfill-prices --tickers LITE,CRWV
    """
    if not SENTIMENTS_FILE.exists():
        print("stock_sentiments.json not found.")
        return
    force_set = {t.upper() for t in tickers} if tickers else set()
    if force_set:
        print(f"Force-refreshing prices for: {', '.join(sorted(force_set))}")
    db = json.loads(SENTIMENTS_FILE.read_text())
    filled = skipped = failed = 0
    for ticker, entry in db.get("stocks", {}).items():
        force = ticker in force_set
        for mention in entry.get("mentions", []):
            if "closing_price" in mention and not force:
                skipped += 1
                continue
            if _is_private(ticker, mention["date"]):
                skipped += 1
                continue
            price = fetch_closing_price(ticker, mention["date"])
            if price is not None:
                mention["closing_price"] = price
                filled += 1
                print(f"  {ticker} {mention['date']} → ${price}")
                # Keep the DB in sync
                _update_db_closing_price(ticker, mention["date"], mention.get("segment", ""), price)
            else:
                failed += 1
                print(f"  {ticker} {mention['date']} → no data")
            time.sleep(0.3)
    SENTIMENTS_FILE.write_text(json.dumps(db, indent=2))
    print(f"\nDone. Filled: {filled}  Already had price: {skipped}  No data: {failed}")


# ── 5. Podcast RSS + Overcast links ───────────────────────────────────────────

def _parse_rss_pubdate(pubdate_str: str) -> date | None:
    """Parse RFC 2822 pubDate like 'Wed, 17 Sep 2025 22:00:00 +0000'."""
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            return datetime.strptime(pubdate_str.strip(), fmt).date()
        except ValueError:
            continue
    return None


def find_podcast_episode(date_str: str) -> str | None:
    """
    Fetch Mad Money RSS feed and return the audio enclosure URL for the episode
    matching date_str (YYYY-MM-DD), or None if not found.
    """
    target = date.fromisoformat(date_str)
    try:
        resp = requests.get(MAD_MONEY_RSS, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"  RSS fetch failed: {e}")
        return None

    root = ET.fromstring(resp.content)
    ns = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}

    for item in root.iter("item"):
        pubdate_el = item.find("pubDate")
        if pubdate_el is None or not pubdate_el.text:
            continue
        ep_date = _parse_rss_pubdate(pubdate_el.text)
        if ep_date != target:
            continue
        enclosure = item.find("enclosure")
        if enclosure is not None:
            return enclosure.get("url")

    return None


def yt_link(video_id: str, seconds: float) -> str:
    return f"https://youtu.be/{video_id}?t={int(seconds)}"


def overcast_fm_link(episode_id: str, seconds: int) -> str:
    """Build https://overcast.fm/+EPISODE_ID/[H:]M:SS universal link."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"https://overcast.fm/+{episode_id}/{h}:{m:02d}:{s:02d}"
    return f"https://overcast.fm/+{episode_id}/{m}:{s:02d}"


def _load_overcast_cache() -> dict:
    if OVERCAST_CACHE_FILE.exists():
        return json.loads(OVERCAST_CACHE_FILE.read_text())
    return {}


def _save_overcast_cache(cache: dict) -> None:
    OVERCAST_CACHE_FILE.write_text(json.dumps(cache, indent=2))


def fetch_overcast_episode_id(date_str: str) -> str | None:
    """
    Log into Overcast, fetch the Mad Money podcast page, and return the
    Overcast episode ID (e.g. 'AApaDLzNP6o') for the given date.
    Caches results in data/overcast_episode_ids.json.
    Returns None if credentials are missing or episode not found.
    """
    cache = _load_overcast_cache()
    if date_str in cache:
        return cache[date_str]

    email = os.environ.get("OVERCAST_EMAIL")
    password = os.environ.get("OVERCAST_PASSWORD")
    if not email or not password:
        print("  OVERCAST_EMAIL/OVERCAST_PASSWORD not set — using YouTube fallback links")
        return None

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    })

    try:
        resp = session.post(
            "https://overcast.fm/login",
            data={"email": email, "password": password, "then": "podcasts"},
            timeout=15,
            allow_redirects=True,
        )
        resp.raise_for_status()
        # Overcast returns 200 on bad credentials but body contains the login form again
        if 'name="password"' in resp.text:
            print("  Overcast login failed — check OVERCAST_EMAIL and OVERCAST_PASSWORD")
            return None
    except Exception as e:
        print(f"  Overcast login error: {e}")
        return None

    try:
        resp = session.get(OVERCAST_PODCAST_URL, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"  Overcast podcast page fetch failed: {e}")
        return None

    # Episode links look like: href="/+AApaDLzNP6o"
    # Titles look like: "Mad Money w/ Jim Cramer 6/11/26"
    target = datetime.fromisoformat(date_str)
    date_patterns = [
        target.strftime("%-m/%-d/%y"),    # "6/11/26"
        target.strftime("%-m/%-d/%Y"),    # "6/11/2026"
        target.strftime("%B %-d, %Y"),    # "June 11, 2026"
        target.strftime("%b %-d, %Y"),    # "Jun 11, 2026"
    ]

    # Title lives in <div class="title singleline"> inside each <a href="/+ID"> block
    for match in re.finditer(
        r'href="/\+([A-Za-z0-9]+)"[^>]*>.*?<div class="title singleline">([^<]+)</div>',
        resp.text, re.S,
    ):
        ep_id, title = match.group(1), match.group(2).strip()
        for pat in date_patterns:
            if pat in title:
                cache[date_str] = ep_id
                _save_overcast_cache(cache)
                print(f"  Overcast episode ID: {ep_id}  (matched '{title}')")
                return ep_id

    print(f"  No Overcast episode found for {date_str} — using YouTube fallback links")
    return None


# ── 6. GitHub Pages redirect pages ────────────────────────────────────────────

def _section_slug(name: str) -> str:
    """'Interview: Honeywell International (HON)' → 'interview-honeywell-international-hon'"""
    slug = name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-")


def _redirect_page_html(section_name: str, date_label: str, time_label: str,
                        overcast_url: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{section_name} · Mad Money {date_label}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, Arial, sans-serif; background: #f6f8fa;
            display: flex; align-items: center; justify-content: center;
            min-height: 100vh; padding: 20px; }}
    .card {{ background: #fff; border-radius: 16px; padding: 32px 28px;
             max-width: 380px; width: 100%; text-align: center;
             box-shadow: 0 2px 12px rgba(0,0,0,.08); }}
    .show  {{ font-size: 12px; font-weight: 600; letter-spacing: .08em;
              color: #8b949e; text-transform: uppercase; margin-bottom: 6px; }}
    h1     {{ font-size: 20px; color: #24292f; margin-bottom: 6px; line-height: 1.3; }}
    .meta  {{ font-size: 13px; color: #8b949e; margin-bottom: 28px; }}
    .btn   {{ display: block; background: #fc7a1e; color: #fff; padding: 15px 20px;
              border-radius: 12px; text-decoration: none; font-size: 17px;
              font-weight: 600; margin-bottom: 12px; }}
    .btn:active {{ opacity: .85; }}
    .hint  {{ font-size: 12px; color: #8b949e; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="show">Mad Money · Jim Cramer</div>
    <h1>{section_name}</h1>
    <div class="meta">{date_label} &middot; {time_label}</div>
    <a class="btn" href="{overcast_url}">🎙 Open in Overcast</a>
    <div class="hint">Tap the button to jump to this moment in the episode.</div>
  </div>
</body>
</html>"""


def generate_redirect_pages(analysis: dict, date_str: str,
                             overcast_episode_id: str | None = None,
                             audio_url: str | None = None) -> dict[str, str]:
    """
    Write one HTML redirect page per section (and subsection).
    Returns a dict mapping section start_seconds → GitHub Pages URL.

    Prefers Overcast universal links (https://overcast.fm/+ID/MM:SS) when
    overcast_episode_id is provided; falls back to the RSS audio URL approach.
    Returns {} if neither is available.
    """
    if not overcast_episode_id and not audio_url:
        return {}

    dt = datetime.fromisoformat(date_str)
    date_label = dt.strftime("%b %-d, %Y")
    redirect_dir = DOCS_DIR / "redirect" / date_str
    redirect_dir.mkdir(parents=True, exist_ok=True)

    pages: dict[str, str] = {}

    def _write(section: dict, parent_slug: str = "") -> None:
        secs = section.get("start_seconds", 0)
        name = section.get("name", "section")
        slug = _section_slug(name)
        if parent_slug:
            slug = f"{parent_slug}-{slug}"
        time_label = _fmt_seconds(secs)
        if overcast_episode_id:
            oc_url = overcast_fm_link(overcast_episode_id, secs)
        else:
            oc_url = f"overcast://x-callback-url/add?url={quote(audio_url)}&t={secs}"
        html = _redirect_page_html(name, date_label, time_label, oc_url)
        page_path = redirect_dir / f"{slug}.html"
        page_path.write_text(html)
        pages[secs] = f"{GITHUB_PAGES_BASE}/redirect/{date_str}/{slug}.html"

        for sub in section.get("subsections", []):
            _write(sub, parent_slug=slug)

    for section in analysis.get("sections", []):
        _write(section)

    return pages


# ── 7. HTML email formatter ────────────────────────────────────────────────────

_SENTIMENT_DISPLAY_LABELS = {
    "wait_hold_neutral": "WAIT HOLD",
}


def _sentiment_badge(sentiment: str) -> str:
    color = SENTIMENT_COLORS.get(sentiment, "#8b949e")
    label = _SENTIMENT_DISPLAY_LABELS.get(sentiment, sentiment.replace("_", " ").upper())
    return (
        f'<span style="background:{color};color:#fff;padding:3px 8px;'
        f'border-radius:4px;font-size:12px;font-weight:bold">{label}</span>'
    )


def _fmt_seconds(s: int) -> str:
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


# Haiku sometimes emits variant segment values instead of the 6 canonical ones
# documented in the prompt. Fold them to canonical before matching against a
# section's display name (mirrors the CASE mapping in db.py's analytics queries).
_SEGMENT_ALIASES = {
    "investing_club_qa":     "caller_qa",
    "mag_seven_analysis":    "in_depth_analysis",
    "mag7_earnings":         "in_depth_analysis",
    "mag7_analysis":         "in_depth_analysis",
    "software_opportunities": "in_depth_analysis",
    "interview_abridge":     "interview",
}

# The 6 segment values the prompt documents; anything else is a one-off custom
# segment Haiku invented for an unusual section (e.g. "ipo_market_analysis" for
# an "IPO Market Analysis" section) that isn't in _SEGMENT_ALIASES.
_CANONICAL_SEGMENTS = {
    "opening_commentary", "caller_qa", "interview",
    "in_depth_analysis", "lightning_round", "closing_commentary",
}


def _norm_segment(seg: str) -> str:
    return _SEGMENT_ALIASES.get(seg, seg)


def _section_segments(section_name: str) -> set[str]:
    """Map a section display name to the stock segment values it corresponds to."""
    name = section_name.lower()
    if "lightning" in name:
        return {"lightning_round"}
    if "opening" in name:
        # Caller Q&A is folded into Opening Commentary's bullets rather than
        # getting its own section (see prompt rules), so its ticker mentions
        # need to surface here too or they never render anywhere.
        return {"opening_commentary", "caller_qa"}
    if "closing" in name:
        return {"closing_commentary"}
    if "caller" in name or "q&a" in name or "q & a" in name:
        return {"caller_qa"}
    if "interview" in name:
        return {"interview"}
    if ("in-depth" in name or "in depth" in name or "deep dive" in name
            or "mag 7" in name or "mag7" in name or "magnificent" in name):
        return {"in_depth_analysis"}
    return set()


CHART_CACHE_DIR = DATA_DIR / "chart_cache"

# Mirrors SEGMENT_PRIORITY / BULLISH_SET / BEARISH_SET in docs/stocks.html so the
# email chart's mention markers match the site's chart exactly.
_CHART_SEGMENT_PRIORITY = [
    "in_depth_analysis", "interview", "opening_commentary",
    "closing_commentary", "caller_qa", "lightning_round",
]
_CHART_BULLISH = {"strong_buy", "buy", "buy_on_pullback", "mild_buy"}
_CHART_BEARISH = {"sell_avoid", "caution_concern"}

# Per-sentiment (marker, color, size) for the email price charts. Mirrors CHART_MARKER
# in docs/stocks.html so the email and the site look identical. Color carries the
# buy→sell scale; shape carries direction. Buy & Mild Buy collapse to one medium green.
# Buy on Pullback is a BLUE STAR by design — these charts are about timing, and a green
# marker on a specific date reads as "buy here," which a wait-for-the-dip call is not.
_CHART_MARKERS = {
    "strong_buy":        ("^", "#1a7f37", 95),
    "buy":               ("^", "#2da44e", 90),
    "mild_buy":          ("^", "#2da44e", 90),
    "buy_on_pullback":   ("s", "#1f6feb", 70),    # square (matches site's 'rect')
    "wait_hold_neutral": ("o", "#8b949e", 55),
    "caution_concern":   ("v", "#f0a030", 90),
    "sell_avoid":        ("v", "#d03030", 90),
}


def _chart_marker_for(sentiment: str) -> tuple:
    """(matplotlib marker, hex color, point size) for a sentiment; gray circle default."""
    return _CHART_MARKERS.get(sentiment, ("o", "#8b949e", 55))


def _holding_edge(ticker: str) -> dict | None:
    """Paired excess return vs both indexes for a ticker's buy calls, or None.

    Reads docs/data/backtest_by_ticker.json, which the run regenerates before the
    email is built. Only tickers with >=3 buy calls and a full 60-day window are in
    it, so None simply means "not enough calls to say anything".

    Deliberately the *paired* figure (excess_spy_median / excess_qqq_median): each
    call is compared with the index over that call's own window before the median is
    taken. See the paired-excess rule — the naive difference of medians can flip sign.
    """
    try:
        data = json.loads((TICKER_DATA_DIR / "backtest_by_ticker.json").read_text())
        e = data.get("tickers", {}).get(ticker, {}).get("hold")
        if not e:
            return None
        return {"spy": e["excess_spy_median"], "qqq": e["excess_qqq_median"],
                "n": e["n"], "window": data.get("window_days", 60)}
    except Exception:
        return None


def _generate_price_chart_png(ticker: str) -> bytes | None:
    """
    Generate a chart of Cramer's mentions for ticker: one point per episode date
    (deduped by segment priority when mentioned multiple times same day), colored/
    shaped by sentiment, connected by a line, with a dashed line extending the last
    call's price to the most recent date we have a price for — matching the
    mention-chart on docs/stocks.html (not the raw daily-close chart).
    Returns raw PNG bytes (also cached to disk at data/chart_cache/{ticker}.png).
    Returns None if fewer than 3 distinct mention dates have a price.
    """
    try:
        from db import get_connection
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("""
            SELECT m.date, m.sentiment, m.segment, m.closing_price
            FROM mentions m
            WHERE m.ticker = ? AND m.closing_price IS NOT NULL AND m.closing_price > 0
            ORDER BY m.date
        """, (ticker,))
        rows = [dict(r) for r in cur.fetchall()]

        # Daily closes for the purple backdrop bars (matches the site's
        # "Show daily price history" overlay)
        cur.execute(
            "SELECT date, close FROM daily_prices WHERE ticker = ? ORDER BY date",
            (ticker,),
        )
        daily_rows = [dict(r) for r in cur.fetchall()]

        # Most recent date we have any daily price for (dashed line's right endpoint)
        cur.execute("SELECT MAX(date) AS d FROM daily_prices WHERE ticker = ?", (ticker,))
        latest_price_date_row = cur.fetchone()
        conn.close()

        if not rows:
            return None

        # Dedupe same-day mentions by segment priority (highest-priority segment wins)
        by_date: dict[str, dict] = {}
        for r in rows:
            d = r["date"]
            pri = _CHART_SEGMENT_PRIORITY.index(r["segment"]) if r["segment"] in _CHART_SEGMENT_PRIORITY else 99
            if d not in by_date or pri < by_date[d]["_pri"]:
                r["_pri"] = pri
                by_date[d] = r

        date_strs = sorted(by_date.keys())
        if len(date_strs) < 3:
            return None

        dates = [datetime.fromisoformat(d) for d in date_strs]
        prices = [by_date[d]["closing_price"] for d in date_strs]
        sentiments = [normalize_sentiment(by_date[d].get("sentiment") or "") for d in date_strs]

        fig, ax = plt.subplots(figsize=(7, 3.2), dpi=150)

        if daily_rows:
            daily_dates = [datetime.fromisoformat(r["date"]) for r in daily_rows]
            daily_closes = [r["close"] for r in daily_rows]
            # Soft filled price band (+ a faint outline) instead of heavy vertical bars —
            # reads as a modern area chart rather than a barcode. ylim (set below) clips the
            # fill's bottom to the price range so it doesn't stretch down toward $0.
            ax.fill_between(daily_dates, daily_closes, 0, color="#8250df",
                            alpha=0.10, linewidth=0, zorder=0)
            ax.plot(daily_dates, daily_closes, color="#8250df", alpha=0.45,
                    linewidth=0.8, zorder=0)

        ax.plot(dates, prices, "-", color="#0969da", linewidth=2.0, zorder=1)

        for dt, price, sent in zip(dates, prices, sentiments):
            marker, color, size = _chart_marker_for(sent)
            ax.scatter([dt], [price], marker=marker, color=color, s=size,
                       edgecolor="white", linewidth=1.2, zorder=3)

        # Dashed horizontal line: last call's price extended to most recent price date
        last_date, last_price = dates[-1], prices[-1]
        end_date = (
            datetime.fromisoformat(latest_price_date_row["d"])
            if latest_price_date_row and latest_price_date_row["d"] else datetime.now()
        )
        if end_date > last_date:
            ax.plot([last_date, end_date], [last_price, last_price],
                    linestyle="--", color="#0969da", linewidth=1.3, zorder=2)

        # Auto-range the y-axis to the data (like Chart.js does on the site) instead
        # of letting the bar chart's zero-baseline force the axis down to $0, which
        # compresses the actual price movement into a sliver at the top.
        all_vals = prices + ([r["close"] for r in daily_rows] if daily_rows else [])
        y_min, y_max = min(all_vals), max(all_vals)
        pad = (y_max - y_min) * 0.08 or y_max * 0.05
        ax.set_ylim(y_min - pad, y_max + pad)

        # % Days Right — same walk-forward methodology as the site's shard build
        # (_write_ticker_shards): for each buy/sell call, count the daily closes
        # from that call until the next call (or end of data) that landed on the
        # correct side of the call price. Requires >=5 tallied days, matching site.
        pct_right = None
        if daily_rows:
            import bisect
            daily_by_date = {r["date"]: r["close"] for r in daily_rows}
            daily_date_list = [r["date"] for r in daily_rows]
            last_daily_date = daily_date_list[-1]
            total = right = 0
            for i, d in enumerate(date_strs):
                sent = sentiments[i]
                is_buy = sent in _CHART_BULLISH
                is_sell = sent in _CHART_BEARISH
                if not is_buy and not is_sell:
                    continue
                call_price = prices[i]
                end_date = date_strs[i + 1] if i + 1 < len(date_strs) else last_daily_date
                lo = bisect.bisect_right(daily_date_list, d)
                hi = bisect.bisect_right(daily_date_list, end_date)
                for dd in daily_date_list[lo:hi]:
                    price = daily_by_date[dd]
                    total += 1
                    if is_buy and price > call_price:
                        right += 1
                    elif is_sell and price < call_price:
                        right += 1
            if total >= 5:
                pct_right = (round(right / total * 100, 1), total)

        ax.set_facecolor("#ffffff")
        fig.patch.set_facecolor("#ffffff")
        ax.grid(True, axis="y", alpha=0.14, linestyle="-", linewidth=0.7)
        ax.set_axisbelow(True)
        ax.set_ylabel("Close ($)", fontsize=10, color="#57606a")
        ax.set_title(
            f"{ticker}  ${last_price:,.2f} at last call",
            fontsize=12, fontweight="bold", loc="left", color="#24292f",
        )
        # Headline stat: how his buy calls on this name did against BOTH indexes,
        # paired per call. Replaced "% Days Right", which answered a much weaker
        # question — a call can spend most days above its entry and still trail an
        # index fund over the same window, which is the comparison that matters.
        edge = _holding_edge(ticker)
        if edge:
            good = edge["spy"] > 0 and edge["qqq"] > 0
            bad  = edge["spy"] < 0 and edge["qqq"] < 0
            colr = "#1a7f37" if good else ("#a00000" if bad else "#9a6700")
            ax.text(
                1.0, 1.12,
                f"vs S&P {edge['spy']:+.1f}%  ·  vs Nasdaq {edge['qqq']:+.1f}%"
                f"   ({edge['n']} buy calls, {edge['window']}d)",
                transform=ax.transAxes, ha="right", va="bottom",
                fontsize=9.5, fontweight="bold", color=colr,
            )
        elif pct_right:
            # Fewer than 3 buy calls — no honest benchmark comparison exists yet.
            pct, n_days = pct_right
            pct_color = "#1a7f37" if pct >= 50 else "#a00000"
            ax.text(
                1.0, 1.12, f"% Days Right: {pct}% ({n_days}d) — too few calls to benchmark",
                transform=ax.transAxes, ha="right", va="bottom",
                fontsize=9, fontweight="bold", color=pct_color,
            )
        ax.tick_params(axis="both", labelsize=9, colors="#57606a", length=0)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        for spine in ("left", "bottom"):
            ax.spines[spine].set_color("#d0d7de")
        fig.autofmt_xdate(rotation=30, ha="right")

        legend_elements = [
            plt.Line2D([0], [0], marker="^", color="w", markerfacecolor="#1a7f37", markersize=8, label="Strong Buy"),
            plt.Line2D([0], [0], marker="^", color="w", markerfacecolor="#2da44e", markersize=8, label="Buy / Mild Buy"),
            plt.Line2D([0], [0], marker="s", color="w", markerfacecolor="#1f6feb", markersize=8, label="Buy on Pullback"),
            plt.Line2D([0], [0], marker="o", color="w", markerfacecolor="#8b949e", markersize=7, label="Wait / Hold"),
            plt.Line2D([0], [0], marker="v", color="w", markerfacecolor="#f0a030", markersize=8, label="Caution"),
            plt.Line2D([0], [0], marker="v", color="w", markerfacecolor="#d03030", markersize=8, label="Sell"),
            plt.Line2D([0], [0], color="#0969da", linestyle="--", label="Price at last call"),
        ]
        if daily_rows:
            legend_elements.append(
                Patch(facecolor="#8250df", alpha=0.35, edgecolor="#8250df", label="Daily price")
            )
        # More entries now — wrap to a second row so labels don't overrun the axes.
        ax.legend(handles=legend_elements, loc="upper left", fontsize=7, frameon=False,
                  ncol=-(-len(legend_elements) // 2))

        fig.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", facecolor="#ffffff")
        buf.seek(0)
        png_bytes = buf.read()
        plt.close(fig)

        CHART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CHART_CACHE_DIR / f"{ticker}.png").write_bytes(png_bytes)

        return png_bytes
    except Exception as e:
        print(f"    Chart generation failed for {ticker}: {e}")
        return None


def build_email_html(summaries: list[dict],
                     highlight_tickers: set[str] | None = None,
                     embed_charts: str = "base64",
                     all_stocks: bool = False) -> tuple[str, list[tuple[str, bytes]]]:
    """
    summaries: list of dicts with keys:
        date_str, analysis, audio_url (or None), video_id, redirect_pages
    highlight_tickers: whose holdings the stock table is limited to (defaults to
        USER_HOLDINGS). The nightly email is per-recipient, so this is USER_HOLDINGS
        for the main copy and BROTHER_TICKERS for his.
    all_stocks: list every stock mentioned instead of just the holdings. Used for the
        archived summary, which is a permanent full record of the episode — passing an
        empty highlight set would otherwise render it as "no holdings mentioned" and
        drop the table entirely.
    redirect_pages: dict mapping start_seconds (int) → GitHub Pages URL
    embed_charts: "base64" for self-contained <img> (browser-viewable archive/preview
        files) or "cid" for cid: references (paired with MIMEImage attachments for
        actual SMTP-sent email — many clients strip/block inline base64 images).

    Returns (html, chart_attachments) where chart_attachments is a list of
    (content_id, png_bytes) tuples — empty unless embed_charts == "cid".
    """
    hl = highlight_tickers if highlight_tickers is not None else USER_HOLDINGS
    chart_attachments: list[tuple[str, bytes]] = []
    parts = ["""
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body { font-family: -apple-system, Arial, sans-serif; color: #24292f;
         max-width: 700px; margin: 0 auto; padding: 20px;
         font-size: 16px; line-height: 1.5; }
  h2   { color: #0969da; border-bottom: 2px solid #0969da; padding-bottom: 6px; }
  h3   { margin: 24px 0 4px; border-top: 1px solid #d0d7de; padding-top: 12px; }
  h3 a { color: #24292f; text-decoration: none; }
  h3 a:hover { text-decoration: underline; }
  .market-headline { font-size: 15px; font-weight: 600; color: #0969da;
                     margin: 4px 0 6px; }
  .sec-headline { font-size: 14px; font-weight: 600; color: #24292f;
                  margin: 3px 0 4px; font-style: italic; }
  .sub   { margin-left: 20px; }
  .summary { color: #57606a; margin: 4px 0 6px; font-size: 15px; }
  ul.summary { color: #57606a; margin: 4px 0 6px 18px; font-size: 15px; }
  ul.summary li { margin-bottom: 3px; }
  .sec-tickers { margin: 0 0 14px; font-size: 12px; }
  .tlink { font-family: monospace; font-weight: bold; font-size: 13px;
           color: #0969da; text-decoration: none; background: #ddf4ff;
           padding: 5px 9px; border-radius: 4px; margin: 0 5px 5px 0;
           white-space: nowrap; display: inline-block; }
  .tlink:hover { text-decoration: underline; }
  table  { border-collapse: collapse; width: 100%; margin-top: 16px; font-size: 13px; }
  th     { background: #f6f8fa; text-align: left; padding: 6px 10px;
           border-bottom: 2px solid #d0d7de; }
  td     { padding: 5px 10px; border-bottom: 1px solid #d0d7de;
           vertical-align: top; }
  .ticker  { font-weight: bold; font-family: monospace; }
  .holding { background: #fff8c5; }
  .note    { color: #57606a; font-size: 13px; }
  .chart-row td { padding: 8px 10px 14px; border-bottom: 1px solid #d0d7de; text-align: center; }
  .chart-row img { max-width: 100%; height: auto; }
  .footer { margin-top: 24px; color: #8b949e; font-size: 12px; border-top: 1px solid #d0d7de; padding-top: 8px; }
  .ep-subtitle { font-size: 13px; color: #8b949e; margin: -4px 0 10px; font-weight: 400; }
  .fundamentals-banner { background: #fff8c5; border: 1px solid #d4a017; border-radius: 6px;
    padding: 10px 14px; margin: 8px 0 14px; font-size: 13px; color: #633c01; }
  @media (max-width: 600px) {
    body   { padding: 12px; }
    h2     { font-size: 20px; }
    .summary, ul.summary { font-size: 16px; line-height: 1.6; }
    ul.summary li { margin-bottom: 6px; }
    .sec-headline { font-size: 15px; }
    .sub   { margin-left: 0; }
    table  { display: block; overflow-x: auto; -webkit-overflow-scrolling: touch; font-size: 12px; }
    th, td { padding: 4px 6px; }
    .tlink { font-size: 13px; padding: 5px 9px; }
  }
</style></head><body>
"""]

    for ep in summaries:
        analysis = ep["analysis"]
        video_id = ep["video_id"]
        redirect_pages = ep.get("redirect_pages", {})
        overcast_id = ep.get("overcast_episode_id")
        ep_date = analysis.get("episode_date", ep["date_str"])
        dt = datetime.fromisoformat(ep_date)
        date_label = dt.strftime("%A, %B %-d, %Y")

        parts.append(f'<h2>Mad Money &mdash; {date_label}</h2>')
        parts.append('<p class="ep-subtitle">Episode Summary</p>')
        if analysis.get("episode_type") == "fundamentals":
            parts.append(
                '<div class="fundamentals-banner">'
                '<strong>📚 Investing Fundamentals Episode</strong> &mdash; '
                'This episode does not contain day-of stock commentary. '
                'Content covers timeless investing principles and may be re-aired at any time.'
                '</div>'
            )
        if analysis.get("market_headline"):
            parts.append(f'<p class="market-headline">{analysis["market_headline"]}</p>')
        market_bullets = analysis.get("market_bullets")
        if market_bullets and isinstance(market_bullets, list):
            items = "".join(f"<li>{b}</li>" for b in market_bullets)
            parts.append(f'<ul class="summary">{items}</ul>')
        elif analysis.get("market_summary"):
            parts.append(f'<p class="summary">{analysis["market_summary"]}</p>')

        stocks = analysis.get("stocks", [])

        # "Interview" sections reliably cover exactly one company, named in
        # the title (e.g. "Interview: Yum Brands (YUM)") — when an episode has
        # multiple interviews, only name-matching prevents every interview's
        # pills from showing under every other interview. "In-Depth" sections
        # don't follow this pattern: they can be single-stock deep dives OR
        # thematic multi-stock roundups (e.g. "In-Depth: Space Sector
        # Alternatives" covering 5 different tickers never named in the
        # title) — so name-matching for in-depth sections silently filters
        # everything out. Only disambiguate interviews.
        def _ticker_links(section_name: str, section_text: str = "") -> str:
            segs = _section_segments(section_name)
            name_lower = section_name.lower()
            if not segs:
                # No keyword match — this is a one-off custom section (e.g.
                # "IPO Market Analysis"). Haiku's segment value for these is
                # usually a near-literal slug of the section name (e.g.
                # "ipo_market_analysis"), so match by word-overlap against the
                # section's own title rather than lumping into a shared bucket
                # like in_depth_analysis (which would wrongly merge multiple
                # distinct custom sections in the same episode).
                custom_segs = set()
                for s in stocks:
                    raw_seg = s.get("segment", "")
                    norm_seg = _norm_segment(raw_seg)
                    if not raw_seg or norm_seg in _CANONICAL_SEGMENTS:
                        continue
                    words = [w for w in raw_seg.split("_") if w and w != "analysis"]
                    if words and all(w in name_lower for w in words):
                        custom_segs.add(raw_seg)
                if not custom_segs:
                    return ""
                segs = custom_segs
            in_seg = [s for s in stocks
                      if _norm_segment(s.get("segment", "")) in segs and s.get("ticker")]

            def _named_in_title(s: dict) -> bool:
                ticker = s.get("ticker", "")
                company = s.get("company", "")
                return (ticker.lower() in name_lower
                        or bool(company and company.lower() in name_lower))

            if "interview" in segs:
                # Multiple interviews per episode share one segment value, so
                # only the company named in the title belongs to this section.
                matched = [s for s in in_seg if _named_in_title(s)]
            elif "in_depth_analysis" in segs:
                # An "In-Depth: Company (TICKER)" deep dive names its one stock
                # in the title. Several in-depth sections share the same segment
                # value, so a bare segment match lists every in-depth ticker
                # under each section (GEV and GM both showed under both the GE
                # Vernova and the GM deep dive on 2026-07-22). Restrict to the
                # titled stock. A *thematic* in-depth roundup names no ticker in
                # its title, so name-matching finds nothing — fall back to the
                # whole in-depth bucket there so those pills still render.
                named = [s for s in in_seg if _named_in_title(s)]
                matched = named if named else in_seg
            else:
                matched = list(in_seg)
            # Closing Commentary usually recaps names already discussed earlier
            # in the episode (under their original segment, e.g. an interview)
            # rather than introducing new closing_commentary-tagged mentions —
            # so a pure segment match often finds nothing even when the recap
            # text clearly names a ticker. Fall back to scanning the section's
            # own text for "(TICKER)" or the company name for any stock not
            # already matched.
            if "closing_commentary" in segs and section_text:
                matched_tickers = {s["ticker"] for s in matched}
                for s in stocks:
                    ticker = s.get("ticker", "")
                    if not ticker or ticker in matched_tickers:
                        continue
                    company = s.get("company", "")
                    if f"({ticker})" in section_text or (company and company.lower() in section_text.lower()):
                        matched.append(s)
                        matched_tickers.add(ticker)
            if not matched:
                return ""
            # One pill per ticker per section. The raw analysis can name the same
            # stock several times within a single segment (the 2026-09-21 all-Apple
            # Tim Cook tribute listed AAPL 4× in each section), but a section must
            # show each ticker only once. Collapse duplicates, keeping the
            # strongest-conviction sentiment so the pill's colour reflects the most
            # bullish take among them.
            _rank = {s: i for i, s in enumerate(SENTIMENT_ORDER)}
            by_ticker: dict[str, dict] = {}
            for s in matched:
                t = s["ticker"]
                cur = by_ticker.get(t)
                if cur is None or _rank.get(normalize_sentiment(s.get("sentiment", "")), 99) \
                        < _rank.get(normalize_sentiment(cur.get("sentiment", "")), 99):
                    by_ticker[t] = s
            matched = list(by_ticker.values())
            matched.sort(key=lambda s: s.get("ticker", ""))

            def _pill(s: dict) -> str:
                sent = normalize_sentiment(s.get("sentiment", ""))
                color = SENTIMENT_COLORS.get(sent, "#8b949e")
                star = "*" if s["ticker"] in hl else ""
                # Surface the buy-on-pullback price when Cramer names one — the single
                # most actionable number in the summary. price_target holds the specific
                # buy/sell level (see prompts/mad_money_rules.md); shown as "↓$45" to read
                # as "buy on a dip to $45". Only for pullback calls, only when stated.
                price = ""
                if sent == "buy_on_pullback":
                    pt = s.get("price_target")
                    if isinstance(pt, (int, float)) and pt > 0:
                        price = f' <span style="font-weight:normal">&darr;${pt:g}</span>'
                return (
                    f'<a class="tlink" href="#ticker-{s["ticker"]}" '
                    f'style="border:1.5px solid {color};color:{color};background:#fff;">'
                    f'{_ticker_display(s["ticker"], ep_date)}{star}{price}</a>'
                )
            links = "".join(_pill(s) for s in matched)
            return f'<p class="sec-tickers">{links}</p>'

        def _section_parts(section: dict, indent: bool = False,
                           display_name: str = "") -> None:
            secs = section.get("start_seconds", 0)
            ts_label = _fmt_seconds(secs)
            name = section.get("name", "")
            show_name = display_name or name
            if overcast_id:
                href = overcast_fm_link(overcast_id, secs)
                icon = "🎙"
            elif secs in redirect_pages:
                href = redirect_pages[secs]
                icon = "🎙"
            else:
                href = yt_link(video_id, secs)
                icon = "▶"
            tag_open = '<div class="sub">' if indent else ""
            tag_close = "</div>" if indent else ""
            headline = section.get("headline", "")
            bullets = section.get("bullets")
            if bullets and isinstance(bullets, list):
                body_html = '<ul class="summary">' + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>"
                section_text = headline + " " + " ".join(bullets)
            else:
                body_html = f'<p class="summary">{section.get("summary", "")}</p>'
                section_text = headline + " " + section.get("summary", "")
            ticker_html = _ticker_links(name, section_text)
            parts.append(
                f'{tag_open}'
                f'<h3><a href="{href}">{icon} {show_name} [{ts_label}]</a></h3>'
                + (f'<p class="sec-headline">{headline}</p>' if headline else "")
                + ticker_html
                + body_html
                + tag_close
            )

        for section in analysis.get("sections", []):
            _section_parts(section)

        # Holdings table. Deliberately NOT every stock mentioned: the full list ran to
        # ~30 rows and buried the handful that matter, and each section above already
        # covers what he said about everything else. The site is there for depth.
        held = stocks if all_stocks else [s for s in stocks if (s.get("ticker") or "").upper() in hl]
        if stocks and not held:
            n_other = len(stocks)
            parts.append(
                '<h3>Your Holdings</h3>'
                f'<p style="color:#57606a;font-size:14px;margin:4px 0 16px">'
                f'None of your holdings were mentioned tonight '
                f'({n_other} other stock{"s" if n_other != 1 else ""} discussed — see the sections above).</p>'
            )
        if held:
            stocks = held
            parts.append('<h3>Stocks Mentioned</h3>' if all_stocks
                         else '<h3>Your Holdings Mentioned Tonight</h3>')
            parts.append(
                '<table>'
                '<colgroup>'
                '<col style="width:8%"><col style="width:14%"><col style="width:13%">'
                '<col style="width:12%"><col style="width:53%">'
                '</colgroup>'
                '<tr>'
                '<th>Ticker</th><th>Company</th><th>Sentiment</th>'
                '<th>Segment</th><th>Note</th>'
                '</tr>'
            )
            for s in sorted(stocks, key=lambda s: s.get("ticker", "")):
                seg = s.get("segment", "").replace("_", " ").title()
                pt = ""
                if "price_target" in s:
                    pt = f' (target ${s["price_target"]})'
                elif "price_level" in s:
                    pt = f' (at ${s["price_level"]})'
                ticker = s.get("ticker", "")
                is_holding = ticker in hl
                # Every row in this table is a holding now, so the yellow highlight and
                # the "*" marker no longer distinguish anything — drop both.
                row_class = ""
                note = s.get("note", "")
                ticker_note = s.get("ticker_note", "")
                note_html = note
                if ticker_note:
                    note_html += f'<br><em style="color:#f0a030;font-size:11px">{ticker_note}</em>'
                parts.append(
                    f'<tr id="ticker-{ticker}"{row_class}>'
                    f'<td class="ticker">{_ticker_display(ticker, ep_date)}</td>'
                    f'<td>{s.get("company","")}</td>'
                    f'<td>{_sentiment_badge(s.get("sentiment","neutral"))}{pt}</td>'
                    f'<td>{seg}</td>'
                    f'<td class="note">{note_html}</td>'
                    f'</tr>'
                )
                # Embed chart for holdings if available
                if is_holding:
                    png_bytes = _generate_price_chart_png(ticker)
                    if png_bytes:
                        if embed_charts == "cid":
                            cid = f"chart-{ticker}"
                            chart_attachments.append((cid, png_bytes))
                            img_src = f"cid:{cid}"
                        else:
                            img_src = f"data:image/png;base64,{base64.b64encode(png_bytes).decode('utf-8')}"
                        # width="600" is an HTML *attribute*, not CSS. Gmail's reading pane is
                        # ~600px wide and is unreliable about CSS max-width on images, so a
                        # 1035px chart overflows it and later charts land outside the visible
                        # area — which is exactly why only the first one showed in the pane
                        # while all of them showed in "open in new window". display:block
                        # avoids the inline-image baseline gap.
                        parts.append(
                            f'<tr class="chart-row"><td colspan="5">'
                            f'<img src="{img_src}" alt="{ticker} price chart" width="600" '
                            f'style="display:block;width:100%;max-width:600px;height:auto;">'
                            f'</td></tr>'
                        )
            parts.append('</table>')

        parts.append('<br>')

    has_overcast_id = any(ep.get("overcast_episode_id") for ep in summaries)
    has_redirect = any(ep.get("redirect_pages") for ep in summaries)
    if has_overcast_id:
        link_note = "🎙 section links open directly in Overcast at that timestamp"
    elif has_redirect:
        link_note = "🎙 section links open a redirect page that jumps to Overcast"
    else:
        link_note = "▶ section links open on YouTube (Overcast episode ID not found)"
    parts.append(
        f'<div class="footer">Generated by Claude Haiku &middot; {link_note} &middot; '
        f'stock_sentiments.json updated &middot; * = your holding</div>'
    )
    parts.append("</body></html>")
    return "\n".join(parts), chart_attachments


# ── 7. Email delivery ──────────────────────────────────────────────────────────

def send_email_smtp(html: str, subject: str, recipient: str | None = None,
                    chart_attachments: list[tuple[str, bytes]] | None = None) -> None:
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not password:
        raise RuntimeError("GMAIL_APP_PASSWORD environment variable not set")

    sender = os.environ.get("GMAIL_FROM", GMAIL_FROM)
    recipient = recipient or os.environ.get("GMAIL_TO", GMAIL_TO)

    if chart_attachments:
        # "related" wraps the html part + its inline cid: images together
        msg = MIMEMultipart("related")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = recipient
        msg.attach(MIMEText(html, "html"))
        for cid, png_bytes in chart_attachments:
            img = MIMEImage(png_bytes, "png")
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
            msg.attach(img)
    else:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = recipient
        msg.attach(MIMEText(html, "html"))

    with smtplib.SMTP(*GMAIL_SMTP) as server:
        server.ehlo()
        server.starttls()
        server.login(sender, password)
        server.sendmail(sender, recipient, msg.as_string())

    print(f"  Email sent to {recipient}")


def send_email_mcp(html: str, subject: str) -> None:
    """
    Placeholder for Gmail MCP delivery used by the cloud-scheduled agent.
    When running as a cloud agent, replace this body with the MCP tool calls.
    """
    raise NotImplementedError(
        "MCP email mode is for use inside a Claude Code cloud agent. "
        "Run locally with --email-mode smtp instead."
    )


def _inject_backfill_note(html: str, note: tuple | None) -> str:
    """Append a one-line footer about the episode backfilled this run.

    `note` is (date_str, n_stocks) or None. The backfilled historical episode gets
    no email of its own — this line on tonight's email is the only mention of it.
    Inserted before </body> when present so it lands at the foot of the message.
    """
    if not note:
        return html
    date_str, n = note
    try:
        pretty = datetime.fromisoformat(date_str).strftime("%a %b %-d, %Y")
    except Exception:
        pretty = date_str
    picks = f"{n} pick{'' if n == 1 else 's'}"
    site = "https://jf-silverman.github.io/analyzing-stock-calls/stocks.html"
    row = (
        '<p style="font:13px -apple-system,Helvetica,Arial,sans-serif;color:#666;'
        'border-top:1px solid #e5e5e5;padding-top:10px;margin:20px 0 0;">'
        f'↩ Also backfilled an older episode tonight: <b>{pretty}</b> ({picks}), '
        f'now on the <a href="{site}" style="color:#666;">site</a>.</p>'
    )
    return html.replace("</body>", row + "</body>", 1) if "</body>" in html else html + row


def _esc(s: str) -> str:
    """Minimal HTML escape for text dropped into the email body."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _render_ticker_reviews_html(rows: list[dict], newest_date: str) -> str:
    """A footer block listing the ingest guard's ticker corrections, split into
    tonight's episode and any earlier-dated ones not yet reported. Empty string when
    there's nothing to report. Fed by db.get_unemailed_reviews()."""
    if not rows:
        return ""

    def pretty(d: str) -> str:
        try:
            return datetime.fromisoformat(d).strftime("%a %b %-d")
        except Exception:
            return d

    site = "https://jf-silverman.github.io/analyzing-stock-calls/stocks.html"
    kind_tag = {
        "remapped": ('#1a7f37', '↦ fixed'),
        "held":     ('#9a6700', '⏸ held'),
        "trap":     ('#b35900', '⚠ flagged'),
    }

    def item(r: dict, with_date: bool) -> str:
        color, tag = kind_tag.get(r["kind"], ('#555', r["kind"]))
        date_prefix = f'<b>{pretty(r["date"])}</b> · ' if with_date else ''
        return (
            '<li style="margin:5px 0;line-height:1.45;">'
            f'<span style="color:{color};font-weight:600;">{tag}</span> &nbsp;'
            f'{date_prefix}{_esc(r["detail"])}</li>'
        )

    tonight = [r for r in rows if r["date"] == newest_date]
    earlier = [r for r in rows if r["date"] != newest_date]

    parts = [
        '<div style="font:13px -apple-system,Helvetica,Arial,sans-serif;color:#333;'
        'border-top:2px solid #e5e5e5;margin:26px 0 0;padding-top:14px;">',
        '<p style="margin:0 0 6px;font-weight:700;font-size:14px;">'
        '🛠 Data-quality fixes (auto ticker check)</p>',
        '<p style="margin:0 0 10px;color:#666;">The pipeline now verifies each pick\'s '
        'ticker against its company name as it\'s stored. Here\'s what it caught:</p>',
    ]
    if tonight:
        parts.append(f'<p style="margin:10px 0 2px;font-weight:600;">From tonight\'s episode '
                     f'({pretty(newest_date)}):</p><ul style="margin:0 0 6px;padding-left:20px;">')
        parts += [item(r, with_date=False) for r in tonight]
        parts.append('</ul>')
    if earlier:
        parts.append('<p style="margin:10px 0 2px;font-weight:600;">From earlier episodes '
                     '(not previously flagged to you):</p><ul style="margin:0 0 6px;padding-left:20px;">')
        parts += [item(r, with_date=True) for r in earlier]
        parts.append('</ul>')
    parts.append(
        f'<p style="margin:8px 0 0;color:#888;font-size:12px;">Full history: '
        f'<code>notes/ticker-corrections-log.md</code> in the repo · '
        f'held items show as N/A on the <a href="{site}" style="color:#888;">site</a> '
        f'until reviewed.</p></div>')
    return "".join(parts)


def _inject_ticker_reviews(html: str, block: str) -> str:
    """Drop the ticker-reviews footer in before </body> (or append if absent)."""
    if not block:
        return html
    return html.replace("</body>", block + "</body>", 1) if "</body>" in html else html + block


TICKER_CORRECTIONS_LOG = ROOT / "notes" / "ticker-corrections-log.md"


def write_ticker_corrections_log() -> None:
    """Regenerate notes/ticker-corrections-log.md from the ticker_reviews table.

    A maintained, committed record of every correction the ingest guard has made —
    deliberately in the repo so the fixes are visible in history. Generated (rebuilt
    from the DB each run), so it's main-owned like the other notes/ queues.
    """
    rows = get_all_reviews()
    kind_word = {"remapped": "Remapped", "held": "Held (no match)", "trap": "Flagged (wrong company)"}
    lines = [
        "# Ticker corrections log",
        "",
        "GENERATED — rebuilt from the `ticker_reviews` table on every pipeline run. "
        "Do not edit by hand; changes are overwritten. This records ticker↔company "
        "corrections so one company no longer fans out across bogus symbols: the "
        "ingest-time guard (`reconcile_ingest_tickers` in `code/pipeline.py`) going "
        "forward, plus the one-time 2026-10-20 backlog cleanup that prompted it.",
        "",
        "- **Remapped** — the model's symbol wasn't a real ticker; auto-pointed to the real keeper.",
        "- **Held (no match)** — not a real ticker and no confident match found; stored as `????` for review.",
        "- **Flagged (wrong company)** — the symbol is a *different* real company; held as `????` (never auto-remapped, since the company name could be the wrong half).",
        "",
        f"_{len(rows)} correction(s) recorded._",
        "",
        "| Episode | Model said | Company | Action | Result | Reported? |",
        "|---------|-----------|---------|--------|--------|-----------|",
    ]
    for r in rows:
        action = kind_word.get(r["kind"], r["kind"])
        if r["kind"] == "remapped":
            result = f"→ `{r['resolved_ticker']}`"
        elif r["kind"] == "trap":
            result = f"is {r['yahoo_identity']}" if r["yahoo_identity"] else "held `????`"
        else:
            result = "held `????`"
        reported = "yes" if r["emailed_at"] else "pending"
        company = (r["company"] or "").replace("|", "\\|")
        lines.append(f"| {r['date']} | `{r['model_ticker']}` | {company} | {action} | {result} | {reported} |")
    lines.append("")
    TICKER_CORRECTIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
    TICKER_CORRECTIONS_LOG.write_text("\n".join(lines))


# ── Quarterly earnings updates (holdings) ────────────────────────────────────────
#
# Goal: lead the nightly email with a short "Quarterly Earnings" section summarizing
# any of USER_HOLDINGS that reported since the last email — three bullets each, drawn
# from the company's own earnings press release (SEC 8-K/6-K exhibit), summarized by
# the same claude-code backend the pipeline uses for episodes (no API credits).
#
# Flow (all state in the earnings_reports table, see db.py):
#   detect_new_earnings()  — Yahoo earnings calendar flags holdings that reported in
#                            the last EARNINGS_LOOKBACK_DAYS; a new one is recorded
#                            'pending'. Idempotent per (ticker, report_date).
#   run_earnings_updates() — for each pending report (under the attempt cap), fetch the
#                            press release and summarize it. Success → 'ready'; failure
#                            bumps attempts and retries on later NIGHTS. After
#                            EARNINGS_MAX_ATTEMPTS separate nights it's marked 'failed'
#                            and dropped (the "try three times, then give up" rule).
#   _render_earnings_html()— the ready, not-yet-emailed rows become the top section;
#                            marked emailed after the newest email sends (reported once).
#
# Everything here is wrapped by the caller in try/except — a flaky Yahoo/SEC call or a
# summary miss must never block the episode email.

EARNINGS_LOOKBACK_DAYS = 14          # how far back detection looks for a fresh report
EARNINGS_MAX_ATTEMPTS = 3            # separate nights to try before giving up
EARNINGS_MAX_PER_NIGHT = 10          # cap summaries per run so a cluster can't stall it
EARNINGS_UPCOMING_DAYS = 7           # "reporting in the week ahead" lookahead window
UPCOMING_CACHE = DATA_DIR / "upcoming_earnings.json"   # refreshed each detect pass (gitignored)
_SEC_UA = {"User-Agent": "mad-money-pipeline (joelfsilverman@gmail.com)"}
_sec_cik_cache: dict | None = None


def _company_name(ticker: str) -> str:
    """Best-effort display name for a holding, from the DB stocks table; ticker if unknown."""
    try:
        from db import get_connection
        conn = get_connection()
        row = conn.execute("SELECT company FROM stocks WHERE ticker = ?", (ticker,)).fetchone()
        conn.close()
        if row and row["company"]:
            return row["company"]
    except Exception:
        pass
    return ticker


def _sec_cik_map() -> dict:
    """ticker → 10-digit zero-padded CIK, from SEC's master list (fetched once/run)."""
    global _sec_cik_cache
    if _sec_cik_cache is None:
        data = requests.get("https://www.sec.gov/files/company_tickers.json",
                            headers=_SEC_UA, timeout=15).json()
        _sec_cik_cache = {row["ticker"].upper(): str(row["cik_str"]).zfill(10)
                          for row in data.values()}
    return _sec_cik_cache


def _strip_html(h: str) -> str:
    """Crude HTML → plain text: drop script/style, tags, collapse whitespace."""
    import html as _htmlmod
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    h = _htmlmod.unescape(h)
    return re.sub(r"\s+", " ", h).strip()


def _pick_release_exhibit(items: list, primary: str) -> str | None:
    """Choose the earnings press-release document from an 8-K/6-K filing's file list.

    Exhibit names are wildly inconsistent across filers (`ex991_…`, `q326exhibit991.htm`,
    `exhibit99-…`, or a plain `pressreleaseq32026.htm`), so score each .htm candidate on
    the EX-99.1 markers AND on press/earnings wording, preferring 99.1 over the 99.2
    supplemental financials. Returns None when nothing scores positive.
    """
    scored = []
    for n in items:
        ln = n.lower()
        if not ln.endswith((".htm", ".html")) or n == primary:
            continue
        score = 0
        if re.search(r"ex\.?-?99", ln) or "exhibit99" in ln:
            score += 3
        if re.search(r"99[\-_.]?1(?!\d)", ln):
            score += 4
        if re.search(r"99[\-_.]?2", ln):
            score -= 3
        for kw in ("press", "release", "earning", "result", "financ"):
            if kw in ln:
                score += 2
        if "supplement" in ln:
            score -= 4
        if score > 0:
            scored.append((score, n))
    scored.sort(reverse=True)
    return scored[0][1] if scored else None


def fetch_earnings_release(ticker: str, report_date: str) -> tuple[str | None, str | None]:
    """Return (plain_text, source_url) of the earnings press release for a holding's
    report, or (None, None) if it can't be located.

    Source is the company's own filing via SEC EDGAR — an 8-K (domestic) or 6-K
    (foreign issuers, e.g. SKHY) filed within 2 days of report_date. We pull the
    press-release exhibit, falling back to the filing's primary document if that's the
    substantive one. Primary source, so it sidesteps the news aggregators that kept
    mixing up fiscal quarters.
    """
    cik = _sec_cik_map().get(ticker.upper())
    if not cik:
        return None, None
    sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json",
                       headers=_SEC_UA, timeout=15).json()
    rec = sub["filings"]["recent"]
    target = datetime.fromisoformat(report_date).date()
    for form, fdate, acc, doc in zip(rec["form"], rec["filingDate"],
                                     rec["accessionNumber"], rec["primaryDocument"]):
        if form not in ("8-K", "6-K"):
            continue
        if abs((datetime.fromisoformat(fdate).date() - target).days) > 2:
            continue
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}"
        try:
            items = [it["name"] for it in
                     requests.get(f"{base}/index.json", headers=_SEC_UA, timeout=15)
                     .json()["directory"]["item"]]
        except Exception:
            continue
        name = _pick_release_exhibit(items, doc)
        if not name:
            # No obvious exhibit — use the primary doc only if it's substantive text.
            name = doc
        text = _strip_html(requests.get(f"{base}/{name}", headers=_SEC_UA, timeout=20).text)
        if len(text) >= 1200:            # a real release, not a one-line cover page
            return text, f"{base}/{name}"
    return None, None


def _analyst_snapshot(ticker: str, report_date: str,
                      surprise_pct: float | None = None) -> dict:
    """Best-effort Yahoo snapshot of how the Street sees the stock, for the LLM to
    characterize and for the email's factual stat line. Every field is optional — any
    lookup that fails is simply omitted. Keys: eps_surprise_pct, rec_mean, rec_key,
    n_analysts, target_mean/low/high, price, upside_pct, reaction_pct.
    """
    import yfinance as yf
    snap: dict = {}
    if surprise_pct is not None:
        snap["eps_surprise_pct"] = round(float(surprise_pct), 1)
    try:
        tk = yf.Ticker(ticker)
    except Exception:
        return snap
    try:
        info = tk.info or {}
        for src, dst in [("recommendationMean", "rec_mean"),
                         ("recommendationKey", "rec_key"),
                         ("numberOfAnalystOpinions", "n_analysts"),
                         ("targetMeanPrice", "target_mean"),
                         ("targetLowPrice", "target_low"),
                         ("targetHighPrice", "target_high"),
                         ("currentPrice", "price")]:
            v = info.get(src)
            if v not in (None, ""):
                snap[dst] = v
        if snap.get("target_mean") and snap.get("price"):
            snap["upside_pct"] = round((snap["target_mean"] / snap["price"] - 1) * 100, 1)
    except Exception:
        pass
    # Analyst-rating breakdown by bucket (current "0m" period): how many analysts
    # sit at strong buy / buy / hold / sell / strong sell. Powers the colored
    # count chip in the email. Best-effort — omitted if the lookup fails.
    try:
        rec = tk.recommendations
        if rec is not None and len(rec):
            row = rec.iloc[0]  # "0m" = current month
            counts = {k: int(row[k]) for k in
                      ("strongBuy", "buy", "hold", "sell", "strongSell")
                      if k in row and row[k] == row[k]}  # k==k drops NaN
            if sum(counts.values()) > 0:
                snap["rec_counts"] = counts
    except Exception:
        pass
    # Post-earnings reaction: last close before the report → first close after it.
    try:
        import datetime as _dt
        rd = _dt.date.fromisoformat(report_date)
        hist = tk.history(start=(rd - _dt.timedelta(days=7)).isoformat(),
                          end=(rd + _dt.timedelta(days=7)).isoformat())
        closes = [(i.date(), float(c)) for i, c in hist["Close"].items()]
        pre = [c for d, c in closes if d < rd]
        post = [c for d, c in closes if d > rd]
        if pre and post and pre[-1]:
            snap["reaction_pct"] = round((post[0] / pre[-1] - 1) * 100, 1)
    except Exception:
        pass
    return snap


def _analyst_snapshot_text(snap: dict) -> str:
    """Render the snapshot as a compact line for the summarizer prompt."""
    if not snap:
        return "(no analyst data available)"
    bits = []
    if "eps_surprise_pct" in snap:
        bits.append(f"EPS surprise vs consensus {snap['eps_surprise_pct']:+}%")
    if "rec_key" in snap or "rec_mean" in snap:
        bits.append(f"Street consensus {snap.get('rec_key','?')} "
                    f"(mean {snap.get('rec_mean','?')} on 1=StrongBuy..5=Sell, "
                    f"{snap.get('n_analysts','?')} analysts)")
    if "upside_pct" in snap:
        bits.append(f"mean price target {snap.get('target_mean')} "
                    f"({snap['upside_pct']:+}% vs ${snap.get('price')})")
    if "reaction_pct" in snap:
        bits.append(f"stock moved {snap['reaction_pct']:+}% the session after the report")
    return "; ".join(bits)


_EARNINGS_SYS_PROMPT = (
    "You summarize one company's quarterly earnings press release for a personal "
    "investing digest. Output STRICT JSON only, no markdown fences, exactly these keys:\n"
    '{"company": "Legal Name", "fiscal_period": "Q# YYYY", '
    '"results_vs_prior": "above|in_line|below", '
    '"guidance_direction": "raising|maintaining|lowering|none", '
    '"analyst_view": "one sentence", "bullets": ["...", "...", "..."]}\n'
    "`company` is the issuer's name as the release gives it. `fiscal_period` is the "
    "quarter the release is for (e.g. 'Q3 2026'); use the company's fiscal label if it "
    "differs from the calendar quarter.\n"
    "`results_vs_prior`: judge THIS quarter's headline results against the prior-year "
    "period from the release — 'above' if revenue and EPS both grew meaningfully, "
    "'below' if they fell, 'in_line' if roughly flat or mixed.\n"
    "`guidance_direction`: did the company RAISE, maintain, or lower its forward "
    "(next-quarter or full-year) outlook versus its prior guidance? 'none' if the "
    "release gives no comparable forward guidance.\n"
    "`analyst_view`: ONE sentence characterizing how the Street/market is receiving the "
    "quarter and guidance, grounded ONLY in the analyst snapshot provided below (EPS "
    "surprise, consensus rating, price-target upside, and the post-report stock move) — "
    "e.g. note a beat met by a sell-off, or an in-line quarter the Street still rates a "
    "buy. Do not invent ratings, targets, or quotes beyond that snapshot; if the "
    "snapshot is empty, say analyst data was unavailable.\n"
    "Exactly three bullets, each a single sentence grounded in concrete figures from "
    "the release. Bullet 1: revenue (with YoY %) and EPS (GAAP and adjusted if both "
    "given). Bullet 2: a key operational, segment, or margin detail. Bullet 3: forward "
    "guidance (raised/lowered, with the new range) or the single most notable event. "
    "Use only figures present in the text; never invent numbers."
)


def summarize_earnings_release(ticker: str, company: str, report_date: str,
                               text: str, snapshot: dict) -> dict:
    """Summarize a press release into {company, fiscal_period, results_vs_prior,
    guidance_direction, analyst_view, bullets:[3]} via the claude CLI (Claude Code
    subscription — no API credits). `snapshot` is the Yahoo analyst snapshot the
    analyst_view must be grounded in. Raises RuntimeError on failure so the caller can
    count the attempt and retry on a later night."""
    msg = (f"Ticker: {ticker}\nCompany: {company}\nReported: {report_date}\n\n"
           f"Analyst snapshot (Yahoo): {_analyst_snapshot_text(snapshot)}\n\n"
           f"Press release text:\n{text[:12000]}")
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    argv = [
        _claude_bin(), "-p", msg,
        "--system-prompt", _EARNINGS_SYS_PROMPT,
        "--model", ANALYSIS_MODEL,
        "--tools", "", "--setting-sources", "", "--strict-mcp-config",
        "--disable-slash-commands", "--no-session-persistence",
    ]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=300)
    except subprocess.TimeoutExpired:
        raise RuntimeError("summary timed out after 300s")
    if result.returncode != 0:
        detail = (result.stdout or result.stderr or "").strip()[:300]
        if _is_auth_error(detail):
            raise RuntimeError(f"claude CLI not authenticated — {detail}")
        raise RuntimeError(f"claude CLI rc={result.returncode}: {detail}")
    raw = result.stdout.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"invalid JSON from summary ({e}); head: {raw[:160]}")
    bullets = [str(b).strip() for b in data.get("bullets", []) if str(b).strip()]
    if len(bullets) < 2:
        raise RuntimeError(f"summary returned {len(bullets)} bullet(s), need ≥2")
    res = (data.get("results_vs_prior") or "").strip().lower()
    guid = (data.get("guidance_direction") or "").strip().lower()
    return {"company": (data.get("company") or "").strip(),
            "fiscal_period": data.get("fiscal_period") or "",
            "results_vs_prior": res if res in ("above", "in_line", "below") else "",
            "guidance_direction": guid if guid in ("raising", "maintaining", "lowering", "none") else "",
            "analyst_view": (data.get("analyst_view") or "").strip(),
            "bullets": bullets[:3]}


def detect_new_earnings(holdings: set | None = None,
                        lookback_days: int = EARNINGS_LOOKBACK_DAYS) -> int:
    """Flag any holding that reported earnings within the last `lookback_days`, recording
    a pending earnings_reports row for each newly-seen (ticker, date). Returns the count
    of newly-detected reports. Uses Yahoo's earnings calendar via yfinance; a holding
    with no calendar data is simply skipped."""
    import yfinance as yf
    holdings = holdings or USER_HOLDINGS
    today = datetime.now().date()
    cutoff = today - timedelta(days=lookback_days)
    ahead = today + timedelta(days=EARNINGS_UPCOMING_DAYS)
    found = 0
    upcoming: list[dict] = []
    for ticker in sorted(holdings):
        try:
            ed = yf.Ticker(ticker).get_earnings_dates(limit=8)
        except Exception as e:
            print(f"    earnings calendar lookup failed for {ticker}: {e}")
            continue
        if ed is None or ed.empty:
            continue
        now_ts = datetime.now(ed.index.tz) if ed.index.tz else datetime.now()
        reported = [(ix, r.get("Reported EPS"), r.get("EPS Estimate"), r.get("Surprise(%)"))
                    for ix, r in ed.iterrows()
                    if ix <= now_ts and r.get("Reported EPS") == r.get("Reported EPS")]
        # Upcoming: the nearest FUTURE scheduled date (no reported EPS yet). The same
        # calendar DataFrame already holds it, so this costs no extra Yahoo call.
        future = sorted(ix.date() for ix, r in ed.iterrows()
                        if ix > now_ts and r.get("Reported EPS") != r.get("Reported EPS"))
        if future and today <= future[0] <= ahead:
            upcoming.append({"ticker": ticker, "company": _company_name(ticker),
                             "date": future[0].isoformat()})
        if not reported:
            continue
        ix, rep, est, sur = max(reported, key=lambda x: x[0])
        rdate = ix.date()
        if rdate < cutoff:
            continue
        def _f(v):
            try:
                return float(v) if v == v else None   # NaN → None
            except (TypeError, ValueError):
                return None
        if record_earnings_detection(ticker, _company_name(ticker), rdate.isoformat(),
                                     _f(rep), _f(est), _f(sur)):
            found += 1
            print(f"    earnings detected: {ticker} reported {rdate}")
    # Refresh the "week ahead" cache (dates are Yahoo estimates and can shift).
    upcoming.sort(key=lambda u: (u["date"], u["ticker"]))
    try:
        UPCOMING_CACHE.write_text(json.dumps(
            {"generated": today.isoformat(), "window_days": EARNINGS_UPCOMING_DAYS,
             "reporters": upcoming}, indent=2))
    except Exception as e:
        print(f"    could not write upcoming-earnings cache: {e}")
    return found


def run_earnings_updates(holdings: set | None = None,
                         detect: bool = True,
                         max_summaries: int = EARNINGS_MAX_PER_NIGHT) -> None:
    """One nightly pass: detect freshly-reported holdings, then try to summarize each
    pending report (under the per-night cap). Each failed fetch/summary counts as one
    of EARNINGS_MAX_ATTEMPTS nightly attempts before the report is abandoned."""
    if detect:
        n = detect_new_earnings(holdings)
        if n:
            print(f"  Detected {n} new earnings report(s) among holdings.")
    pend = pending_earnings(EARNINGS_MAX_ATTEMPTS)[:max_summaries]
    if not pend:
        return
    print(f"  Summarizing {len(pend)} pending earnings report(s)…")
    for r in pend:
        tkr, rdate = r["ticker"], r["report_date"]
        try:
            text, url = fetch_earnings_release(tkr, rdate)
            if not text:
                raise RuntimeError("no press release found via SEC EDGAR")
            snapshot = _analyst_snapshot(tkr, rdate, r.get("surprise_pct"))
            summary = summarize_earnings_release(tkr, r.get("company") or tkr, rdate,
                                                 text, snapshot)
            # Prefer the filing's company name when detection had none (or only the
            # ticker as a placeholder — e.g. a holding Cramer never picked, so no DB row).
            cur = (r.get("company") or "").strip()
            if cur and cur != tkr:
                summary["company"] = ""   # keep the established name
            save_earnings_summary(r["id"], url, summary, analyst=snapshot)
            print(f"    ✓ {tkr} {rdate} → {summary['fiscal_period']} "
                  f"[{summary.get('results_vs_prior') or '?'}/{summary.get('guidance_direction') or '?'}] "
                  f"({len(summary['bullets'])} bullets)")
        except Exception as e:
            record_earnings_failure(r["id"], str(e), EARNINGS_MAX_ATTEMPTS)
            attempt = (r["attempts"] or 0) + 1
            gave_up = " — giving up" if attempt >= EARNINGS_MAX_ATTEMPTS else ""
            print(f"    ✗ {tkr} {rdate} attempt {attempt}/{EARNINGS_MAX_ATTEMPTS}: "
                  f"{str(e).splitlines()[0][:90]}{gave_up}")


def _read_upcoming_cache() -> list[dict]:
    """The 'reporting in the week ahead' reporters written by the last detect pass.
    Returns [] if the cache is missing/unreadable."""
    try:
        data = json.loads(UPCOMING_CACHE.read_text())
        return data.get("reporters", []) or []
    except Exception:
        return []


def _render_earnings_html(rows: list) -> str:
    """The top-of-email 'Quarterly Earnings' section: one card per holding that reported,
    newest first, three bullets each, then a short 'week ahead' list of holdings slated to
    report. Empty string when there's neither. Fed by db.get_unemailed_earnings() plus the
    upcoming-earnings cache."""
    rows = rows or []

    def pretty(d: str) -> str:
        try:
            return datetime.fromisoformat(d).strftime("%a %b %-d")
        except Exception:
            return d

    site = "https://jf-silverman.github.io/analyzing-stock-calls/stocks.html"
    GREEN, GRAY, RED, AMBER = "#1a7f37", "#57606a", "#b02a2a", "#9a6700"
    results_tag = {
        "above":   (GREEN, "▲ Above prior-year results"),
        "in_line": (GRAY,  "▬ In line with prior results"),
        "below":   (RED,   "▼ Below prior results"),
    }
    guidance_tag = {
        "raising":     (GREEN, "Guidance raised"),
        "maintaining": (GRAY,  "Guidance maintained"),
        "lowering":    (RED,   "Guidance lowered"),
    }

    GREEN_DARK, GREEN_LT = "#0a6b2e", "#2da44e"  # strong buy (dark) vs buy

    def chip(text: str, color: str) -> str:
        return (f'<span style="display:inline-block;margin:0 6px 4px 0;padding:2px 8px;'
                f'border:1px solid {color}44;border-radius:12px;background:{color}0d;'
                f'color:{color};font-size:11px;font-weight:600;white-space:nowrap;">{text}</span>')

    def rec_chip(counts: dict) -> str:
        # One pill, "Street N/N/N/N", each count colored by bucket (strong buy
        # dark green, buy green, hold grey, sell red). Sell folds in strong sell.
        # Zero buckets are dropped so the pill stays short; color + left-to-right
        # order (SB→B→H→S) carry which is which.
        order = [("strongBuy", GREEN_DARK, "Strong Buy"), ("buy", GREEN_LT, "Buy"),
                 ("hold", GRAY, "Hold"), ("sell", RED, "Sell")]
        vals = dict(counts)
        vals["sell"] = int(counts.get("sell", 0)) + int(counts.get("strongSell", 0))
        nums = []
        for key, color, lbl in order:
            v = int(vals.get(key, 0))
            if v:
                nums.append(f'<span style="color:{color};font-weight:700;" '
                            f'title="{lbl}">{v}</span>')
        if not nums:
            return ""
        inner = ' <span style="color:#c0c0c0;">/</span> '.join(nums)
        return (f'<span style="display:inline-block;margin:0 6px 4px 0;padding:2px 8px;'
                f'border:1px solid #d0d7de;border-radius:12px;background:#f6f8fa;'
                f'font-size:11px;font-weight:600;white-space:nowrap;color:#57606a;">'
                f'Street {inner}</span>')

    def stat_chips(r) -> str:
        try:
            a = json.loads(r["analyst_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            a = {}
        out = []
        sur = a.get("eps_surprise_pct")
        if sur is not None:
            out.append(chip(f"EPS {sur:+}% vs est", GREEN if sur >= 0 else RED))
        counts = a.get("rec_counts")
        if counts and sum(int(v or 0) for v in counts.values()) > 0:
            out.append(rec_chip(counts))
        elif a.get("rec_key"):
            n = a.get("n_analysts")
            label = str(a["rec_key"]).replace("_", " ").title()
            out.append(chip(f"Street: {label}" + (f" ({n})" if n else ""),
                            GREEN if str(a["rec_key"]).endswith("buy") else
                            (RED if "sell" in str(a["rec_key"]) else GRAY)))
        up = a.get("upside_pct")
        if up is not None:
            out.append(chip(f"{up:+}% to mean target", GREEN if up >= 0 else AMBER))
        rx = a.get("reaction_pct")
        if rx is not None:
            out.append(chip(f"{rx:+}% after report", GREEN if rx >= 0 else RED))
        return "".join(out)

    cards = []
    for r in rows:
        try:
            bullets = json.loads(r["bullets"] or "[]")
        except (json.JSONDecodeError, TypeError):
            bullets = []
        if not bullets:
            continue
        star = " ★" if r["ticker"] in USER_HOLDINGS else ""
        period = _esc(r["fiscal_period"]) if r.get("fiscal_period") else "latest quarter"

        # Verdict line: results-vs-prior and guidance direction, color-coded.
        verdict_parts = []
        rc, rt = results_tag.get((r["results_vs_prior"] or "").lower(), (None, None))
        if rt:
            verdict_parts.append(f'<span style="color:{rc};font-weight:700;">{rt}</span>')
        gc, gt = guidance_tag.get((r["guidance_direction"] or "").lower(), (None, None))
        if gt:
            verdict_parts.append(f'<span style="color:{gc};font-weight:700;">{gt}</span>')
        verdict = ('<p style="margin:0 0 6px;font-size:13px;">'
                   + ' <span style="color:#ccc;">·</span> '.join(verdict_parts)
                   + '</p>') if verdict_parts else ''

        view = (f'<p style="margin:0 0 7px;font-size:12.5px;color:#444;font-style:italic;'
                f'line-height:1.45;">Street view: {_esc(r["analyst_view"])}</p>'
                if r.get("analyst_view") else '')
        chips = stat_chips(r)
        chips_html = f'<p style="margin:0 0 8px;">{chips}</p>' if chips else ''
        lis = "".join(f'<li style="margin:4px 0;line-height:1.5;">{_esc(b)}</li>'
                      for b in bullets)
        cards.append(
            '<div style="margin:0 0 14px;padding:12px 14px;background:#f6f8fa;'
            'border:1px solid #e5e5e5;border-radius:8px;">'
            f'<p style="margin:0 0 6px;font-weight:700;font-size:14px;color:#1a1a1a;">'
            f'{_esc(r["ticker"])}{star} · {_esc(r.get("company") or "")} '
            f'<span style="color:#666;font-weight:500;">— {period}, reported {pretty(r["report_date"])}</span></p>'
            f'{verdict}{view}{chips_html}'
            f'<ul style="margin:0;padding-left:20px;font:13px -apple-system,Helvetica,Arial,sans-serif;color:#333;">{lis}</ul>'
            '</div>'
        )
    # "Reporting in the week ahead" — holdings slated to report in the next few days.
    upcoming = _read_upcoming_cache()
    upcoming_html = ""
    if upcoming:
        def pretty_u(d: str) -> str:
            try:
                return datetime.fromisoformat(d).strftime("%a %b %-d")
            except Exception:
                return d
        items = "".join(
            f'<li style="margin:3px 0;line-height:1.5;">'
            f'<span style="font-weight:700;color:#1a1a1a;">{_esc(u["ticker"])}'
            f'{" ★" if u["ticker"] in USER_HOLDINGS else ""}</span> '
            f'<span style="color:#444;">{_esc(u.get("company") or "")}</span> '
            f'<span style="color:#666;">— {pretty_u(u["date"])}</span></li>'
            for u in upcoming)
        upcoming_html = (
            '<div style="margin:16px 0 4px;padding-top:12px;border-top:1px solid #e5e5e5;">'
            '<p style="margin:0 0 6px;font-weight:700;font-size:13px;color:#0b3d91;">'
            '🗓 Reporting in the week ahead</p>'
            '<ul style="margin:0 0 6px;padding-left:20px;'
            'font:13px -apple-system,Helvetica,Arial,sans-serif;color:#333;">'
            f'{items}</ul>'
            '<p style="margin:0;color:#999;font-size:11px;">Expected dates from Yahoo — '
            'unconfirmed quarters can still shift.</p></div>')

    if not cards and not upcoming_html:
        return ""
    subtitle = ('Your holdings that reported since the last email — three takeaways from '
                "each company's earnings release.") if cards else \
               ('No holdings reported since the last email — here is what is coming up.')
    header = (
        '<div style="font:13px -apple-system,Helvetica,Arial,sans-serif;'
        'margin:0 0 22px;padding:16px 16px 4px;border:2px solid #1f6feb33;'
        'border-radius:10px;background:#fbfdff;">'
        '<p style="margin:0 0 4px;font-weight:800;font-size:16px;color:#0b3d91;">'
        '📊 Quarterly Earnings</p>'
        f'<p style="margin:0 0 12px;color:#666;">{subtitle}</p>'
    )
    footer = (
        f'<p style="margin:2px 0 4px;color:#888;font-size:12px;">Bullets summarized from '
        f'each company\'s SEC filing; verdict and Street view from the filing and Yahoo '
        f'analyst data · see all your picks on the '
        f'<a href="{site}" style="color:#888;">site</a>.</p></div>'
    )
    return header + "".join(cards) + upcoming_html + footer


def _inject_earnings(html: str, block: str) -> str:
    """Drop the earnings section in right after <body> so it leads the email."""
    if not block:
        return html
    return html.replace("<body>", "<body>" + block, 1) if "<body>" in html else block + html


def send_email(html: str, subject: str, mode: str = "smtp",
               recipient: str | None = None,
               chart_attachments: list[tuple[str, bytes]] | None = None) -> None:
    if mode == "smtp":
        send_email_smtp(html, subject, recipient=recipient, chart_attachments=chart_attachments)
    elif mode == "mcp":
        send_email_mcp(html, subject)
    else:
        raise ValueError(f"Unknown email mode: {mode!r}")


def send_failure_notice(failures: list[dict], mode: str = "smtp") -> None:
    """Email a short notice when a run found episodes but processed none of them.

    A run that discovers nothing (weekend, holiday, no upload yet) is normal and
    silent. A run that discovers episodes and then fails on every one of them is
    NOT normal, and used to be indistinguishable from a quiet night: the log said
    "nothing to email" and no email arrived, which looks exactly like "Cramer was
    off tonight". Two consecutive nights (2026-07-21, 07-22) were lost that way,
    when the claude CLI could not read its credentials under cron.

    Deliberately plain: no charts, no DB queries, no analysis. Whatever broke the
    run may well break those too, and a notice that fails to send is no notice.
    """
    rows = "".join(
        f"<tr>"
        f"<td style='padding:6px 12px 6px 0;white-space:nowrap;'><code>{html_lib.escape(f['video_id'])}</code></td>"
        f"<td style='padding:6px 12px 6px 0;'>{html_lib.escape(f['title'])}</td>"
        f"<td style='padding:6px 0;color:#b3261e;'>{html_lib.escape(f['error'])}</td>"
        f"</tr>"
        for f in failures
    )
    # An auth failure won't self-heal on the next run (the OAuth token only
    # refreshes via an interactive `claude` login), so when that's the cause,
    # replace the "next run will retry" reassurance with an action banner.
    auth_failed = any(_is_auth_error(f.get("error", "")) for f in failures)
    if auth_failed:
        banner = (
            '<p style="margin:0 0 16px;padding:12px 14px;background:#fff4f4;'
            'border:1px solid #f3c2c2;border-radius:6px;color:#b3261e;">'
            '<strong>Action needed:</strong> the Claude Code CLI is signed out '
            '(OAuth session expired). It will <em>not</em> recover on its own — '
            'run <code>claude</code> in a terminal and sign in, then re-run tonight '
            'with <code>python3 code/pipeline.py --email-mode smtp</code>.</p>'
        )
    else:
        banner = (
            '<p style="margin:0 0 16px;color:#555;">'
            f'{len(failures)} episode(s) were discovered but every one failed. Nothing '
            'was written to the database and nothing was published; they stay '
            'unprocessed and the next run will retry them.</p>'
        )
    body = f"""\
<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:14px;color:#1a1a1a;">
  <h2 style="margin:0 0 4px;font-size:17px;">Mad Money pipeline — no episodes processed</h2>
  {banner}
  <table style="border-collapse:collapse;font-size:13px;">{rows}</table>
  <p style="margin:20px 0 0;color:#555;font-size:13px;">
    Log: <code>/tmp/mad_money_cron.log</code>
  </p>
</body></html>"""
    send_email(body, f"⚠️ Mad Money pipeline failed — {len(failures)} episode(s)", mode=mode)


def send_rerun_notice(reruns: list[dict], mode: str = "smtp") -> None:
    """Email a short note when discovered episode(s) were re-runs of prior ones.

    CNBC re-airs older (often fundamentals/teaching) episodes under a fresh
    video_id. The transcript is identical to one already analyzed, so the pipeline
    skips re-analysis — but staying silent would look like a missed night. This
    points back to the date each re-run first aired: its original email and the
    site's Episodes tab already hold the analysis, so there's nothing to redo.
    """
    episodes_tab = f"{GITHUB_PAGES_BASE}/stocks.html"
    rows = "".join(
        f"<tr>"
        f"<td style='padding:6px 12px 6px 0;'>{html_lib.escape(r['title'] or r['video_id'])}</td>"
        f"<td style='padding:6px 0;white-space:nowrap;'>first ran "
        f"<strong>{html_lib.escape(r['prior_date'])}</strong></td>"
        f"</tr>"
        for r in reruns
    )
    n = len(reruns)
    lead = ("A re-aired episode was found" if n == 1
            else f"{n} re-aired episodes were found")
    body = f"""\
<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:14px;color:#1a1a1a;">
  <h2 style="margin:0 0 4px;font-size:17px;">Mad Money — re-run detected</h2>
  <p style="margin:0 0 16px;color:#555;">
    {lead}. The transcript matches an episode already analyzed, so nothing was
    re-processed. The original analysis is in that date's email and on the
    <a href="{episodes_tab}">Episodes tab</a> — pick the date below.
  </p>
  <table style="border-collapse:collapse;font-size:13px;">{rows}</table>
</body></html>"""
    subject = (f"↩️ Mad Money re-run — see {reruns[0]['prior_date']}" if n == 1
               else f"↩️ Mad Money — {n} re-runs")
    send_email(body, subject, mode=mode)


# ── 9. Git commit + push ──────────────────────────────────────────────────────

PAGES_BRANCH = "main"   # GitHub Pages publishes from main


def commit_and_push(dates: list[str], msg: str | None = None) -> None:
    """Commit generated docs/ + data/ and push them to origin/main.

    GitHub Pages serves from main, so nightly artifacts must be committed *while checked out
    on main*. The pipeline is the source of truth for these files; this function does not
    reconcile them with anything — it stages what's dirty under docs/ + data/ and pushes.

    That "stage everything dirty" behavior is why the cron must run on a clean main and never
    on a feature branch: it would sweep any in-progress edits (e.g. an unsaved stocks.html)
    straight to the live site. Isolation is enforced structurally by running the cron from a
    dedicated main-pinned git worktree (~/Documents/DS/yt-words-cron), so this function can
    stay a plain add/commit/push and simply *refuse* to run anywhere but main.

    Earlier versions tried to publish from a feature branch by switching branches at runtime
    (first via `git stash pop`, then a filesystem snapshot). Both were fragile — the stash
    pop is a 3-way merge that conflicted on every run and stranded the repo (this broke the
    2026-07-14 run). The worktree removes the need for any of that: if we're not on main,
    that's an operator mistake, so we bail loudly and leave the files on disk rather than
    trying to move them.
    """
    label = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"
    commit_msg = msg or f"Mad Money {label}: redirect pages + sentiment update"
    # notes/ticker-corrections-log.md is a generated, main-owned file (see the pre-commit
    # guard list); it rides out on the same push as the artifacts it describes. Staged
    # only when present so a run before the first correction can't trip `git add`.
    paths = ["docs/", "data/"]
    if TICKER_CORRECTIONS_LOG.exists():
        paths.append("notes/ticker-corrections-log.md")

    def git(*args, check=True):
        return subprocess.run(["git", *args], cwd=ROOT, check=check,
                              capture_output=True, text=True)

    def has_staged() -> bool:
        return git("diff", "--cached", "--quiet", check=False).returncode != 0

    try:
        branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

        if branch != PAGES_BRANCH:
            print(f"  Refusing to publish: on '{branch}', not '{PAGES_BRANCH}'.")
            print(f"  GitHub Pages serves from '{PAGES_BRANCH}' — run the pipeline from the")
            print(f"  main-pinned worktree (~/Documents/DS/yt-words-cron), not a feature branch.")
            print("  Generated files are still on disk — links will use YouTube fallback until next push.")
            return

        git("add", *paths)
        if not has_staged():
            print("  No docs/ or data/ changes to commit.")
            return
        git("commit", "-m", commit_msg)
        git("push", "origin", PAGES_BRANCH)
        print(f"  Pushed to origin/{PAGES_BRANCH} — redirect pages are live")
    except subprocess.CalledProcessError as e:
        err = (e.stderr or "").strip().splitlines()[-1:] or [str(e)]
        # Loud on purpose: this failed silently for days (BUG-007) while the nightly email
        # kept arriving, so nothing signalled that the live site had stopped updating.
        print("\n" + "!" * 72)
        print(f"!! GIT PUSH FAILED: {err[0]}")
        print("!! The live site is NOT updating. Commits are stacking up locally.")
        try:
            behind = git("log", f"origin/{PAGES_BRANCH}..{PAGES_BRANCH}", "--oneline",
                         check=False).stdout.strip().splitlines()
            if behind:
                print(f"!! {len(behind)} unpushed commit(s); oldest: {behind[-1]}")
        except Exception:
            pass
        print(f"!! Recover with:  git -C {ROOT} push origin {PAGES_BRANCH}")
        print("!" * 72 + "\n")
        print("  Generated files are still on disk — links will use YouTube fallback until next push")


# ── Ticker/company validation ─────────────────────────────────────────────────
#
# Haiku picks the ticker from what it hears, and the auto-captions mangle names:
# "Newor" -> NWR instead of NUE, "Sanders" -> SNPS instead of SNDK, "Wirehouser"
# -> WHW instead of WY. A wrong ticker is worse than a missing one, because the
# call silently inherits a real, unrelated company's price history.
#
# Yahoo is the arbiter: it knows what a symbol actually is. We only *flag* —
# never auto-correct — because the model's company name can itself be the wrong
# half of the pair, and because Yahoo has no entry for private companies or for
# the placeholder tickers.

TICKER_NAME_CACHE = ROOT / "data" / "ticker_names.json"
NAME_MISMATCH_DOC = ROOT / "notes" / "ticker-name-mismatches.md"

_NAME_NOISE = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|companies|ltd|limited|llc|lp|plc|"
    r"holdings?|group|the|sa|nv|ag|se|ab|as|oyj|technologies|technology|international|"
    r"and|class|common|stock|shares|depositary|receipts?)\b"
)


def _name_token_list(s: str | None) -> list[str]:
    """Significant words of a company name, in the order they appear."""
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())
    return [t for t in _NAME_NOISE.sub(" ", s).split() if len(t) > 1]


def _name_tokens(s: str | None) -> set[str]:
    return set(_name_token_list(s))


def company_in_transcript(company: str | None, transcript: str | None) -> bool | None:
    """Does the stored company name have any footing in what was actually said?

    Returns:
      True  — at least one distinctive word of the company name (or of an alias in
              a "(formerly X)" clause) appears in the transcript, so the name is at
              least derivable from the audio.
      False — none of them appear. This is the highest-value hallucination signal
              we have: the model named a company nobody on the show did. `AVX`
              stored as "Aeva Technologies", `BDN` as "Blue" — the name is invented.
      None  — can't say. No transcript on hand, or the name reduces to no
              significant words (a bare ticker, or only legal-suffix noise). Never
              flagged, so the check can't cry wolf on missing data.

    Deliberately lenient toward True: auto-captions garble spelling, so one matching
    distinctive word is enough to clear a name. A wrong True (hiding a hallucinated
    name) is the costly direction and stays rare; a wrong False only adds one row to
    eyeball, matching the queue's standing "a false positive costs one glance" bias.
    Advisory only — like the rest of validate_analysis_tickers, it never edits.
    """
    if not transcript:
        return None
    tokens = set()
    for name in (_name_aliases(company) or [company]):
        tokens |= _name_tokens(name)
    if not tokens:
        return None
    words = set(re.sub(r"[^a-z0-9]+", " ", transcript.lower()).split())
    return any(t in words for t in tokens)


def ticker_in_transcript(ticker: str | None, transcript: str | None) -> bool | None:
    """Companion to company_in_transcript: was the *symbol* itself spoken?

    True  — the ticker appears verbatim in the transcript (a caller or Cramer said
            "GDRX"), so the symbol came from the audio, not the model's inference.
    False — it does not appear. Either the symbol was inferred from a spoken company
            name, or the caption garbled it (Sterling's "STRL" was heard as "SPRL").
    None  — no transcript, or no usable ticker string.

    Same weak-hint caveats as its companion, plus one of its own: a short symbol can
    collide with a common word (a two-letter ticker especially), so a `yes` on a
    tiny symbol means little. Advisory only.
    """
    if not transcript:
        return None
    t = (ticker or "").strip().lower()
    if not t or is_unknown_ticker(ticker):
        return None
    words = set(re.sub(r"[^a-z0-9]+", " ", transcript.lower()).split())
    return t in words


def _tok_match(x: str, y: str) -> bool:
    """One token against one, allowing a clear abbreviation.

    "Labs" for "Laboratories" is the recurring case. The bar is deliberately high —
    the shorter token must be at least 4 characters and a true prefix of the longer,
    with at least 2 characters of difference — so that near-miss company names stay
    distinct: "blackstone"/"blackrock", "inspire"/"inspira", "tempo"/"tempest" and
    "immunity"/"immatics" all diverge before the prefix ends and are unaffected.
    """
    if x == y:
        return True
    # Strip a trailing plural before the prefix test: "labs" is not a prefix of
    # "laboratories" ("labo…"), but "lab" is.
    x, y = x.rstrip("s"), y.rstrip("s")
    short, long = (x, y) if len(x) <= len(y) else (y, x)
    return len(short) >= 3 and len(long) - len(short) >= 3 and long.startswith(short)


def _subsumes(ta: set[str], tb: set[str]) -> bool:
    """True if either token set is contained in the other, allowing abbreviations."""
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return all(any(_tok_match(s, b) for b in big) for s in small)


_ALIAS_CLAUSE = re.compile(
    r"\(\s*(?:formerly(?:\s+known\s+as)?|f/?k/?a|née|nee|now|was)?\s*([^)]+?)\s*\)",
    re.IGNORECASE,
)


def _name_aliases(s: str | None) -> list[str]:
    """Every name a stored company string claims to be.

    We record a renamed company as "Strategy (formerly MicroStrategy)" so the old
    name stays searchable on the site — the transcripts and our own memory keep
    using it for years after the rename. Yahoo only ever returns the *current*
    name, so a single-string comparison would flag the row as a mismatch every
    night forever. Splitting the parenthetical gives both names a chance to match.

    Also picks up bare parentheticals used the same way: "RH (Restoration
    Hardware)", "BXP (Boston Properties)".

    This can only ever *add* ways to agree, so it cannot make a real mismatch
    slip through — each candidate still has to clear names_agree on its own.
    """
    s = (s or "").strip()
    if not s:
        return []
    inner = _ALIAS_CLAUSE.findall(s)
    outer = _ALIAS_CLAUSE.sub(" ", s).strip()
    return [c for c in [outer, *inner] if c]


def names_agree(a: str | None, b: str | None) -> bool:
    """True if two company names plausibly describe the same company.

    A name carrying a "(formerly X)" clause agrees if *either* the current or the
    former name agrees — see _name_aliases.
    """
    ca, cb = _name_aliases(a) or [a], _name_aliases(b) or [b]
    if len(ca) == 1 and len(cb) == 1:
        return _names_agree_one(a, b)
    # Drop candidates that carry no significant words ("Timken Company (The)" splits
    # off a bare "The"). _names_agree_one treats an empty side as "nothing to compare,
    # don't cry wolf" and returns True — as a split-out candidate that would be a
    # wildcard matching anything, hiding real mismatches.
    ca = [c for c in ca if _name_tokens(c)] or ca
    cb = [c for c in cb if _name_tokens(c)] or cb
    return any(_names_agree_one(x, y) for x in ca for y in cb)


def _names_agree_one(a: str | None, b: str | None) -> bool:
    """The core comparison: one name against one name, no alias splitting.

    Deliberately token-based rather than a similarity ratio. "Blackstone" and
    "BlackRock" — two real, different companies we actually confused — score 0.74
    on difflib, which sails past any threshold loose enough to accept
    "Lam Research" vs "Lam Research Corporation". Comparing token sets separates
    them cleanly: shared tokens mean the same company, a bare string resemblance
    does not.
    """
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return True          # nothing to compare — don't cry wolf
    if ta == tb:
        return True
    # A subset counts only when the smaller name carries at least two significant
    # words. One shared word is not identity: "Marriott Vacations Worldwide" and
    # "Marriott International" are different companies, as are Liberty/Morgan/First
    # anything.
    if _subsumes(ta, tb) and min(len(ta), len(tb)) >= 2:
        return True
    # NB: deliberately NOT guarded on >=2 significant words, unlike the subset rule
    # above. This branch is what accepts "Amazon" for "Amazon.com", "Cisco" for
    # "Cisco Systems", "Ford" for "Ford Motor" — our stored name is the distinctive
    # word and Yahoo adds one generic one. Adding the guard flagged 28 obviously
    # correct tickers (AMZN, COST, CSCO, F, DE, LULU …) to catch one dubious row,
    # because "Cabot Brands" vs "Cabot Corporation" has exactly the same shape.
    if len(ta & tb) / len(ta | tb) >= 0.5:
        return True
    # Fall back to the whitespace-free forms, so a name that merely spells or splits
    # differently ("JPMorgan Chase" / "JP Morgan Chase", "Symbiotic" / "Symbotic")
    # isn't reported as a different company. 0.85 is deliberately high: "blackstone"
    # vs "blackrock" scores 0.74 and must stay flagged.
    import difflib
    # Join in the order the words appear, not set order — set iteration order is not
    # stable across runs, and sorting would scramble "United Health" away from
    # "UnitedHealth".
    ca = "".join(_name_token_list(a))
    cb = "".join(_name_token_list(b))
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.85


def _yahoo_ticker_name(ticker: str, cache: dict) -> str | None:
    """Yahoo's name for a symbol, memoised to data/ticker_names.json."""
    if ticker in cache:
        return cache[ticker]
    name = None
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"interval": "1d", "range": "1d"},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=8,
        )
        if r.ok:
            meta = (r.json().get("chart", {}).get("result") or [{}])[0].get("meta", {})
            name = meta.get("longName") or meta.get("shortName")
    except Exception:
        return None          # network trouble must never break a run
    cache[ticker] = name
    return name


COMPANY_SYMBOL_CACHE = ROOT / "data" / "company_symbols.json"


def suggest_ticker(company: str, cache: dict | None = None) -> str | None:
    """Ask Yahoo which symbol a company name belongs to."""
    return suggest_ticker_detail(company, cache)[0]


def suggest_ticker_detail(company: str, cache: dict | None = None) -> tuple[str | None, str | None]:
    """As suggest_ticker, but also returns the name Yahoo attached to that symbol.

    The name matters: Yahoo's search index matches on *historical* ticker
    associations, so querying "Barrick Gold" returns `ABX` — Barrick's ticker until
    2019 — while itself reporting that symbol's name as "Abacus Global Management".
    Taking the symbol alone would read that as confirmation and mark a genuine
    mis-ticker cosmetic. Callers should check the returned name is related to what
    they asked for.

    Pass `cache` (company name -> [symbol, name]) when looking up many names in a
    row; the review-queue build does ~65 of these and Yahoo rate-limits.
    """
    if cache is not None and company in cache:
        got = cache[company]
        # Tolerate the older cache format, which stored a bare symbol.
        return tuple(got) if isinstance(got, list) else (got, None)
    result = _suggest_ticker_uncached(company)
    if cache is not None:
        cache[company] = list(result)
    return result


def _suggest_ticker_uncached(company: str) -> tuple[str | None, str | None]:
    try:
        r = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": company, "quotesCount": 5, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=8,
        )
        if not r.ok:
            return (None, None)
        for q in r.json().get("quotes", []):
            # US listings only — the same company lists in a dozen places
            if q.get("quoteType") == "EQUITY" and q.get("exchange") in {
                "NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS", "NYS"
            }:
                return (q.get("symbol"), q.get("shortname") or q.get("longname"))
    except Exception:
        pass
    return (None, None)


def _symbol_identity(ticker: str, cache: dict) -> tuple[str, str | None]:
    """What a symbol really is, distinguishing 'not a real ticker' from a network
    hiccup so the ingest guard never buries a good pick just because Yahoo was down.

    Returns one of:
      ("ok", name)      — Yahoo has this US symbol; `name` is its company (may be None).
      ("absent", None)  — Yahoo definitively has no such symbol (HTTP 404 / chart error).
      ("error", None)   — couldn't tell (timeout, other non-OK). The caller must NOT act.

    Shares the data/ticker_names.json memo with _yahoo_ticker_name. Only an 'ok' name
    is cached; 'absent'/'error' are never written, so a transient failure isn't frozen in.
    """
    if cache.get(ticker):
        return ("ok", cache[ticker])
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"interval": "1d", "range": "1d"},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=8,
        )
    except Exception:
        return ("error", None)
    if r.status_code == 404:
        return ("absent", None)
    if not r.ok:
        return ("error", None)
    try:
        chart = r.json().get("chart", {})
        if chart.get("error"):
            return ("absent", None)
        meta = (chart.get("result") or [{}])[0].get("meta", {})
        name = meta.get("longName") or meta.get("shortName")
    except Exception:
        return ("error", None)
    if name:
        cache[ticker] = name
    return ("ok", name)


def reconcile_ingest_tickers(analysis: dict, date_str: str) -> list[dict]:
    """Ingest-time name↔ticker guard. Mutates analysis['stocks'] in place so the DB
    write never files a pick under a bad symbol, and returns one review record per
    correction (for the episode email and the maintained log).

    Three graded responses — only the first is automatic, per CLAUDE.md's rule that a
    wrong ticker is worse than a missing one and that the model's *company name* can
    itself be the wrong half:

      • garble + confident keeper  → remap the symbol to the real keeper (automatic).
      • garble, no keeper found    → hold the pick under the '????' placeholder.
      • trap (symbol is a real *different* company) → hold under '????' and flag it,
        suggesting the keeper but never applying it — the name might be the wrong half.

    Acts only on a *definitive* Yahoo verdict; a network error leaves the pick
    untouched (advisory-only, as before), so a bad Yahoo night can't bury good calls.
    """
    cache = {}
    if TICKER_NAME_CACHE.exists():
        try:
            cache = json.loads(TICKER_NAME_CACHE.read_text())
        except Exception:
            cache = {}

    reviews = []
    for stock in analysis.get("stocks", []):
        ticker = (stock.get("ticker") or "").upper()
        company = (stock.get("company") or "").strip()
        if not ticker or not company or is_unknown_ticker(ticker) or ticker in PRIVATE_COMPANIES:
            continue
        status, actual = _symbol_identity(ticker, cache)
        if status == "error":
            continue                                   # couldn't verify → leave as-is
        if status == "ok" and (actual is None or names_agree(company, actual)):
            continue                                   # real symbol that matches → fine

        # Off: find the real keeper for the spoken company via Yahoo's search.
        keeper, keeper_name = suggest_ticker_detail(company)
        keeper = (keeper or "").upper() or None
        good_keeper = bool(keeper and keeper != ticker and names_agree(company, keeper_name))

        if status == "absent":
            if good_keeper:
                stock["ticker"] = keeper
                reviews.append({
                    "model_ticker": ticker, "company": company, "kind": "remapped",
                    "resolved_ticker": keeper, "yahoo_identity": None,
                    "detail": f"{ticker} isn't a real ticker — remapped to {keeper} "
                              f"({keeper_name}) for {company!r}."})
            else:
                stock["ticker"] = UNKNOWN_TICKER
                reviews.append({
                    "model_ticker": ticker, "company": company, "kind": "held",
                    "resolved_ticker": None, "yahoo_identity": None,
                    "detail": f"{ticker} isn't a real ticker and no match was found for "
                              f"{company!r} — held as {UNKNOWN_TICKER} for review."})
        else:
            # status == "ok" but the symbol is a different real company (a trap).
            stock["ticker"] = UNKNOWN_TICKER
            hint = f" (Yahoo says {company!r} is {keeper})" if good_keeper else ""
            reviews.append({
                "model_ticker": ticker, "company": company, "kind": "trap",
                "resolved_ticker": None, "yahoo_identity": actual,
                "detail": f"{ticker} is {actual!r}, not {company!r} — held as "
                          f"{UNKNOWN_TICKER} for review{hint}."})

    try:
        TICKER_NAME_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    except Exception:
        pass
    return reviews


def validate_analysis_tickers(analysis: dict, suggest: bool = True) -> list[dict]:
    """Check every (ticker, company) the model produced against Yahoo.

    Returns one dict per suspicious pair. Never raises and never edits the
    analysis — a bad network day should cost us a warning, not an episode.

    Deliberately does NOT flag on company_in_transcript: testing showed that signal
    cries wolf (a correct pick spoken only as its ticker, e.g. "GDRX" for GoodRx,
    has no name in the transcript) and misses the real thing (a caption garble that
    becomes the stored name reads as "present"). It survives only as an advisory
    column in the --check-ticker-names queue, never as a nightly alarm.
    """
    cache = {}
    if TICKER_NAME_CACHE.exists():
        try:
            cache = json.loads(TICKER_NAME_CACHE.read_text())
        except Exception:
            cache = {}

    flags = []
    for stock in analysis.get("stocks", []):
        ticker = (stock.get("ticker") or "").upper()
        company = stock.get("company") or ""
        if not ticker or not company or is_unknown_ticker(ticker):
            continue
        if ticker in PRIVATE_COMPANIES:
            continue                     # deliberately not on Yahoo
        actual = _yahoo_ticker_name(ticker, cache)
        if actual is None:
            flags.append({"ticker": ticker, "company": company,
                          "actual": None, "suggested": suggest_ticker(company) if suggest else None,
                          "reason": "ticker not found on Yahoo"})
        elif not names_agree(company, actual):
            flags.append({"ticker": ticker, "company": company,
                          "actual": actual,
                          "suggested": suggest_ticker(company) if suggest else None,
                          "reason": "ticker belongs to a different company"})

    try:
        TICKER_NAME_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    except Exception:
        pass
    return flags


def report_ticker_flags(flags: list[dict], date_str: str) -> None:
    """Print flagged tickers so they're visible in the nightly run's output."""
    if not flags:
        print("  Ticker check: all tickers match their company names")
        return
    print(f"\n  {'!' * 60}")
    print(f"  !! {len(flags)} suspicious ticker(s) in the {date_str} analysis:")
    for f in flags:
        actual = f["actual"] or "— no such symbol —"
        line = f"  !!   {f['ticker']:<8} stored as {f['company'][:32]!r}, but {f['ticker']} is {actual!r}"
        print(line)
        if f["suggested"] and f["suggested"] != f["ticker"]:
            print(f"  !!   {'':<8} Yahoo says {f['company'][:32]!r} is {f['suggested']}")
    print(f"  !! Review with: python3 code/pipeline.py --check-ticker-names")
    print(f"  {'!' * 60}\n")


def _looks_related(a: str | None, b: str | None) -> bool:
    """Weak hint: do two names resemble each other at all?

    Strictly a triage aid for rows where Yahoo's search recognises neither name, and
    deliberately NOT used to decide anything. There is no reliable string rule here:
    "Inspira Technologies" vs "Inspire Medical" are different companies but score like
    "Snapchat" vs "Snap Inc", and "Eagle Gold" vs "Eagle Cement" share a token exactly
    the way "D-Wave Systems" vs "D-Wave Quantum" do. Treat a True as "check this one
    last", never as "this one is fine".
    """
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return False
    if ta & tb or _subsumes(ta, tb):
        return True
    import difflib
    ca, cb = "".join(_name_token_list(a)), "".join(_name_token_list(b))
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.7


def build_name_mismatch_report(write: bool = True) -> list[dict]:
    """Regenerate notes/ticker-name-mismatches.md from the whole DB.

    Same shape as the unknown-ticker queue: always derived from current data, so a
    row that gets resolved simply stops appearing. Manual — the nightly run checks
    only the episode it just analyzed.
    """
    from db import get_connection

    cache = {}
    if TICKER_NAME_CACHE.exists():
        try:
            cache = json.loads(TICKER_NAME_CACHE.read_text())
        except Exception:
            cache = {}

    # Read names from the DB, not stock_sentiments.json. The JSON is a *tracked,
    # main-owned* file, so each worktree carries its own copy and a feature branch's
    # is stale the moment main rebuilds — running this there reported 100 rows against
    # main's 78, purely from a week-old company list. The DB is a single shared file
    # (symlinked into the cron worktree), so sourcing names from it makes this command
    # give the same answer wherever it runs.
    conn = get_connection()
    stocks = {r["ticker"]: {"company": r["company"]}
              for r in conn.execute("SELECT ticker, company FROM stocks WHERE company != ''")}
    counts = {r["ticker"]: (r["n"], r["lo"], r["hi"]) for r in conn.execute(
        "SELECT ticker, COUNT(*) n, MIN(date) lo, MAX(date) hi FROM mentions GROUP BY ticker")}
    # Per-mention (date, segment, video_id) so the queue can point at the exact spot
    # in the video for each call, not just a date span. Resolved to a timestamp by
    # _mention_locations() at render time.
    mentions_by_ticker: dict[str, list[tuple[str, str, str]]] = {}
    for r in conn.execute(
        "SELECT m.ticker, m.date, m.segment, e.video_id "
        "FROM mentions m JOIN episodes e ON e.id = m.episode_id ORDER BY m.date, m.segment"
    ):
        mentions_by_ticker.setdefault(r["ticker"], []).append(
            (r["date"], r["segment"] or "", r["video_id"] or ""))
    # Episode transcripts, keyed by date, so a flagged name can be checked against
    # what was actually said in the episode(s) it was mentioned in.
    transcripts_by_date = {r["date"]: (r["transcript_text"] or "")
                           for r in conn.execute("SELECT date, transcript_text FROM episodes")}
    conn.close()
    # Only tickers that still have mentions are worth reviewing.
    stocks = {t: v for t, v in stocks.items() if t in counts}

    rows, checked = [], 0
    for ticker, entry in sorted(stocks.items()):
        company = entry.get("company") or ""
        if not company or is_unknown_ticker(ticker) or ticker in PRIVATE_COMPANIES:
            continue
        # A company stored as its own symbol is unnamed, not mis-named.
        if company.strip().upper() == ticker:
            continue
        actual = _yahoo_ticker_name(ticker, cache)
        # Yahoo sometimes answers with a bare number instead of a name; that is not
        # evidence of anything.
        if actual and actual.strip().isdigit():
            actual = None
        checked += 1
        if actual and not names_agree(company, actual):
            n, lo, hi = counts.get(ticker, (0, "", ""))
            rows.append({"ticker": ticker, "company": company, "actual": actual,
                         "n": n, "lo": lo, "hi": hi,
                         "mentions": mentions_by_ticker.get(ticker, [])})

    # Classify each flagged row by asking the question in reverse: forget the symbol
    # we filed it under — what symbol does Yahoo give for the company name we stored?
    #
    #   same symbol back  -> the ticker is right, our name is just informal or dated
    #                        ("Snapchat" for Snap Inc). Cosmetic; no data is wrong.
    #   different symbol  -> the call is probably filed on the wrong company, where it
    #                        inherits that company's price history. This is the one
    #                        that corrupts returns, and now we can name the fix.
    #   nothing back      -> Yahoo doesn't recognise the stored name at all — usually a
    #                        caption garble ("Kagra", "Verdiv") needing the transcript.
    sym_cache = {}
    if COMPANY_SYMBOL_CACHE.exists():
        try:
            sym_cache = json.loads(COMPANY_SYMBOL_CACHE.read_text())
        except Exception:
            sym_cache = {}
    for r in rows:
        # Do the stored name and symbol appear in any episode they were mentioned in?
        # True in at least one wins; False only if every checkable episode says no;
        # None when no transcript is on hand. (Either can be garbled in one episode
        # and clear in another, so a single hit is enough to call it grounded.)
        dates = {m[0] for m in r.get("mentions", [])}

        def _any(fn, val):
            vs = [fn(val, transcripts_by_date.get(d)) for d in dates]
            vs = [v for v in vs if v is not None]
            return True if any(vs) else (False if vs else None)

        r["name_tx"] = _any(company_in_transcript, r["company"])
        r["sym_tx"] = _any(ticker_in_transcript, r["ticker"])
        # Strip an alias clause first: Yahoo's search does better on "Strategy" than
        # on "Strategy (formerly MicroStrategy)".
        query = (_name_aliases(r["company"]) or [r["company"]])[0]
        sug, sug_name = suggest_ticker_detail(query, sym_cache)
        r["suggest"] = sug
        # A suggestion is only evidence if Yahoo's own name for that symbol resembles
        # what we asked about. Without this check "Barrick Gold" -> ABX reads as
        # confirmation that ABX is right, when ABX is now Abacus Global Management.
        if sug and not _looks_related(query, sug_name):
            sug = r["suggest"] = None
        if sug and sug == r["ticker"]:
            r["kind"] = "variant"
        elif sug:
            r["kind"] = "misticker"
        else:
            r["kind"] = "unknown"
            r["related"] = _looks_related(r["company"], r["actual"])
    try:
        COMPANY_SYMBOL_CACHE.write_text(json.dumps(sym_cache, indent=0, sort_keys=True))
    except Exception:
        pass

    try:
        TICKER_NAME_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    except Exception:
        pass

    rows.sort(key=lambda r: (-r["n"], r["ticker"]))
    if write:
        mis = [r for r in rows if r["kind"] == "misticker"]
        var = [r for r in rows if r["kind"] == "variant"]
        unk = [r for r in rows if r["kind"] == "unknown"]
        unk.sort(key=lambda r: (r.get("related", False), -r["n"], r["ticker"]))
        out = [
            "# Ticker / Company Name Mismatches — Review Queue\n",
            f"**{len(rows)} ticker(s)** hold a company name that Yahoo Finance says belongs to",
            "a different company. These are not all the same problem — some are wrong data,",
            "most are a name we wrote informally — so they are split by **what can actually be",
            "proved**, not by what they look like.\n",
            "The test is the question in reverse: ignoring the symbol we filed it under, what",
            "symbol does Yahoo return for the company name we stored? A different symbol back",
            "means the call is sitting on the wrong company; the same symbol means our name is",
            "merely informal.\n",
            f"That settles **{len(mis) + len(var)} of {len(rows)}**. It cannot settle the other",
            f"**{len(unk)}**, because Yahoo's search only matches *current legal* names — it",
            "returns nothing for \"Snapchat\", \"Burlington Coat Factory\" or \"D-Wave Systems\"",
            "exactly as it returns nothing for a caption garble. Those need the transcript.\n",
            "> **Generated file — do not edit by hand.**",
            ">",
            "> ```bash",
            "> python3 code/pipeline.py --check-ticker-names",
            "> ```",
            ">",
            "> **Manual — the nightly pipeline does not run this.** The nightly run checks only",
            "> the episode it just analyzed and prints any flags in its output; this rebuilds the",
            "> full picture across every ticker. Re-run it to pick up new episodes and to drop",
            "> rows you have resolved.\n",
            "Confirm against the transcript first, then retarget the mention (or delete it if it",
            "duplicates a correct row):\n",
            "```bash",
            "sqlite3 data/mad_money.db \\",
            "  \"UPDATE mentions SET ticker='CORRECT', closing_price=NULL WHERE ticker='WRONG';\"",
            "python3 code/pipeline.py --rebuild-shards",
            "python3 code/pipeline.py --backfill-prices --tickers CORRECT",
            "```\n",
            "The **Where** column links each mention to its spot in the episode "
            "(`date · segment · timestamp`) so you can confirm the call by ear. A "
            "timestamp that resolves to the episode start means that section has no "
            "timing on disk yet — the same fallback the unknown-ticker queue uses.\n",
            "**Said? sym/name** is two hints: did the **symbol** and did the **company "
            "name** each appear in the episode(s) it was mentioned in — `yes` / `✗` / "
            "`—` (no transcript). Read together they suggest where a bad row came from: "
            "`✗ / yes` = symbol inferred from a spoken name; `yes / ✗` = symbol was "
            "said but the name looks invented; `✗ / ✗` = neither was said (a caption "
            "garble, like Sterling's \"STRL\" heard as \"SPRL\"). **Weak hints, not "
            "verdicts.** They misfire in both directions: a correct pick spoken only "
            "as its ticker shows `yes / ✗` (the caller said \"GDRX\", never \"GoodRx\"), "
            "and a garble that became the stored name shows a false `yes` (\"AEVEX\" "
            "mis-heard as \"Aeva\"). A short symbol can also match a common word. And a "
            "handful of early-2026 episodes have a stale transcript in the DB, so their "
            "answer is unreliable. Worth a glance, nothing more.\n",
        ]

        # One section-index cache shared by every row, so an episode's timing is
        # parsed from disk once even when several flagged tickers share a date.
        loc_cache: dict = {}

        def _where(r):
            return _mention_locations(r.get("mentions", []), loc_cache)

        def _intx(r):
            # Two flags, sym / name. ✗ (absent from every episode) is the loud one:
            # a symbol nobody said may be inferred; a name nobody said may be invented.
            m = {True: "yes", False: "**✗**", None: "—"}
            return f"{m[r.get('sym_tx')]} / {m[r.get('name_tx')]}"

        def _table(section, blurb, items, suggest_col):
            out.append(f"\n## {section}\n")
            out.extend(blurb)
            if not items:
                out.append("\n_None._\n")
                return
            def _ctx(r):
                # Raw transcript quote near where the ticker was discussed — often
                # enough to identify the real company without opening the episode.
                return _transcript_context(r, transcripts_by_date, loc_cache) or "—"

            if suggest_col == "hint":
                out.append("\n| Ticker | We stored it as | Yahoo's name | Similar? "
                           "| Said? sym/name | Where — date · segment · time | Transcript context |")
                out.append("|--------|-----------------|--------------|----------|"
                           "----------------|-------------------------------|--------------------|")
                for r in items:
                    out.append(f"| `{r['ticker']}` | **{r['company']}** | {r['actual']} "
                               f"| {'~' if r.get('related') else '**no**'} | {_intx(r)} | {_where(r)} | {_ctx(r)} |")
            elif suggest_col:
                out.append("\n| Ticker | We stored it as | That name is probably "
                           "| But this symbol is | Said? sym/name | Where — date · segment · time | Transcript context |")
                out.append("|--------|-----------------|----------------------|"
                           "--------------------|----------------|-------------------------------|--------------------|")
                for r in items:
                    out.append(f"| `{r['ticker']}` | **{r['company']}** | `{r['suggest']}` "
                               f"| {r['actual']} | {_intx(r)} | {_where(r)} | {_ctx(r)} |")
            else:
                out.append("\n| Ticker | We stored it as | Yahoo's name "
                           "| Said? sym/name | Where — date · segment · time | Transcript context |")
                out.append("|--------|-----------------|--------------|"
                           "----------------|-------------------------------|--------------------|")
                for r in items:
                    out.append(f"| `{r['ticker']}` | **{r['company']}** | {r['actual']} "
                               f"| {_intx(r)} | {_where(r)} | {_ctx(r)} |")
            out.append("")

        _table(
            f"1. Likely mis-tickers — {len(mis)} ticker(s), the data is wrong",
            ["**This is the section that matters.** Yahoo maps our stored company name to a",
             "*different* symbol than the one we filed the call under, so the call is most",
             "likely attached to an unrelated company and has inherited its price history.",
             "Every return, chart and backtest for both tickers is affected.\n",
             "The suggested symbol is advisory — Yahoo's search picks the first US listing and",
             "can be wrong, and the *company* half of the pair may be the mistaken one.",
             "Confirm against the transcript before changing anything."],
            mis, suggest_col=True,
        )
        _table(
            f"2. Undecidable without the transcript — {len(unk)} ticker(s)",
            ["Yahoo's search recognises neither name, so there is no evidence either way. This",
             "bucket genuinely mixes both problems: harmless old names (\"Burlington Coat",
             "Factory\", \"Snapchat\") sit next to real mis-tickers (\"Kagra\" filed on Kinross",
             "Gold, \"Verdiv\" on a Vanguard ETF). Read the transcript.\n",
             "**`Similar?` is a weak triage hint, not a verdict.** `no` means the two names",
             "share nothing and is worth looking at first; `~` means they resemble each other",
             "and is worth looking at last. No string rule does better than this — \"Inspira",
             "Technologies\" vs \"Inspire Medical\" are different companies but score like",
             "\"Snapchat\" vs \"Snap Inc\", and \"Eagle Gold\" vs \"Eagle Cement\" share a word",
             "exactly the way \"D-Wave Systems\" vs \"D-Wave Quantum\" do. Sorted hint-first."],
            unk, suggest_col="hint",
        )
        _table(
            f"3. Name variants — {len(var)} ticker(s), cosmetic only",
            ["Yahoo maps our stored name back to the *same* symbol, so the ticker is correct",
             "and no price history is affected. Our name is just informal (\"Snapchat\"),",
             "shortened (\"Petco\"), dated (\"Burlington Coat Factory\"), or a caption",
             "misspelling. Safe to leave alone; fix only if the wording bothers you on the",
             "site. For a genuine rename, prefer `New Name (formerly Old Name)` — see the",
             "renamed-companies note in CLAUDE.md."],
            var, suggest_col=False,
        )

        out.append("")
        out.append(f"_Checked {checked} tickers with a stored company name. Tickers Yahoo does not")
        out.append("recognise at all (hallucinated, private, OTC) are not listed here — see the")
        out.append("'Hallucinated tickers' note in CLAUDE.md._\n")
        out.append("_This list intentionally over-flags. A shared single word is not treated as a")
        out.append("match, so `Chipotle` vs `Chipotle Mexican Grill` appears even though it is fine —")
        out.append("the same rule is what keeps `Marriott Vacations Worldwide` from matching")
        out.append("`Marriott International`. Missing a real mis-ticker costs a corrupted price")
        out.append("history; a false positive costs one glance._")
        NAME_MISMATCH_DOC.write_text("\n".join(out) + "\n")
        print(f"  {len(rows)} name mismatch(es) out of {checked} checked "
              f"({len(mis)} proven mis-ticker, {len(var)} proven cosmetic, "
              f"{len(unk)} need the transcript) → {NAME_MISMATCH_DOC}")
    return rows


# ── Unknown-ticker report ─────────────────────────────────────────────────────

UNKNOWN_TICKER = "????"
UNKNOWN_TICKERS_DOC = ROOT / "notes" / "unknown-tickers.md"


def is_unknown_ticker(ticker: str | None) -> bool:
    """True for Haiku's placeholder when it heard a company but not its symbol.

    Matches any all-'?' ticker: both '????' and the '???' variant occur in the DB.
    These must never reach the site — every unidentified company collapses into one
    entry that renders under whichever company name happened to be stored last (the
    '????' entry was showing 22 unrelated companies as "OpenAI").
    """
    t = (ticker or "").strip()
    return bool(t) and set(t) == {"?"}


def _secs_from_link(s: str) -> int | None:
    """Recover start-seconds from a section link in either shape we emit: a
    `?t=SECONDS` query (YouTube / redirect pages) or an Overcast universal link
    `overcast.fm/+ID/M:SS` (or H:MM:SS). Returns None if neither is present."""
    if (m := re.search(r"[?&]t=(\d+)", s)):
        return int(m.group(1))
    if (m := re.search(r"overcast\.fm/\+[\w-]+/([\d:]+)", s)):
        secs = 0
        for p in (int(x) for x in m.group(1).split(":")):
            secs = secs * 60 + p
        return secs
    return None


def _section_index(date_str: str) -> dict[str, list[tuple[str, int]]]:
    """Map segment -> [(section title, start_seconds)] for one episode date.

    start_seconds lives nowhere in the DB, so recover it from generated artifacts. The
    archived summary HTML is the better source: it carries every section as
    `<h3><a href="...?t=SECS">▶ Name [M:SS]</a></h3>` and exists for every episode back to
    January. Redirect pages are the fallback — they only start in June.
    """
    out: dict[str, list[tuple[str, int]]] = {}

    def _add(title: str, secs: int) -> None:
        for seg in _section_segments(title):
            out.setdefault(seg, []).append((title, secs))

    summary = SUMMARIES_DIR / f"{date_str}_summary.html"
    if summary.exists():
        html = summary.read_text(errors="replace")
        for href, label in re.findall(r"<h3><a href=\"([^\"]+)\">(.*?)</a></h3>", html, re.S):
            secs = _secs_from_link(href)
            if secs is None:
                continue
            # "🎙 In-Depth: Costco (COST) [29:31]" -> "In-Depth: Costco (COST)"
            # (older summaries led with ▶; strip whatever marker/emoji leads it)
            title = re.sub(r"\s*\[[\d:]+\]\s*$", "", label).strip()
            title = re.sub(r"^[^\w(]+", "", title)
            _add(re.sub(r"\s+", " ", title), secs)
        if out:
            return out

    d = DOCS_DIR / "redirect" / date_str
    if not d.is_dir():
        return out

    for page in sorted(d.glob("*.html")):
        page_html = page.read_text(errors="replace")
        title_m = re.search(r"<h1>(.*?)</h1>", page_html, re.S)
        title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else page.stem

        # Two link shapes: overcast.fm/+ID/M:SS (or H:MM:SS) and ...?t=SECONDS
        secs = _secs_from_link(page_html)
        if secs is not None:
            _add(title, secs)

    return out


def _mention_locations(mentions, idx_cache: dict | None = None) -> str:
    """Render one markdown cell of `date · segment · [time](jump link)` per mention.

    Recovers each mention's start-second from _section_index() — the same
    archived-summary/redirect source the unknown-ticker queue uses — so a reviewer
    can jump straight to the spot in the video to confirm the call. A date with two
    sections of the same kind (e.g. two interviews) lists every candidate rather
    than guessing. When no section timing exists on disk the link falls back to the
    episode start, matching the unknown-ticker queue's behaviour.

    `mentions` is an iterable of (date, segment, video_id). Multiple mentions are
    joined with <br>, which GitHub renders as separate lines inside the cell.
    """
    idx_cache = {} if idx_cache is None else idx_cache
    cells = []
    for date_str, seg, vid in mentions:
        if date_str not in idx_cache:
            idx_cache[date_str] = _section_index(date_str)
        cands = idx_cache[date_str].get(_norm_segment(seg or ""), [])
        seg_label = seg or "—"
        if cands:
            parts = [
                f"[{_fmt_seconds(secs)}](https://youtu.be/{vid}?t={secs})" if vid
                else _fmt_seconds(secs)
                for _title, secs in sorted(cands, key=lambda c: c[1])
            ]
            loc = " / ".join(parts)
        else:
            loc = f"[episode](https://youtu.be/{vid})" if vid else "—"
        cells.append(f"{date_str} · {seg_label} · {loc}")
    return "<br>".join(cells) if cells else "—"


def _line_at_secs(lines: list[str], target: int) -> int | None:
    """Index of the last transcript line whose [M:SS]/[H:MM:SS] stamp is at/before
    `target` seconds — i.e. what was being said at that moment. None if unparseable."""
    best = None
    for i, ln in enumerate(lines):
        m = re.match(r"\[([\d:]+)\]", ln)
        if not m:
            continue
        secs = 0
        for p in m.group(1).split(":"):
            secs = secs * 60 + int(p)
        if secs <= target:
            best = i
        else:
            break
    return best


def _transcript_context(row: dict, transcripts_by_date: dict, idx_cache: dict,
                        width: int = 160) -> str:
    """A short raw-transcript quote showing where a flagged ticker was discussed, so a
    reviewer can often identify the real company without opening the episode.

    Location strategy, most trustworthy first:
      1. the line where the *ticker* was spoken verbatim ("ask you about DX, Dynex"),
      2. else the line sharing the most distinctive words with the stored company name
         (survives caption garbles — one shared word is enough),
      3. else the segment's opening line, found via _section_index timing — the only
         handle left for a full garble, which is exactly where a quote helps most.
    Returns '' when no transcript or no anchor is found. Advisory, read-only."""
    company, ticker = row.get("company", ""), row.get("ticker", "")
    name_tokens: set[str] = set()
    for nm in (_name_aliases(company) or [company]):
        name_tokens |= _name_tokens(nm)
    tkr = "" if is_unknown_ticker(ticker) else (ticker or "").strip().lower()

    def _clean(s: str) -> str:
        s = re.sub(r"^\[[\d:]+\]\s*", "", s.strip())   # drop the [M:SS] stamp
        s = re.sub(r"^>>\s*", "", s)                    # drop a speaker marker
        return re.sub(r"\s+", " ", s)

    for date_str, seg, _vid in row.get("mentions", []):
        tx = transcripts_by_date.get(date_str, "")
        if not tx:
            continue
        lines = tx.splitlines()
        toks = [set(re.sub(r"[^a-z0-9]+", " ", ln.lower()).split()) for ln in lines]

        pick = None
        if tkr:
            pick = next((i for i, w in enumerate(toks) if tkr in w), None)
        if pick is None and name_tokens:
            best = 0
            for i, w in enumerate(toks):
                sc = len(name_tokens & w)
                if sc > best:
                    best, pick = sc, i
        if pick is None:
            if date_str not in idx_cache:
                idx_cache[date_str] = _section_index(date_str)
            cands = idx_cache[date_str].get(_norm_segment(seg or ""), [])
            if cands:
                pick = _line_at_secs(lines, min(secs for _t, secs in cands))

        if pick is not None:
            window = " ".join(_clean(l) for l in lines[pick:pick + 2] if l.strip())
            window = window.replace("|", "\\|").strip()
            if not window:
                continue
            if len(window) > width:
                window = window[:width].rstrip() + "…"
            return f"…{window}…"
    return ""


def build_unknown_ticker_report(write: bool = True) -> str:
    """Regenerate the manual-review list of mentions stored under a placeholder ticker.

    Derived from the DB every time rather than hand-maintained. The previous hand-written
    table in notes/bugs.md silently rotted: reanalysing an episode calls
    _clear_mentions_for_date(), which rewrites every mention for that date, so rows in a
    transcribed list stop corresponding to anything. By 2026-07-21 only 6 of its 18 rows
    still existed while 16 undocumented ones had accumulated.

    Deliberately NOT wired into the nightly run: commit_and_push() only stages docs/ and
    data/, so a nightly-written notes/ file would sit dirty on main forever. Automating it
    would mean adding this path to both commit_and_push()'s staged paths and the
    .githooks/pre-commit blocked list. Run it by hand when working the queue.
    """
    from db import get_connection

    conn = get_connection()
    rows = conn.execute(
        """
        SELECT m.ticker, m.date, m.segment, m.sentiment, m.note, e.video_id
        FROM mentions m
        JOIN episodes e ON e.id = m.episode_id
        WHERE m.ticker GLOB '*[?]*'
        ORDER BY m.date, m.segment
        """
    ).fetchall()
    rows = [r for r in rows if is_unknown_ticker(r["ticker"])]

    lines = [
        "# Unknown Tickers — Manual Review Queue",
        "",
        f"**{len(rows)} mention(s)** are stored under a placeholder ticker "
        f"(`????` / `???`) — Haiku heard a company but could not identify its symbol. "
        "These are excluded from the website until they are resolved.",
        "",
        "> **Generated file — do not edit by hand.**",
        ">",
        "> ```bash",
        "> python3 code/pipeline.py --list-unknown-tickers",
        "> ```",
        ">",
        "> This is **manual — the nightly pipeline does not run it**, so this file does not",
        "> update itself as new episodes land. Re-run the command to pick up new placeholders",
        "> (and to drop rows you have already resolved).",
        "",
        "Each row needs someone to open the episode at the timestamp and identify the",
        "company. Once you know it:",
        "",
        "```bash",
        "sqlite3 data/mad_money.db \\",
        '  "UPDATE mentions SET ticker=\'CORRECT\' '
        "WHERE ticker='????' AND date='YYYY-MM-DD' AND segment='SEGMENT';\"",
        "python3 code/pipeline.py --backfill-prices --tickers CORRECT",
        "python3 code/pipeline.py --rebuild-shards",
        "```",
        "",
        "Re-run the generator afterwards and the row disappears on its own.",
        "",
        "| Date | Placeholder | Segment | Time | Call | Cramer's description | Episode |",
        "|------|-------------|---------|------|------|----------------------|---------|",
    ]

    idx_cache: dict[str, dict] = {}
    unresolved = 0

    for r in rows:
        date_str, seg = r["date"], r["segment"] or ""
        if date_str not in idx_cache:
            idx_cache[date_str] = _section_index(date_str)
        cands = idx_cache[date_str].get(_norm_segment(seg), [])

        vid = r["video_id"] or ""
        if cands:
            # Ambiguous only when a date has two sections of the same kind (e.g. two
            # interviews); list every candidate rather than silently guessing one.
            stamps, links = [], []
            for title, secs in sorted(cands, key=lambda c: c[1]):
                stamps.append(_fmt_seconds(secs))
                label = title if len(cands) > 1 else "watch"
                links.append(f"[{label}](https://youtu.be/{vid}?t={secs})" if vid else label)
            time_cell, link_cell = " / ".join(stamps), " · ".join(links)
        else:
            unresolved += 1
            time_cell = "—"
            link_cell = f"[episode](https://youtu.be/{vid})" if vid else "—"

        note = re.sub(r"\s+", " ", (r["note"] or "")).replace("|", "\\|").strip()
        lines.append(
            f"| {date_str} | `{r['ticker']}` | {seg} | {time_cell} | "
            f"{r['sentiment'] or ''} | {note} | {link_cell} |"
        )

    if unresolved:
        lines += [
            "",
            f"_{unresolved} row(s) show no timestamp — that episode has no redirect pages "
            "on disk (they are only generated when an Overcast ID or audio URL is found), "
            "so the link points at the start of the episode._",
        ]
    lines.append("")

    md = "\n".join(lines)
    if write:
        UNKNOWN_TICKERS_DOC.parent.mkdir(parents=True, exist_ok=True)
        UNKNOWN_TICKERS_DOC.write_text(md)
        print(f"  {len(rows)} unknown-ticker mention(s) → {UNKNOWN_TICKERS_DOC}")
        if unresolved:
            print(f"  {unresolved} without a resolvable timestamp (no redirect pages on disk)")
    return md


# ── Redirect page repair utility ──────────────────────────────────────────────

def fix_redirect_pages(date_str: str) -> None:
    """
    Re-generate redirect pages for an already-processed date using the
    correct Overcast universal link format (https://overcast.fm/+ID/MM:SS).

    Reads existing pages from docs/redirect/DATE/, extracts section names and
    timestamps from the old HTML, fetches the Overcast episode ID, then rewrites
    each page with the corrected URL.
    """
    redirect_dir = DOCS_DIR / "redirect" / date_str
    if not redirect_dir.exists():
        print(f"No redirect pages found for {date_str} — nothing to fix.")
        return

    overcast_episode_id = fetch_overcast_episode_id(date_str)
    if not overcast_episode_id:
        print("Cannot fix redirect pages without Overcast episode ID.")
        return

    dt = datetime.fromisoformat(date_str)
    date_label = dt.strftime("%b %-d, %Y")

    fixed = 0
    for page in redirect_dir.glob("*.html"):
        content = page.read_text()
        # Extract seconds from old overcast://x-callback-url/add?...&t=SECONDS
        m_t = re.search(r"[?&]t=(\d+)", content)
        # Extract section name from <h1>
        m_name = re.search(r"<h1>([^<]+)</h1>", content)
        if not m_t or not m_name:
            print(f"  Could not parse {page.name} — skipping")
            continue
        secs = int(m_t.group(1))
        name = m_name.group(1)
        time_label = _fmt_seconds(secs)
        oc_url = overcast_fm_link(overcast_episode_id, secs)
        page.write_text(_redirect_page_html(name, date_label, time_label, oc_url))
        fixed += 1
        print(f"  Fixed {page.name} → {oc_url}")

    print(f"Fixed {fixed} redirect pages for {date_str}.")


# ── Main ───────────────────────────────────────────────────────────────────────

def _cookie_age_days() -> int | None:
    """Return age of YOUTUBE_COOKIE_FILE in days, or None if not using a file."""
    path = os.environ.get("YOUTUBE_COOKIE_FILE")
    if not path:
        return None
    try:
        return int((time.time() - Path(path).stat().st_mtime) / 86400)
    except Exception:
        return None


# Nightly backfill walks history backward one episode per run, starting just before
# our current oldest (~2026-01-02) and continuing until it reaches this floor. Set to
# 2025-01-01 for now (a full year of 2025 history); once we reach it we'll decide
# whether to go further back. At one episode per weeknight, a year is ~250 runs.
BACKFILL_STOP_DATE = "2025-01-01"

# A real ~43-min Mad Money episode transcribes to ~50KB+ of text. Even a light
# "teaching"/fundamentals night (few or no stock picks) still carries a full
# transcript. Anything far below this means captions weren't ready yet or the
# fetch was truncated — not a genuine no-picks episode — so we retry rather than
# analyze (and mark processed) a stub. Set low enough to never flag a real episode.
MIN_TRANSCRIPT_CHARS = 5000


def resync_transcripts(threshold: float = 0.6) -> list[tuple[str, float]]:
    """Repair episodes whose DB transcript_text drifted from the on-disk file.

    The date-named files in data/transcripts/ are authoritative — each is fetched
    from that date's own video, and the episode's mentions were analyzed from it. A
    few DB copies were found overwritten with a *different* episode's transcript
    (2026-02-25 / 03-12 / 04-15, root cause a one-off historical migration/backfill;
    see notes/bugs.md BUG-014). This re-syncs any episode whose DB↔file word-set
    Jaccard falls below `threshold` back to the file. Idempotent and safe to re-run;
    only the DB transcript_text is touched (mentions, prices, shards are untouched).
    """
    from db import get_connection
    conn = get_connection()

    def words(t):
        return set(re.sub(r"[^a-z0-9 ]", " ", (t or "").lower()).split())

    fixed = []
    for r in conn.execute("SELECT date, transcript_text FROM episodes ORDER BY date"):
        f = OUTPUT_DIR / f"{r['date']}_transcript.txt"
        if not f.exists():
            continue
        ft = f.read_text(errors="replace")
        dbw, ftw = words(r["transcript_text"]), words(ft)
        if not dbw or not ftw:
            continue
        j = len(dbw & ftw) / len(dbw | ftw)
        if j < threshold:
            conn.execute("UPDATE episodes SET transcript_text=?, updated_at=? WHERE date=?",
                         (ft, datetime.now().isoformat(), r["date"]))
            fixed.append((r["date"], round(j, 2)))
    conn.commit()
    conn.close()
    if fixed:
        for d, j in fixed:
            print(f"  re-synced {d} (was jaccard {j} vs file)")
        print(f"{len(fixed)} transcript(s) re-synced from data/transcripts/.")
    else:
        print("All DB transcripts already match their files — nothing to re-sync.")
    return fixed


class DuplicateEpisode(Exception):
    """Raised when a discovered episode's transcript matches one already analyzed.

    Carries `prior_date` — the date the identical transcript first ran — so the
    caller can skip re-analysis and point the operator back to that episode.
    """
    def __init__(self, prior_date: str):
        self.prior_date = prior_date
        super().__init__(f"transcript already analyzed on {prior_date}")


def _normalize_transcript(text: str) -> str:
    """Lowercased word tokens joined by single spaces — punctuation/whitespace-agnostic."""
    return " ".join(re.findall(r"\w+", (text or "").lower()))


def _find_prior_transcript_date(transcript_text: str, exclude_date: str = "") -> str | None:
    """Return the most-recent prior episode date whose transcript matches this one.

    A re-aired ("re-run") episode gets a brand-new YouTube video_id and upload
    date, but its auto-captions come from the same audio, so the transcript is
    (near-)identical to an episode we already analyzed. Detecting that lets the
    pipeline skip a pointless re-analysis and just point back to the original date.

    Matches on normalized text: exact, or — to tolerate the odd caption re-encode —
    normalized length within 2% and a >=0.97 similarity ratio. The length prefilter
    keeps the expensive ratio to the one or two real candidates.
    """
    import difflib
    from db import get_connection

    sig = _normalize_transcript(transcript_text)
    if not sig:
        return None
    n = len(sig)
    conn = get_connection()
    rows = conn.execute(
        "SELECT date, transcript_text FROM episodes "
        "WHERE transcript_text IS NOT NULL ORDER BY date DESC"
    ).fetchall()
    conn.close()
    for r in rows:
        if r["date"] == exclude_date:
            continue
        other = _normalize_transcript(r["transcript_text"])
        if not other:
            continue
        if other == sig:
            return r["date"]
        m = len(other)
        if abs(m - n) / max(n, m) <= 0.02 and \
                difflib.SequenceMatcher(None, sig, other).ratio() >= 0.97:
            return r["date"]
    return None


def _process_episode(ep: dict, args) -> dict:
    """Fetch, analyze, persist and generate artifacts for one episode.

    The shared body of both the nightly new-episode loop and the backfill step.
    Returns the summary dict the caller appends to `summaries`; raises on any
    failure so the caller decides whether to skip (new-episode loop) or just log
    (backfill). Does NOT touch `processed` or send email — those are the caller's.
    """
    video_id = ep["id"]
    print("  Fetching transcript...")
    date_str, snippets, transcript_text = fetch_transcript(video_id, ep.get("upload_date", ""))
    print(f"  Date: {date_str}  Lines: {len(snippets)}  Chars: {len(transcript_text)}")

    # A stub transcript means captions weren't ready or the fetch was truncated —
    # not a no-picks episode. Fail so it retries next run instead of being analyzed
    # and marked processed with next to no content. See MIN_TRANSCRIPT_CHARS.
    if len(transcript_text) < MIN_TRANSCRIPT_CHARS:
        raise RuntimeError(
            f"transcript is only {len(transcript_text)} chars "
            f"(< {MIN_TRANSCRIPT_CHARS}) — captions likely not ready yet; "
            "treating as a failed fetch so it retries next run"
        )

    # Re-runs: CNBC re-airs older (often "fundamentals"/teaching) episodes under a
    # fresh video_id. The transcript is identical to one we already analyzed, so
    # re-running Haiku just spends tokens to reproduce an existing episode — worse,
    # it would file the same picks under a new date. Detect the duplicate and bail
    # with the original date so the caller can skip and point back to it.
    prior_date = _find_prior_transcript_date(transcript_text, exclude_date=date_str)
    if prior_date:
        print(f"  Transcript matches {prior_date} — re-run, skipping analysis")
        raise DuplicateEpisode(prior_date)

    if args.backend == "claude-code":
        print("  Analyzing with claude CLI (Claude Code subscription)...")
        analysis = analyze_with_claude_code(date_str, transcript_text)
    else:
        print("  Analyzing with Claude Haiku...")
        analysis = analyze_with_haiku(date_str, transcript_text)
    n_stocks = len(analysis.get("stocks", []))
    n_sections = len(analysis.get("sections", []))
    print(f"  Sections: {n_sections}  Stocks: {n_stocks}")

    # A no-picks night is real: Cramer runs "teaching" / game-plan episodes with
    # sections but zero stock mentions (e.g. 2026-07-23's how-to-handle-a-selloff
    # lesson). Those flow through as a normal — if empty — episode and get their own
    # email. Only a *completely* empty analysis (no sections AND no stocks) signals a
    # broken fetch/analysis; treat that as a failure so the next run retries it.
    # Tradeoff: a model glitch that drops all stocks on a real picks episode will now
    # send an empty email and mark itself processed rather than retrying (the
    # 2026-07-17 empty-result incident that the old sections-but-no-stocks guard was
    # built for). Accepted so genuine teaching episodes stop looping as failures.
    if not n_sections and not n_stocks:
        raise RuntimeError(
            "analysis returned 0 sections and 0 stocks — "
            "treating as a failed analysis so it retries next run"
        )

    # Name↔ticker guard: catch mis-tickered calls at the moment they enter the DB,
    # while the transcript is right there. Garbles are remapped to the real keeper,
    # unverifiable or trap calls are held as '????' — so one company never fans out
    # across several bogus symbols the way it used to. Mutates `analysis` in place.
    print("  Reconciling tickers (name↔ticker guard)…")
    reviews = reconcile_ingest_tickers(analysis, date_str)
    for r in reviews:
        print(f"    • {r['detail']}")
    if not reviews:
        print("    • no corrections needed")
    # Keep the advisory Yahoo check too, now on the reconciled analysis (so it stays
    # a quiet second line of defence rather than re-flagging what the guard just fixed).
    report_ticker_flags(validate_analysis_tickers(analysis), date_str)

    print("  Updating stock_sentiments.json...")
    update_stock_sentiments(analysis, video_id=video_id)

    # Record the guard's corrections (idempotent per date) for the email + the log.
    replace_ticker_reviews(date_str, reviews)

    print("  Looking up podcast episode in RSS feed...")
    audio_url = find_podcast_episode(date_str)

    print("  Looking up Overcast episode ID...")
    overcast_episode_id = fetch_overcast_episode_id(date_str)

    upsert_episode(date=date_str, video_id=video_id, transcript_text=transcript_text,
                   overcast_episode_id=overcast_episode_id)

    if overcast_episode_id:
        link_mode = "Overcast universal links (https://overcast.fm/+ID/MM:SS)"
    elif audio_url:
        link_mode = "GitHub Pages redirect (audio URL)"
    else:
        link_mode = "YouTube fallback"
    print(f"  Links: {link_mode}")

    print("  Generating redirect pages...")
    redirect_pages = generate_redirect_pages(
        analysis, date_str, overcast_episode_id=overcast_episode_id, audio_url=audio_url)
    print(f"  Redirect pages: {len(redirect_pages)}")

    return {
        "date_str": date_str,
        "analysis": analysis,
        "audio_url": audio_url,
        "video_id": video_id,
        "redirect_pages": redirect_pages,
        "overcast_episode_id": overcast_episode_id,
    }


# The CNBC channel's /videos feed is flooded with short clips (~13 uploads/day), so
# full "Audio Only" episodes sit deep: ~3.2k entries back to reach Jan 2026, ~6k to
# reach late 2025. Discovery pulls only as deep as it must, escalating through these
# depths until the window reaches past our current oldest. The ceiling bounds a
# nightly run's cost; reaching deep-2024 history would need a larger cap or a
# different source (the podcast RSS lists every episode but gives no YouTube id).
_BACKFILL_PULL_DEPTHS = (4000, 8000, 12000)


def _channel_mm_entries(depth: int) -> list[dict]:
    """Flat channel listing → [{id, title, date}] for Mad Money episodes, newest first."""
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "playlistend": depth}
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(
            f"https://www.youtube.com/channel/{CNBC_CHANNEL_ID}/videos", download=False)
    out = []
    for entry in result.get("entries", []):
        title = entry.get("title") or ""
        if "Mad Money" not in title:
            continue
        raw = entry.get("upload_date", "")
        date = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}" if raw else _date_from_title(title)
        if date:
            out.append({"id": entry.get("id"), "title": title, "date": date})
    return out


def discover_backfill_episode(stop_date: str = BACKFILL_STOP_DATE) -> dict | None:
    """The newest not-yet-processed Mad Money episode older than our current oldest.

    Returns one episode dict {id, title, upload_date} to extend coverage back by a
    single step, or None once we've walked back to `stop_date` (inclusive), caught up
    to processed history, or run past the deepest pull. Run nightly, it reaches
    steadily further into the past, one episode at a time.
    """
    processed = load_processed()
    processed_ids = {r["video_id"] for r in processed}
    processed_dates = [r["date"] for r in processed if r.get("date")]
    if not processed_dates:
        return None
    oldest = min(processed_dates)
    if oldest <= stop_date:
        return None

    for depth in _BACKFILL_PULL_DEPTHS:
        entries = _channel_mm_entries(depth)
        cands = [{"id": e["id"], "title": e["title"], "upload_date": e["date"]}
                 for e in entries
                 if e["id"] not in processed_ids and stop_date <= e["date"] < oldest]
        if cands:
            # Newest of the older-than-oldest set: extend back exactly one per run.
            cands.sort(key=lambda e: e["upload_date"], reverse=True)
            return cands[0]
        # No candidate. If the window already reaches past `oldest`, then everything
        # older is processed or below the floor — we're genuinely done, no deeper pull.
        if entries and min(e["date"] for e in entries) < oldest:
            return None
        # Otherwise the window stopped short of `oldest`; go deeper.
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-episodes", type=int, default=5,
                        help="Max new episodes to process (default: 5) — each gets its own separate email")
    parser.add_argument("--email-mode", choices=["smtp", "mcp"], default="smtp",
                        help="Email delivery mode (default: smtp)")
    parser.add_argument("--backend", choices=["api", "claude-code"], default="claude-code",
                        help="Analysis backend: 'claude-code' shells out to the claude CLI and "
                             "uses your subscription (default); 'api' spends Haiku API credits")
    parser.add_argument("--dry-run", action="store_true",
                        help="Analyze and format but do not send email")
    parser.add_argument("--no-backfill", action="store_true",
                        help=f"Skip the nightly one-older-episode backfill "
                             f"(which walks history back toward {BACKFILL_STOP_DATE})")
    parser.add_argument("--fix-redirects", metavar="DATE",
                        help="Re-generate existing redirect pages for DATE (YYYY-MM-DD) "
                             "with correct Overcast universal links")
    parser.add_argument("--resync-transcripts", action="store_true",
                        help="Repair episodes whose DB transcript_text drifted from the "
                             "authoritative data/transcripts/ file (see BUG-014). Manual.")
    parser.add_argument("--list-unknown-tickers", action="store_true",
                        help="Regenerate notes/unknown-tickers.md — the manual-review queue of "
                             "mentions stored under a placeholder ticker (???? / ???). "
                             "Run by hand; the nightly pipeline does not do this for you")
    parser.add_argument("--check-ticker-names", action="store_true",
                        help="Regenerate notes/ticker-name-mismatches.md — every ticker whose stored "
                             "company disagrees with Yahoo Finance. Run by hand; the nightly pipeline "
                             "checks only the episode it just analyzed")
    parser.add_argument("--backfill-prices", action="store_true",
                        help="Fetch closing prices for all mentions missing them in stock_sentiments.json")
    parser.add_argument("--tickers", metavar="TICKER1,TICKER2",
                        help="With --backfill-prices: comma-separated tickers to force-refresh "
                             "even when a closing price already exists (use after ticker corrections)")
    parser.add_argument("--rebuild-shards", action="store_true",
                        help="Rebuild all per-ticker JSON shards in docs/data/ from stock_sentiments.json")
    parser.add_argument("--earnings-updates", action="store_true",
                        help="Detect holdings that reported earnings recently and summarize each "
                             "into 3 bullets (stored for the next email's Quarterly Earnings section). "
                             "The nightly run does this automatically; this forces it now.")
    parser.add_argument("--update-prices", action="store_true",
                        help="Fetch/refresh daily price history files for all active tickers in docs/data/")
    parser.add_argument("--refresh-prices", action="store_true",
                        help="Refresh the latest close for every valid ticker (batched Yahoo) and "
                             "rewrite docs/data/latest_prices.json — the site header's price fallback")
    parser.add_argument("--reconcile-prices", action="store_true",
                        help="Snap mention closing prices to the split-adjusted daily close "
                             "(BUG-015) and rebuild shards. Runs automatically every "
                             f"{RECONCILE_EVERY_DAYS} days on the nightly run.")
    parser.add_argument("--fetch-sectors", action="store_true",
                        help="Batch-fetch sector/style from Yahoo Finance for all tickers and rebuild shards")
    parser.add_argument("--mark-fundamentals", metavar="DATE[,DATE,...]",
                        help="Mark one or more episode dates as fundamentals (comma-separated YYYY-MM-DD). "
                             "Their mentions will be excluded from shards and analytics after --rebuild-shards.")
    args = parser.parse_args()

    age = _cookie_age_days()
    if age is not None:
        if age > 60:
            print(f"\n⚠️  WARNING: YouTube cookie file is {age} days old — refresh soon or the pipeline may fail.\n")
        else:
            print(f"  YouTube cookie file age: {age} days")

    if args.fix_redirects:
        fix_redirect_pages(args.fix_redirects)
        return

    if args.resync_transcripts:
        resync_transcripts()
        return

    if args.list_unknown_tickers:
        build_unknown_ticker_report()
        return

    if args.check_ticker_names:
        build_name_mismatch_report()
        return

    if args.rebuild_shards:
        rebuild_ticker_shards()
        return

    if args.earnings_updates:
        run_earnings_updates()
        ready = get_unemailed_earnings()
        print(f"\n{len(ready)} earnings summary(ies) ready and awaiting the next email:")
        for r in ready:
            try:
                bl = json.loads(r["bullets"] or "[]")
            except (json.JSONDecodeError, TypeError):
                bl = []
            print(f"\n  {r['ticker']} · {r.get('company') or ''} — "
                  f"{r.get('fiscal_period') or '?'}, reported {r['report_date']}")
            for b in bl:
                print(f"    • {b}")
        return

    if args.update_prices:
        update_all_prices()
        return

    if args.refresh_prices:
        refresh_latest_prices()
        _write_latest_prices_json()
        return

    if args.reconcile_prices:
        fixed = reconcile_mention_prices()
        if fixed:
            print(f"Reconciled {len(fixed)} mention price(s) to the daily close:")
            for f in fixed:
                print(f"  {f['ticker']:6} {f['date']}  {f['old']} → {f['new']}")
            rebuild_ticker_shards()
        else:
            print("No mention prices drifted from the daily close — nothing to fix.")
        _mark_reconciled()
        return

    if args.fetch_sectors:
        fetch_all_sectors()
        return

    if args.backfill_prices:
        tickers = [t.strip() for t in args.tickers.split(",")] if args.tickers else None
        backfill_prices(tickers=tickers)
        return

    if args.mark_fundamentals:
        dates = [d.strip() for d in args.mark_fundamentals.split(",")]
        from db import get_connection as _get_conn
        conn = _get_conn()
        updated = 0
        for date in dates:
            result = conn.execute(
                "UPDATE episodes SET is_fundamentals=1 WHERE date=?", (date,)
            )
            if result.rowcount:
                print(f"  Marked {date} as fundamentals.")
                updated += 1
            else:
                print(f"  WARNING: no episode found for {date} — skipping.")
        conn.commit()
        conn.close()
        if updated:
            print(f"\n{updated} episode(s) marked. Run --rebuild-shards to update the site.")
        return

    episodes = discover_new_episodes(args.max_episodes)
    if not episodes:
        print("No new episodes found.")
        return

    print(f"Found {len(episodes)} new episode(s):")
    for ep in episodes:
        print(f"  {ep['id']} — {ep['title']}")

    summaries = []
    failures: list[dict] = []
    reruns: list[dict] = []
    processed = load_processed()

    for ep in episodes:
        video_id = ep["id"]
        print(f"\n── Processing {video_id} ──")
        try:
            summary = _process_episode(ep, args)
        except DuplicateEpisode as dup:
            # A re-aired episode: no new analysis, but mark it processed so it
            # doesn't re-discover every night, and note it for the re-run email.
            print(f"  Skipping {video_id}: re-run of {dup.prior_date}")
            reruns.append({
                "video_id": video_id,
                "title": ep.get("title", ""),
                "prior_date": dup.prior_date,
            })
            processed.append({"video_id": video_id, "date": dup.prior_date})
            continue
        except Exception as e:
            # Don't let one bad episode (e.g. captions not ready yet) block the
            # rest of the queue — skip it and leave it unprocessed for next run.
            print(f"  Skipping {video_id}: {e}")
            # str(e) can be empty (the claude CLI failed this way on 2026-07-21,
            # printing a bare "rc=1" with no detail), so fall back to the type name
            # rather than mailing a blank cell.
            failures.append({
                "video_id": video_id,
                "title": ep.get("title", ""),
                "error": str(e).strip() or f"{type(e).__name__} (no message)",
            })
            continue
        summaries.append(summary)
        processed.append({"video_id": video_id, "date": summary["date_str"]})

    # ── Backfill one older episode per run, walking back toward BACKFILL_STOP_DATE.
    # Only when tonight already has a real episode (so its one-line note has an email
    # to ride on) and never on a dry run. A failure here must not sink the night.
    backfill_note = None
    backfill_summary = None
    if summaries and not args.dry_run and not args.no_backfill:
        bf = discover_backfill_episode()
        if bf is None:
            print(f"\nBackfill: nothing older to fetch (reached {BACKFILL_STOP_DATE} "
                  "or none in the channel's recent listing).")
        else:
            print(f"\n── Backfilling older episode {bf['id']} ({bf['upload_date']}) ──")
            try:
                backfill_summary = _process_episode(bf, args)
                processed.append({"video_id": bf["id"], "date": backfill_summary["date_str"]})
                n = len(backfill_summary["analysis"].get("stocks", []))
                backfill_note = (backfill_summary["date_str"], n)
            except DuplicateEpisode as dup:
                print(f"  Backfill skipped: re-run of {dup.prior_date}")
                reruns.append({
                    "video_id": bf["id"],
                    "title": bf.get("title", ""),
                    "prior_date": dup.prior_date,
                })
                processed.append({"video_id": bf["id"], "date": dup.prior_date})
            except Exception as e:
                print(f"  Backfill skipped: {e}")

    # A re-aired episode carries no new picks; email a short note pointing back to
    # the date it originally ran (its email + the site's Episodes tab hold the
    # analysis) so a re-run night isn't mistaken for a missed one.
    if reruns and not args.dry_run:
        try:
            send_rerun_notice(reruns, mode=args.email_mode)
        except Exception as e:
            print(f"  Could not send re-run notice: {e}")

    if not summaries:
        if not args.dry_run:
            save_processed(processed)   # record re-runs + failures so neither re-discovers
            # A run that discovered only re-runs is a *success* — nothing broke,
            # the note already went out. Only genuine failures warrant the failure
            # notice and the non-zero exit that flags the night as failed.
            if failures:
                print("\nNo episodes processed successfully — every one failed.")
                try:
                    send_failure_notice(failures, mode=args.email_mode)
                except Exception as e:
                    print(f"  Could not send failure notice: {e}")
                sys.exit(1)
            print("\nNo new episodes — discovered only re-run(s)." if reruns
                  else "\nNo episodes processed successfully — nothing to email.")
        return

    # The backfilled episode publishes and archives exactly like a new one — it just
    # gets no email of its own (only the one-line note on tonight's).
    archive_set = summaries + ([backfill_summary] if backfill_summary else [])
    dates = [s["date_str"] for s in archive_set]

    # Refresh every valid ticker's latest close so the site header shows a current
    # price (not just the tickers mentioned tonight). Batched, so it's a light Yahoo
    # hit; written to the single latest_prices.json the header reads. Best-effort —
    # a rate-limited night just leaves yesterday's file in place.
    if not args.dry_run:
        print("\nRefreshing latest prices for all tickers…")
        try:
            refresh_latest_prices()
            _write_latest_prices_json()
        except Exception as e:
            print(f"  Price refresh skipped: {e}")

    # Every ~2 weeks, reconcile mention prices against the split-adjusted daily
    # close and rebuild shards (BUG-015 option 3). daily_prices is refetched
    # split-adjusted nightly, so this is what carries a split through to the stored
    # mention prices that feed the triangles and backtests. Best-effort and gated on
    # a marker file so it runs on one night per fortnight; the rebuilt shards ride
    # out on the same commit_and_push below.
    if not args.dry_run and _reconcile_due():
        print(f"\nBi-weekly price reconciliation (every {RECONCILE_EVERY_DAYS}d)…")
        try:
            fixed = reconcile_mention_prices()
            if fixed:
                print(f"  Corrected {len(fixed)} mention price(s); rebuilding shards…")
                rebuild_ticker_shards()
            else:
                print("  No drift found.")
            _mark_reconciled()
        except Exception as e:
            print(f"  Reconciliation skipped: {e}")

    # Push redirect pages to GitHub Pages (needed before email so links are live)
    if not args.dry_run:
        print("\nPushing redirect pages to GitHub...")
        commit_and_push(dates)

    # Archive one HTML summary per episode date (no holdings highlighting, no charts needed)
    SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
    for ep_summary in archive_set:
        # all_stocks=True: the archive is the permanent full record of the episode,
        # not a per-recipient email.
        ep_html, _ = build_email_html([ep_summary], highlight_tickers=set(), all_stocks=True)
        arc = SUMMARIES_DIR / f"{ep_summary['date_str']}_summary.html"
        arc.write_text(ep_html)
        print(f"  Archived summary → {arc.name}")

    # The backfill note rides on the newest episode's email only.
    newest_date = max(s["date_str"] for s in summaries)

    # Ticker-guard corrections ride on the newest email too: tonight's plus any
    # earlier-dated ones not yet reported. Built once; marked emailed after it sends.
    review_rows = get_unemailed_reviews()
    reviews_html = _render_ticker_reviews_html(review_rows, newest_date)

    # Quarterly earnings: detect holdings that reported since the last email and
    # summarize each into three bullets, then lead the newest email with them. Fully
    # guarded — a Yahoo/SEC hiccup or a summary miss must never block the episode email
    # (failed reports just retry on later nights, up to EARNINGS_MAX_ATTEMPTS).
    try:
        run_earnings_updates()
    except Exception as e:
        print(f"  Earnings updates skipped ({type(e).__name__}: {e})")
    earnings_rows = get_unemailed_earnings()
    earnings_html = _render_earnings_html(earnings_rows)

    # One email per episode — if we fell behind a day or two, this sends several
    # separate emails in one run rather than bundling multiple episodes together.
    for ep_summary in summaries:
        date_str = ep_summary["date_str"]
        n_stocks = len(ep_summary["analysis"].get("stocks", []))
        dt = datetime.fromisoformat(date_str)
        picks_label = f"{n_stocks} stocks" if n_stocks else "teaching episode (no picks)"
        subject = f"Mad Money — {dt.strftime('%a %b %-d')} · {picks_label}"

        ep_tickers = {s.get("ticker", "").upper() for s in ep_summary["analysis"].get("stocks", [])}
        brother_hits = ep_tickers & BROTHER_TICKERS

        # Only the newest email carries the backfill note, ticker-guard fixes, and the
        # quarterly-earnings section (which leads the email, above the episode summary).
        note = backfill_note if date_str == newest_date else None
        rv = reviews_html if date_str == newest_date else ""
        eh = earnings_html if date_str == newest_date else ""

        def _footer(h):
            return _inject_earnings(
                _inject_ticker_reviews(_inject_backfill_note(h, note), rv), eh)

        if args.dry_run:
            # base64 so the standalone preview file is viewable in a browser
            html, _ = build_email_html([ep_summary], embed_charts="base64")
            html = _footer(html)
            EMAIL_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            out = EMAIL_PREVIEW_DIR / f"{date_str}_email_preview.html"
            out.write_text(html)
            print(f"\nDry run — email preview saved to {out}")
            if brother_hits:
                bro_html, _ = build_email_html([ep_summary], highlight_tickers=BROTHER_TICKERS, embed_charts="base64")
                bro_out = EMAIL_PREVIEW_DIR / f"{date_str}_email_preview_brother.html"
                bro_out.write_text(_footer(bro_html))
                print(f"Brother preview saved to {bro_out} (hits: {', '.join(sorted(brother_hits))})")
        else:
            # cid: attachments render more reliably than inline base64 in most email clients
            html, chart_attachments = build_email_html([ep_summary], embed_charts="cid")
            html = _footer(html)
            print(f"\nSending email: {subject}")
            send_email(html, subject, mode=args.email_mode, chart_attachments=chart_attachments)
            if brother_hits:
                print(f"  Brother's tickers mentioned: {', '.join(sorted(brother_hits))} — sending copy to {BROTHER_TO}")
                bro_html, bro_charts = build_email_html([ep_summary], highlight_tickers=BROTHER_TICKERS, embed_charts="cid")
                send_email(_footer(bro_html), subject,
                           mode=args.email_mode, recipient=BROTHER_TO, chart_attachments=bro_charts)
            # Mark the guard's corrections reported once the newest email has gone out,
            # so they're never flagged to the reader twice.
            if date_str == newest_date and review_rows:
                mark_reviews_emailed([r["id"] for r in review_rows])
                print(f"  Reported {len(review_rows)} ticker correction(s) in this email.")
            if date_str == newest_date and earnings_rows:
                mark_earnings_emailed([r["id"] for r in earnings_rows])
                print(f"  Reported {len(earnings_rows)} quarterly earnings update(s) in this email.")

    # Dry runs must not mark episodes as processed — no email was actually sent,
    # so a real run later should still discover and send for these dates.
    if not args.dry_run:
        save_processed(processed)
        # Refresh the maintained corrections log (now that this run's reviews are marked
        # emailed) so it rides out on the commit below with current "Reported?" status.
        write_ticker_corrections_log()
        # save_processed() writes processed_episodes.json under data/ *after* the redirect
        # push above, so a second commit is needed to capture it. Without this, the file
        # lags git by exactly one run — each night commits the *previous* night's IDs but
        # not its own, so a fresh clone or the CI fallback re-discovers and re-processes the
        # episodes we just handled (idempotent, but wasteful and re-sends email).
        # Kept *after* the email on purpose: an email failure crashes before this, leaving
        # the episode unmarked (and uncommitted) for a clean retry on the next run. The first
        # push already made the redirect links live before the email, so this only carries
        # the processed-episode bookkeeping. (data/summaries/ is gitignored, so it never lagged.)
        commit_and_push(dates, msg=f"Mad Money {dates[0]}: mark episodes processed")
    print("\nDone.")


if __name__ == "__main__":
    main()
