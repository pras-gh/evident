"""US equity trading sessions: which one a moment falls in.

A filing alert says when EDGAR accepted the filing and which trading session
that was. Under 23-hour trading, a filing accepted at 9:30 p.m. ET is traded
within minutes, in the overnight session, not at the next morning's open.

The schedule is Nasdaq's, from https://www.nasdaq.com/23-5-trading (read
2026-12-02):

* **Overnight**, 9:00 p.m.–3:55 a.m. ET: new, from Sunday 6 December 2026,
  "pending SIP readiness as well as any applicable SEC rule changes".
* **Pre-market**, 4:00–9:30 a.m. ET, and **after-hours**, 4:00–8:00 p.m. ET:
  the extended hours that run today.
* **Regular**, 9:30 a.m.–4:00 p.m. ET, opened and closed by the crosses.
* **A pause**, 8:00–9:00 p.m. ET daily, industry-wide, for the change of
  trade date. Trades from 9 p.m. to midnight carry the next day's date.
* **The week** runs from 9 p.m. ET Sunday to 8 p.m. ET Friday. After a holiday
  that falls Monday to Thursday, trading starts again at 9 p.m. that evening.

Exchange holidays and early closes are NYSE's published calendar
(https://www.nyse.com/markets/hours-calendars, read 2026-12-02): on an early
close, the regular session ends at 1:00 p.m. and late trading at 5:00 p.m.
Before the overnight session starts, the market is closed from 8 p.m. to 4 a.m.

All of it is `SCHEDULE`, one constant. If the launch date moves, or a new
year's holidays are published, that is the one place to change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal, Mapping
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

Kind = Literal["overnight", "premarket", "regular", "after_hours", "pause", "closed"]


@dataclass(frozen=True, slots=True)
class Window:
    kind: Kind
    #: ET wall clock; `start` is in the window, `end` is not
    start: time
    end: time
    label: str


@dataclass(frozen=True, slots=True)
class Schedule:
    #: where the times come from
    source: str
    #: the first overnight session opens then. Before it, 8 p.m.–4 a.m. ET is closed.
    overnight_from: datetime
    #: one trading day, from the overnight session that opens it, in ET.
    #: The overnight session starts the evening before the trade date.
    windows: tuple[Window, ...]
    #: no trade date on these: closed all day, and the evening before
    holidays: Mapping[date, str]
    #: the regular session ends at 1:00 p.m., late trading at 5:00 p.m.
    early_closes: frozenset[date]


SCHEDULE = Schedule(
    source="https://www.nasdaq.com/23-5-trading and "
           "https://www.nyse.com/markets/hours-calendars, read 2026-12-02",
    overnight_from=datetime(2026, 12, 6, 21, 0, tzinfo=ET),
    windows=(
        Window("overnight", time(21, 0), time(3, 55), "Overnight session (9:00 p.m.–3:55 a.m. ET)"),
        Window("pause", time(3, 55), time(4, 0), "Between sessions (3:55–4:00 a.m. ET)"),
        Window("premarket", time(4, 0), time(9, 30), "Pre-market (4:00–9:30 a.m. ET)"),
        Window("regular", time(9, 30), time(16, 0), "Regular session (9:30 a.m.–4:00 p.m. ET)"),
        Window("after_hours", time(16, 0), time(20, 0), "After-hours (4:00–8:00 p.m. ET)"),
        Window("pause", time(20, 0), time(21, 0), "Daily pause (8:00–9:00 p.m. ET)"),
    ),
    holidays={
        date(2026, 1, 1): "New Year's Day", date(2026, 1, 19): "Martin Luther King, Jr. Day",
        date(2026, 2, 16): "Washington's Birthday", date(2026, 4, 3): "Good Friday",
        date(2026, 5, 25): "Memorial Day", date(2026, 6, 19): "Juneteenth",
        date(2026, 7, 3): "Independence Day (observed)", date(2026, 9, 7): "Labor Day",
        date(2026, 11, 26): "Thanksgiving Day", date(2026, 12, 25): "Christmas Day",
        date(2027, 1, 1): "New Year's Day", date(2027, 1, 18): "Martin Luther King, Jr. Day",
        date(2027, 2, 15): "Washington's Birthday", date(2027, 3, 26): "Good Friday",
        date(2027, 5, 31): "Memorial Day", date(2027, 6, 18): "Juneteenth (observed)",
        date(2027, 7, 5): "Independence Day (observed)", date(2027, 9, 6): "Labor Day",
        date(2027, 11, 25): "Thanksgiving Day", date(2027, 12, 24): "Christmas Day (observed)",
        date(2028, 1, 17): "Martin Luther King, Jr. Day",
        date(2028, 2, 21): "Washington's Birthday", date(2028, 4, 14): "Good Friday",
        date(2028, 5, 29): "Memorial Day", date(2028, 6, 19): "Juneteenth",
        date(2028, 7, 4): "Independence Day", date(2028, 9, 4): "Labor Day",
        date(2028, 11, 23): "Thanksgiving Day", date(2028, 12, 25): "Christmas Day",
    },
    early_closes=frozenset({date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26),
                            date(2028, 7, 3), date(2028, 11, 24)}),
)

#: the published calendar runs through this year; later holidays are unknown
CALENDAR_THROUGH = max(SCHEDULE.holidays).year

EARLY_CLOSE = time(13, 0)
EARLY_LATE_CLOSE = time(17, 0)


@dataclass(frozen=True, slots=True)
class Session:
    kind: Kind
    #: "After-hours (4:00–8:00 p.m. ET)", "Market closed: Thanksgiving Day"
    label: str
    #: the trading day the moment belongs to; None when the market is closed
    trade_date: date | None


def is_trading_day(d: date, schedule: Schedule = SCHEDULE) -> bool:
    return d.weekday() < 5 and d not in schedule.holidays


def _in(t: time, w: Window) -> bool:
    if w.start <= w.end:
        return w.start <= t < w.end
    return t >= w.start or t < w.end                 # spans midnight


def _closed(why: str) -> Session:
    return Session("closed", f"Market closed: {why}", None)


_EARLY_REGULAR = Window("regular", time(9, 30), EARLY_CLOSE,
                        "Regular session (early close, 9:30 a.m.–1:00 p.m. ET)")
_EARLY_LATE = Window("after_hours", EARLY_CLOSE, EARLY_LATE_CLOSE,
                     "After-hours (early close, 1:00–5:00 p.m. ET)")


def session_at(when: datetime, schedule: Schedule = SCHEDULE) -> Session:
    """The trading session `when` falls in. `when` must be timezone-aware:
    EDGAR's acceptance times are, and a naive one would be read in the
    server's zone."""
    if when.tzinfo is None:
        raise ValueError("session_at needs an aware datetime")
    et = when.astimezone(ET)
    t = et.time()
    w = next(w for w in schedule.windows if _in(t, w))
    opens = schedule.windows[0].start                 # the overnight session, 9 p.m.
    launch = schedule.overnight_from
    before_launch = _closed(f"overnight trading starts {launch.day} {launch:%B %Y}")

    def closed_on(d: date) -> Session:
        return _closed(schedule.holidays.get(d, "weekend"))

    if w.kind == "pause" and w.start == schedule.windows[-1].start:
        # 8–9 p.m.: between today's trading and the overnight session that
        # opens the next trading day. A pause only with trading on both sides.
        today, upcoming = et.date(), et.date() + timedelta(days=1)
        if not is_trading_day(today, schedule):
            return closed_on(today)
        if datetime.combine(today, opens, ET) < launch:
            return before_launch
        if not is_trading_day(upcoming, schedule):
            return closed_on(upcoming)
        return Session("pause", w.label, upcoming)

    # From 9 p.m. a moment belongs to the next day's trading; before, to today's.
    trade_date = et.date() + timedelta(days=1) if t >= opens else et.date()
    if not is_trading_day(trade_date, schedule):
        return closed_on(trade_date)
    if w.kind in ("overnight", "pause") and et < launch:
        return before_launch
    if trade_date in schedule.early_closes:
        if w.kind == "regular":
            w = _EARLY_REGULAR if t < EARLY_CLOSE else _EARLY_LATE
        elif w.kind == "after_hours":
            if t >= EARLY_LATE_CLOSE:
                return _closed("early close")
            w = _EARLY_LATE
    return Session(w.kind, w.label, trade_date)
