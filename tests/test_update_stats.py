import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import update_stats  # noqa: E402

SAMPLE_SCHEDULE_HTML = """
<ul>
  <li class="sidearm-schedule-game sidearm-schedule-game-completed">
    <div class="sidearm-schedule-game-opponent-date"><span>Dec 5 (Sat)</span></div>
    <div class="sidearm-schedule-game-opponent-name">Western New Mexico</div>
    <a href="/sports/mens-basketball/stats/2026-27/western-new-mexico/boxscore/8629">Box Score</a>
  </li>
</ul>
"""

SAMPLE_BOXSCORE_HTML = """
<table>
  <caption>Western New Mexico 61</caption>
  <thead>
    <tr>
      <th>##</th><th>Player</th><th>GS</th><th>MIN</th><th>FG</th><th>3PT</th><th>FT</th>
      <th>ORB-DRB</th><th>REB</th><th>PF</th><th>A</th><th>TO</th><th>BLK</th><th>STL</th><th>PTS</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>TM</td><td>TEAM</td><td></td><td>0</td><td>0-0</td><td>0-0</td><td>0-0</td><td>1-2</td><td>3</td><td>0</td><td>0</td><td>1</td><td>0</td><td>0</td><td>0</td></tr>
    <tr><td></td><td>Totals</td><td>-</td><td>200</td><td>22-55</td><td>6-19</td><td>11-15</td><td>8-22</td><td>30</td><td>18</td><td>10</td><td>14</td><td>2</td><td>5</td><td>61</td></tr>
  </tbody>
</table>
<table>
  <caption>St. Mary's (TX) 74</caption>
  <thead>
    <tr>
      <th>##</th><th>Player</th><th>GS</th><th>MIN</th><th>FG</th><th>3PT</th><th>FT</th>
      <th>ORB-DRB</th><th>REB</th><th>PF</th><th>A</th><th>TO</th><th>BLK</th><th>STL</th><th>PTS</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>32</td><td>Clarke, Ayden</td><td></td><td>12</td><td>2-4</td><td>1-2</td><td>2-2</td><td>1-3</td><td>4</td><td>1</td><td>2</td><td>1</td><td>0</td><td>1</td><td>7</td></tr>
    <tr><td></td><td>Totals</td><td>-</td><td>200</td><td>27-58</td><td>8-20</td><td>12-16</td><td>10-25</td><td>35</td><td>14</td><td>15</td><td>9</td><td>3</td><td>7</td><td>74</td></tr>
  </tbody>
</table>
"""


class UpdateStatsTests(unittest.TestCase):
    def test_parse_schedule(self):
        entries = update_stats.parse_schedule(SAMPLE_SCHEDULE_HTML)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["displayDate"], "Dec 5 (Sat)")
        self.assertEqual(entries[0]["opponent"], "Western New Mexico")
        self.assertEqual(
            entries[0]["boxScoreUrl"],
            "https://rattlerathletics.com/sports/mens-basketball/stats/2026-27/western-new-mexico/boxscore/8629",
        )

    def test_parse_boxscore_with_clarke(self):
        parsed = update_stats.parse_boxscore(SAMPLE_BOXSCORE_HTML)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["stmuScore"], 74)
        self.assertEqual(parsed["oppScore"], 61)
        self.assertEqual(parsed["teamBox"]["oreb"], 10)
        self.assertEqual(parsed["teamBox"]["fgm"], 27)
        self.assertEqual(parsed["oppBox"]["fga"], 55)
        self.assertTrue(parsed["clarke"]["played"])
        self.assertEqual(parsed["clarke"]["pts"], 7)
        self.assertEqual(parsed["clarke"]["dreb"], 3)
        # Every StMU player line is kept (TEAM / Totals rows are not players)
        self.assertEqual(len(parsed["players"]), 1)
        p = parsed["players"][0]
        self.assertEqual(p["name"], "Ayden Clarke")
        self.assertEqual(p["jersey"], "32")
        self.assertEqual((p["pts"], p["reb"], p["ast"], p["stl"], p["blk"], p["to"], p["pf"]), (7, 4, 2, 1, 0, 1, 1))

    def test_display_name(self):
        self.assertEqual(update_stats.display_name("Jones, Lawyer"), "Lawyer Jones")
        self.assertEqual(update_stats.display_name("*Winitana,  Paora"), "Paora Winitana")
        self.assertEqual(update_stats.display_name("KD Davis"), "KD Davis")
        self.assertEqual(update_stats.display_name("05 Banks, Amare"), "Amare Banks")
        self.assertEqual(update_stats.display_name("Amare 05 Banks"), "Amare Banks")
        self.assertEqual(update_stats.clean_jersey("05"), "5")
        self.assertEqual(update_stats.clean_jersey("00"), "00")
        self.assertEqual(update_stats.clean_jersey("32"), "32")

    def test_final_game_without_players_is_backfilled(self):
        g = {
            "id": "g7", "date": "2026-12-05", "displayDate": "Dec 5 (Sat)", "time": "Final",
            "opponent": "Western New Mexico", "status": "Final", "stmuScore": 74, "oppScore": 61,
            "boxScoreUrl": "", "teamBox": {"fga": 1}, "oppBox": {"fga": 1},
            "clarke": update_stats.empty_clarke(),
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "games.json"
            path.write_text(json.dumps([g], indent=2) + "\n", encoding="utf-8")
            with patch.object(update_stats.requests, "get",
                              side_effect=[MagicMock(text=SAMPLE_SCHEDULE_HTML), MagicMock(text=SAMPLE_BOXSCORE_HTML)]):
                self.assertTrue(update_stats.update_games_file(path, today=date(2026, 12, 6)))
            updated = json.loads(path.read_text(encoding="utf-8"))[0]
            self.assertEqual(updated["players"][0]["name"], "Ayden Clarke")
            # Missing player lines alone never trip the staleness alarm
            g_no_players = dict(g)
            self.assertEqual(update_stats.find_stale_games([g_no_players], date(2026, 12, 20)), [])

    def test_update_games_file_writes_only_when_changed(self):
        games = [
            {
                "id": "g7",
                "date": "2026-12-05",
                "displayDate": "Dec 5 (Sat)",
                "time": "3:00 PM CT",
                "opponent": "Western New Mexico",
                "status": "Upcoming",
                "stmuScore": None,
                "oppScore": None,
                "boxScoreUrl": "",
                "clarke": update_stats.empty_clarke(),
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "games.json"
            path.write_text(json.dumps(games, indent=2) + "\n", encoding="utf-8")

            sched_resp = MagicMock(text=SAMPLE_SCHEDULE_HTML)
            box_resp = MagicMock(text=SAMPLE_BOXSCORE_HTML)

            with patch.object(update_stats.requests, "get", side_effect=[sched_resp, box_resp]):
                changed = update_stats.update_games_file(path, today=date(2026, 12, 6))

            self.assertTrue(changed)
            updated = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(updated[0]["status"], "Final")
            self.assertEqual(updated[0]["stmuScore"], 74)
            self.assertEqual(updated[0]["oppScore"], 61)
            self.assertTrue(updated[0]["clarke"]["played"])

            # Second run with same data should detect no changes
            sched_resp2 = MagicMock(text=SAMPLE_SCHEDULE_HTML)
            with patch.object(update_stats.requests, "get", return_value=sched_resp2):
                changed_again = update_stats.update_games_file(path, today=date(2026, 12, 6))
            self.assertFalse(changed_again)

    def _game(self, gid, d, display, opp, status="Upcoming"):
        return {
            "id": gid, "date": d, "displayDate": display, "time": "3:00 PM CT",
            "opponent": opp, "status": status, "stmuScore": None, "oppScore": None,
            "boxScoreUrl": "", "clarke": update_stats.empty_clarke(),
        }

    def test_future_games_are_not_fetched(self):
        games = [self._game("g8", "2026-12-09", "Dec 9 (Wed)", "DBU")]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "games.json"
            path.write_text(json.dumps(games, indent=2) + "\n", encoding="utf-8")
            get = MagicMock(return_value=MagicMock(text=SAMPLE_SCHEDULE_HTML))
            with patch.object(update_stats.requests, "get", get):
                changed = update_stats.update_games_file(path, today=date(2026, 12, 6))
            self.assertFalse(changed)
            self.assertEqual(get.call_count, 1)  # schedule only, no box score request

    def test_one_failing_boxscore_does_not_block_others(self):
        schedule = SAMPLE_SCHEDULE_HTML.replace(
            "</ul>",
            '<li class="sidearm-schedule-game sidearm-schedule-game-completed">'
            '<div class="sidearm-schedule-game-opponent-date"><span>Dec 3 (Thu)</span></div>'
            '<div class="sidearm-schedule-game-opponent-name">Sul Ross State</div>'
            '<a href="/boxscore.aspx?id=8628">Box Score</a></li></ul>',
        )
        games = [
            self._game("g6", "2026-12-03", "Dec 3 (Thu)", "Sul Ross State"),
            self._game("g7", "2026-12-05", "Dec 5 (Sat)", "Western New Mexico"),
        ]
        bad = MagicMock()
        bad.raise_for_status.side_effect = update_stats.requests.HTTPError("503")
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "games.json"
            path.write_text(json.dumps(games, indent=2) + "\n", encoding="utf-8")
            responses = [MagicMock(text=schedule), bad, MagicMock(text=SAMPLE_BOXSCORE_HTML)]
            with patch.object(update_stats.requests, "get", side_effect=responses):
                changed = update_stats.update_games_file(path, today=date(2026, 12, 6))
            self.assertTrue(changed)
            updated = {g["id"]: g for g in json.loads(path.read_text(encoding="utf-8"))}
            self.assertEqual(updated["g6"]["status"], "Upcoming")
            self.assertEqual(updated["g7"]["status"], "Final")

    def test_staleness_alarm(self):
        games = [
            self._game("g6", "2026-12-03", "Dec 3 (Thu)", "Sul Ross State"),
            self._game("g7", "2026-12-05", "Dec 5 (Sat)", "Western New Mexico"),
            self._game("g8", "2026-12-09", "Dec 9 (Wed)", "DBU"),
            self._game("gp", "2026-12-01", "Dec 1 (Tue)", "Somebody", status="Postponed"),
        ]
        today = date(2026, 12, 6)
        stale_ids = [g["id"] for g in update_stats.find_stale_games(games, today)]
        # g6 is 3 days old and not Final -> alarm. g7 (yesterday) still inside its grace day.
        self.assertEqual(stale_ids, ["g6"])
        self.assertEqual(
            [g["id"] for g in update_stats.find_stale_games(games, date(2026, 12, 7))], ["g6", "g7"]
        )

    def test_game_day_polling(self):
        from datetime import datetime
        tz = update_stats.LOCAL_TZ
        g = self._game("g8", "2026-12-09", "Dec 9 (Wed)", "DBU")
        g["time"] = "2:00 PM CT"
        wait = update_stats.next_poll_wait
        # Evening before: sleep the max hop toward tip-off
        self.assertEqual(wait([g], datetime(2026, 12, 8, 20, 0, tzinfo=tz)), update_stats.MAX_WAIT)
        # Morning of: wake about when the game should be final (2:00 PM + 105 min = 3:45 PM)
        self.assertEqual(wait([g], datetime(2026, 12, 9, 11, 56, tzinfo=tz)), (3 * 60 + 49) * 60)
        # After the game, box score not posted yet: poll every 15 min
        self.assertEqual(wait([g], datetime(2026, 12, 9, 19, 0, tzinfo=tz)), update_stats.POLL_INTERVAL)
        # Next day, still missing: keep polling
        self.assertEqual(wait([g], datetime(2026, 12, 10, 9, 0, tzinfo=tz)), update_stats.POLL_INTERVAL)
        # Two days later: stop polling (staleness alarm takes over)
        self.assertIsNone(wait([g], datetime(2026, 12, 11, 9, 0, tzinfo=tz)))
        # Game is Final with box scores: nothing to watch
        done = dict(g, status="Final", teamBox={"fga": 1}, oppBox={"fga": 1})
        self.assertIsNone(wait([done], datetime(2026, 12, 9, 19, 0, tzinfo=tz)))
        # Far-off game: nothing to watch
        self.assertIsNone(wait([g], datetime(2026, 12, 5, 9, 0, tzinfo=tz)))


if __name__ == "__main__":
    unittest.main()
