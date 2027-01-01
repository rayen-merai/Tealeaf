"""PostgreSQL helpers and schema."""
import os
import time
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import RealDictCursor


def connect():
    return psycopg2.connect(
        host=os.getenv("DB_HOST"),
        dbname=os.getenv("POSTGRES_DB"),
        user=os.getenv("POSTGRES_USER"),
        password=os.getenv("POSTGRES_PASSWORD"),
    )


@contextmanager
def cursor():
    """One transaction: commits on success, rolls back on error."""
    conn = connect()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    daily_goal    INT  NOT NULL DEFAULT 4,
    notes         TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Named pomodoro_tasks so it never clashes with the old single-user "tasks" table.
CREATE TABLE IF NOT EXISTS pomodoro_tasks (
    id               SERIAL PRIMARY KEY,
    user_id          INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title            TEXT NOT NULL,
    sessions_total   INT  NOT NULL DEFAULT 4,
    focus_min        INT  NOT NULL DEFAULT 25,
    break_min        INT  NOT NULL DEFAULT 5,
    sessions_done    INT  NOT NULL DEFAULT 0,
    phase            TEXT NOT NULL DEFAULT 'idle',   -- idle | focus | break
    phase_started_at TIMESTAMPTZ,
    done             BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- History. No foreign key on task_id: history stays when a task is deleted.
CREATE TABLE IF NOT EXISTS session_log (
    id          SERIAL PRIMARY KEY,
    user_id     INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    task_id     INT,
    task_title  TEXT NOT NULL,
    kind        TEXT NOT NULL,                       -- focus | break
    planned_sec INT  NOT NULL,
    actual_sec  INT  NOT NULL,
    completed   BOOLEAN NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL,
    ended_at    TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS session_log_user_ended ON session_log (user_id, ended_at DESC);

CREATE TABLE IF NOT EXISTS documents (
    id          SERIAL PRIMARY KEY,
    user_id     INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    filename    TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    size_bytes  BIGINT NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'processing',  -- processing | ready | failed
    error       TEXT,
    n_pages     INT NOT NULL DEFAULT 0,
    n_chunks    INT NOT NULL DEFAULT 0,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id         SERIAL PRIMARY KEY,
    user_id    INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,                        -- user | assistant
    content    TEXT NOT NULL,
    sources    JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_user_id ON chat_messages (user_id, id);

-- ---- sign-in with e-mail / Google / Discord (safe to run on a database from the previous version)
ALTER TABLE users ADD COLUMN IF NOT EXISTS email          TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub     TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS discord_id     TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS background     TEXT NOT NULL DEFAULT 'garden';
ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;   -- Google/Discord accounts have no password
CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower ON users (lower(email)) WHERE email IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub  ON users (google_sub)  WHERE google_sub  IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_discord_id  ON users (discord_id)  WHERE discord_id  IS NOT NULL;
-- accounts made before e-mail existed have nothing to verify and keep logging in with their username
UPDATE users SET email_verified = TRUE WHERE email IS NULL AND NOT email_verified;

-- readable copy of each document, shown in the viewer window
ALTER TABLE documents ADD COLUMN IF NOT EXISTS content JSONB;

-- backgrounds uploaded by the user
CREATE TABLE IF NOT EXISTS backgrounds (
    id          SERIAL PRIMARY KEY,
    user_id     INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    stored_path TEXT NOT NULL,
    mime        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---- rooms: invite link, shared YouTube, text chat (voice/video/screen share are live only)
CREATE TABLE IF NOT EXISTS rooms (
    id         SERIAL PRIMARY KEY,
    code       TEXT UNIQUE NOT NULL,                     -- the secret part of the invite link
    name       TEXT NOT NULL,
    owner_id   INT  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS room_members (
    room_id   INT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id   INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, user_id)
);
CREATE TABLE IF NOT EXISTS room_messages (
    id         SERIAL PRIMARY KEY,
    room_id    INT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id    INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS room_messages_room ON room_messages (room_id, id);

-- ---- profiles: display name, bio and picture (the picture file lives in the uploads volume)
ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS bio          TEXT NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_path  TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_mime  TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_ver   INT NOT NULL DEFAULT 0;
"""


def name_sql(alias="u"):
    """SQL for the name other people see: the display name, or the username when none was set."""
    return f"COALESCE(NULLIF({alias}.display_name, ''), {alias}.username)"


def init_db(retries=15):
    """Create tables. Waits for PostgreSQL to be ready (up to ~30 s)."""
    for _ in range(retries):
        try:
            conn = connect()
            break
        except psycopg2.OperationalError:
            time.sleep(2)
    else:
        raise RuntimeError("Database unreachable")
    try:
        cur = conn.cursor()
        cur.execute(SCHEMA)
        # A restart can interrupt indexing: don't leave documents "processing" forever
        cur.execute(
            "UPDATE documents SET status='failed', error='Interrupted by a restart. Please upload it again.' "
            "WHERE status='processing'"
        )
        conn.commit()
    finally:
        conn.close()