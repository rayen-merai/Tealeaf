"""Pomodoro state machine, stored in PostgreSQL so it survives page reloads and restarts.

A task has: sessions_total, focus_min, break_min, sessions_done.
phase is 'idle', 'focus' or 'break'; phase_started_at says when the current phase began.

Flow: Start -> focus (focus_min) -> break (break_min, starts by itself) -> idle (press Start
for the next session) ... after the last focus session the task is marked done (no break).

settle() is called on every page load. If a phase ended while the page was closed, it is
logged as completed with its real end time and the state moves on.
"""
from datetime import timedelta


def _planned_sec(task, phase):
    return (task["focus_min"] if phase == "focus" else task["break_min"]) * 60


def _log(cur, task, kind, planned, actual, completed, started, ended):
    cur.execute(
        "INSERT INTO session_log (user_id, task_id, task_title, kind, planned_sec, actual_sec, "
        "completed, started_at, ended_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (task["user_id"], task["id"], task["title"], kind, planned, actual, completed, started, ended),
    )


def _save(cur, task):
    cur.execute(
        "UPDATE pomodoro_tasks SET sessions_done=%s, phase=%s, phase_started_at=%s, done=%s WHERE id=%s",
        (task["sessions_done"], task["phase"], task["phase_started_at"], task["done"], task["id"]),
    )


def settle(cur, user_id):
    """Close every phase whose time is over (even if nobody was looking)."""
    cur.execute("SELECT clock_timestamp() AS now")
    now = cur.fetchone()["now"]
    cur.execute(
        "SELECT * FROM pomodoro_tasks WHERE user_id=%s AND phase<>'idle' FOR UPDATE", (user_id,)
    )
    for task in cur.fetchall():
        changed = False
        while task["phase"] != "idle":
            planned = _planned_sec(task, task["phase"])
            end = task["phase_started_at"] + timedelta(seconds=planned)
            if end > now:
                break
            _log(cur, task, task["phase"], planned, planned, True, task["phase_started_at"], end)
            changed = True
            if task["phase"] == "focus":
                task["sessions_done"] += 1
                if task["sessions_done"] >= task["sessions_total"]:
                    task.update(done=True, phase="idle", phase_started_at=None)
                else:
                    task.update(phase="break", phase_started_at=end)
            else:
                task.update(phase="idle", phase_started_at=None)
        if changed:
            _save(cur, task)


def _stop_row(cur, task, now):
    """Stop a running phase early and log it as not completed."""
    planned = _planned_sec(task, task["phase"])
    elapsed = int(min(planned, max(0, (now - task["phase_started_at"]).total_seconds())))
    if elapsed >= 1:
        _log(cur, task, task["phase"], planned, elapsed, False, task["phase_started_at"], now)
    task.update(phase="idle", phase_started_at=None)
    _save(cur, task)


def stop_all(cur, user_id, except_id=None):
    cur.execute("SELECT clock_timestamp() AS now")
    now = cur.fetchone()["now"]
    cur.execute("SELECT * FROM pomodoro_tasks WHERE user_id=%s AND phase<>'idle' FOR UPDATE", (user_id,))
    for task in cur.fetchall():
        if task["id"] != except_id:
            _stop_row(cur, task, now)


def start(cur, user_id, task_id):
    """Start the next focus session of a task. Only one task runs at a time."""
    settle(cur, user_id)
    cur.execute("SELECT * FROM pomodoro_tasks WHERE id=%s AND user_id=%s FOR UPDATE", (task_id, user_id))
    task = cur.fetchone()
    if task is None:
        return "Task not found."
    if task["done"]:
        return "This task is finished. Reset it to grow it again."
    if task["phase"] != "idle":
        return None  # already running
    stop_all(cur, user_id, except_id=task_id)
    cur.execute(
        "UPDATE pomodoro_tasks SET phase='focus', phase_started_at=clock_timestamp() WHERE id=%s", (task_id,)
    )
    return None


def stop(cur, user_id, task_id):
    """Stop a focus session (not counted) or skip a break."""
    settle(cur, user_id)
    cur.execute("SELECT clock_timestamp() AS now")
    now = cur.fetchone()["now"]
    cur.execute("SELECT * FROM pomodoro_tasks WHERE id=%s AND user_id=%s FOR UPDATE", (task_id, user_id))
    task = cur.fetchone()
    if task and task["phase"] != "idle":
        _stop_row(cur, task, now)


def reset(cur, user_id, task_id):
    stop(cur, user_id, task_id)
    cur.execute(
        "UPDATE pomodoro_tasks SET sessions_done=0, done=FALSE, phase='idle', phase_started_at=NULL "
        "WHERE id=%s AND user_id=%s",
        (task_id, user_id),
    )


def list_tasks(cur, user_id):
    """Tasks with remaining seconds for the running phase. Call settle() first."""
    cur.execute(
        "SELECT *, clock_timestamp() AS _now FROM pomodoro_tasks WHERE user_id=%s ORDER BY done, id",
        (user_id,),
    )
    tasks = cur.fetchall()
    for t in tasks:
        if t["phase"] == "idle":
            t["planned"] = t["focus_min"] * 60
            t["remaining"] = t["planned"]
        else:
            t["planned"] = _planned_sec(t, t["phase"])
            elapsed = (t.pop("_now") - t["phase_started_at"]).total_seconds()
            t["remaining"] = max(0, round(t["planned"] - elapsed, 1))
        t.pop("_now", None)
    tasks.sort(key=lambda t: (t["done"], t["phase"] == "idle", t["id"]))
    return tasks
