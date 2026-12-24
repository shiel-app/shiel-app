"""Routines, reminders and to-dos: the schedule format, its math, and the chat tools' definitions.

Standard library only, no I/O beyond
loading time zone data. server.py runs the scheduler thread and the tools; shiel/chat/store.py keeps
the rows.

Words: a **routine** is a prompt run on a schedule (each run is a new reply in the routine's own chat);
a **reminder** is fixed text sent as a push at a time (it never calls the model); a **to-do** is an
item on the account's list, with no time.

Stored schedule (one object, plus the routine's `tz`, an IANA zone name):

  {"repeat": "once",    "date": "2026-12-09", "time": "17:00"}
  {"repeat": "daily",   "time": "07:30"}
  {"repeat": "weekly",  "days": ["mon", ...], "time": "07:30", "every": 1, "anchor": "2026-12-08"}
  {"repeat": "monthly", "day": 1, "time": "09:00"}                    (day -1: the last day)
  {"repeat": "monthly", "weekday": "fri", "week": -1, "time": "16:00"}  (week 1-4, -1: the last)
  {"repeat": "hourly",  "every": 2, "from": "08:00", "to": "20:00"}   (routines only)

Any repeating kind may add "ends": {"after": n} or {"on": "YYYY-MM-DD"}. Times are wall-clock in
the zone: a time that doesn't exist that day (clocks go forward) runs at the first minute after the
gap, one that happens twice (clocks go back) runs on its first occurrence. A day of month past the
month's end runs on its last day. `anchor` is the Monday of the week of the first run, so "every
other week" counts from there.

Routes (server.py, signed in, same-origin, scoped to the caller's account):

  GET    /api/routines                 {"routines": [doc + "describe", "upcoming": [ms x3]], "reminders": [...],
                                        "earlier": [fired once-reminders, last 7 days], "tz", "zone_ok",
                                        "devices": push devices}
  POST   /api/routines                 {kind, title, text, schedule | when, tz?, mode?, web?, profile?, quiet_ok?}
                                       -> 201 doc (the user's own form, so no proposal)
  PUT    /api/routines/<id>            partial: enabled, title, text, schedule, tz, mode, web, quiet_ok
  DELETE /api/routines/<id>            the routine goes; its chat stays, as an ordinary chat
  GET    /api/routines/unseen          {"reminders": [{"id", "title", "text", "due": ms}]}: sent reminders not
                                       dismissed yet
  POST   /api/routines/<id>/seen       dismisses one ("last": {"unseen"} is cleared)
  POST   /api/routines/<id>/run        run now / send now; not late, doesn't move next_at
  POST   /api/routines/preview         {"schedule" | "when", "tz"?, "kind"?} -> {"ok", "schedule", "describe",
                                        "upcoming": [ms x3], "problems": [str]}
  GET    /api/todos                    {"open": [...], "done": [checked in the last 30 days]}
  POST   /api/todos                    {"text"} -> 201 item
  PUT    /api/todos/<id>               {"done"?: bool, "text"?}
  DELETE /api/todos/<id>               one item;  DELETE /api/todos?done=1 clears checked items
  POST   /api/proposals/<id>/approve   {"edit": {title, text, kind, schedule, mode, web}} for routine and
                                       reminder proposals (400 with the problem, still waiting, if the
                                       schedule is invalid or over)
"""
import datetime as _dt
import os
import re
import time

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
REPEATS = ("once", "daily", "weekly", "monthly", "hourly")
KINDS = ("routine", "reminder")
RUN_MODES = ("fast", "balanced")

TITLE_CHARS = 60
ROUTINE_TEXT_CHARS = 2000
REMINDER_TEXT_CHARS = 200
MAX_ROUTINES = 20          # enabled routines per account
MAX_REMINDERS = 200        # enabled reminders per account
TODO_CHARS = 200
MAX_TODOS = 500
TODO_KEEP_DONE_S = 30 * 86400
TODO_LIST_MAX = 50
MAX_PROPOSALS_PER_REPLY = 3
EARLIER_S = 7 * 86400      # fired once-reminders stay listed under "Earlier" this long

GRACE_S = 600              # later than this is "late"
HOURLY_LATE_S = 1800
MAX_LATE_S = 12 * 3600
YIELD_S = 15 * 60          # a routine waits for people's replies this long past its time, then runs anyway
SCAN_DAYS = 800            # how far ahead next_after looks before calling a schedule over

QUIET_MARK = "[nothing]"
QUIET_FIRST_LINE_CHARS = 200


# ---------------------------------------------------------------- zones
def zone(tz):
    """(tzinfo, ok) for an IANA name. ok False: the name is missing or can't be loaded (Windows without
    tzdata, a typo), and the computer's own zone is used instead."""
    try:
        from zoneinfo import ZoneInfo
        if isinstance(tz, str) and tz and len(tz) < 64:
            return ZoneInfo(tz), True
    except Exception:   # noqa: BLE001  (ZoneInfoNotFoundError, ValueError on a bad key, no zoneinfo)
        pass
    return local_zone(), False


def local_zone():
    """The computer's zone, with its daylight-saving rules when they can be read."""
    try:
        from zoneinfo import ZoneInfo
        name = local_zone_name()
        if name:
            return ZoneInfo(name)
        if os.path.exists("/etc/localtime"):
            with open("/etc/localtime", "rb") as f:
                return ZoneInfo.from_file(f)
    except Exception:   # noqa: BLE001
        pass
    return _dt.datetime.now().astimezone().tzinfo


def local_zone_name():
    """The computer's IANA zone name ("Europe/London"), or None when it can't be told."""
    name = os.environ.get("TZ", "").lstrip(":")
    if "/" in name and valid_zone(name):
        return name
    try:
        target = os.path.realpath("/etc/localtime")
        m = re.search(r"zoneinfo/(.+)$", target)
        if m and valid_zone(m.group(1)):
            return m.group(1)
    except OSError:
        pass
    try:
        with open("/etc/timezone") as f:
            name = f.read().strip()
        if valid_zone(name):
            return name
    except OSError:
        pass
    return None


def valid_zone(tz):
    return zone(tz)[1]


# ---------------------------------------------------------------- parsing
_TIME = re.compile(r"^\s*(\d{1,2})(?:[:.h](\d{2}))?\s*([ap])?\.?\s*m?\.?\s*$", re.I)


def parse_time(s):
    """"17:00", "7:30", "5pm", "5:30 pm", "17" -> "HH:MM", or None."""
    if isinstance(s, int) and not isinstance(s, bool):
        s = str(s)
    if not isinstance(s, str):
        return None
    s = s.strip().lower()
    if s in ("noon", "midday"):
        return "12:00"
    if s == "midnight":
        return "00:00"
    m = _TIME.match(s)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if not 1 <= h <= 12:
            return None
        h = (h % 12) + (12 if ap == "p" else 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return f"{h:02d}:{mi:02d}"


def _hm(t):
    h, m = t.split(":")
    return int(h), int(m)


def parse_date(s):
    if not isinstance(s, str):
        return None
    try:
        return _dt.date.fromisoformat(s.strip()[:10])
    except ValueError:
        return None


def _day(s):
    """"mon", "Monday", "MON" -> "mon"; None otherwise."""
    if not isinstance(s, str):
        return None
    s = s.strip().lower()[:3]
    return s if s in DAYS else None


def _int(v, lo, hi):
    if isinstance(v, bool):
        return None
    if isinstance(v, str) and re.fullmatch(r"\s*-?\d+\s*", v):
        v = int(v)
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return v if isinstance(v, int) and lo <= v <= hi else None


# ---------------------------------------------------------------- wall clock <-> epoch
def _local(ts, tzinfo):
    return _dt.datetime.fromtimestamp(ts, tzinfo)


def wall_ts(date, hm, tzinfo):
    """Epoch seconds for wall-clock `hm` (h, m) on `date` in the zone. In a gap: the first minute after
    it. Twice in one night: the first time."""
    naive = _dt.datetime(date.year, date.month, date.day, hm[0], hm[1])
    first = naive.replace(tzinfo=tzinfo, fold=0)
    ts = first.timestamp()
    back = _local(ts, tzinfo).replace(tzinfo=None)
    if back == naive:
        return ts
    # Doesn't exist (clocks went forward): step from the earliest reading to the first minute that's past it.
    other = naive.replace(tzinfo=tzinfo, fold=1).timestamp()
    t = (min(ts, other) // 60) * 60
    for _ in range(240):
        if _local(t, tzinfo).replace(tzinfo=None) >= naive:
            return t
        t += 60
    return ts


# ---------------------------------------------------------------- schedule math
def _month_len(y, m):
    return ((_dt.date(y + (m == 12), m % 12 + 1, 1)) - _dt.date(y, m, 1)).days


def _monday(d):
    return d - _dt.timedelta(days=d.weekday())


def times_on(schedule, date):
    """The wall-clock (h, m) times the schedule runs on this date (ignoring ends), earliest first."""
    rep = schedule.get("repeat")
    if rep == "once":
        return [_hm(schedule["time"])] if parse_date(schedule.get("date")) == date else []
    if rep == "daily":
        return [_hm(schedule["time"])]
    if rep == "weekly":
        if DAYS[date.weekday()] not in schedule.get("days", ()):
            return []
        every = schedule.get("every") or 1
        if every > 1:
            anchor = parse_date(schedule.get("anchor")) or _monday(date)
            if ((_monday(date) - _monday(anchor)).days // 7) % every:
                return []
        return [_hm(schedule["time"])]
    if rep == "monthly":
        n = _month_len(date.year, date.month)
        if "day" in schedule:
            d = schedule["day"]
            want = n if d == -1 or d > n else d
            return [_hm(schedule["time"])] if date.day == want else []
        if DAYS[date.weekday()] != schedule.get("weekday"):
            return []
        week = schedule.get("week")
        if week == -1:
            return [_hm(schedule["time"])] if date.day + 7 > n else []
        return [_hm(schedule["time"])] if (date.day - 1) // 7 + 1 == week else []
    if rep == "hourly":
        every = schedule.get("every") or 1
        start = _hm(schedule.get("from") or "00:00")
        end = _hm(schedule.get("to") or "23:59")
        out, mins = [], start[0] * 60 + start[1]
        while mins <= end[0] * 60 + end[1] and mins < 24 * 60:
            out.append(divmod(mins, 60))
            mins += every * 60
        return out
    return []


def next_after(schedule, tz, after_ts):
    """The first run strictly after after_ts (epoch seconds), or None when the schedule is over
    (a once that has passed, or past ends.on). ends.after is counted by the caller (doc["left"])."""
    if not schedule:
        return None
    tzinfo = zone(tz)[0]
    start = _local(after_ts, tzinfo).date() - _dt.timedelta(days=1)
    end_on = parse_date((schedule.get("ends") or {}).get("on")) if schedule.get("repeat") != "once" else None
    if schedule.get("repeat") == "once":
        d = parse_date(schedule.get("date"))
        if not d:
            return None
        ts = wall_ts(d, _hm(schedule["time"]), tzinfo)
        return ts if ts > after_ts else None
    for i in range(SCAN_DAYS):
        d = start + _dt.timedelta(days=i)
        if end_on and d > end_on:
            return None
        for hm in times_on(schedule, d):
            ts = wall_ts(d, hm, tzinfo)
            if ts > after_ts:
                return ts
    return None


def upcoming(schedule, tz, after_ts, n=3, left=None):
    """The next n run times (epoch seconds) after after_ts; fewer when it ends. left: runs remaining."""
    out, t = [], after_ts
    if left is not None:
        n = min(n, left)
    while len(out) < n:
        t = next_after(schedule, tz, t)
        if t is None:
            break
        out.append(t)
    return out


def late_limit(schedule, tz, due_ts):
    """How late (seconds) a run due at due_ts may still happen: always for once, 30 minutes for hourly,
    else half the gap to the next run, at most 12 hours."""
    rep = (schedule or {}).get("repeat")
    if rep == "once":
        return float("inf")
    if rep == "hourly":
        return HOURLY_LATE_S
    nxt = next_after(schedule, tz, due_ts)
    if nxt is None:
        return MAX_LATE_S
    return min(MAX_LATE_S, (nxt - due_ts) / 2)


# ---------------------------------------------------------------- validation
def validate(schedule, kind="routine"):
    """A stored schedule, cleaned: (schedule | None, problems)."""
    if not isinstance(schedule, dict):
        return None, ["Choose when it should run."]
    rep = schedule.get("repeat")
    if rep == "weekdays":
        schedule = dict(schedule, repeat="weekly", days=list(DAYS[:5]))
        rep = "weekly"
    if rep not in REPEATS:
        return None, ["Choose how often it repeats."]
    out, problems = {"repeat": rep}, []
    if rep == "hourly":
        if kind == "reminder":
            return None, ["A reminder repeats at most once a day. Use a routine for something more often."]
        every = _int(schedule.get("every", 1), 1, 24)
        if every is None:
            problems.append("Hourly runs are 1 to 24 hours apart.")
        out["every"] = every or 1
        for k in ("from", "to"):
            if schedule.get(k) not in (None, ""):
                t = parse_time(schedule.get(k))
                if t is None:
                    problems.append("The hours to run between must be times like 08:00.")
                else:
                    out[k] = t
        if out.get("from") and out.get("to") and out["from"] > out["to"]:
            problems.append("The start of the hours must be before the end.")
    else:
        t = parse_time(schedule.get("time"))
        if t is None:
            problems.append("Choose a time, like 17:00.")
        out["time"] = t or "09:00"
    if rep == "once":
        d = parse_date(schedule.get("date"))
        if d is None:
            problems.append("Choose a date.")
        out["date"] = d.isoformat() if d else None
    elif rep == "weekly":
        raw = schedule.get("days") or []
        days = [_day(x) for x in (raw if isinstance(raw, list) else [raw])]
        if not days or None in days:
            problems.append("Choose the days, mon to sun.")
        out["days"] = [x for x in DAYS if x in days]
        every = _int(schedule.get("every", 1), 1, 4)
        if every is None:
            problems.append("Weekly runs repeat every 1 to 4 weeks.")
        out["every"] = every or 1
        if out["every"] > 1:
            a = parse_date(schedule.get("anchor"))
            if a:
                out["anchor"] = _monday(a).isoformat()
    elif rep == "monthly":
        if schedule.get("weekday") is not None or schedule.get("week") is not None:
            wd = _day(schedule.get("weekday"))
            week = _int(schedule.get("week"), -1, 4)
            if wd is None or week in (None, 0):
                problems.append("Choose which weekday of the month: the 1st to 4th, or the last.")
            out["weekday"], out["week"] = wd or "mon", week if week not in (None, 0) else 1
        else:
            day = _int(schedule.get("day"), -1, 31)
            if day in (None, 0):
                problems.append("Choose a day of the month, 1 to 31, or the last day.")
            out["day"] = day if day not in (None, 0) else 1
    ends = schedule.get("ends")
    if rep != "once" and isinstance(ends, dict):
        if ends.get("after") is not None:
            n = _int(ends.get("after"), 1, 1000)
            if n is None:
                problems.append("It can stop after 1 to 1000 times.")
            else:
                out["ends"] = {"after": n}
        elif ends.get("on"):
            d = parse_date(ends.get("on"))
            if d is None:
                problems.append("The end date must be a date.")
            else:
                out["ends"] = {"on": d.isoformat()}
    return (None if problems else out), problems


def normalize(when, now, tz, kind="routine"):
    """The schedule tool's `when` form (or an already stored schedule) -> (stored schedule | None,
    problems). Picks today or tomorrow for a bare time, the next such weekday for "on": "fri", and sets
    the anchor of an every-other-week schedule. The model never computes a date."""
    if not isinstance(when, dict):
        return None, ["Choose when it should run."]
    tzinfo = zone(tz)[0]
    local_now = _local(now, tzinfo)
    today = local_now.date()
    w = dict(when)
    rep = str(w.get("repeat") or "").strip().lower()
    if not rep:
        rep = "once" if (w.get("in_minutes") or w.get("on") or w.get("date")) or not w.get("days") else "weekly"
    times = w.get("times")
    if times is not None and not isinstance(w.get("ends"), dict):
        w["ends"] = {"after": times}
    if rep == "weekdays":
        rep, w["days"] = "weekly", list(DAYS[:5])
    if rep == "weekends":
        rep, w["days"] = "weekly", ["sat", "sun"]
    if rep == "once":
        mins = _int(w.get("in_minutes"), 1, 60 * 24 * 366)
        if mins is not None:
            target = now + mins * 60 + 59
            at = _local(target, tzinfo).replace(second=0, microsecond=0)
            # The stored once-time is wall-clock and resolves to its first occurrence. In the repeated hour
            # when clocks go back that is already past, so move to the first wall minute that is still ahead
            # (the reminder then fires up to an hour late instead of being refused).
            for _ in range(180):
                if wall_ts(at.date(), (at.hour, at.minute), tzinfo) > now:
                    break
                at += _dt.timedelta(minutes=1)
            return validate({"repeat": "once", "date": at.date().isoformat(), "time": f"{at.hour:02d}:{at.minute:02d}"}, kind)
        if w.get("in_minutes") is not None:
            return None, ["\"In minutes\" must be a whole number of minutes."]
        t = parse_time(w.get("time"))
        if t is None:
            return None, ["The time couldn't be read; use 24-hour HH:MM, like 17:00."]
        hm = _hm(t)
        on = w.get("on") if w.get("on") is not None else w.get("date")
        on_s = str(on).strip().lower() if on is not None else ""
        if not on_s:
            d = today if wall_ts(today, hm, tzinfo) > now else today + _dt.timedelta(days=1)
        elif on_s == "today":
            d = today
        elif on_s == "tomorrow":
            d = today + _dt.timedelta(days=1)
        elif _day(on_s) and not parse_date(on_s):
            want = DAYS.index(_day(on_s))
            d = today + _dt.timedelta(days=(want - today.weekday()) % 7)
            if wall_ts(d, hm, tzinfo) <= now:
                d += _dt.timedelta(days=7)
        else:
            d = parse_date(on_s)
            if d is None:
                return None, ["The day couldn't be read; use today, tomorrow, a weekday like fri, or YYYY-MM-DD."]
        if wall_ts(d, hm, tzinfo) <= now:
            return None, ["That time has already passed."]
        return validate({"repeat": "once", "date": d.isoformat(), "time": t}, kind)
    if rep == "weekly":
        days = w.get("days")
        if not days and w.get("on"):
            days = [w.get("on")]
        if isinstance(days, str):
            days = [x for x in re.split(r"[\s,]+", days) if x]
        s = {"repeat": "weekly", "days": days, "time": w.get("time"), "every": w.get("every", 1), "ends": w.get("ends")}
        sched, problems = validate(s, kind)
        if sched and sched["every"] > 1:
            first = next_after(dict(sched, every=1), tz, now)
            sched["anchor"] = (parse_date(w.get("anchor")) or (_local(first, tzinfo).date() if first else today))
            sched["anchor"] = _monday(sched["anchor"]).isoformat()
        return sched, problems
    if rep == "monthly":
        s = {"repeat": "monthly", "time": w.get("time"), "ends": w.get("ends")}
        day = w.get("day_of_month", w.get("day"))
        wd = w.get("weekday")
        if wd is None and w.get("week") is not None:
            ds = w.get("days") or []
            wd = ds[0] if isinstance(ds, list) and ds else ds if isinstance(ds, str) else None
        if w.get("week") is not None or wd is not None:
            s.update(weekday=wd, week=w.get("week"))
        else:
            s["day"] = day
        return validate(s, kind)
    if rep == "daily":
        return validate({"repeat": "daily", "time": w.get("time"), "ends": w.get("ends")}, kind)
    if rep == "hourly":
        return validate({"repeat": "hourly", "every": w.get("every", 1), "from": w.get("from"), "to": w.get("to"),
                         "ends": w.get("ends")}, kind)
    return validate(dict(w, repeat=rep), kind)


# ---------------------------------------------------------------- describe
def fmt_time(t, h12=False):
    """"07:30" -> "7:30" (24-hour) or "7:30 AM"."""
    h, m = _hm(t)
    if h12:
        return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
    return f"{h}:{m:02d}"


def fmt_date(d, today=None):
    s = f"{DAY_NAMES[d.weekday()][:3]} {d.day} {MONTHS[d.month - 1]}"
    return s + (f" {d.year}" if today and d.year != today.year else "")


def fmt_when(ts, tz, h12=False, now=None):
    """"Tue 9 Dec, 07:30" for a run time; "Today, 17:00" / "Tomorrow, 17:00" near now."""
    tzinfo = zone(tz)[0]
    dt = _local(ts, tzinfo)
    t = fmt_time(f"{dt.hour:02d}:{dt.minute:02d}", h12)
    if now is not None:
        today = _local(now, tzinfo).date()
        if dt.date() == today:
            return f"Today, {t}"
        if dt.date() == today + _dt.timedelta(days=1):
            return f"Tomorrow, {t}"
        return f"{fmt_date(dt.date(), today)}, {t}"
    return f"{fmt_date(dt.date())}, {t}"


def _ordinal(n):
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _join(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def describe(schedule, tz=None, now=None, h12=False):
    """"Weekdays at 7:30", "Every other Tuesday at 9:00", "Last Friday of the month at 16:00",
    "Tomorrow at 17:00". now: for once ("Today", "Tomorrow"); h12: a 12-hour clock."""
    if not schedule:
        return "No time set"
    rep = schedule.get("repeat")
    at = f" at {fmt_time(schedule['time'], h12)}" if schedule.get("time") else ""
    if rep == "once":
        d = parse_date(schedule.get("date"))
        if d is None:
            return "No time set"
        today = _local(now, zone(tz)[0]).date() if now is not None else None
        if today and d == today:
            return f"Today{at}"
        if today and d == today + _dt.timedelta(days=1):
            return f"Tomorrow{at}"
        return f"{fmt_date(d, today)}{at}"
    if rep == "daily":
        s = f"Every day{at}"
    elif rep == "weekly":
        days, every = schedule.get("days") or [], schedule.get("every") or 1
        names = [DAY_NAMES[DAYS.index(d)] for d in days]
        if len(days) == 7:
            s = f"Every day{at}" if every == 1 else f"Every day, every {every} weeks{at}"
        elif days == list(DAYS[:5]):
            s = f"Weekdays{at}" if every == 1 else f"Weekdays, every {'other' if every == 2 else every} week{'s' if every > 2 else ''}{at}"
        elif days == ["sat", "sun"]:
            s = f"Weekends{at}" if every == 1 else f"Weekends, every {'other' if every == 2 else every} week{'s' if every > 2 else ''}{at}"
        elif len(days) == 1:
            pre = {1: "Every", 2: "Every other"}.get(every, f"Every {every} weeks on")
            s = f"{pre} {names[0]}{at}"
        else:
            short = _join([n[:3] for n in names])
            s = f"{short}{at}" if every == 1 else f"Every {'other' if every == 2 else str(every)} week{'s' if every > 2 else ''} on {short}{at}"
    elif rep == "monthly":
        if "day" in schedule:
            d = schedule["day"]
            s = f"Last day of the month{at}" if d == -1 else f"Monthly on the {_ordinal(d)}{at}"
        else:
            week = schedule.get("week")
            which = "Last" if week == -1 else ("First", "Second", "Third", "Fourth")[max(1, min(4, week or 1)) - 1]
            s = f"{which} {DAY_NAMES[DAYS.index(schedule.get('weekday') or 'mon')]} of the month{at}"
    elif rep == "hourly":
        every = schedule.get("every") or 1
        s = "Every hour" if every == 1 else f"Every {every} hours"
        if schedule.get("from") or schedule.get("to"):
            s += f", {fmt_time(schedule.get('from') or '00:00', h12)}–{fmt_time(schedule.get('to') or '23:59', h12)}"
    else:
        return "No time set"
    ends = schedule.get("ends") or {}
    if ends.get("after"):
        n = ends["after"]
        s += f", {n} time{'s' if n != 1 else ''}"
    elif ends.get("on"):
        d = parse_date(ends["on"])
        if d:
            s += f", until {fmt_date(d)}"
    return s


def zone_label(tz):
    """"London time" for "Europe/London"; the name itself for odd ones."""
    if not tz:
        return "this computer's time"
    city = tz.rsplit("/", 1)[-1].replace("_", " ")
    return f"{city} time" if city and city != "UTC" else "UTC"


# ---------------------------------------------------------------- quiet replies
_WRAP = re.compile(r"^[\s`*_\"'“”‘’>]+|[\s`*_\"'“”‘’.!,;:]+$")


def is_quiet(reply):
    """Whether a routine run's reply is the "nothing to report" marker: alone (whitespace, trailing
    punctuation, backticks, quotes or * around it allowed), or as the first line of a short reply."""
    if not isinstance(reply, str):
        return False
    text = reply.strip()
    if not text:
        return False
    first = text.split("\n", 1)[0]
    if _WRAP.sub("", first).lower() != QUIET_MARK:
        return False
    return first == text or len(text) <= QUIET_FIRST_LINE_CHARS


# ---------------------------------------------------------------- documents
def clean_title(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:TITLE_CHARS]


def clean_text(s, kind):
    limit = ROUTINE_TEXT_CHARS if kind == "routine" else REMINDER_TEXT_CHARS
    s = str(s or "").strip()
    if kind == "reminder":
        s = re.sub(r"\s+", " ", s)
    return s, len(s) <= limit


def new_id():
    import secrets
    return "r_" + secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")


def check_doc(fields, now, tz, kind=None):
    """Validates a routine/reminder from a form, an edited card or a proposal payload. Returns
    (clean fields, problems). fields may have "schedule" (stored shape) or "when" (tool shape)."""
    kind = kind or fields.get("kind")
    if kind not in KINDS:
        return None, ["Choose Reminder or Routine."]
    problems = []
    title = clean_title(fields.get("title"))
    text, ok = clean_text(fields.get("text"), kind)
    if not ok:
        limit = ROUTINE_TEXT_CHARS if kind == "routine" else REMINDER_TEXT_CHARS
        problems.append(f"The text can be at most {limit} characters; it's {len(text)}.")
    if not text:
        problems.append("Write what Shiel should answer each time." if kind == "routine" else "Write the reminder.")
    if not title:
        title = clean_title(text.split("\n", 1)[0]) or ("Routine" if kind == "routine" else "Reminder")
    raw = fields.get("schedule") if fields.get("schedule") is not None else fields.get("when")
    sched, sp = normalize(raw, now, tz, kind)
    problems += sp
    out = {"kind": kind, "title": title, "text": text, "schedule": sched, "tz": tz}
    if kind == "routine":
        out["mode"] = fields.get("mode") if fields.get("mode") in RUN_MODES else "balanced"
        out["web"] = fields.get("web") is not False
        out["quiet_ok"] = fields.get("quiet_ok") is not False
    if sched and next_after(sched, tz, now) is None:
        problems.append("That time has already passed." if sched["repeat"] == "once" else "That schedule has already ended.")
    return out, problems


def public(doc, now=None, h12=False):
    """A routine document as the page sees it: with "describe" and "upcoming" (ms x3)."""
    now = time.time() if now is None else now
    out = {k: v for k, v in doc.items() if k not in ("email",)}
    sched, tz = doc.get("schedule"), doc.get("tz")
    out["describe"] = describe(sched, tz, now, h12)
    if doc.get("enabled") and sched:
        nxt = doc.get("next_at")
        rest = upcoming(sched, tz, nxt, 2) if nxt else upcoming(sched, tz, now, 3)
        times = ([nxt] if nxt else []) + rest
        left = doc.get("left")
        out["upcoming"] = [round(t * 1000) for t in (times[:left] if left is not None else times)[:3]]
    else:
        out["upcoming"] = []
    out["zone"] = zone_label(tz)
    return out


# ---------------------------------------------------------------- the chat tools
SCHEDULE_TOOL = {"type": "function", "function": {
    "name": "schedule",
    "description": (
        "Set up a reminder or a routine when the user asks for something at a time or on a schedule "
        "(\"remind me at 5 to…\", \"every Monday tell me…\"). Use \"reminder\" when the same short text should "
        "be sent each time. Use \"routine\" when you should write something new each time (news, weather, a "
        "plan, a check-in). Fill `when` from the user's words: don't work out dates yourself. Nothing is set "
        "until the user confirms the card. Don't use this tool unless the user asked for something scheduled."),
    "parameters": {"type": "object", "required": ["what", "title", "text", "when"], "properties": {
        "what": {"type": "string", "enum": list(KINDS)},
        "title": {"type": "string", "description": "A short name, at most 60 characters: \"Call Mum\", \"Weekday plan\"."},
        "text": {"type": "string", "description": "Reminder: the words to send. Routine: the request to answer each "
                                                  "time, written as the user would ask it."},
        "when": {"type": "object", "properties": {
            "repeat": {"type": "string", "enum": ["once", "daily", "weekdays", "weekly", "monthly", "hourly"]},
            "time": {"type": "string", "description": "24-hour HH:MM, e.g. 17:00."},
            "in_minutes": {"type": "integer", "description": "Once, relative: \"in 20 minutes\" is 20."},
            "on": {"type": "string", "description": "Once: \"today\", \"tomorrow\", a weekday such as \"fri\", "
                                                    "or YYYY-MM-DD only if the user gave a date."},
            "days": {"type": "array", "items": {"type": "string", "enum": list(DAYS)}},
            "every": {"type": "integer", "description": "Weekly: 2 for every other week. Hourly: hours between runs."},
            "day_of_month": {"type": "integer", "description": "Monthly: 1-31, or -1 for the last day."},
            "week": {"type": "integer", "description": "Monthly by weekday: 1-4, or -1 for the last one; use with days."},
            "from": {"type": "string", "description": "Hourly: first run of the day, HH:MM."},
            "to": {"type": "string", "description": "Hourly: last run of the day, HH:MM."},
            "times": {"type": "integer", "description": "Stop after this many times, if the user said so."}}}}},
}}

TODO_TOOL = {"type": "function", "function": {
    "name": "todo",
    "description": ("The user's to-do list. add: put items on it. done: check items off by id. list: read it. "
                    "Use it when the user asks to add to, check or read their list. It has no times; for a time "
                    "use schedule."),
    "parameters": {"type": "object", "required": ["action"], "properties": {
        "action": {"type": "string", "enum": ["add", "done", "list"]},
        "items": {"type": "array", "items": {"type": "string"}, "description": "add: each at most 200 characters."},
        "ids": {"type": "array", "items": {"type": "string"}, "description": "done: ids like t12, from list."}}},
}}

TOOL_NAMES = {"schedule", "todo"}


def run_prompt(title):
    """Added to the system prompt of a scheduled run."""
    return (f"\n\nThis is a scheduled run of a routine the user set up (\"{clean_title(title)}\"). They aren't in "
            "the chat right now; they'll read your reply later. If the request is to check for something and "
            f"there's nothing worth telling them, reply with only: {QUIET_MARK}")


def late_prefix(due_ts, tz, h12=False):
    dt = _local(due_ts, zone(tz)[0])
    return f"Late (due {fmt_time(f'{dt.hour:02d}:{dt.minute:02d}', h12)}): "
