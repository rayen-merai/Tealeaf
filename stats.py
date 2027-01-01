"""Numbers shown in the sidebar and on the History page. Days follow the user's own timezone."""
from datetime import timedelta


def _today(cur, tz):
    cur.execute("SELECT (now() AT TIME ZONE %s)::date AS d", (tz,))
    return cur.fetchone()["d"]


def per_day(cur, user_id, tz, days=400):
    """{date: (completed focus sessions, focus seconds)} for the last `days` days."""
    cur.execute(
        "SELECT (ended_at AT TIME ZONE %s)::date AS d, "
        "count(*) FILTER (WHERE kind='focus' AND completed) AS n, "
        "COALESCE(sum(actual_sec) FILTER (WHERE kind='focus'), 0) AS secs "
        "FROM session_log WHERE user_id=%s AND ended_at > now() - make_interval(days => %s) GROUP BY 1",
        (tz, user_id, days),
    )
    return {r["d"]: (r["n"], int(r["secs"])) for r in cur.fetchall()}


def streak(day_map, today):
    """Consecutive days with at least one completed focus session (today may still be empty)."""
    d = today if day_map.get(today, (0, 0))[0] > 0 else today - timedelta(days=1)
    count = 0
    while day_map.get(d, (0, 0))[0] > 0:
        count += 1
        d -= timedelta(days=1)
    return count


def sidebar(cur, user_id, tz, goal):
    today = _today(cur, tz)
    days = per_day(cur, user_id, tz, days=120)
    n, secs = days.get(today, (0, 0))
    return {
        "sessions": n,
        "minutes": secs // 60,
        "goal": goal,
        "streak": streak(days, today),
        "goal_met": n >= goal,
    }


def level(n):
    return 0 if n == 0 else 1 if n == 1 else 2 if n <= 3 else 3 if n <= 5 else 4


def history_overview(cur, user_id, tz):
    today = _today(cur, tz)
    days = per_day(cur, user_id, tz)

    # Garden heatmap: 12 week columns, Monday first, ending with the current week
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=11)
    weeks = []
    for w in range(12):
        col = []
        for dow in range(7):
            d = start + timedelta(weeks=w, days=dow)
            n, secs = days.get(d, (0, 0))
            col.append({"date": d, "n": n, "minutes": secs // 60, "level": level(n), "future": d > today})
        weeks.append(col)

    # Last 7 days of focus minutes
    last7 = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        n, secs = days.get(d, (0, 0))
        last7.append({"date": d, "label": d.strftime("%a"), "minutes": secs // 60, "n": n})
    peak = max([x["minutes"] for x in last7] + [1])
    for x in last7:
        x["pct"] = round(100 * x["minutes"] / peak)

    total_n = sum(v[0] for v in days.values())
    total_secs = sum(v[1] for v in days.values())
    week_start = today - timedelta(days=6)
    week_n = sum(v[0] for d, v in days.items() if week_start <= d <= today)
    week_secs = sum(v[1] for d, v in days.items() if week_start <= d <= today)
    best = max([v[0] for v in days.values()] + [0])
    return {
        "weeks": weeks,
        "last7": last7,
        "today_n": days.get(today, (0, 0))[0],
        "week_n": week_n,
        "week_minutes": week_secs // 60,
        "total_n": total_n,
        "total_minutes": total_secs // 60,
        "streak": streak(days, today),
        "best_day": best,
    }


def history_rows(cur, user_id, tz, limit=300):
    cur.execute(
        "SELECT task_title, kind, planned_sec, actual_sec, completed, "
        "(started_at AT TIME ZONE %s) AS s, (ended_at AT TIME ZONE %s) AS e "
        "FROM session_log WHERE user_id=%s ORDER BY ended_at DESC LIMIT %s",
        (tz, tz, user_id, limit),
    )
    return cur.fetchall()


# ---------------------------------------------------------------- the garden: one week as a graph, or a month as a calendar
def range_days(cur, user_id, tz, start, end):
    """{date: (completed focus sessions, focus seconds)} for start..end, both included."""
    cur.execute(
        "SELECT (ended_at AT TIME ZONE %s)::date AS d, "
        "count(*) FILTER (WHERE kind='focus' AND completed) AS n, "
        "COALESCE(sum(actual_sec) FILTER (WHERE kind='focus'), 0) AS secs "
        "FROM session_log WHERE user_id=%s AND (ended_at AT TIME ZONE %s)::date BETWEEN %s AND %s GROUP BY 1",
        (tz, user_id, tz, start, end),
    )
    return {r["d"]: (r["n"], int(r["secs"])) for r in cur.fetchall()}


def _smooth(points, ymin, ymax):
    """SVG path through the points as a soft curve (Catmull-Rom turned into Bezier curves)."""
    if not points:
        return ""
    d = f"M{points[0][0]:.1f},{points[0][1]:.1f}"
    for i in range(len(points) - 1):
        p0, p1, p2 = points[max(i - 1, 0)], points[i], points[i + 1]
        p3 = points[min(i + 2, len(points) - 1)]
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        c1 = (c1[0], min(max(c1[1], ymin), ymax))      # the curve never dips below zero or above the top
        c2 = (c2[0], min(max(c2[1], ymin), ymax))
        d += f" C{c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} {p2[0]:.1f},{p2[1]:.1f}"
    return d


def _ceiling(minutes):
    step = 30 if minutes <= 120 else 60 if minutes <= 480 else 120
    return max(step, -(-minutes // step) * step)


def week_view(cur, user_id, tz, offset, goal):
    """Focus minutes for each day of one Monday-to-Sunday week, as the numbers for a line graph."""
    today = _today(cur, tz)
    try:
        off = max(-520, min(0, int(offset)))
    except (TypeError, ValueError):
        off = 0
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=off)
    sunday = monday + timedelta(days=6)
    days = range_days(cur, user_id, tz, monday, sunday)

    W, H, left, right, top, base = 640, 270, 52, 24, 34, 226
    top_value = _ceiling(max([days.get(monday + timedelta(days=i), (0, 0))[1] // 60 for i in range(7)] + [1]))
    step_x = (W - left - right) / 6
    pts = []
    for i in range(7):
        d = monday + timedelta(days=i)
        n, secs = days.get(d, (0, 0))
        minutes = secs // 60
        future = d > today
        pts.append({"date": d, "label": d.strftime("%a"), "day": d.day, "n": n, "minutes": minutes, "future": future,
                    "today": d == today, "goal_met": n >= goal and not future,
                    "x": round(left + i * step_x, 1), "y": round(base - minutes / top_value * (base - top), 1)})
    drawn = [(p["x"], p["y"]) for p in pts if not p["future"]]
    line = _smooth(drawn, top, base)
    area = f"{line} L{drawn[-1][0]:.1f},{base} L{drawn[0][0]:.1f},{base} Z" if len(drawn) > 1 else ""
    ticks = [{"y": round(base - f * (base - top), 1), "label": f"{round(top_value * f)} min"} for f in (0, 0.5, 1)]

    elapsed = [p for p in pts if not p["future"]]
    total = sum(p["minutes"] for p in pts)
    best = max(elapsed, key=lambda p: p["minutes"]) if elapsed else None
    if monday.year == sunday.year:
        title = f"{monday.strftime('%-d %b')} – {sunday.strftime('%-d %b %Y')}" if monday.month != sunday.month \
            else f"{monday.day} – {sunday.strftime('%-d %b %Y')}"
    else:
        title = f"{monday.strftime('%-d %b %Y')} – {sunday.strftime('%-d %b %Y')}"
    return {
        "kind": "week", "title": title, "points": pts, "line": line, "area": area, "ticks": ticks,
        "W": W, "H": H, "left": left, "right": W - right, "base": base,
        "prev": off - 1, "next": off + 1 if off < 0 else None, "offset": off,
        "total": total, "avg": round(total / max(len(elapsed), 1)),
        "best": best if best and best["minutes"] else None,
        "goal_days": sum(1 for p in pts if p["goal_met"]), "any": total > 0,
    }


def month_view(cur, user_id, tz, key):
    """A calendar month, one leaf per day, darker leaf = more completed sessions."""
    today = _today(cur, tz)
    y, m = today.year, today.month
    try:
        ky, km = (int(x) for x in str(key).split("-"))
        if 2000 <= ky <= today.year and 1 <= km <= 12 and (ky, km) <= (today.year, today.month):
            y, m = ky, km
    except (TypeError, ValueError):
        pass
    first = today.replace(year=y, month=m, day=1)
    nxt = first.replace(year=y + (m == 12), month=m % 12 + 1)
    last = nxt - timedelta(days=1)
    days = range_days(cur, user_id, tz, first, last)
    cells = [None] * first.weekday()
    total_n = total_secs = active = 0
    best = None
    for k in range(last.day):
        d = first + timedelta(days=k)
        n, secs = days.get(d, (0, 0))
        total_n += n
        total_secs += secs
        active += 1 if n else 0
        cell = {"date": d, "day": d.day, "n": n, "minutes": secs // 60, "level": level(n),
                "future": d > today, "today": d == today}
        if n and (best is None or n > best["n"]):
            best = cell
        cells.append(cell)
    prev = first - timedelta(days=1)
    return {
        "kind": "month", "title": first.strftime("%B %Y"), "cells": cells,
        "prev": prev.strftime("%Y-%m") if prev.year >= 2000 else None,
        "next": nxt.strftime("%Y-%m") if nxt <= today else None,
        "total_n": total_n, "total_minutes": total_secs // 60, "active": active, "best": best,
        "any": total_n > 0,
    }