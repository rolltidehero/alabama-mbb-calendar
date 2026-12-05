#!/usr/bin/env python3
"""
Alabama Men's Basketball 2026-27 Live Calendar & YouTube Link Updater
=====================================================================
Single-script automation that:
  1. Fetches the official 2026-27 schedule from rolltide.com (__NUXT_DATA__ JSON).
  2. Parses every game (exhibitions, regular season, SEC Tournament, and any
     newly added postseason games) with TV networks, tip-off times, venues,
     and final results.
  3. Searches YouTube automatically (no API key required):
       - When a game is about to begin or live (-30 min to +3 hrs from tip-off):
         searches YouTube's Live filter for an active stream and attaches the
         direct YouTube watch URL to the calendar event.
       - For completed games: finds official/full-game highlight videos on
         YouTube and caches the direct URL.
       - For future games not yet tipped off: attaches a one-click YouTube Live
         search link that upgrades automatically to a direct watch URL at tip-off.
  4. Compares against the previous snapshot (docs/schedule_state.json) to detect
     confirmed TV channels, tip-off time updates, SEC Tournament bracket
     announcements, new YouTube links, and final scores.
  5. Writes:
       - docs/alabama-mbb-2026-27.ics  (RFC 5545 calendar for auto-sync)
       - docs/index.html               (GitHub Pages landing + live schedule)
       - docs/schedule_state.json      (state snapshot & change log)
       - Alabama_MBB_2026-27.md        (Markdown schedule table)

Usage:
  python3 update_calendar.py                 # Full sync (schedule + YouTube)
  python3 update_calendar.py --gameday-only  # Fast check: runs only if a game is
                                             # starting/live or just finished
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SCHEDULE_URL = "https://rolltide.com/sports/mens-basketball/schedule"
REPO_OWNER = "rolltidehero"
REPO_NAME = "alabama-mbb-calendar"
PAGES_BASE_URL = f"https://{REPO_OWNER}.github.io/{REPO_NAME}"
ICS_FILENAME = "alabama-mbb-2026-27.ics"
ICS_PUBLIC_URL = f"{PAGES_BASE_URL}/{ICS_FILENAME}"
WEBCAL_URL = ICS_PUBLIC_URL.replace("https://", "webcal://", 1)

ROOT_DIR = Path(__file__).resolve().parent
DOCS_DIR = ROOT_DIR / "docs"
ICS_PATH = DOCS_DIR / ICS_FILENAME
HTML_PATH = DOCS_DIR / "index.html"
STATE_PATH = DOCS_DIR / "schedule_state.json"
ALERT_PATH = DOCS_DIR / "latest_alert.md"
MD_PATH = ROOT_DIR / "Alabama_MBB_2026-27.md"

# Change prefixes that trigger an immediate notification alert
ALERT_PREFIXES = (
    "[TV Updated]",
    "[Time Updated]",
    "[SEC Tournament]",
    "[YouTube LIVE]",
)

HTTP_TIMEOUT_SECONDS = 25
HTTP_MAX_RETRIES = 3
DEFAULT_GAME_DURATION_HOURS = 2

# Preferred channels for played-game highlights/replays (higher score wins)
PREFERRED_YT_CHANNELS = {
    "espn": 30,
    "alabama crimson tide": 35,
    "sec network": 30,
    "acc digital network": 25,
    "roll tide rewind": 20,
    "auburntigers": 20,
    "march madness": 25,
    "fox54 news huntsville": 10,
}

# Progress tracking steps
STEPS = [
    "Fetch official schedule page from rolltide.com",
    "Decode embedded Nuxt schedule JSON payload",
    "Normalize games, TV networks, times, and SEC Tournament entries",
    "Search YouTube for live streams (at tip-off) and game highlight videos",
    "Compare with previous snapshot to detect TV/time/bracket/YouTube updates",
    "Generate RFC 5545 iCalendar (.ics) file with YouTube links",
    "Generate GitHub Pages landing page (docs/index.html) and Markdown table",
    "Save updated state snapshot (docs/schedule_state.json)",
    "Dispatch notification alerts for TV, tip-off time, or live stream updates",
]


# ---------------------------------------------------------------------------
# Progress & Logging Helpers
# ---------------------------------------------------------------------------
def log_step_start(step_index: int) -> None:
    """Print detailed progress: completed steps, current step, remaining steps."""
    total = len(STEPS)
    completed = STEPS[:step_index]
    current = STEPS[step_index]
    remaining = STEPS[step_index + 1 :]

    print("\n" + "=" * 72)
    print(f"[PROGRESS] Step {step_index + 1}/{total} IN PROGRESS: {current}")
    print(f"  Completed ({len(completed)}): {', '.join(completed) if completed else 'None'}")
    print(f"  Remaining ({len(remaining)}): {', '.join(remaining) if remaining else 'None'}")
    print("=" * 72)


def log_info(message: str) -> None:
    print(f"  [INFO] {message}")


def log_warn(message: str) -> None:
    print(f"  [WARN] {message}", file=sys.stderr)


def log_error(message: str) -> None:
    print(f"  [ERROR] {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Timezone Helper
# ---------------------------------------------------------------------------
def get_central_tz(dt_naive: datetime | None = None) -> timezone:
    """Return Central Time offset (CDT UTC-5 Mar-Oct, CST UTC-6 Nov-Feb)."""
    month = (dt_naive or datetime.now(timezone.utc)).month
    return timezone(timedelta(hours=-5 if 3 <= month <= 10 else -6))


def game_window_status(game: dict[str, Any], now_utc: datetime) -> str:
    """Classify a game relative to now: 'live_window', 'postgame_window', 'past', or 'future'."""
    if game.get("all_day"):
        return "future"
    try:
        start_naive = datetime.fromisoformat(game["date_iso"])
    except ValueError:
        return "future"
    start_aware = start_naive.replace(tzinfo=get_central_tz(start_naive)).astimezone(timezone.utc)
    delta_min = (now_utc - start_aware).total_seconds() / 60.0
    if -30 <= delta_min <= 180:
        return "live_window"
    if 180 < delta_min <= 480:
        return "postgame_window"
    if delta_min > 480:
        return "past"
    return "future"


# ---------------------------------------------------------------------------
# Step 1: Fetch Schedule HTML with Retry & Error Handling
# ---------------------------------------------------------------------------
def http_get_text(url: str, min_bytes: int = 1000) -> str:
    """Download a web page with retries and clear diagnostics."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last_error: Exception | None = None
    for attempt in range(1, HTTP_MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"Unexpected HTTP status {status}")
                body = resp.read().decode("utf-8", errors="replace")
                if len(body) < min_bytes:
                    raise RuntimeError(
                        f"Response unexpectedly short ({len(body)} bytes)."
                    )
                return body
        except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            last_error = exc
            if attempt < HTTP_MAX_RETRIES:
                time.sleep(attempt * 2)

    raise RuntimeError(f"Failed to fetch {url} after {HTTP_MAX_RETRIES} attempts: {last_error}")


# ---------------------------------------------------------------------------
# Step 2: Decode Nuxt 3 __NUXT_DATA__ Payload
# ---------------------------------------------------------------------------
def extract_nuxt_games(page_html: str) -> list[dict[str, Any]]:
    """Extract and dereference game objects from Sidearm Nextgen __NUXT_DATA__."""
    match = re.search(
        r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>',
        page_html,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        raise ValueError(
            "Could not locate <script id='__NUXT_DATA__'> in schedule HTML. "
            "rolltide.com may have changed its page structure."
        )

    try:
        raw_table = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse __NUXT_DATA__ JSON: {exc}") from exc

    if not isinstance(raw_table, list) or not raw_table:
        raise ValueError("__NUXT_DATA__ payload is not a non-empty JSON list.")

    memo: dict[int, Any] = {}

    def resolve(idx: int, depth: int = 0) -> Any:
        if depth > 25:
            return None
        if idx in memo:
            return memo[idx]
        if not (0 <= idx < len(raw_table)):
            return None
        val = raw_table[idx]
        if isinstance(val, list):
            if (
                len(val) == 2
                and isinstance(val[0], str)
                and val[0] in ("ShallowReactive", "Reactive", "Ref", "ShallowRef")
                and isinstance(val[1], int)
            ):
                resolved = resolve(val[1], depth + 1)
            else:
                resolved = [
                    resolve(item, depth + 1) if isinstance(item, int) else item
                    for item in val
                ]
        elif isinstance(val, dict):
            resolved = {
                k: (resolve(v, depth + 1) if isinstance(v, int) else v)
                for k, v in val.items()
            }
        else:
            resolved = val
        memo[idx] = resolved
        return resolved

    games: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for i, item in enumerate(raw_table):
        if (
            isinstance(item, dict)
            and "opponent" in item
            and "game_state" in item
            and "media" in item
        ):
            game_obj = resolve(i)
            gid = game_obj.get("id")
            if gid is not None and gid not in seen_ids:
                seen_ids.add(gid)
                games.append(game_obj)

    if not games:
        raise ValueError("No game objects found inside __NUXT_DATA__ payload.")

    log_info(f"Decoded {len(games)} unique game records from __NUXT_DATA__.")
    return games


# ---------------------------------------------------------------------------
# Step 3: Normalize Game Records
# ---------------------------------------------------------------------------
def clean_tv_label(raw_tv: str | None) -> str:
    """Normalize TV channel labels into clear human-readable strings."""
    tv = (raw_tv or "").strip()
    if not tv:
        return "TV TBD"
    replacements = {
        "ESPN/2": "ESPN or ESPN2",
        "ESPN2/U": "ESPN2 or ESPNU",
        "ESPN/2/U": "ESPN, ESPN2, or ESPNU",
        "SECN": "SEC Network",
        "SECN+": "SEC Network+",
    }
    return replacements.get(tv, tv)


def is_tv_pending(tv_raw: str | None, played: bool) -> bool:
    if played:
        return False
    val = (tv_raw or "").strip().upper()
    return not val or "TBD" in val or "TBA" in val or "/" in val or " OR " in val


def is_time_pending(time_str: str | None, tbd_flag: bool, played: bool) -> bool:
    if played:
        return False
    val = (time_str or "").strip().upper()
    return tbd_flag or not val or "TBD" in val or "TBA" in val or "/" in val


def normalize_games(raw_games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert raw Sidearm game dicts into clean, sorted calendar records."""
    normalized: list[dict[str, Any]] = []

    for g in raw_games:
        gid = str(g.get("id"))
        date_iso = (g.get("date") or "").strip()
        enddate_iso = (g.get("enddate") or "").strip() or None
        time_display = re.sub(r"\s+", " ", (g.get("time") or "").strip()) or "TBD"
        tbd_flag = bool(g.get("tbd"))

        opp_obj = g.get("opponent") if isinstance(g.get("opponent"), dict) else {}
        opp_name = (opp_obj.get("title") or "TBD Opponent").strip()
        opp_rank = opp_obj.get("ranking")
        if opp_rank and not opp_name.startswith("#"):
            opp_name = f"#{opp_rank} {opp_name}"

        loc_indicator = (g.get("location_indicator") or "").strip().upper()
        at_vs = (g.get("at_vs") or "vs").strip().lower()
        if loc_indicator == "A" or at_vs == "at":
            matchup = f"at {opp_name}"
            site_type = "Away"
        elif loc_indicator == "N":
            matchup = f"vs {opp_name}"
            site_type = "Neutral"
        else:
            matchup = opp_name
            site_type = "Home"

        location = (g.get("location") or "TBD").strip()
        facility_obj = g.get("facility") if isinstance(g.get("facility"), dict) else {}
        facility = (facility_obj.get("title") or "").strip()

        tourn_obj = g.get("tournament") if isinstance(g.get("tournament"), dict) else {}
        tournament = (tourn_obj.get("title") or "").strip()

        media_obj = g.get("media") if isinstance(g.get("media"), dict) else {}
        tv_raw = (media_obj.get("tv") or "").strip()

        res_obj = g.get("result") if isinstance(g.get("result"), dict) else {}
        res_status = (res_obj.get("status") or "").strip()
        team_score = res_obj.get("team_score")
        opp_score = res_obj.get("opponent_score")
        played = bool(res_status and team_score is not None and opp_score is not None)
        result_str = f"{res_status} {team_score}-{opp_score}" if played else ""

        if not tv_raw and played:
            tv_clean = "Not televised"
        else:
            tv_clean = clean_tv_label(tv_raw)

        is_exhibition = date_iso.startswith("2026-10-") or str(g.get("type") or "").upper() == "E"
        matchup_display = (
            f"{matchup} (Exh.)" if (is_exhibition and "(Exh.)" not in matchup) else matchup
        )

        is_sec_tournament = (
            "SEC Tournament" in opp_name or "SEC Tournament" in tournament
        )
        is_postseason = (
            is_sec_tournament
            or "NCAA" in tournament.upper()
            or "NIT" in tournament.upper()
        )

        try:
            start_dt = datetime.fromisoformat(date_iso)
        except ValueError as exc:
            log_warn(f"Skipping game {gid} due to unparseable date '{date_iso}': {exc}")
            continue

        all_day = tbd_flag or time_display.upper() in ("TBD", "TBA")
        end_date_only: str | None = None
        if all_day:
            if enddate_iso:
                try:
                    end_dt = datetime.fromisoformat(enddate_iso)
                    end_date_only = (end_dt.date() + timedelta(days=1)).strftime("%Y%m%d")
                except ValueError:
                    end_date_only = (start_dt.date() + timedelta(days=1)).strftime("%Y%m%d")
            else:
                end_date_only = (start_dt.date() + timedelta(days=1)).strftime("%Y%m%d")

        normalized.append(
            {
                "id": gid,
                "date_iso": date_iso,
                "enddate_iso": enddate_iso,
                "start_date": start_dt.strftime("%Y-%m-%d"),
                "all_day": all_day,
                "end_date_exclusive": end_date_only,
                "time_display": time_display,
                "time_pending": is_time_pending(time_display, tbd_flag, played),
                "opponent": opp_name,
                "matchup": matchup_display,
                "site_type": site_type,
                "location": location,
                "facility": facility,
                "tournament": tournament,
                "conference": bool(g.get("conference")),
                "is_exhibition": is_exhibition,
                "is_sec_tournament": is_sec_tournament,
                "is_postseason": is_postseason,
                "tv_raw": tv_raw,
                "tv": tv_clean,
                "tv_pending": is_tv_pending(tv_raw, played),
                "played": played,
                "result": result_str,
                "youtube_url": "",
                "youtube_title": "",
                "youtube_type": "",
            }
        )

    normalized.sort(key=lambda x: (x["date_iso"], x["id"]))
    sec_t_count = sum(1 for x in normalized if x["is_sec_tournament"])
    pending_tv = sum(1 for x in normalized if x["tv_pending"])
    pending_time = sum(1 for x in normalized if x["time_pending"])
    log_info(
        f"Normalized {len(normalized)} games "
        f"({sec_t_count} SEC Tournament entries, {pending_tv} pending TV, {pending_time} pending time)."
    )
    return normalized


# ---------------------------------------------------------------------------
# Step 4: YouTube Video & Tip-Off Live Stream Lookup
# ---------------------------------------------------------------------------
def clean_opponent_for_search(opponent: str) -> str:
    """Strip rankings like '#17 ' from opponent name for cleaner YouTube queries."""
    return re.sub(r"^#\d+\s+", "", opponent).strip()


def build_youtube_live_search_url(opponent: str) -> str:
    """Direct YouTube Live-filtered search URL using 'Alabama vs [opponent] live'."""
    opp = clean_opponent_for_search(opponent)
    query = f"Alabama vs {opp} live"
    return (
        "https://www.youtube.com/results?"
        + urllib.parse.urlencode({"search_query": query})
        + "&sp=EgJAAQ%253D%253D"
    )


def search_youtube(query: str, live_only: bool = False) -> list[dict[str, Any]]:
    """Query YouTube search HTML and extract video items from ytInitialData."""
    params = {"search_query": query}
    url = "https://www.youtube.com/results?" + urllib.parse.urlencode(params)
    if live_only:
        url += "&sp=EgJAAQ%253D%253D"

    try:
        page = http_get_text(url, min_bytes=5000)
    except RuntimeError as exc:
        log_warn(f"YouTube search failed for '{query}': {exc}")
        return []

    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});</script>", page)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []

    results: list[dict[str, Any]] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "videoRenderer" in obj:
                vr = obj["videoRenderer"]
                vid = vr.get("videoId")
                title = "".join(r.get("text", "") for r in vr.get("title", {}).get("runs", []))
                chan = "".join(r.get("text", "") for r in vr.get("ownerText", {}).get("runs", []))
                pub = vr.get("publishedTimeText", {}).get("simpleText", "")
                badges = [
                    b.get("metadataBadgeRenderer", {}).get("label", "")
                    for b in vr.get("badges", [])
                ]
                is_live = any("LIVE" in b.upper() for b in badges) or not pub
                if vid and title:
                    results.append(
                        {
                            "id": vid,
                            "title": title,
                            "channel": chan,
                            "published": pub,
                            "is_live": is_live,
                            "url": f"https://www.youtube.com/watch?v={vid}",
                        }
                    )
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    walk(data)
    return results[:10]


def pick_best_youtube_video(
    candidates: list[dict[str, Any]],
    opponent: str,
    game_year: str,
    want_live: bool,
    is_sec_tournament: bool = False,
    used_video_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Score YouTube candidates to find the best match for this specific 2026-27 game."""
    opp_clean = clean_opponent_for_search(opponent).lower()
    opp_tokens = [t for t in re.split(r"[^a-z0-9]+", opp_clean) if len(t) >= 3]
    used = used_video_ids or set()

    best: tuple[int, dict[str, Any]] | None = None
    for c in candidates:
        if c["id"] in used:
            continue
        title_l = c["title"].lower()
        chan_l = c["channel"].lower()
        pub_l = c["published"].lower()

        # Must reference Alabama (or Crimson Tide) and at least one key opponent token
        if "alabama" not in title_l and "crimson tide" not in title_l:
            continue
        if opp_tokens and not any(tok in title_l for tok in opp_tokens):
            continue
        # Avoid matching an old SEC Tournament game for a regular-season/exhibition matchup
        if not is_sec_tournament and "sec tournament" in title_l:
            continue
        # Exclude non-basketball sports and non-game videos (press conferences, previews, podcasts, reactions)
        if any(
            bad in title_l
            for bad in (
                "women",
                "football",
                "softball",
                "baseball",
                "press conference",
                "postgame",
                "pregame",
                "preview",
                "prediction",
                "podcast",
                "reaction",
                "reacts",
                "interview",
                "recap show",
            )
        ):
            continue
        # Strictly require live stream when want_live=True, or highlights/replay/full game when want_live=False
        if want_live:
            if not c["is_live"]:
                continue
        else:
            if not any(
                kw in title_l
                for kw in ("highlight", "full game", "replay", "condensed game", "full match")
            ):
                continue
        # Exclude old seasons (e.g., 2024, 2025, 'years ago', or >5 months ago)
        if "year" in pub_l:
            continue
        m_months = re.search(r"(\d+)\s+month", pub_l)
        if m_months and int(m_months.group(1)) >= 5:
            continue
        if any(old_yr in title_l for old_yr in ("2022", "2023", "2024", "2025")):
            if game_year not in title_l:
                continue

        score = 10
        if want_live and c["is_live"]:
            score += 40
        if game_year in title_l:
            score += 15
        if any(kw in title_l for kw in ("highlight", "full game", "replay", "condensed game")):
            score += 12
        for pref_chan, bonus in PREFERRED_YT_CHANNELS.items():
            if pref_chan in chan_l:
                score += bonus
                break

        if best is None or score > best[0]:
            best = (score, c)

    return best[1] if best else None


def enrich_games_with_youtube(
    games: list[dict[str, Any]],
    prev_state: dict[str, Any],
    now_utc: datetime,
) -> None:
    """Attach direct YouTube live/highlight links or live-search links to every game."""
    prev_by_id = {g["id"]: g for g in prev_state.get("games", []) if "id" in g}
    used_video_ids: set[str] = set()
    direct_count = 0
    live_count = 0

    for g in games:
        gid = g["id"]
        opp_clean = clean_opponent_for_search(g["opponent"])
        start_dt = datetime.fromisoformat(g["date_iso"])
        game_year = str(start_dt.year)
        month_name = start_dt.strftime("%B")
        day_num = start_dt.day
        win_status = game_window_status(g, now_utc)
        old = prev_by_id.get(gid, {})

        # 1. Game is starting or live right now -> search YouTube Live streams!
        if win_status == "live_window":
            q_live = f"Alabama vs {opp_clean} live"
            log_info(f"Checking YouTube LIVE for tip-off: {g['matchup']}...")
            live_hits = search_youtube(q_live, live_only=True)
            best_live = pick_best_youtube_video(
                live_hits,
                g["opponent"],
                game_year,
                want_live=True,
                is_sec_tournament=g["is_sec_tournament"],
                used_video_ids=used_video_ids,
            )
            if best_live:
                used_video_ids.add(best_live["id"])
                g["youtube_url"] = best_live["url"]
                g["youtube_title"] = f"LIVE: {best_live['title']} ({best_live['channel']})"
                g["youtube_type"] = "live"
                live_count += 1
                direct_count += 1
                continue

        # 2. Game already played (or just ended) -> reuse cached direct highlight URL or search YouTube
        if g["played"] or win_status == "postgame_window":
            if old.get("youtube_type") == "highlights" and old.get("youtube_url", "").startswith(
                "https://www.youtube.com/watch?v="
            ):
                vid_m = re.search(r"v=([^&]+)", old["youtube_url"])
                if vid_m:
                    used_video_ids.add(vid_m.group(1))
                g["youtube_url"] = old["youtube_url"]
                g["youtube_title"] = old.get("youtube_title", "Game Highlights on YouTube")
                g["youtube_type"] = "highlights"
                direct_count += 1
                continue

            exh_kw = " exhibition" if g["is_exhibition"] else ""
            q_hl = f"Alabama vs {opp_clean} basketball{exh_kw} highlights {month_name} {day_num} {game_year}"
            hits = search_youtube(q_hl, live_only=False)
            best_hl = pick_best_youtube_video(
                hits,
                g["opponent"],
                game_year,
                want_live=False,
                is_sec_tournament=g["is_sec_tournament"],
                used_video_ids=used_video_ids,
            )
            if best_hl:
                used_video_ids.add(best_hl["id"])
                g["youtube_url"] = best_hl["url"]
                g["youtube_title"] = f"{best_hl['title']} ({best_hl['channel']})"
                g["youtube_type"] = "highlights"
                direct_count += 1
                log_info(f"Matched YouTube video for {g['start_date']} {g['matchup']}: {best_hl['url']}")
                time.sleep(0.4)
                continue

        # 3. Upcoming game (or no direct video found yet) -> attach YouTube Live search link
        g["youtube_url"] = build_youtube_live_search_url(g["opponent"])
        g["youtube_title"] = f"YouTube Live Search: Alabama vs {opp_clean}"
        g["youtube_type"] = "live_search"

    log_info(
        f"YouTube enrichment complete: {direct_count} direct video links "
        f"({live_count} active live streams), {len(games) - direct_count} tip-off live search links."
    )


# ---------------------------------------------------------------------------
# Step 5: Diff Against Previous State Snapshot
# ---------------------------------------------------------------------------
def load_previous_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        log_info("No previous state snapshot found; treating as initial baseline run.")
        return {"games": [], "recent_changes": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log_warn(f"Could not read previous state snapshot ({exc}); starting fresh.")
        return {"games": [], "recent_changes": []}


def detect_changes(
    prev_state: dict[str, Any], current_games: list[dict[str, Any]]
) -> list[str]:
    """Identify TV confirmations, time updates, new SEC Tournament games, YouTube links, and results."""
    prev_by_id = {g["id"]: g for g in prev_state.get("games", []) if "id" in g}
    if not prev_by_id:
        return ["Initial calendar baseline generated from rolltide.com with YouTube video links."]

    changes: list[str] = []
    for g in current_games:
        gid = g["id"]
        label = f"{g['start_date']} {g['matchup']}"
        if gid not in prev_by_id:
            tag = "[SEC Tournament]" if g["is_sec_tournament"] else "[New Game]"
            changes.append(f"{tag} Added {label} ({g['time_display']} | {g['tv']})")
            continue

        old = prev_by_id[gid]
        if old.get("tv") != g["tv"]:
            changes.append(f"[TV Updated] {label}: {old.get('tv')} -> {g['tv']}")
        if old.get("time_display") != g["time_display"] or old.get("date_iso") != g["date_iso"]:
            changes.append(
                f"[Time Updated] {label}: {old.get('time_display')} -> {g['time_display']}"
            )
        if old.get("opponent") != g["opponent"]:
            changes.append(
                f"[Opponent Updated] {g['start_date']}: {old.get('opponent')} -> {g['opponent']}"
            )
        if old.get("result") != g["result"] and g["result"]:
            changes.append(f"[Final] {label}: {g['result']}")
        if old.get("youtube_url") != g["youtube_url"] and g["youtube_type"] in ("live", "highlights"):
            tag = "[YouTube LIVE]" if g["youtube_type"] == "live" else "[YouTube Video]"
            changes.append(f"{tag} {label}: {g['youtube_url']}")

    if changes:
        log_info(f"Detected {len(changes)} schedule/video update(s):")
        for c in changes:
            log_info(f"  - {c}")
    else:
        log_info("No schedule or video changes detected since last run.")
    return changes


# ---------------------------------------------------------------------------
# Step 6: Generate RFC 5545 iCalendar (.ics)
# ---------------------------------------------------------------------------
def ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def fold_ics_line(line: str) -> str:
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    chunks: list[str] = []
    current = ""
    current_bytes = 0
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current_bytes + ch_bytes > 75:
            chunks.append(current)
            current = " " + ch
            current_bytes = 1 + ch_bytes
        else:
            current += ch
            current_bytes += ch_bytes
    if current:
        chunks.append(current)
    return "\r\n".join(chunks)


def build_ics(games: list[dict[str, Any]], now_utc: datetime) -> str:
    """Build RFC 5545 compliant VCALENDAR with TV info and YouTube links."""
    dtstamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//rolltidehero//Alabama MBB 2026-27 Live Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Alabama Men's Basketball 2026-27",
        "X-WR-CALDESC:Auto-updating Alabama Men's Basketball schedule with TV channels, Central tip-off times, YouTube video links, and SEC Tournament updates from rolltide.com.",
        "X-WR-TIMEZONE:America/Chicago",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
        "BEGIN:VTIMEZONE",
        "TZID:America/Chicago",
        "BEGIN:STANDARD",
        "DTSTART:19701101T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0600",
        "TZNAME:CST",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:19700308T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
        "TZOFFSETFROM:-0600",
        "TZOFFSETTO:-0500",
        "TZNAME:CDT",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]

    for g in games:
        uid = f"bama-mbb-{g['id']}@{REPO_OWNER}.github.io"
        summary = f"Alabama MBB {g['matchup']} - {g['tv']}"
        if g["time_pending"] and not g["all_day"]:
            summary += f" ({g['time_display']})"
        elif g["all_day"]:
            summary += " (Time TBD)"

        loc_parts = [p for p in (g["facility"], g["location"]) if p]
        location_str = ", ".join(loc_parts) if loc_parts else "TBD"

        desc_parts = [
            f"TV: {g['tv']}",
            f"Tip-off: {g['time_display']}",
            f"Site: {g['site_type']} ({location_str})",
        ]
        if g["tournament"]:
            desc_parts.append(f"Event: {g['tournament']}")
        if g["result"]:
            desc_parts.append(f"Result: {g['result']}")
        if g.get("youtube_url"):
            yt_lbl = (
                "YouTube Live Stream"
                if g["youtube_type"] == "live"
                else ("YouTube Highlights" if g["youtube_type"] == "highlights" else "YouTube Live Search (updates at tip-off)")
            )
            desc_parts.append(f"{yt_lbl}: {g['youtube_url']}")
            if g.get("youtube_title") and g["youtube_type"] != "live_search":
                desc_parts.append(f"Video: {g['youtube_title']}")
        if g["tv_pending"] or g["time_pending"]:
            desc_parts.append("Note: TV channel or tip-off time is still subject to confirmation.")
        desc_parts.append(f"Official Schedule: {SCHEDULE_URL}")
        description_str = "\n".join(desc_parts)

        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{uid}")
        lines.append(f"DTSTAMP:{dtstamp}")

        start_dt = datetime.fromisoformat(g["date_iso"])
        if g["all_day"]:
            lines.append(f"DTSTART;VALUE=DATE:{start_dt.strftime('%Y%m%d')}")
            lines.append(f"DTEND;VALUE=DATE:{g['end_date_exclusive']}")
        else:
            end_dt = start_dt + timedelta(hours=DEFAULT_GAME_DURATION_HOURS)
            lines.append(f"DTSTART;TZID=America/Chicago:{start_dt.strftime('%Y%m%dT%H%M%S')}")
            lines.append(f"DTEND;TZID=America/Chicago:{end_dt.strftime('%Y%m%dT%H%M%S')}")

        lines.append(fold_ics_line(f"SUMMARY:{ics_escape(summary)}"))
        lines.append(fold_ics_line(f"LOCATION:{ics_escape(location_str)}"))
        lines.append(fold_ics_line(f"DESCRIPTION:{ics_escape(description_str)}"))
        if g.get("youtube_url"):
            lines.append(fold_ics_line(f"URL:{g['youtube_url']}"))

        if not g["all_day"]:
            alarm_text = f"Alabama MBB {g['matchup']} tips off in 30 min on {g['tv']}"
            lines.extend(
                [
                    "BEGIN:VALARM",
                    "TRIGGER:-PT30M",
                    "ACTION:DISPLAY",
                    fold_ics_line(f"DESCRIPTION:{ics_escape(alarm_text)}"),
                    "END:VALARM",
                ]
            )
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------
# Step 7: Generate GitHub Pages HTML & Markdown Table
# ---------------------------------------------------------------------------
def build_markdown(games: list[dict[str, Any]], updated_ct: str) -> str:
    lines = [
        "# Alabama Men's Basketball 2026-27 Schedule",
        "",
        f"- Live Calendar Feed (.ics): {ICS_PUBLIC_URL}",
        f"- Subscribe Link (webcal): {WEBCAL_URL}",
        f"- Official Source: {SCHEDULE_URL}",
        f"- Last Checked: {updated_ct}",
        "",
        "| Date | Time (CT) | Matchup | Location | TV | Result | YouTube |",
        "|---|---|---|---|---|---|---|",
    ]
    for g in games:
        start_dt = datetime.fromisoformat(g["date_iso"])
        if g["all_day"] and g["enddate_iso"]:
            end_dt = datetime.fromisoformat(g["enddate_iso"])
            date_lbl = f"{start_dt.strftime('%b %d')}–{end_dt.strftime('%d, %Y')}"
        else:
            date_lbl = start_dt.strftime("%a %b %d, %Y").replace(" 0", " ")
        result_lbl = g["result"] or "-"
        if g["youtube_type"] == "live":
            yt_cell = f"[Watch Live]({g['youtube_url']})"
        elif g["youtube_type"] == "highlights":
            yt_cell = f"[Highlights]({g['youtube_url']})"
        else:
            yt_cell = f"[Live Search]({g['youtube_url']})"
        lines.append(
            f"| {date_lbl} | {g['time_display']} | {g['matchup']} | {g['location']} | {g['tv']} | {result_lbl} | {yt_cell} |"
        )
    return "\n".join(lines) + "\n"


def build_html(
    games: list[dict[str, Any]],
    recent_changes: list[str],
    updated_ct: str,
) -> str:
    pending_games = [g for g in games if g["tv_pending"] or g["time_pending"]]
    sec_t_games = [g for g in games if g["is_sec_tournament"]]
    sec_t_announced = any(not g["all_day"] for g in sec_t_games)
    direct_yt_count = sum(1 for g in games if g["youtube_type"] in ("live", "highlights"))

    rows_html: list[str] = []
    for g in games:
        start_dt = datetime.fromisoformat(g["date_iso"])
        if g["all_day"] and g["enddate_iso"]:
            end_dt = datetime.fromisoformat(g["enddate_iso"])
            date_lbl = f"{start_dt.strftime('%b %d')}–{end_dt.strftime('%d, %Y')}"
        else:
            date_lbl = start_dt.strftime("%a, %b %d, %Y").replace(" 0", " ")

        badges: list[str] = []
        if g["tv_pending"]:
            badges.append('<span class="badge warn">TV Flex</span>')
        if g["time_pending"]:
            badges.append('<span class="badge warn">Time TBD</span>')
        if g["is_sec_tournament"]:
            badges.append('<span class="badge crimson">SEC Tournament</span>')

        row_class = "played" if g["played"] else ("sec-t" if g["is_sec_tournament"] else "")
        res_cell = html.escape(g["result"]) if g["result"] else "&mdash;"
        tourn_note = (
            f'<div class="sub">{html.escape(g["tournament"])}</div>'
            if g["tournament"]
            else ""
        )

        if g["youtube_type"] == "live":
            yt_html = f'<a class="yt-link live" href="{html.escape(g["youtube_url"])}" target="_blank" rel="noopener">Watch Live</a>'
        elif g["youtube_type"] == "highlights":
            yt_html = f'<a class="yt-link" href="{html.escape(g["youtube_url"])}" target="_blank" rel="noopener" title="{html.escape(g["youtube_title"])}">Highlights</a>'
        else:
            yt_html = f'<a class="yt-link muted" href="{html.escape(g["youtube_url"])}" target="_blank" rel="noopener">Live at Tip-off</a>'

        rows_html.append(
            f'<tr class="{row_class}">'
            f"<td>{html.escape(date_lbl)}</td>"
            f"<td>{html.escape(g['time_display'])}</td>"
            f"<td><strong>{html.escape(g['matchup'])}</strong>{tourn_note}</td>"
            f"<td>{html.escape(g['location'])}</td>"
            f"<td>{html.escape(g['tv'])} {' '.join(badges)}</td>"
            f"<td>{res_cell}</td>"
            f"<td>{yt_html}</td>"
            f"</tr>"
        )

    changes_html = "".join(
        f"<li>{html.escape(item)}</li>" for item in recent_changes[:8]
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Alabama Men's Basketball 2026-27 Live Calendar</title>
  <style>
    :root {{
      --crimson: #9e1b32;
      --crimson-dark: #7a1325;
      --bg: #0f1115;
      --card: #171a21;
      --border: #2a2f3a;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --warn-bg: #3b2d12;
      --warn-fg: #fbbf24;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    header {{
      background: linear-gradient(135deg, var(--crimson), var(--crimson-dark));
      padding: 2rem 1.25rem;
      border-bottom: 1px solid rgba(255,255,255,0.12);
    }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    h1 {{ margin: 0 0 0.4rem; font-size: 1.8rem; }}
    .subtitle {{ margin: 0; color: rgba(255,255,255,0.88); font-size: 0.98rem; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 0.75rem; margin-top: 1.25rem; }}
    .btn {{
      display: inline-block;
      padding: 0.65rem 1.1rem;
      border-radius: 8px;
      text-decoration: none;
      font-weight: 600;
      font-size: 0.92rem;
      cursor: pointer;
      border: 1px solid rgba(255,255,255,0.28);
      color: #fff;
      background: rgba(0,0,0,0.22);
    }}
    .btn.primary {{ background: #fff; color: var(--crimson-dark); border-color: #fff; }}
    main {{ padding: 1.5rem 1.25rem 3rem; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 1rem;
      margin-bottom: 1.5rem;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 1rem 1.15rem;
    }}
    .card h2 {{ margin: 0 0 0.4rem; font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }}
    .metric {{ font-size: 1.35rem; font-weight: 700; }}
    .small {{ font-size: 0.86rem; color: var(--muted); margin-top: 0.25rem; }}
    .url-box {{ display: flex; gap: 0.5rem; margin-top: 0.6rem; }}
    .url-box input {{
      flex: 1;
      background: #0d0f13;
      border: 1px solid var(--border);
      color: var(--text);
      padding: 0.5rem 0.7rem;
      border-radius: 6px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.84rem;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      font-size: 0.9rem;
    }}
    th, td {{
      text-align: left;
      padding: 0.68rem 0.75rem;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }}
    th {{ background: #1d212b; color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    tr.played {{ opacity: 0.78; }}
    tr.sec-t {{ background: rgba(158, 27, 50, 0.14); }}
    .sub {{ font-size: 0.78rem; color: var(--muted); }}
    .badge {{
      display: inline-block;
      padding: 0.12rem 0.45rem;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 600;
      margin-left: 0.3rem;
      vertical-align: middle;
    }}
    .badge.warn {{ background: var(--warn-bg); color: var(--warn-fg); }}
    .badge.crimson {{ background: var(--crimson); color: #fff; }}
    .yt-link {{
      color: #f87171;
      text-decoration: none;
      font-weight: 600;
      white-space: nowrap;
    }}
    .yt-link.live {{
      background: #dc2626;
      color: #fff;
      padding: 0.2rem 0.55rem;
      border-radius: 6px;
    }}
    .yt-link.muted {{ color: var(--muted); font-weight: 500; }}
    .yt-link:hover {{ text-decoration: underline; }}
    ul.log {{ margin: 0.4rem 0 0; padding-left: 1.15rem; font-size: 0.88rem; color: var(--muted); }}
    footer {{ text-align: center; color: var(--muted); font-size: 0.84rem; padding: 1rem; }}
    footer a {{ color: #f87171; }}
    @media (max-width: 780px) {{ table {{ display: block; overflow-x: auto; }} }}
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <h1>Alabama Men's Basketball 2026-27 Live Calendar</h1>
      <p class="subtitle">Auto-syncing calendar with TV channels, Central tip-off times, YouTube video &amp; live-stream links, and SEC Tournament updates.</p>
      <div class="actions">
        <a class="btn primary" href="{html.escape(WEBCAL_URL)}">Subscribe (Apple / Outlook)</a>
        <a class="btn" href="{html.escape(ICS_FILENAME)}">Download .ics File</a>
        <a class="btn" href="https://calendar.google.com/calendar/u/0/r/settings/addbyurl" target="_blank" rel="noopener">Open Google Calendar Add-by-URL</a>
      </div>
    </div>
  </header>
  <main class="wrap">
    <div class="grid">
      <div class="card">
        <h2>Total Events</h2>
        <div class="metric">{len(games)} games</div>
        <div class="small">Last checked: {html.escape(updated_ct)}</div>
      </div>
      <div class="card">
        <h2>YouTube Links</h2>
        <div class="metric">{direct_yt_count} direct videos</div>
        <div class="small">Auto-checks YouTube Live at tip-off</div>
      </div>
      <div class="card">
        <h2>Pending TV / Time</h2>
        <div class="metric">{len(pending_games)} games</div>
        <div class="small">Checked weekly (+ daily in March)</div>
      </div>
      <div class="card">
        <h2>SEC Tournament</h2>
        <div class="metric">{"Announced" if sec_t_announced else "Tracking"}</div>
        <div class="small">Mar 10–14, 2027 (Nashville)</div>
      </div>
    </div>

    <div class="card" style="margin-bottom: 1.5rem;">
      <h2>Calendar Subscription URL</h2>
      <div class="url-box">
        <input id="icsUrl" type="text" readonly value="{html.escape(ICS_PUBLIC_URL)}">
        <button class="btn" style="background: var(--crimson); border-color: var(--crimson);" onclick="navigator.clipboard.writeText(document.getElementById('icsUrl').value); this.textContent='Copied'; setTimeout(()=>this.textContent='Copy URL', 1500);">Copy URL</button>
      </div>
      <div class="small">In Google Calendar: Other calendars &rarr; + &rarr; From URL &rarr; paste the link above.</div>
    </div>

    <div class="card" style="margin-bottom: 1.5rem;">
      <h2>Recent Automatic Updates</h2>
      <ul class="log">{changes_html}</ul>
    </div>

    <table>
      <thead>
        <tr>
          <th>Date</th>
          <th>Time (CT)</th>
          <th>Matchup</th>
          <th>Location</th>
          <th>TV Channel</th>
          <th>Result</th>
          <th>YouTube</th>
        </tr>
      </thead>
      <tbody>
        {''.join(rows_html)}
      </tbody>
    </table>
  </main>
  <footer>
    Schedule sourced from <a href="{html.escape(SCHEDULE_URL)}" target="_blank" rel="noopener">Alabama Athletics (rolltide.com)</a>; game videos linked from YouTube.
  </footer>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Step 9: Notification Alert Dispatcher (GitHub Issue + ntfy/Discord/Pushover/Webhook)
# ---------------------------------------------------------------------------
def http_post(url: str, data: bytes, headers: dict[str, str]) -> None:
    """Send an HTTP POST request with clear error reporting."""
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise RuntimeError(f"HTTP {status} from {url}")


def build_test_alert_items(state: dict[str, Any]) -> list[str]:
    """Build realistic test alert lines using the last played game and next upcoming game."""
    games = state.get("games", [])
    played = [g for g in games if g.get("played")]
    upcoming = [g for g in games if not g.get("played")]
    items: list[str] = []

    if played:
        last_g = played[-1]
        items.append(
            f"[Last Game] {last_g['start_date']} {last_g['matchup']} ({last_g['result']}) | "
            f"TV: {last_g['tv']} | YouTube: {last_g.get('youtube_url', 'N/A')}"
        )
    if upcoming:
        next_g = upcoming[0]
        items.append(
            f"[Next Game] {next_g['start_date']} {next_g['time_display']} {next_g['matchup']} "
            f"({next_g['location']}) | TV: {next_g['tv']} | YouTube Live: {next_g.get('youtube_url', 'N/A')}"
        )
    if not items:
        items.append(
            "[Test Alert] Alabama MBB notification pipeline is active (TV channels, tip-off times, SEC Tournament, and YouTube live streams)."
        )
    return items


def dispatch_notifications(
    changes: list[str],
    updated_ct: str,
    force_test: bool = False,
    state_for_test: dict[str, Any] | None = None,
) -> bool:
    """Filter for TV/time/SEC Tournament/YouTube LIVE updates and send alerts."""
    if force_test:
        alert_items = build_test_alert_items(state_for_test or {})
    else:
        alert_items = [
            c for c in changes if any(c.startswith(prefix) for prefix in ALERT_PREFIXES)
        ]

    if not alert_items:
        # Remove stale alert file so GitHub Actions does not post a duplicate comment
        if ALERT_PATH.exists():
            ALERT_PATH.unlink()
        log_info("No TV channel, tip-off time, SEC Tournament, or YouTube LIVE alerts to send.")
        return False

    title = f"Alabama MBB Update ({len(alert_items)} alert{'s' if len(alert_items) != 1 else ''})"
    bullets = "\n".join(f"- {item}" for item in alert_items)
    markdown_body = (
        f"### {title} — {updated_ct}\n\n"
        f"{bullets}\n\n"
        f"- Live Calendar: {PAGES_BASE_URL}/\n"
        f"- Direct .ics Feed: {ICS_PUBLIC_URL}\n"
    )
    plain_body = f"{title} ({updated_ct})\n{bullets}\nCalendar: {PAGES_BASE_URL}/"

    # Write docs/latest_alert.md so GitHub Actions can post a GitHub Issue notification
    ALERT_PATH.write_text(markdown_body, encoding="utf-8")
    log_info(f"Wrote alert payload to {ALERT_PATH} ({len(alert_items)} item(s)).")

    sent_channels: list[str] = ["GitHub Issue (via workflow)"]

    # Optional Channel 1: ntfy.sh (or self-hosted ntfy server)
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if ntfy_topic:
        ntfy_url = ntfy_topic if ntfy_topic.startswith("http") else f"https://ntfy.sh/{ntfy_topic}"
        try:
            http_post(
                ntfy_url,
                plain_body.encode("utf-8"),
                {
                    "Title": title,
                    "Tags": "basketball,tv",
                    "Click": f"{PAGES_BASE_URL}/",
                },
            )
            sent_channels.append("ntfy")
            log_info(f"Sent ntfy alert to {ntfy_url}.")
        except Exception as exc:
            log_warn(f"ntfy notification failed: {exc}")

    # Optional Channel 2: Discord Webhook
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        try:
            payload = json.dumps({"content": markdown_body}).encode("utf-8")
            http_post(
                discord_url,
                payload,
                {"Content-Type": "application/json", "User-Agent": "Alabama-MBB-Calendar/1.0"},
            )
            sent_channels.append("Discord")
            log_info("Sent Discord webhook alert.")
        except Exception as exc:
            log_warn(f"Discord notification failed: {exc}")

    # Optional Channel 3: Pushover
    po_token = os.environ.get("PUSHOVER_TOKEN", "").strip()
    po_user = os.environ.get("PUSHOVER_USER", "").strip()
    if po_token and po_user:
        try:
            form = urllib.parse.urlencode(
                {
                    "token": po_token,
                    "user": po_user,
                    "title": title,
                    "message": plain_body,
                    "url": f"{PAGES_BASE_URL}/",
                }
            ).encode("utf-8")
            http_post(
                "https://api.pushover.net/1/messages.json",
                form,
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            sent_channels.append("Pushover")
            log_info("Sent Pushover alert.")
        except Exception as exc:
            log_warn(f"Pushover notification failed: {exc}")

    # Optional Channel 4: Generic JSON Webhook (e.g., Home Assistant / Slack / Gotify)
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        try:
            payload = json.dumps(
                {
                    "title": title,
                    "updated_ct": updated_ct,
                    "alerts": alert_items,
                    "text": plain_body,
                    "calendar_url": f"{PAGES_BASE_URL}/",
                    "ics_url": ICS_PUBLIC_URL,
                }
            ).encode("utf-8")
            http_post(webhook_url, payload, {"Content-Type": "application/json"})
            sent_channels.append("Webhook")
            log_info("Sent generic webhook alert.")
        except Exception as exc:
            log_warn(f"Generic webhook notification failed: {exc}")

    log_info(f"Alert channels ready/dispatched: {', '.join(sent_channels)}.")
    return True


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Update Alabama MBB 2026-27 calendar & YouTube links.")
    parser.add_argument(
        "--gameday-only",
        action="store_true",
        help="Exit early unless an Alabama game is currently in its tip-off/live/postgame window.",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Trigger a test notification alert immediately to verify delivery.",
    )
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    updated_ct = now_utc.astimezone(get_central_tz(now_utc)).strftime("%Y-%m-%d %I:%M %p CT")

    if args.test_alert:
        log_step_start(8)
        prev_state = load_previous_state(STATE_PATH)
        dispatch_notifications([], updated_ct, force_test=True, state_for_test=prev_state)
        print("\n[SUCCESS] Test alert generated cleanly.")
        return 0

    prev_state = load_previous_state(STATE_PATH)

    if args.gameday_only and prev_state.get("games"):
        active = [
            g for g in prev_state["games"]
            if game_window_status(g, now_utc) in ("live_window", "postgame_window")
        ]
        if not active:
            print("[INFO] --gameday-only: No Alabama game starting, live, or just finished right now. Exiting cleanly.")
            return 0
        print(f"[INFO] --gameday-only: Active game window detected ({active[0]['matchup']}); running full live YouTube sync.")

    try:
        # Step 1
        log_step_start(0)
        log_info(f"GET {SCHEDULE_URL}")
        page_html = http_get_text(SCHEDULE_URL, min_bytes=10_000)
        log_info(f"Fetched {len(page_html):,} bytes successfully.")

        # Step 2
        log_step_start(1)
        raw_games = extract_nuxt_games(page_html)

        # Step 3
        log_step_start(2)
        games = normalize_games(raw_games)

        # Step 4
        log_step_start(3)
        enrich_games_with_youtube(games, prev_state, now_utc)

        # Step 5
        log_step_start(4)
        changes = detect_changes(prev_state, games)

        # Step 6
        log_step_start(5)
        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        ics_content = build_ics(games, now_utc)
        ICS_PATH.write_text(ics_content, encoding="utf-8", newline="")
        log_info(f"Wrote {ICS_PATH} ({len(ics_content):,} bytes, {len(games)} VEVENTs).")

        # Step 7
        log_step_start(6)
        recent_changes = prev_state.get("recent_changes", [])
        if changes:
            stamped = [f"{updated_ct}: {c}" for c in changes]
            recent_changes = (stamped + recent_changes)[:20]

        html_content = build_html(games, recent_changes, updated_ct)
        HTML_PATH.write_text(html_content, encoding="utf-8")
        log_info(f"Wrote {HTML_PATH} ({len(html_content):,} bytes).")

        md_content = build_markdown(games, updated_ct)
        MD_PATH.write_text(md_content, encoding="utf-8")
        log_info(f"Wrote {MD_PATH} ({len(md_content):,} bytes).")

        # Step 8
        log_step_start(7)
        state_payload = {
            "last_checked_utc": now_utc.isoformat(),
            "last_checked_ct": updated_ct,
            "source_url": SCHEDULE_URL,
            "game_count": len(games),
            "recent_changes": recent_changes,
            "games": games,
        }
        STATE_PATH.write_text(json.dumps(state_payload, indent=2) + "\n", encoding="utf-8")
        log_info(f"Wrote {STATE_PATH}.")

        # Step 9
        log_step_start(8)
        dispatch_notifications(changes, updated_ct)

        print(f"\n[SUCCESS] All {len(STEPS)}/{len(STEPS)} steps completed cleanly.")
        return 0

    except Exception as exc:
        log_error(f"Calendar update failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
