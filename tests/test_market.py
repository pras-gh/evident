"""Trading sessions (`parallx_parser.market`): which one a filing landed in.

Every moment is given in UTC, as EDGAR's acceptance times are, and read in
New York time. The 23-hour market starts on Sunday 6 December 2026 at 9 p.m.
ET; before that the evenings and nights are closed.
"""
from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

from parallx_parser.market import (CALENDAR_THROUGH, ET, SCHEDULE, is_trading_day,
                                   session_at)


def et(y, mo, d, h, mi=0, s=0) -> datetime:
    """A New York wall-clock time, as the UTC instant EDGAR would report."""
    return datetime(y, mo, d, h, mi, s, tzinfo=ET).astimezone(timezone.utc)


class Day(unittest.TestCase):
    """Wednesday 9 December 2026: a full 23-hour trading day."""

    def kind(self, when):
        return session_at(when).kind

    def test_the_regular_session_and_its_edges(self):
        self.assertEqual(self.kind(et(2026, 12, 9, 9, 29, 59)), "premarket")
        s = session_at(et(2026, 12, 9, 9, 30))
        self.assertEqual((s.kind, s.label, s.trade_date),
                         ("regular", "Regular session (9:30 a.m.–4:00 p.m. ET)", date(2026, 12, 9)))
        self.assertEqual(self.kind(et(2026, 12, 9, 15, 59, 59)), "regular")
        self.assertEqual(self.kind(et(2026, 12, 9, 16)), "after_hours")
        self.assertEqual(self.kind(et(2026, 12, 9, 19, 59, 59)), "after_hours")

    def test_the_pause_belongs_to_the_next_trade_date(self):
        s = session_at(et(2026, 12, 9, 20, 30))
        self.assertEqual((s.kind, s.label, s.trade_date),
                         ("pause", "Daily pause (8:00–9:00 p.m. ET)", date(2026, 12, 10)))

    def test_overnight_trades_carry_the_next_days_date(self):
        s = session_at(et(2026, 12, 9, 21))
        self.assertEqual((s.kind, s.label, s.trade_date),
                         ("overnight", "Overnight session (9:00 p.m.–3:55 a.m. ET)",
                          date(2026, 12, 10)))
        after_midnight = session_at(et(2026, 12, 10, 2, 15))
        self.assertEqual((after_midnight.kind, after_midnight.trade_date),
                         ("overnight", date(2026, 12, 10)))
        self.assertEqual(self.kind(et(2026, 12, 10, 3, 54, 59)), "overnight")
        self.assertEqual(self.kind(et(2026, 12, 10, 3, 55)), "pause")
        self.assertEqual(self.kind(et(2026, 12, 10, 4)), "premarket")

    def test_a_trade_date_has_23_hours_of_trading(self):
        minutes: dict[str, int] = {}
        t = et(2026, 12, 8, 20)
        while t < et(2026, 12, 9, 21):
            s = session_at(t)
            if s.trade_date == date(2026, 12, 9):
                minutes[s.kind] = minutes.get(s.kind, 0) + 1
            t += timedelta(minutes=1)
        self.assertEqual(minutes, {"pause": 65, "overnight": 415, "premarket": 330,
                                   "regular": 390, "after_hours": 240})
        # 8 p.m. to 8 p.m.: the hour's pause, then 23 hours from the overnight open
        # to the after-hours close (its five minutes at 3:55 a.m. included)
        self.assertEqual(sum(minutes.values()), 24 * 60)
        self.assertEqual(sum(minutes.values()) - 60, 23 * 60)

    def test_a_naive_time_is_refused(self):
        with self.assertRaises(ValueError):
            session_at(datetime(2026, 12, 9, 14, 0))


class Launch(unittest.TestCase):
    """Before Sunday 6 December 2026, 9 p.m. ET, nights are closed."""

    def test_before_the_launch_evenings_and_nights_are_closed(self):
        for when in (et(2026, 12, 2, 20, 30), et(2026, 12, 2, 21, 30), et(2026, 12, 3, 2)):
            s = session_at(when)
            self.assertEqual((s.kind, s.label, s.trade_date),
                             ("closed", "Market closed: overnight trading starts 6 December 2026",
                              None), when)
        self.assertEqual(session_at(et(2026, 12, 3, 3, 57)).kind, "closed")

    def test_extended_hours_run_as_they_do_today(self):
        self.assertEqual(session_at(et(2026, 12, 3, 4)).kind, "premarket")
        self.assertEqual(session_at(et(2026, 12, 3, 17)).kind, "after_hours")

    def test_the_first_overnight_session(self):
        self.assertEqual(session_at(et(2026, 12, 6, 20, 59)).label, "Market closed: weekend")
        s = session_at(et(2026, 12, 6, 21))
        self.assertEqual((s.kind, s.trade_date), ("overnight", date(2026, 12, 7)))
        self.assertEqual(s.trade_date, SCHEDULE.overnight_from.date() + timedelta(days=1))


class Calendar(unittest.TestCase):
    def test_the_week_runs_from_sunday_evening_to_friday_evening(self):
        self.assertEqual(session_at(et(2026, 12, 11, 19, 59)).kind, "after_hours")   # Friday
        self.assertEqual(session_at(et(2026, 12, 11, 20, 30)).label, "Market closed: weekend")
        self.assertEqual(session_at(et(2026, 12, 11, 23)).label, "Market closed: weekend")
        self.assertEqual(session_at(et(2026, 12, 12, 12)).label, "Market closed: weekend")
        self.assertEqual(session_at(et(2026, 12, 13, 20, 59)).kind, "closed")       # Sunday
        s = session_at(et(2026, 12, 13, 21))
        self.assertEqual((s.kind, s.trade_date), ("overnight", date(2026, 12, 14)))

    def test_a_holiday_and_the_evening_before_it(self):
        self.assertEqual(session_at(et(2026, 12, 25, 12)).label, "Market closed: Christmas Day")
        self.assertEqual(session_at(et(2026, 12, 24, 21, 30)).label,
                         "Market closed: Christmas Day")
        # Monday 18 January 2027: closed from Sunday evening, open again at 9 p.m.
        self.assertEqual(session_at(et(2027, 1, 17, 22)).label,
                         "Market closed: Martin Luther King, Jr. Day")
        self.assertEqual(session_at(et(2027, 1, 18, 10)).kind, "closed")
        self.assertEqual(session_at(et(2027, 1, 18, 20, 30)).kind, "closed")
        s = session_at(et(2027, 1, 18, 21))
        self.assertEqual((s.kind, s.trade_date), ("overnight", date(2027, 1, 19)))

    def test_an_early_close(self):
        # Thursday 24 December 2026: the regular session ends at 1 p.m., late trading at 5
        s = session_at(et(2026, 12, 24, 12, 59))
        self.assertEqual((s.kind, s.label),
                         ("regular", "Regular session (early close, 9:30 a.m.–1:00 p.m. ET)"))
        s = session_at(et(2026, 12, 24, 13))
        self.assertEqual((s.kind, s.label),
                         ("after_hours", "After-hours (early close, 1:00–5:00 p.m. ET)"))
        self.assertEqual(session_at(et(2026, 12, 24, 16, 30)).kind, "after_hours")
        self.assertEqual(session_at(et(2026, 12, 24, 17)).label, "Market closed: early close")
        self.assertEqual(session_at(et(2026, 12, 23, 22)).trade_date, date(2026, 12, 24),
                         "the night before an early close trades for it")

    def test_daylight_saving_time_moves_the_session_in_utc(self):
        # 13:45 UTC is 8:45 a.m. EST on Friday 12 March 2027, and 9:45 a.m. EDT
        # on Monday 15 March, after the clocks changed on the 14th
        self.assertEqual(session_at(datetime(2027, 3, 12, 13, 45, tzinfo=timezone.utc)).kind,
                         "premarket")
        self.assertEqual(session_at(datetime(2027, 3, 15, 13, 45, tzinfo=timezone.utc)).kind,
                         "regular")

    def test_trading_days(self):
        self.assertTrue(is_trading_day(date(2026, 12, 2)))
        self.assertFalse(is_trading_day(date(2026, 12, 5)))         # Saturday
        self.assertFalse(is_trading_day(date(2027, 3, 26)))         # Good Friday
        self.assertGreaterEqual(CALENDAR_THROUGH, 2028)

    def test_every_minute_of_a_week_has_a_session(self):
        kinds = set()
        t = et(2026, 12, 13, 0)
        while t < et(2026, 12, 20, 0):
            s = session_at(t)
            self.assertTrue(s.label)
            self.assertEqual(s.trade_date is None, s.kind == "closed", t)
            kinds.add(s.kind)
            t += timedelta(minutes=5)
        self.assertEqual(kinds, {"overnight", "pause", "premarket", "regular", "after_hours",
                                 "closed"})


if __name__ == "__main__":
    unittest.main()
