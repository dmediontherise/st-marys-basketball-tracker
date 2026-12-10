#!/usr/bin/env python3
"""Fetch completed 2026-27 St. Mary's Men's Basketball games and update data/games.json."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

SCHEDULE_URL = "https://rattlerathletics.com/sports/mens-basketball/schedule/2026-27"
BASE_URL = "https://rattlerathletics.com"
DEFAULT_GAMES_PATH = Path(__file__).resolve().parent.parent / "data" / "games.json"
REQUEST_TIMEOUT = 20
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; StMU-Rattlers-Tracker/1.0; +https://rattlerathletics.com)"
}
LOCAL_TZ = ZoneInfo("America/Chicago")
# A game still not Final this many days after its date fails the run (GitHub emails the repo owner).
STALE_AFTER_DAYS = 1
# Statuses that mean "intentionally not played" and should never trip the staleness alarm.
NOT_PLAYED_STATUSES = {"Postponed", "Cancelled", "Canceled"}


def today_local() -> date:
    return datetime.now(LOCAL_TZ).date()


def game_date(game: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(game.get("date", ""))
    except ValueError:
        return None


def find_stale_games(games: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Games whose date is more than STALE_AFTER_DAYS in the past but still lack final data."""
    cutoff = today - timedelta(days=STALE_AFTER_DAYS)
    stale = []
    for game in games:
        gd = game_date(game)
        if gd is None or gd >= cutoff:
            continue
        if game.get("status") in NOT_PLAYED_STATUSES:
            continue
        if not needs_update(game):
            continue
        stale.append(game)
    return stale


def empty_clarke() -> dict[str, Any]:
    return {
        "played": False,
        "min": 0,
        "pts": 0,
        "fgm": 0,
        "fga": 0,
        "tpm": 0,
        "tpa": 0,
        "ftm": 0,
        "fta": 0,
        "oreb": 0,
        "dreb": 0,
        "ast": 0,
        "to": 0,
        "stl": 0,
        "blk": 0,
        "pf": 0,
    }


def normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def normalize_date_prefix(display_date: str) -> str:
    # "Nov 13 (Fri)" -> "nov13"
    base = display_date.split("(")[0].strip()
    return normalize_text(base)


def parse_int(value: str, default: int = 0) -> int:
    cleaned = re.sub(r"[^\d-]", "", value or "")
    if not cleaned or cleaned == "-":
        return default
    return int(cleaned)


def parse_pair(value: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\s*-\s*(\d+)", value or "")
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def parse_schedule(html: str) -> list[dict[str, str]]:
    """Extract completed games with their display date, opponent, and box score URL."""
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, str]] = []

    for item in soup.select("li.sidearm-schedule-game"):
        box_link = item.select_one('a[href*="boxscore"]')
        classes = item.get("class") or []
        is_completed = "sidearm-schedule-game-completed" in classes or box_link is not None
        if not is_completed or not box_link:
            continue

        date_el = item.select_one(".sidearm-schedule-game-opponent-date span")
        if not date_el:
            date_el = item.select_one(".sidearm-schedule-game-opponent-date")
        display_date = date_el.get_text(" ", strip=True) if date_el else ""

        opp_el = item.select_one(".sidearm-schedule-game-opponent-name")
        opponent = opp_el.get_text(" ", strip=True) if opp_el else ""

        href = box_link.get("href", "").strip()
        if not href:
            continue
        box_url = urljoin(BASE_URL, href)

        results.append(
            {
                "displayDate": display_date,
                "opponent": opponent,
                "boxScoreUrl": box_url,
            }
        )

    return results


def _header_index_map(table: Tag) -> dict[str, int]:
    headers: list[str] = []
    thead = table.find("thead")
    if thead:
        header_rows = thead.find_all("tr")
        if header_rows:
            headers = [th.get_text(" ", strip=True).upper() for th in header_rows[-1].find_all(["th", "td"])]
    return {h: idx for idx, h in enumerate(headers) if h}


def _row_cells(tr: Tag) -> list[str]:
    return [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]


def display_name(raw: str) -> str:
    """'05 Clarke, Ayden' -> 'Ayden Clarke'; strips jersey numbers, starter markers, extra whitespace."""
    name = re.sub(r"\b\d+\b", " ", raw.replace("*", ""))
    name = re.sub(r"\s+", " ", name).strip()
    if "," in name:
        last, first = [p.strip() for p in name.split(",", 1)]
        name = f"{first} {last}".strip()
    return name


def clean_jersey(raw: str) -> str:
    """'05' -> '5', '00' -> '00', 'TM' -> 'TM'."""
    raw = (raw or "").strip()
    return str(int(raw)) if raw.isdigit() and raw.strip("0") else raw


def normalize_players(games: list[dict[str, Any]]) -> None:
    """Idempotently clean names/jerseys on already-saved player lines."""
    for game in games:
        for p in game.get("players") or []:
            p["name"] = display_name(p.get("name", ""))
            p["jersey"] = clean_jersey(p.get("jersey", ""))


def _extract_box_from_table(
    table: Tag,
) -> tuple[str, dict[str, int], dict[str, Any] | None, list[dict[str, Any]]]:
    """Return (team_label, totals, clarke_or_None, players) from a Sidearm player box table."""
    caption = table.find("caption")
    team_label = caption.get_text(" ", strip=True) if caption else ""
    if not team_label:
        prev_heading = table.find_previous(["h2", "h3", "h4"])
        if prev_heading:
            team_label = prev_heading.get_text(" ", strip=True)

    idx_map = _header_index_map(table)

    def get_col(cells: list[str], name: str, fallback_idx: int) -> str:
        idx = idx_map.get(name, fallback_idx)
        return cells[idx] if 0 <= idx < len(cells) else ""

    totals: dict[str, int] = {}
    clarke: dict[str, Any] | None = None
    players: list[dict[str, Any]] = []

    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody else table.find_all("tr")
    tfoot = table.find("tfoot")
    if tfoot:
        rows.extend(tfoot.find_all("tr"))

    for tr in rows:
        cells = _row_cells(tr)
        if len(cells) < 10:
            continue
        row_text = " ".join(cells)

        if any(c.strip().lower() == "totals" for c in cells[:3]):
            total_min = parse_int(get_col(cells, "MIN", 3), 200)
            fgm, fga = parse_pair(get_col(cells, "FG", 4))
            tpm, tpa = parse_pair(get_col(cells, "3PT", 5))
            ftm, fta = parse_pair(get_col(cells, "FT", 6))
            oreb, _dreb = parse_pair(get_col(cells, "ORB-DRB", 7))
            reb = parse_int(get_col(cells, "REB", 8))
            pf = parse_int(get_col(cells, "PF", 9))
            ast = parse_int(get_col(cells, "A", 10))
            to = parse_int(get_col(cells, "TO", 11))
            blk = parse_int(get_col(cells, "BLK", 12))
            stl = parse_int(get_col(cells, "STL", 13))
            pts = parse_int(get_col(cells, "PTS", 14))
            totals = {
                "min": max(40, round(total_min / 5)) if total_min else 40,
                "oreb": oreb,
                "fgm": fgm,
                "fga": fga,
                "tpm": tpm,
                "tpa": tpa,
                "ftm": ftm,
                "fta": fta,
                "reb": reb,
                "ast": ast,
                "to": to,
                "stl": stl,
                "blk": blk,
                "pf": pf,
                "pts": pts,
            }
            continue

        jersey = cells[0].strip() if cells else ""
        raw_name = get_col(cells, "PLAYER", 1)
        if raw_name and normalize_text(raw_name) not in ("team", "tm", "") and jersey.upper() != "TM":
            p_min = parse_int(get_col(cells, "MIN", 3))
            p_fgm, p_fga = parse_pair(get_col(cells, "FG", 4))
            p_tpm, p_tpa = parse_pair(get_col(cells, "3PT", 5))
            p_ftm, p_fta = parse_pair(get_col(cells, "FT", 6))
            p_oreb, p_dreb = parse_pair(get_col(cells, "ORB-DRB", 7))
            p = {
                "jersey": clean_jersey(jersey),
                "name": display_name(raw_name),
                "min": p_min,
                "pts": parse_int(get_col(cells, "PTS", 14)),
                "fgm": p_fgm, "fga": p_fga, "tpm": p_tpm, "tpa": p_tpa, "ftm": p_ftm, "fta": p_fta,
                "oreb": p_oreb, "dreb": p_dreb,
                "reb": parse_int(get_col(cells, "REB", 8)),
                "pf": parse_int(get_col(cells, "PF", 9)),
                "ast": parse_int(get_col(cells, "A", 10)),
                "to": parse_int(get_col(cells, "TO", 11)),
                "blk": parse_int(get_col(cells, "BLK", 12)),
                "stl": parse_int(get_col(cells, "STL", 13)),
            }
            if p["min"] > 0 or any(p[k] for k in ("pts", "fga", "fta", "reb", "ast", "stl", "blk", "to", "pf")):
                players.append(p)

        # Check for Ayden Clarke (#32)
        if "clarke" in row_text.lower() or (jersey == "32" and "ayden" in row_text.lower()):
            c_min = parse_int(get_col(cells, "MIN", 3))
            fgm, fga = parse_pair(get_col(cells, "FG", 4))
            tpm, tpa = parse_pair(get_col(cells, "3PT", 5))
            ftm, fta = parse_pair(get_col(cells, "FT", 6))
            oreb, dreb = parse_pair(get_col(cells, "ORB-DRB", 7))
            pf = parse_int(get_col(cells, "PF", 9))
            ast = parse_int(get_col(cells, "A", 10))
            to = parse_int(get_col(cells, "TO", 11))
            blk = parse_int(get_col(cells, "BLK", 12))
            stl = parse_int(get_col(cells, "STL", 13))
            pts = parse_int(get_col(cells, "PTS", 14))
            if c_min > 0 or pts > 0 or fga > 0 or fta > 0 or ast > 0 or (oreb + dreb) > 0:
                clarke = {
                    "played": True,
                    "min": c_min,
                    "pts": pts,
                    "fgm": fgm,
                    "fga": fga,
                    "tpm": tpm,
                    "tpa": tpa,
                    "ftm": ftm,
                    "fta": fta,
                    "oreb": oreb,
                    "dreb": dreb,
                    "ast": ast,
                    "to": to,
                    "stl": stl,
                    "blk": blk,
                    "pf": pf,
                }

    return team_label, totals, clarke, players


def parse_boxscore(html: str) -> dict[str, Any] | None:
    """Parse a Sidearm Sports box score page into scores, teamBox, oppBox, and clarke."""
    soup = BeautifulSoup(html, "html.parser")
    box_tables: list[tuple[str, dict[str, int], dict[str, Any] | None, list[dict[str, Any]]]] = []

    for table in soup.find_all("table"):
        text = table.get_text(" ", strip=True)
        if "Player" in text and "Totals" in text and "FG" in text and "PTS" in text:
            label, totals, clarke, players = _extract_box_from_table(table)
            if totals:
                box_tables.append((label, totals, clarke, players))

    if len(box_tables) < 2:
        return None

    stmu_entry = None
    opp_entry = None
    for entry in box_tables:
        label_lower = entry[0].lower()
        if "st. mary" in label_lower or "smu-tx" in label_lower or "stmu" in label_lower:
            stmu_entry = entry
        else:
            opp_entry = entry

    if not stmu_entry or not opp_entry:
        return None

    _stmu_label, stmu_totals, clarke, stmu_players = stmu_entry
    _opp_label, opp_totals, _, _ = opp_entry

    stmu_score = stmu_totals["pts"]
    opp_score = opp_totals["pts"]

    team_box = {
        k: stmu_totals[k]
        for k in ("min", "oreb", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "reb", "ast", "to", "stl", "blk", "pf")
    }
    opp_box = {
        k: opp_totals[k]
        for k in ("min", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "reb", "ast", "to", "stl", "blk", "pf")
    }

    return {
        "stmuScore": stmu_score,
        "oppScore": opp_score,
        "teamBox": team_box,
        "oppBox": opp_box,
        "clarke": clarke if clarke is not None else empty_clarke(),
        "players": stmu_players,
    }


def match_schedule_game(game: dict[str, Any], schedule_entries: list[dict[str, str]]) -> dict[str, str] | None:
    game_date = normalize_date_prefix(game.get("displayDate", ""))
    game_opp = normalize_text(game.get("opponent", ""))

    for entry in schedule_entries:
        entry_date = normalize_date_prefix(entry.get("displayDate", ""))
        entry_opp = normalize_text(entry.get("opponent", ""))
        if game_date and entry_date == game_date:
            if not game_opp or game_opp in entry_opp or entry_opp in game_opp:
                return entry
    return None


def needs_update(game: dict[str, Any]) -> bool:
    return game.get("status") != "Final" or not game.get("teamBox") or not game.get("oppBox")


def needs_players(game: dict[str, Any]) -> bool:
    return game.get("status") == "Final" and not game.get("players")


def update_games_file(games_path: Path = DEFAULT_GAMES_PATH, today: date | None = None) -> bool:
    """Fetch schedule and new box scores; return True if games.json was modified."""
    today = today or today_local()
    original_raw = games_path.read_text(encoding="utf-8")
    games: list[dict[str, Any]] = json.loads(original_raw)
    normalize_players(games)

    resp = requests.get(SCHEDULE_URL, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    schedule_entries = parse_schedule(resp.text)
    print(f"Schedule page: {len(schedule_entries)} completed game(s) with box score links")

    updated_count = 0
    for game in games:
        if not needs_update(game) and not needs_players(game):
            continue
        gd = game_date(game)
        if gd is not None and gd > today:
            continue  # future game; nothing to fetch yet

        matched = match_schedule_game(game, schedule_entries)
        box_url = (matched or {}).get("boxScoreUrl") or game.get("boxScoreUrl")
        if not box_url:
            print(f"Pending {game.get('id')} ({game.get('displayDate')} vs {game.get('opponent')}): no box score link yet")
            continue

        # One bad box score must not block every other game from updating.
        try:
            box_resp = requests.get(box_url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            box_resp.raise_for_status()
            parsed = parse_boxscore(box_resp.text)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN {game.get('id')}: failed to fetch/parse {box_url}: {exc}", file=sys.stderr)
            continue
        if not parsed:
            print(f"WARN {game.get('id')}: box score at {box_url} could not be parsed", file=sys.stderr)
            continue

        game["status"] = "Final"
        game["time"] = "Final"
        game["stmuScore"] = parsed["stmuScore"]
        game["oppScore"] = parsed["oppScore"]
        game["boxScoreUrl"] = box_url
        game["teamBox"] = parsed["teamBox"]
        game["oppBox"] = parsed["oppBox"]
        game["clarke"] = parsed["clarke"]
        game["players"] = parsed["players"]
        updated_count += 1
        print(f"Updated {game['id']} ({game['displayDate']} vs {game['opponent']}): {parsed['stmuScore']}-{parsed['oppScore']}, {len(parsed['players'])} player lines")

    new_raw = json.dumps(games, indent=2) + "\n"
    if new_raw != original_raw:
        games_path.write_text(new_raw, encoding="utf-8")
        print(f"Saved {updated_count} updated game(s) to {games_path}")
        return True

    print("No new completed game data detected.")
    return False


POLL_INTERVAL = 15 * 60          # poll every 15 min once a game should be over
MAX_WAIT = int(5.5 * 3600)       # a GitHub job may run at most 6 h; stay under it
GAME_LENGTH = timedelta(minutes=105)  # tip-off to final horn, roughly


def tip_time(game: dict[str, Any]) -> datetime | None:
    """Tip-off as an aware CT datetime from date + '2:00 PM CT'; noon if the time is unknown."""
    gd = game_date(game)
    if gd is None:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})\s*([AP])M", game.get("time", "") or "", re.I)
    hour, minute = 12, 0
    if m:
        hour = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "P" else 0)
        minute = int(m.group(2))
    return datetime(gd.year, gd.month, gd.day, hour, minute, tzinfo=LOCAL_TZ)


def next_poll_wait(games: list[dict[str, Any]], now: datetime | None = None) -> int | None:
    """
    Seconds to wait before the workflow should re-run itself, or None when no game needs watching.

    GitHub's cron is best-effort and in practice drops most runs, so on game days the workflow
    keeps itself alive: from the day before a game until its box score is in (or the game is
    2 days old, when the staleness alarm takes over), each run dispatches the next one.
    """
    now = now or datetime.now(LOCAL_TZ)
    today = now.astimezone(LOCAL_TZ).date()
    waits = []
    for game in games:
        gd = game_date(game)
        if gd is None or game.get("status") in NOT_PLAYED_STATUSES or not needs_update(game):
            continue
        if not (today - timedelta(days=1) <= gd <= today + timedelta(days=1)):
            continue
        tip = tip_time(game)
        expected_final = tip + GAME_LENGTH
        until_final = int((expected_final - now).total_seconds())
        waits.append(min(max(POLL_INTERVAL, until_final), MAX_WAIT))
    return min(waits) if waits else None


def write_github_output(**values: Any) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in values.items():
            fh.write(f"{k}={'' if v is None else v}\n")


def check_staleness(games_path: Path = DEFAULT_GAMES_PATH, today: date | None = None) -> list[dict[str, Any]]:
    today = today or today_local()
    games = json.loads(games_path.read_text(encoding="utf-8"))
    return find_stale_games(games, today)


if __name__ == "__main__":
    try:
        update_games_file()
    except Exception as exc:
        print(f"Error updating stats: {exc}", file=sys.stderr)
        sys.exit(1)

    wait = next_poll_wait(json.loads(DEFAULT_GAMES_PATH.read_text(encoding="utf-8")))
    print(f"Next game-day poll: {'in ' + str(wait // 60) + ' min' if wait is not None else 'none needed'}")
    write_github_output(poll_wait=wait)

    stale = check_staleness()
    if stale:
        for g in stale:
            print(
                f"STALE {g.get('id')} ({g.get('displayDate')} vs {g.get('opponent')}): still not Final",
                file=sys.stderr,
            )
        # Data that did update is already saved; the workflow commits it before acting on this code.
        sys.exit(2)
