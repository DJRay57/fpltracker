"""
Per-match player data the snapshot scripts don't capture, plus fixture difficulty:

  player_gw_history.csv : one row per player per match -- minutes, starts,
                          points, goals, assists, expected goals/assists,
                          defensive contribution, clean sheets, saves, bonus.
  fixtures.csv          : every upcoming fixture with FPL's 1-5 difficulty
                          rating for each side (lower = easier).

The API keeps match history, so player_gw_history.csv is simply rebuilt in
full -- but only once per finished gameweek, and only for players who have
played this season (a few hundred calls). fixtures.csv is rebuilt every run
from one player per club (20 calls), because kick-off times and postponements
move.

A failed or partial fetch never overwrites a good file: the old one is kept.
"""

import csv
import os
import time

import http_retry

BASE = "https://draft.premierleague.com/api"
SEASON = "2026-27"
SEASON_DIR = os.path.join("seasons", SEASON)
POSITION_LABELS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}

HISTORY_FILE = os.path.join(SEASON_DIR, "player_gw_history.csv")
HISTORY_STATS = [
    "minutes", "starts", "total_points", "goals_scored", "assists",
    "expected_goals", "expected_assists", "expected_goal_involvements", "expected_goals_conceded",
    "defensive_contribution", "clearances_blocks_interceptions", "tackles", "recoveries",
    "clean_sheets", "goals_conceded", "saves", "bonus", "bps",
    "yellow_cards", "red_cards", "own_goals", "penalties_missed", "penalties_saved",
]
HISTORY_FIELDS = ["gameweek", "fixture_id", "player_id", "player_name", "position", "team",
                  "opponent", "was_home", "result"] + HISTORY_STATS

FIXTURES_FILE = os.path.join(SEASON_DIR, "fixtures.csv")
FIXTURES_FIELDS = ["gameweek", "fixture_id", "kickoff_time", "home_team", "away_team",
                   "home_difficulty", "away_difficulty"]

MAX_FAILURE_SHARE = 0.05  # more failed player fetches than this and the old file is kept
PAUSE = 0.1               # seconds between calls, to go easy on the API


def fetch(url):
    r = http_retry.get(url, timeout=10)
    r.raise_for_status()
    return r.json()


def write_csv(filename, fieldnames, rows):
    """Write to a temp file then swap it in, so a crash never leaves half a file."""
    tmp = filename + ".tmp"
    with open(tmp, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, filename)
    print(f"  -> Wrote {len(rows)} rows to {filename}")


def latest_gw_in_history():
    if not os.path.exists(HISTORY_FILE):
        return 0
    with open(HISTORY_FILE, newline="") as f:
        gws = [int(r["gameweek"]) for r in csv.DictReader(f) if r.get("gameweek")]
    return max(gws, default=0)


def history_rows(element, summary, teams, last_finished):
    rows = []
    for h in summary.get("history", []):
        gw = h.get("event")
        if gw is None or gw > last_finished:
            continue  # skip a gameweek that is still being played
        detail = h.get("detail") or ""
        rows.append({
            "gameweek": gw,
            "fixture_id": h.get("fixture", ""),
            "player_id": element["id"],
            "player_name": element["web_name"],
            "position": POSITION_LABELS.get(element["element_type"], "?"),
            "team": teams.get(element["team"], element["team"]),
            "opponent": teams.get(h.get("opponent_team"), h.get("opponent_team", "")),
            "was_home": "(H)" in detail if detail else h.get("was_home", ""),
            "result": detail.split(") ", 1)[-1] if ") " in detail else "",
            **{k: h.get(k, "") for k in HISTORY_STATS},
        })
    return rows


def add_fixtures(fixtures, summary, teams):
    """Each player's summary lists his club's upcoming fixtures, with the
    difficulty from his club's side. Two clubs' views make one full row."""
    for fx in summary.get("fixtures", []):
        fid = fx.get("id")
        if fid is None:
            continue
        row = fixtures.setdefault(fid, {
            "gameweek": fx.get("event", ""),
            "fixture_id": fid,
            "kickoff_time": fx.get("kickoff_time", ""),
            "home_team": teams.get(fx.get("team_h"), fx.get("team_h", "")),
            "away_team": teams.get(fx.get("team_a"), fx.get("team_a", "")),
            "home_difficulty": "",
            "away_difficulty": "",
        })
        side = "home_difficulty" if fx.get("is_home") else "away_difficulty"
        row[side] = fx.get("difficulty", "")


def main():
    os.makedirs(SEASON_DIR, exist_ok=True)
    bootstrap = fetch(f"{BASE}/bootstrap-static")
    elements = bootstrap["elements"]
    teams = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    finished = [e["id"] for e in bootstrap["events"]["data"] if e["finished"]]
    last_finished = max(finished, default=0)

    have = latest_gw_in_history()
    rebuild = last_finished > have
    print(f"Last finished GW {last_finished}; history file has up to GW {have}"
          f" -> {'rebuilding history' if rebuild else 'history up to date'}")

    fixtures = {}
    fetched_clubs = set()

    if rebuild:
        played = [el for el in elements if (el.get("minutes") or 0) > 0]
        rows, failures = [], 0
        for i, el in enumerate(played, 1):
            try:
                summary = fetch(f"{BASE}/element-summary/{el['id']}")
            except Exception as exc:  # noqa: BLE001 -- one bad player shouldn't stop the rest
                failures += 1
                print(f"  ! {el['web_name']} (id {el['id']}): {exc}")
                continue
            rows.extend(history_rows(el, summary, teams, last_finished))
            if el["team"] not in fetched_clubs:
                add_fixtures(fixtures, summary, teams)
                fetched_clubs.add(el["team"])
            if i % 100 == 0:
                print(f"  {i}/{len(played)} players fetched")
            time.sleep(PAUSE)
        if played and failures / len(played) > MAX_FAILURE_SHARE:
            print(f"  {failures} of {len(played)} fetches failed -- keeping the existing {HISTORY_FILE}")
        else:
            rows.sort(key=lambda r: (r["gameweek"], r["player_id"]))
            write_csv(HISTORY_FILE, HISTORY_FIELDS, rows)

    # Fixtures: one player from every club not already covered above
    for team_id in teams:
        if team_id in fetched_clubs:
            continue
        el = next((e for e in elements if e["team"] == team_id), None)
        if el is None:
            continue
        try:
            add_fixtures(fixtures, fetch(f"{BASE}/element-summary/{el['id']}"), teams)
            fetched_clubs.add(team_id)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! fixtures for {teams[team_id]}: {exc}")
        time.sleep(PAUSE)

    if len(fetched_clubs) < len(teams):
        print(f"  Only {len(fetched_clubs)} of {len(teams)} clubs fetched -- keeping the existing {FIXTURES_FILE}")
    elif fixtures:
        rows = sorted(fixtures.values(), key=lambda r: (r["gameweek"] or 0, r["kickoff_time"] or "", r["fixture_id"]))
        write_csv(FIXTURES_FILE, FIXTURES_FIELDS, rows)

    print("\nDone!")


if __name__ == "__main__":
    main()
