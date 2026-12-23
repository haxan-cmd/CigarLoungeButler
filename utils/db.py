"""
utils/db.py — Async Postgres layer replacing utils/sheets.py.

Drop-in replacement: same data shapes returned, no SheetCache needed.
Connection pool is initialised once on bot startup via db_init().
"""

import functools
import os
import json
import asyncpg
import time as _time
from datetime import datetime

import config  # dependency-free by design, so no import cycle
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
from utils.counting import judge, MAX_COUNT

_pool: asyncpg.Pool | None = None


async def db_init():
    """Call once at bot startup to create the connection pool."""
    global _pool
    # Sizing: the submission queue is serial per guild, but _bg_tasks is detached
    # and unbounded, so a burst of submissions opens many connections at once. At
    # max_size=10 that saturated silently — asyncpg waits for a free connection
    # with no timeout, so the symptom was "everything got slow", not an error.
    _pool = await asyncpg.create_pool(
        os.environ['DATABASE_URL'],
        min_size=int(os.environ.get('DB_POOL_MIN', 4)),
        max_size=int(os.environ.get('DB_POOL_MAX', 24)),
        # A query that hangs must not hold a connection forever.
        command_timeout=float(os.environ.get('DB_COMMAND_TIMEOUT', 30)),
        max_inactive_connection_lifetime=300,
    )
    await _ensure_indexes()
    await _ensure_schema()
    await _backfill_legacy_ids()
    print("[DB] Postgres pool ready.")
    await _log_db_latency()


async def _log_db_latency():
    """Print how far away the database is. Every page and command makes many round trips,
    so a public-proxy DATABASE_URL (or a database in another region) slows everything even
    though each query is quick. Railway's private host should be about 1-2 ms."""
    try:
        from urllib.parse import urlparse
        host = urlparse(os.environ.get('DATABASE_URL', '')).hostname or ''
        async with _pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
            t0 = _time.monotonic()
            for _ in range(5):
                await conn.fetchval("SELECT 1")
            ms = (_time.monotonic() - t0) / 5 * 1000
        kind = 'private network' if host.endswith('.internal') else 'NOT the private network'
        print(f"[DB] round trip {ms:.1f} ms ({kind})"
              + (" - slow: check DATABASE_URL and region" if ms > 10 else ""))
    except Exception as e:
        print(f"[DB] latency check skipped: {e}")


async def _backfill_legacy_ids():
    """Stamp discord_id onto legacy_bounties / legacy_feats rows that don't have one,
    by matching their stored name against the players table (name + IGNs). Idempotent:
    only touches NULL-id rows, so it's safe to run on every startup. Once stamped, a
    row is found by id and survives any future rename."""
    try:
        name_to_id = await get_name_to_id_map()
        if not name_to_id:
            return
        pool = _pool_check()
        stamped = 0
        async with pool.acquire() as conn:
            for tbl in ('legacy_bounties', 'legacy_feats'):
                rows = await conn.fetch(
                    f"SELECT id, player_name FROM {tbl} WHERE discord_id IS NULL")
                for r in rows:
                    did = name_to_id.get((r['player_name'] or '').strip().lower())
                    if did:
                        await conn.execute(
                            f"UPDATE {tbl} SET discord_id = $1 WHERE id = $2", did, r['id'])
                        stamped += 1
        if stamped:
            print(f"[DB] Backfilled discord_id onto {stamped} legacy rows.")
    except Exception as e:
        print(f"[DB] legacy id backfill skipped: {e}")


# Hot-path indexes. These columns are filtered on constantly (per-player and
# per-board lookups); without them Postgres full-scans the table every time.
_INDEXES = [
    ("idx_submissions_discord_id", "submissions",      "(discord_id)"),
    ("idx_submissions_link",       "submissions",      "(message_link)"),
    ("idx_ld_board_discord",       "leaderboard_data", "(board_name, discord_id)"),
    ("idx_ld_discord_id",          "leaderboard_data", "(discord_id)"),
    ("idx_ld_message_link",        "leaderboard_data", "(message_link)"),
    ("idx_bounty_players_title",   "bounty_players",   "(bounty_title)"),
    # Same-lobby lookup filters on map + submission time (then fuzzy-matches the
    # lobby kill total in Python), so index those two columns.
    ("idx_submissions_map_time",   "submissions",      "(map, submitted_at)"),
    # CHIVGAMI lookup: "has this exact TD/K/D statline happened before" filters on the
    # three stat columns, so index the triple.
    ("idx_submissions_statline",   "submissions",      "(takedowns, kills, deaths)"),
    ("idx_sub_rosters_sid",        "submission_rosters", "(submission_id)"),
    ("idx_lab_opens_time",         "lab_opens",          "(opened_at)"),
    ("idx_bot_events_cat_time",    "bot_events",         "(category, ts)"),
    ("idx_join_requests_token",    "join_requests",      "(token)"),
    ("idx_bounty_suggestions_msg", "bounty_suggestions", "(message_id)"),
    ("idx_bounty_suggestions_stat","bounty_suggestions", "(status)"),
    ("idx_page_views_time",        "page_views",         "(viewed_at)"),
    ("idx_page_views_path",        "page_views",         "(path)"),
    ("idx_ai_usage_time",          "ai_usage",           "(ts)"),
    ("idx_ai_usage_provider",      "ai_usage",           "(provider, model)"),
]


# All post-creation DDL. Runs once at startup. Never put ALTER/CREATE inside
# per-call query functions (each takes a brief ACCESS EXCLUSIVE lock).
_SCHEMA_STATEMENTS = [
    # /reset_boards: one row per reset. payload = the boards as the website showed them.
    "CREATE TABLE IF NOT EXISTS board_archives ("
    "name TEXT PRIMARY KEY, archived_at TIMESTAMP NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS leaderboard_archive ("
    "id BIGSERIAL PRIMARY KEY, archive_name TEXT NOT NULL, board_name TEXT, player_name TEXT, "
    "discord_id TEXT, score BIGINT, message_link TEXT, weapon TEXT)",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS score BIGINT",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS igns TEXT[] DEFAULT '{}'",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS kills_100_count INTEGER",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS takedowns_200_count INTEGER",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS triple_count INTEGER",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS card_featured_boards TEXT",
    "ALTER TABLE bounties ADD COLUMN IF NOT EXISTS bonus_completions TEXT DEFAULT '[]'",
    "ALTER TABLE bounties ADD COLUMN IF NOT EXISTS grace_delete_at TIMESTAMP",
    "CREATE TABLE IF NOT EXISTS hundred_handed ("
    "id SERIAL PRIMARY KEY, discord_id TEXT NOT NULL, player_name TEXT, "
    "subclass TEXT NOT NULL, weapon TEXT NOT NULL, achieved_at TIMESTAMP DEFAULT NOW(), "
    "UNIQUE(discord_id, subclass, weapon))",
    "CREATE TABLE IF NOT EXISTS counting_state ("
    "id INT PRIMARY KEY DEFAULT 1, current INT DEFAULT 0, last_user TEXT, "
    "record INT DEFAULT 0, total_counts BIGINT DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS counting_users ("
    "discord_id TEXT PRIMARY KEY, name TEXT, counts INT DEFAULT 0, breaks INT DEFAULT 0)",
    # Butler reply feedback: one row per AI reply, updated in place as players
    # react or reply to it. The raw material for prompt tuning — see /butler_report.
    "CREATE TABLE IF NOT EXISTS butler_feedback ("
    "message_id TEXT PRIMARY KEY, created_at TIMESTAMP DEFAULT NOW(), "
    "player_name TEXT, trigger TEXT, response TEXT, ctx_kind TEXT, "
    "reactions TEXT DEFAULT '', positive INT DEFAULT 0, negative INT DEFAULT 0, "
    "replies INT DEFAULT 0)",
    # Legacy tables were keyed by player NAME, so a rename hid a player's bounty/feat
    # credit off their card (the Eggplant/Ascension/Ser Wolf whack-a-mole). Add a
    # discord_id so a stamped row is found by id regardless of what they rename to.
    "ALTER TABLE legacy_bounties ADD COLUMN IF NOT EXISTS discord_id TEXT",
    "ALTER TABLE legacy_feats ADD COLUMN IF NOT EXISTS discord_id TEXT",
    # legacy_marks was missed when the other two were stamped. A rename silently
    # detached a player's whole mark history (786 marks across 6 players, found
    # 2026-07-20), taking their weapon ranks and mastery badges with it.
    "ALTER TABLE legacy_marks ADD COLUMN IF NOT EXISTS discord_id TEXT",
    # season_bonus was name-keyed too. A rename mid-season split a player in two
    # on the championship table: category points under the new name, an orphaned
    # bonus row under the old one.
    "ALTER TABLE season_bonus ADD COLUMN IF NOT EXISTS discord_id TEXT",
    # Faction banner kill totals (the big "AGATHA 642 / MASON 604" numbers). These are
    # read far more reliably than the roster-summed total_lobby_kills, and the (min,max)
    # pair is a much stronger same-lobby fingerprint — two different games rarely share
    # both team totals. Used by get_lobbymates to stop false-positive lobby matches.
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS team_total_kills INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS enemy_total_kills INTEGER",
    # Best teammate's KILLS on the submitter's side — the kills cousin of second_place_td
    # (best teammate TD, which TUFF uses). Stored so the Kill Gap board is edit- and
    # rebuild-aware exactly like TUFF (gap = player kills - best_teammate_kill).
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS best_teammate_kill INTEGER",
    # FALSE from the moment a run is saved until its boards, card and post are done, so a
    # run cut off by a restart or timeout can be found and finished (cogs/recovery.py).
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS finished BOOLEAN DEFAULT TRUE",
    # Peasant board: its own isolated table so it never touches marks, weapon
    # boards, or mastery. One row per logged Peasant Run; the board dedupes to the
    # best score per player per map at render time.
    "CREATE TABLE IF NOT EXISTS peasant_runs ("
    "id SERIAL PRIMARY KEY, submitted_at TIMESTAMP DEFAULT NOW(), "
    "discord_id TEXT, player_name TEXT, map TEXT NOT NULL, score INTEGER, "
    "takedowns INTEGER, kills INTEGER, deaths INTEGER, message_link TEXT)",
    # The Peasant board lives at a single message the mod chooses (any channel or
    # thread). Kept OUT of the leaderboards table on purpose, so the generic board
    # machinery never renders it as a weapon board.
    "ALTER TABLE peasant_runs ADD COLUMN IF NOT EXISTS kind TEXT DEFAULT 'performance'",
    "CREATE TABLE IF NOT EXISTS peasant_board ("
    "id INT PRIMARY KEY DEFAULT 1, channel_id TEXT, message_id TEXT)",
    # The combined All-Time Titles board (Grand Marshal / Weapons Master / Campaign
    # Master rankings), pinned at a single mod-chosen message in the feats forum.
    "CREATE TABLE IF NOT EXISTS titles_board ("
    "id INT PRIMARY KEY DEFAULT 1, channel_id TEXT, message_id TEXT)",
    # Parsed lobby roster per submission: the NAMES the vision parser reads off
    # the scoreboard (it already OCRs every row for the team/enemy stat arrays;
    # we now keep the names too). Ground-truth lobby membership -> accurate
    # nemesis/ally without the time-window guess. One row per other player.
    "CREATE TABLE IF NOT EXISTS submission_rosters ("
    "submission_id INTEGER NOT NULL, name TEXT NOT NULL, side TEXT, "
    "takedowns INTEGER, kills INTEGER)",
    # One row per time someone opens a Stats Lab link (the token carries the
    # opener's id/name). Lets a mod see if the Lab is actually being used.
    "CREATE TABLE IF NOT EXISTS lab_opens ("
    "id SERIAL PRIMARY KEY, discord_id TEXT, name TEXT, opened_at TIMESTAMP DEFAULT NOW())",
    # Sighting counter for auto-learned IGNs: a vision-read name is only promoted
    # to players.igns once it RECURS (>=2), so a one-off wrong-row read / OCR slip
    # never sticks (what polluted the witness-protection board with foreign names).
    "CREATE TABLE IF NOT EXISTS ign_pending ("
    "discord_id TEXT NOT NULL, name TEXT NOT NULL, seen INTEGER DEFAULT 1, "
    "PRIMARY KEY (discord_id, name))",
    # Persistent bot event log — survives restarts / Railway's ~1000-line truncation.
    # Only curated, review-worthy events are written (errors, deploys, fabrication
    # flags, vision failures, Butler Q&A), buffered and flushed in batches. 30-day
    # retention. Reviewed via /logs.
    "CREATE TABLE IF NOT EXISTS bot_events ("
    "id BIGSERIAL PRIMARY KEY, ts TIMESTAMP DEFAULT NOW(), "
    "category TEXT NOT NULL, level TEXT DEFAULT 'inf', message TEXT)",
    # Website "Apply to join" requests: a public form creates one (pending); a mod
    # accepts (mints a single-use invite) or denies it from the admin channel; the
    # applicant's status page reads the outcome by (id, token).
    "CREATE TABLE IF NOT EXISTS join_requests ("
    "id BIGSERIAL PRIMARY KEY, token TEXT NOT NULL, ign TEXT, note TEXT, "
    "status TEXT DEFAULT 'pending', invite_url TEXT, message_id TEXT, "
    "decided_by TEXT, created_at TIMESTAMP DEFAULT NOW(), decided_at TIMESTAMP)",
    # Discord OAuth account-linking on the apply form (added after launch).
    "ALTER TABLE join_requests ADD COLUMN IF NOT EXISTS discord_id TEXT",
    "ALTER TABLE join_requests ADD COLUMN IF NOT EXISTS discord_username TEXT",
    "ALTER TABLE join_requests ADD COLUMN IF NOT EXISTS avatar TEXT",
    # Community bounty suggestions: /suggest_bounty posts one to the public board where
    # members upvote; mods shortlist / use / dismiss it. status: open|shortlisted|used|dismissed.
    "CREATE TABLE IF NOT EXISTS bounty_suggestions ("
    "id BIGSERIAL PRIMARY KEY, discord_id TEXT, name TEXT, text TEXT, "
    "status TEXT DEFAULT 'open', message_id TEXT, "
    "decided_by TEXT, created_at TIMESTAMP DEFAULT NOW(), decided_at TIMESTAMP)",
    # Pointer (single row id=1) to the pinned "Top Suggestions" leaderboard message.
    "CREATE TABLE IF NOT EXISTS suggestion_board ("
    "id INTEGER PRIMARY KEY DEFAULT 1, channel_id TEXT, message_id TEXT)",
    # Privacy-first website traffic: one row per human page view (home / lab / hof /
    # join). No IP, no cookies — 'visitor' is a salted, DAILY-ROTATING sha256 of
    # ip+ua so same-day repeat views collapse to one visitor but nothing is stored
    # that can be traced back to a person or linked across days. Referrer + UA kept
    # (truncated) for source/browser breakdowns. Viewed via the token-gated /traffic
    # dashboard.
    "CREATE TABLE IF NOT EXISTS page_views ("
    "id BIGSERIAL PRIMARY KEY, viewed_at TIMESTAMP DEFAULT NOW(), "
    "path TEXT, referrer TEXT, ua TEXT, visitor TEXT)",
    # Per-call AI token usage, buffered in-process and flushed in batches (like
    # bot_events), for the /dev dashboard. provider = openai | gemini; purpose = a
    # short tag (chat / quip / vision …). completion = VISIBLE output tokens only;
    # reasoning/thinking tokens are stored separately but billed at the output rate.
    "CREATE TABLE IF NOT EXISTS ai_usage ("
    "id BIGSERIAL PRIMARY KEY, ts TIMESTAMP DEFAULT NOW(), "
    "provider TEXT, model TEXT, purpose TEXT, "
    "prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, "
    "reasoning_tokens INTEGER DEFAULT 0)",
    # Structured, VALIDATED player preferences declared in the Butler's polls (favourite
    # weapon/map/faction/subclass). One row per (player, key); the value is always a
    # config-validated enum, never free text — the safe alternative to the free-form memory
    # that got abused. Lets the Butler reference "your professed favourite".
    "CREATE TABLE IF NOT EXISTS butler_prefs ("
    "discord_id TEXT NOT NULL, pref_key TEXT NOT NULL, pref_value TEXT NOT NULL, "
    "updated_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (discord_id, pref_key))",
]


_COUNTING_SCHEMA = """
-- Reference copy of the counting-only bootstrap in utils/db.py.
-- Names are separate from the pre-existing counting_state/counting_users tables.
CREATE TABLE IF NOT EXISTS counting_games (
    channel_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL,
    current INTEGER NOT NULL DEFAULT 0, last_user TEXT,
    record INTEGER NOT NULL DEFAULT 0, total_counts BIGINT NOT NULL DEFAULT 0,
    last_message BIGINT NOT NULL DEFAULT 0, paused BOOLEAN NOT NULL DEFAULT TRUE,
    disruption BOOLEAN NOT NULL DEFAULT FALSE, generation BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS counting_game_users (
    channel_id BIGINT NOT NULL REFERENCES counting_games(channel_id), discord_id TEXT NOT NULL,
    name TEXT NOT NULL, counts BIGINT NOT NULL DEFAULT 0, breaks BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY(channel_id,discord_id)
);
CREATE TABLE IF NOT EXISTS counting_messages (
    message_id BIGINT PRIMARY KEY, channel_id BIGINT NOT NULL REFERENCES counting_games(channel_id),
    generation BIGINT NOT NULL, discord_id TEXT NOT NULL, number INTEGER NOT NULL,
    disrupted BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS counting_penalties (
    guild_id BIGINT NOT NULL, discord_id TEXT NOT NULL, role_id BIGINT NOT NULL,
    expires_at TIMESTAMP NOT NULL, state TEXT NOT NULL DEFAULT 'pending', error TEXT,
    PRIMARY KEY(guild_id,discord_id,role_id)
);
CREATE TABLE IF NOT EXISTS counting_audit (
    id BIGSERIAL PRIMARY KEY, created_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    channel_id BIGINT, actor TEXT, action TEXT NOT NULL, details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_counting_messages_channel ON counting_messages(channel_id,generation,message_id);
CREATE INDEX IF NOT EXISTS idx_counting_penalties_due ON counting_penalties(state,expires_at);

ALTER TABLE counting_games ADD COLUMN IF NOT EXISTS record_message_id BIGINT;
ALTER TABLE counting_game_users ADD COLUMN IF NOT EXISTS highest_valid INTEGER NOT NULL DEFAULT 0;
ALTER TABLE counting_game_users ADD COLUMN IF NOT EXISTS highest_message_id BIGINT;
ALTER TABLE counting_game_users ADD COLUMN IF NOT EXISTS last_active_id BIGINT;
ALTER TABLE counting_game_users ADD COLUMN IF NOT EXISTS idiot_penalties BIGINT NOT NULL DEFAULT 0;
ALTER TABLE counting_messages ADD COLUMN IF NOT EXISTS expression TEXT;

"""


async def _ensure_schema():
    """Add columns/tables introduced after first creation (idempotent). Each
    statement runs in its own try so one missing table can't block the rest."""
    for stmt in _SCHEMA_STATEMENTS:
        try:
            async with _pool.acquire() as conn:
                await conn.execute(stmt)
        except Exception as e:
            print(f"[DB] schema statement skipped ({stmt[:60]}...): {e}")

    # Counting bootstrap is additive and atomic. If it fails, fail startup rather
    # than run an enabled referee without durable state.
    async with _pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(_COUNTING_SCHEMA)

    # Stamp discord_id onto legacy rows whose player_name still matches a current
    # player. Only fills NULLs, so it is safe to run on every boot and cannot
    # overwrite a correct id. Rows for players who already renamed AND were never
    # reconciled stay NULL — those need a manual name match, once.
    for _tbl in ('legacy_marks', 'legacy_feats', 'legacy_bounties', 'season_bonus'):
        try:
            async with _pool.acquire() as conn:
                _res = await conn.execute(
                    f"UPDATE {_tbl} lt SET discord_id = p.discord_id "
                    "FROM players p "
                    "WHERE lt.discord_id IS NULL "
                    "  AND LOWER(TRIM(p.player_name)) = LOWER(TRIM(lt.player_name))")
                _n = _res.split()[-1]
                if _n not in ('0', ''):
                    print(f"[DB] backfilled discord_id on {_n} {_tbl} rows")
        except Exception as e:
            print(f"[DB] {_tbl} discord_id backfill skipped: {e}")
    print("[DB] schema ensured.")


async def _ensure_indexes():
    """Create hot-path indexes if missing. Idempotent (IF NOT EXISTS); each runs
    in its own statement so a lazily-created table can't block the others. The
    names/tables are internal constants, not user input, so the f-string is safe."""
    for name, table, cols in _INDEXES:
        try:
            async with _pool.acquire() as conn:
                await conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {cols}")
        except Exception as e:
            print(f"[DB] index {name} on {table} skipped: {e}")
    print("[DB] indexes ensured.")


async def db_close():
    """Call on bot shutdown."""
    if _pool:
        await _pool.close()


_pool_warn_at = 0.0  # throttle for the saturation warning


def _pool_check():
    if not _pool:
        raise RuntimeError("DB pool not initialised — call db_init() first.")
    # Saturation is otherwise invisible: asyncpg queues acquire() with no timeout,
    # so a full pool looks like "the bot got slow" rather than an error. Warn at
    # most twice a minute so a burst can be seen in the logs after the fact.
    global _pool_warn_at
    try:
        _idle, _size = _pool.get_idle_size(), _pool.get_size()
        if _idle == 0 and _size >= _pool.get_max_size():
            _now = _time.monotonic()
            if _now - _pool_warn_at > 30:
                _pool_warn_at = _now
                print(f"[DB] pool saturated: {_size}/{_pool.get_max_size()} "
                      f"connections in use, 0 idle — queries are now queuing")
    except Exception:
        pass
    return _pool


# ── In-memory read cache ────────────────────────────────────────────────────
# The full-table getters below (submissions / players / leaderboard_data) get
# hit repeatedly within a single event handler — a Butler chat reply alone can
# fetch the same table several times. Cache each briefly so those bursts collapse
# into one query. Writers invalidate the affected table immediately; the short
# TTL is a backstop so any missed invalidation self-heals within seconds.
# NOTE: returned lists are shared references — callers must treat them read-only,
# same contract as the old SheetCache this replaces.
_CACHE_TTL = 5.0  # seconds
_cache: dict = {}

def _cache_get(key: str):
    entry = _cache.get(key)
    if entry and (_time.monotonic() - entry[0]) < _CACHE_TTL:
        return entry[1]
    return None

def _cache_set(key: str, data: list, ver: int = None):
    # `ver` = the table's version when the read STARTED. If a write landed while the
    # query was in flight, this copy may predate it, so don't cache it.
    if ver is not None and ver != _data_versions.get(key, 0):
        return
    _cache[key] = (_time.monotonic(), data)

def _as_int(v, default=0):
    """Coerce a Sheets-era string to int for a typed Postgres column. asyncpg
    does not coerce, and these blow up only when the write actually runs."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    try:
        return int(float(str(v).replace(',', '').strip()))
    except (ValueError, TypeError, AttributeError):
        return default


_data_versions: dict = {}


def _cache_invalidate(*keys: str):
    for k in keys:
        _cache.pop(k, None)
        _data_versions[k] = _data_versions.get(k, 0) + 1


def _invalidates(*keys: str):
    """Decorator for writers: invalidate again once the write has finished.

    Invalidating only BEFORE the write left a gap: a read landing between the two cached
    the old rows, and any memo keyed on data_version (titles, Hall of Fame, seasons) then
    kept that stale answer until the next write. Invalidating on both sides closes it."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            finally:
                _cache_invalidate(*keys)
        return wrapper
    return deco


def data_version(*keys: str) -> int:
    """Monotonic counter over the named tables, bumped on every write.

    Lets an expensive DERIVED aggregate memoize exactly: key the memo on this and
    it stays correct forever without guessing a TTL, because any write to the
    underlying table changes the key. Cheap to call.
    """
    return sum(_data_versions.get(k, 0) for k in keys)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _row_to_submission(r) -> list:
    """Convert asyncpg Record to the same list format the cogs expect from Sheets."""
    return [
        r['submitted_at'].strftime('%Y-%m-%d %H:%M:%S') if r['submitted_at'] else '',
        r['player_name'] or '',
        r['discord_id'] or '',
        r['weapon'] or '',
        r['subclass'] or '',
        r['map'] or '',
        r['faction'] or '',
        str(r['takedowns']) if r['takedowns'] is not None else '',
        str(r['kills']) if r['kills'] is not None else '',
        str(r['deaths']) if r['deaths'] is not None else '',
        'Yes' if r['vip'] else 'No',
        r['feats'] or '',
        r['message_link'] or '',
        str(r['lobby_rank']) if r['lobby_rank'] is not None else '',
        str(r['lobby_size']) if r['lobby_size'] is not None else '',
        str(r['kills_rank']) if r['kills_rank'] is not None else '',
        str(r['team_rank']) if r['team_rank'] is not None else '',
        str(r['team_size']) if r['team_size'] is not None else '',
        str(r['total_lobby_kills']) if r['total_lobby_kills'] is not None else '',
        str(r['team_td_ratio']) if r['team_td_ratio'] is not None else '',
        str(r['team_kill_share']) if r['team_kill_share'] is not None else '',
        str(r['team_td_share']) if r['team_td_share'] is not None else '',
        str(r['second_place_td']) if r['second_place_td'] is not None else '',
        str(r['id']),  # row index equivalent
        str(r['score']) if r['score'] is not None else '',
        # 25/26 — the two faction banner totals (documented row map). Previously omitted,
        # so anything indexing [25]/[26] silently got nothing; now exposed for /correlate.
        str(r['team_total_kills']) if r['team_total_kills'] is not None else '',
        str(r['enemy_total_kills']) if r['enemy_total_kills'] is not None else '',
        # 27 — best teammate's kills (for the Kill Gap board). Appended at the end so the
        # existing positional indices (0-26) are untouched.
        str(r['best_teammate_kill']) if r['best_teammate_kill'] is not None else '',
    ]


def _row_to_player(r) -> list:
    return [
        r['discord_id'] or '',
        r['player_name'] or '',
        r['forum_thread_id'] or '',
        str(r['total_marks']) if r['total_marks'] is not None else '0',
        str(r['submission_count']) if r['submission_count'] is not None else '0',
        str(r['last_submission']) if r['last_submission'] else '',
        r['weapon_marks'] or '',
        r['class_marks'] or '',
        # indices 8, 9, 10 — manual feat count overrides (None = not set, use auto)
        r['kills_100_count'] if 'kills_100_count' in r.keys() and r['kills_100_count'] is not None else None,
        r['takedowns_200_count'] if 'takedowns_200_count' in r.keys() and r['takedowns_200_count'] is not None else None,
        r['triple_count'] if 'triple_count' in r.keys() and r['triple_count'] is not None else None,
    ]


# ── Submissions ───────────────────────────────────────────────────────────────

async def dump_database() -> dict:
    """Return {table_name: [row-dicts]} for every public table — used by the
    scheduled backup. Caller serializes with json(default=str)."""
    pool = _pool_check()
    out = {}
    # Skip tables holding donor PII (names/amounts/transaction ids) — no need to
    # snapshot those into a file mods can download.
    _EXCLUDE = {"kofi_donations", "kofi_dashboard"}
    async with pool.acquire() as conn:
        tbls = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        for t in tbls:
            name = t['tablename']
            if name in _EXCLUDE:
                out[name] = "[excluded from backup — contains donor PII]"
                continue
            try:
                rows = await conn.fetch(f'SELECT * FROM "{name}"')
                out[name] = [dict(r) for r in rows]
            except Exception as e:
                out[name] = [{"__error__": str(e)}]
    return out


async def get_all_submissions() -> list[list]:
    cached = _cache_get('submissions')
    if cached is not None:
        return cached
    _ver = _data_versions.get('submissions', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM submissions ORDER BY id")
    data = [_row_to_submission(r) for r in rows]
    _cache_set('submissions', data, _ver)
    return data


async def get_submissions_after(after_id: int, limit: int = 500) -> list[dict]:
    """Cursor page for the read-only export endpoint (route in bot.py):
    submissions with id > after_id, ascending, as raw row dicts, the same
    shape dump_database emits. Uncached on purpose: export callers poll
    rarely, and a mirror must see deletions promptly."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM submissions WHERE id > $1 ORDER BY id LIMIT $2",
            after_id, limit)
    return [dict(r) for r in rows]


async def get_tilt_games() -> list:
    """Per-lobby (team_total_kills, enemy_total_kills, map, faction) for the lobby-tilt
    distribution. DISTINCT ON collapses the several submissions from one game
    (same map + both banner totals + day) down to a single lobby, so the spread
    describes games, not submissions. Resubmits (old runs re-uploaded) are
    excluded so a backfill can't skew the shape. Uncached: /tilt_stats is rare
    and wants live numbers."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT ON (map, team_total_kills, enemy_total_kills, DATE(submitted_at)) "
            "team_total_kills AS t, enemy_total_kills AS e, map, faction "
            "FROM submissions "
            "WHERE team_total_kills > 0 AND enemy_total_kills > 0 "
            "AND COALESCE(feats,'') NOT LIKE '%Resubmit%'")
    return [(int(r['t']), int(r['e']), r['map'], r['faction']) for r in rows]


async def add_peasant_run(discord_id, player_name, map_name, score, takedowns, kills, deaths, message_link, kind="performance"):
    """Log a Peasant Run into its isolated table (no marks / boards / mastery).
    kind: 'extraction' (survived to the end) or 'performance' (best single life)."""
    pool = _pool_check()
    _kind = kind if kind in ("extraction", "performance") else "performance"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO peasant_runs "
            "(discord_id, player_name, map, score, takedowns, kills, deaths, message_link, kind) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            str(discord_id), player_name, map_name,
            int(score), int(takedowns), int(kills), int(deaths), message_link, _kind)


async def get_peasant_runs():
    """All logged Peasant Runs as row dicts, highest score first. The board render
    groups these by map and keeps one row per player per map."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM peasant_runs ORDER BY score DESC NULLS LAST")
    return [dict(r) for r in rows]


async def get_peasant_extraction_count(discord_id) -> int:
    """How many Successful Peasant Extractions a player has logged (kind='extraction').
    Feeds the TUFF-style count in the registry card's Feats of Legend."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT COUNT(*) FROM peasant_runs WHERE discord_id=$1 AND kind='extraction'",
            str(discord_id))
    return int(n or 0)


async def delete_peasant_run_by_link(message_link: str) -> int:
    """Delete Peasant Run(s) posted from a given scorecard link. Returns the count."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM peasant_runs WHERE message_link = $1", message_link)
    try:
        return int(res.split()[-1])
    except (ValueError, IndexError):
        return 0


async def get_submissions_by_player(discord_id, limit: int | None = None) -> list[list]:
    """Targeted fetch: one player's submissions, newest first — uses the
    submissions(discord_id) index instead of scanning the whole table.
    Pass a limit to cap the rows returned."""
    pool = _pool_check()
    q = "SELECT * FROM submissions WHERE discord_id=$1 ORDER BY id DESC"
    async with pool.acquire() as conn:
        if limit is not None:
            rows = await conn.fetch(q + " LIMIT $2", str(discord_id), limit)
        else:
            rows = await conn.fetch(q, str(discord_id))
    return [_row_to_submission(r) for r in rows]


async def get_player_weapon_class_counts(discord_id, weapon, subclass) -> tuple[int, int]:
    """Lifetime run totals for this player on a given weapon AND a given subclass
    (case-insensitive), Resubmit re-uploads excluded so re-posts don't inflate the
    tally. Returns (weapon_total, class_total). Powers the blurb's totals beside the
    weapon and class. One round-trip via the discord_id index."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT "
            "  COUNT(*) FILTER (WHERE LOWER(TRIM(weapon))   = LOWER(TRIM($2))) AS w, "
            "  COUNT(*) FILTER (WHERE LOWER(TRIM(subclass)) = LOWER(TRIM($3))) AS c "
            "FROM submissions "
            "WHERE discord_id = $1 AND COALESCE(feats, '') NOT ILIKE '%resubmit%'",
            str(discord_id), str(weapon), str(subclass))
    return (int(r['w'] or 0), int(r['c'] or 0)) if r else (0, 0)


async def get_player_weapon_bests(discord_id, weapon) -> tuple[int, int]:
    """Player's best single-run takedowns and kills on a weapon SO FAR (Resubmit
    excluded). On the fresh-submission path the new run isn't inserted yet, so this
    is the prior best to beat — used to flag a new personal best on the blurb.
    Returns (best_td, best_kills)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT COALESCE(MAX(takedowns), 0) AS td, COALESCE(MAX(kills), 0) AS k "
            "FROM submissions WHERE discord_id = $1 AND LOWER(TRIM(weapon)) = LOWER(TRIM($2)) "
            "AND COALESCE(feats, '') NOT ILIKE '%resubmit%'",
            str(discord_id), str(weapon))
    return (int(r['td'] or 0), int(r['k'] or 0)) if r else (0, 0)


async def get_submission_record_maxes() -> tuple[int, int]:
    """Highest single-game kills and takedowns across all submissions, via SQL MAX
    instead of loading every row into Python. Returns (max_kills, max_takedowns),
    each 0 when there are no rows."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COALESCE(MAX(kills), 0) AS mk, COALESCE(MAX(takedowns), 0) AS mt FROM submissions"
        )
    return int(row['mk']), int(row['mt'])


async def statline_occurrences(takedowns, kills, deaths, exclude_link=None):
    """CHIVGAMI support: how often this exact TD/K/D statline already exists in LISTED
    submissions, and who posted it most recently.

    Returns (count, most_recent_name, most_recent_ts) where count is the number of OTHER
    rows with that exact triple. count == 0 means the line is brand-new (a chivgami).
    Resubmit/Unlisted rows are excluded (not distinct games). On the SUBMISSION path call
    this before inserting the run (so the run isn't counted); on the EDIT path the row
    already exists, so pass exclude_link=<its message_link> to leave it out."""
    try:
        td, k, d = int(takedowns), int(kills), int(deaths)
    except (ValueError, TypeError):
        return 0, None, None
    # $4 is the link to exclude (edit path). When None it's '' and never matches a real
    # link, so the same query serves both paths without branching.
    _ex = exclude_link or ''
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(DISTINCT COALESCE(NULLIF(s1.message_link,''), s1.id::text)) AS n, "
            "       (SELECT player_name FROM submissions s2 "
            "          WHERE s2.takedowns=$1 AND s2.kills=$2 AND s2.deaths=$3 "
            "            AND COALESCE(s2.message_link,'') <> $4 "
            "            AND COALESCE(s2.feats,'') NOT ILIKE '%resubmit%' "
            "            AND COALESCE(s2.feats,'') NOT ILIKE '%unlisted%' "
            "          ORDER BY s2.submitted_at DESC LIMIT 1) AS last_name, "
            "       (SELECT submitted_at FROM submissions s3 "
            "          WHERE s3.takedowns=$1 AND s3.kills=$2 AND s3.deaths=$3 "
            "            AND COALESCE(s3.message_link,'') <> $4 "
            "            AND COALESCE(s3.feats,'') NOT ILIKE '%resubmit%' "
            "            AND COALESCE(s3.feats,'') NOT ILIKE '%unlisted%' "
            "          ORDER BY s3.submitted_at DESC LIMIT 1) AS last_ts "
            "FROM submissions s1 "
            "WHERE s1.takedowns=$1 AND s1.kills=$2 AND s1.deaths=$3 "
            "  AND COALESCE(s1.message_link,'') <> $4 "
            "  AND COALESCE(s1.feats,'') NOT ILIKE '%resubmit%' "
            "  AND COALESCE(s1.feats,'') NOT ILIKE '%unlisted%'",
            td, k, d, _ex,
        )
    if not row:
        return 0, None, None
    return int(row['n']), row['last_name'], row['last_ts']


async def chivgamis_since(cutoff):
    """CHIVGAMI newspaper support: statlines whose FIRST-EVER occurrence landed on/after
    `cutoff` (a naive-UTC datetime) — i.e. the chivgamis minted in that window. Returns a
    list of dicts {name, td, k, d, ts}, oldest first. Resubmit/Unlisted excluded."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, takedowns, kills, deaths, submitted_at FROM ("
            "  SELECT DISTINCT ON (takedowns, kills, deaths) "
            "         player_name, takedowns, kills, deaths, submitted_at "
            "  FROM submissions "
            "  WHERE COALESCE(feats,'') NOT ILIKE '%resubmit%' "
            "    AND COALESCE(feats,'') NOT ILIKE '%unlisted%' "
            "    AND takedowns IS NOT NULL AND kills IS NOT NULL AND deaths IS NOT NULL "
            "  ORDER BY takedowns, kills, deaths, submitted_at ASC"
            ") first_occ "
            "WHERE submitted_at >= $1 "
            "ORDER BY submitted_at ASC",
            cutoff,
        )
    return [{'name': r['player_name'], 'td': r['takedowns'], 'k': r['kills'],
             'd': r['deaths'], 'ts': r['submitted_at']} for r in rows]


async def statline_history(takedowns, kills, deaths):
    """Every LISTED occurrence of one exact TD/K/D statline, oldest first:
    [{name, ts, link}]. The first entry is the chivgami minter. Resubmit/Unlisted excluded.
    Powers /chivgami <statline> ('how many times, and by whom')."""
    try:
        td, k, d = int(takedowns), int(kills), int(deaths)
    except (ValueError, TypeError):
        return []
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, submitted_at, message_link FROM ("
            "  SELECT DISTINCT ON (COALESCE(NULLIF(message_link,''), id::text)) "
            "         player_name, submitted_at, message_link "
            "  FROM submissions "
            "  WHERE takedowns=$1 AND kills=$2 AND deaths=$3 "
            "    AND COALESCE(feats,'') NOT ILIKE '%resubmit%' "
            "    AND COALESCE(feats,'') NOT ILIKE '%unlisted%' "
            "  ORDER BY COALESCE(NULLIF(message_link,''), id::text), submitted_at ASC"
            ") q ORDER BY submitted_at ASC",
            td, k, d,
        )
    return [{'name': r['player_name'], 'ts': r['submitted_at'], 'link': r['message_link']}
            for r in rows]


async def most_recorded_statlines(limit=15):
    """CHIVGAMI companion: the exact TD/K/D statlines recorded the MOST times (the
    'classics' — a line everyone keeps landing). Returns [{td,k,d,count}] desc, only lines
    hit more than once. Resubmit/Unlisted excluded."""
    _lim = max(1, min(int(limit), 50))
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT takedowns AS td, kills AS k, deaths AS d, "
            "       COUNT(DISTINCT COALESCE(NULLIF(message_link,''), id::text)) AS n FROM submissions "
            "WHERE takedowns IS NOT NULL AND kills IS NOT NULL AND deaths IS NOT NULL "
            "  AND COALESCE(feats,'') NOT ILIKE '%resubmit%' "
            "  AND COALESCE(feats,'') NOT ILIKE '%unlisted%' "
            "GROUP BY takedowns, kills, deaths "
            "HAVING COUNT(DISTINCT COALESCE(NULLIF(message_link,''), id::text)) > 1 "
            "ORDER BY n DESC, takedowns DESC "
            "LIMIT $1",
            _lim,
        )
    return [{'td': r['td'], 'k': r['k'], 'd': r['d'], 'count': r['n']} for r in rows]


async def add_submission(
    timestamp, discord_name, discord_id, weapon, cls, map_name, faction,
    takedowns, kills, deaths, vip, feats, message_link,
    lobby_rank=None, lobby_size=None, kills_rank=None,
    team_rank=None, team_size=None, total_lobby_kills=None,
    team_td_ratio=None, team_kill_share=None, team_td_share=None, second_place_td=None, score=None,
    team_total_kills=None, enemy_total_kills=None, best_teammate_kill=None
) -> int:
    """Insert a submission and return its id (replaces sheet row index)."""
    pool = _pool_check()
    vip_bool = vip if isinstance(vip, bool) else str(vip).upper() in ('YES', 'TRUE', '1')
    if isinstance(timestamp, str):
        try: timestamp = datetime.strptime(timestamp, '%Y-%m-%d %H:%M:%S')
        except Exception: timestamp = None
    async with pool.acquire() as conn:
        row_id = await conn.fetchval("""
            INSERT INTO submissions
            (submitted_at, player_name, discord_id, weapon, subclass, map, faction,
             takedowns, kills, deaths, vip, feats, message_link,
             lobby_rank, lobby_size, kills_rank, team_rank, team_size,
             total_lobby_kills, team_td_ratio, team_kill_share, team_td_share, second_place_td, score,
             team_total_kills, enemy_total_kills, best_teammate_kill, finished)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,FALSE)
            RETURNING id
        """,
            timestamp, discord_name, str(discord_id), weapon, cls, map_name, faction,
            takedowns, kills, deaths, vip_bool, feats, message_link,
            lobby_rank, lobby_size, kills_rank, team_rank, team_size,
            total_lobby_kills, team_td_ratio, team_kill_share, team_td_share, second_place_td, score,
            team_total_kills, enemy_total_kills, best_teammate_kill
        )
    # Invalidate AFTER the insert commits: doing it before left a window where a
    # concurrent read (the finalise pipeline does several) re-cached the pre-insert
    # rows for the full TTL, so the same finalise's board render drew a stale Kills
    # section (missing the just-logged run) until a later /refresh.
    _cache_invalidate('submissions')
    return row_id


@_invalidates('rosters')
async def save_submission_roster(submission_id, roster):
    """Persist the parsed lobby roster for a submission. roster: iterable of
    {'name','side','td','k'} ('side' is 'team'=ally / 'enemy'=opponent of the
    submitter). Replaces any existing rows for this submission, so an edit or
    re-parse is idempotent. Best-effort: a failure here never blocks a submission."""
    if not submission_id or not roster:
        return
    try:
        pool = _pool_check()
    except Exception:
        return
    rows = []
    for e in roster:
        nm = (e.get('name') or '').strip()
        if not nm:
            continue
        side = e.get('side') if e.get('side') in ('team', 'enemy') else None
        td = _as_int(e.get('td'), None) if e.get('td') is not None else None
        k = _as_int(e.get('k'), None) if e.get('k') is not None else None
        rows.append((int(submission_id), nm[:64], side, td, k))
    _cache_invalidate('rosters')
    if not rows:
        # still clear stale rows on an edit that produced no roster
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM submission_rosters WHERE submission_id=$1", int(submission_id))
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM submission_rosters WHERE submission_id=$1", int(submission_id))
            await conn.executemany(
                "INSERT INTO submission_rosters (submission_id, name, side, takedowns, kills) "
                "VALUES ($1,$2,$3,$4,$5)", rows)


async def get_all_rosters() -> dict:
    """{submission_id_str: [{'name','side','td','k'}, ...]} for the roster-based
    rivalry engine (utils/roster.py). Cached like the other bulk reads (5s TTL)."""
    cached = _cache_get('rosters')
    if cached is not None:
        return cached
    _ver = _data_versions.get('rosters', 0)
    pool = _pool_check()
    out: dict = {}
    async with pool.acquire() as conn:
        recs = await conn.fetch(
            "SELECT submission_id, name, side, takedowns, kills FROM submission_rosters")
    for r in recs:
        out.setdefault(str(r['submission_id']), []).append(
            {'name': r['name'] or '', 'side': r['side'] or '',
             'td': r['takedowns'], 'k': r['kills']})
    _cache_set('rosters', out, _ver)
    return out


async def record_lab_open(discord_id, name):
    """Log one Stats Lab open. Best-effort — never raises into the web handler."""
    try:
        pool = _pool_check()
    except Exception:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO lab_opens (discord_id, name) VALUES ($1, $2)",
                str(discord_id or ''), (name or '')[:80])
    except Exception as e:
        print(f"[LAB] open-log failed: {e}")


async def get_lab_usage():
    """Summary of Stats Lab opens: totals, unique users, top openers, recent."""
    pool = _pool_check()
    out = {'total': 0, 'last7': 0, 'last30': 0, 'unique': 0, 'top': [], 'recent': []}
    async with pool.acquire() as conn:
        out['total'] = int(await conn.fetchval("SELECT COUNT(*) FROM lab_opens") or 0)
        out['last7'] = int(await conn.fetchval(
            "SELECT COUNT(*) FROM lab_opens WHERE opened_at >= NOW() - INTERVAL '7 days'") or 0)
        out['last30'] = int(await conn.fetchval(
            "SELECT COUNT(*) FROM lab_opens WHERE opened_at >= NOW() - INTERVAL '30 days'") or 0)
        out['unique'] = int(await conn.fetchval(
            "SELECT COUNT(DISTINCT COALESCE(NULLIF(discord_id,''), name)) FROM lab_opens") or 0)
        _top = await conn.fetch(
            "SELECT MAX(name) AS name, COUNT(*) AS n FROM lab_opens "
            "GROUP BY COALESCE(NULLIF(discord_id,''), name) ORDER BY n DESC LIMIT 10")
        out['top'] = [((r['name'] or 'unknown'), int(r['n'])) for r in _top]
        _rec = await conn.fetch(
            "SELECT name, opened_at FROM lab_opens ORDER BY opened_at DESC LIMIT 10")
        out['recent'] = [((r['name'] or 'unknown'), r['opened_at']) for r in _rec]
    return out


async def record_page_view(path, referrer, ua, visitor):
    """Log one website page view. Best-effort — never raises into the web handler."""
    try:
        pool = _pool_check()
    except Exception:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO page_views (path, referrer, ua, visitor) "
                "VALUES ($1, $2, $3, $4)",
                (path or '')[:200], (referrer or '')[:300],
                (ua or '')[:300], (visitor or '')[:32])
    except Exception as e:
        print(f"[TRAFFIC] view-log failed: {e}")


def _referrer_label(ref):
    """Bare host of a referrer URL, or 'direct' when there is none. Own-domain
    referrers (internal navigation) collapse to 'internal' so the source list
    reflects real inbound traffic, not clicks between our own pages."""
    if not ref:
        return 'direct'
    try:
        from urllib.parse import urlparse
        host = (urlparse(ref).hostname or '').lower()
    except Exception:
        host = ''
    if not host:
        return 'direct'
    if host.startswith('www.'):
        host = host[4:]
    if 'thecigarlounge.app' in host:
        return 'internal'
    return host


async def get_traffic(days: int = 30):
    """Website traffic summary over the last `days`: totals, approx unique visitors,
    per-day counts, top pages, and top referring sources."""
    pool = _pool_check()
    days = max(1, min(int(days or 30), 365))
    out = {'days': days, 'total': 0, 'last24h': 0, 'last7': 0, 'visitors': 0,
           'by_day': [], 'by_path': [], 'by_referrer': []}
    _win = f"NOW() - INTERVAL '{days} days'"
    async with pool.acquire() as conn:
        out['total'] = int(await conn.fetchval(
            f"SELECT COUNT(*) FROM page_views WHERE viewed_at >= {_win}") or 0)
        out['last24h'] = int(await conn.fetchval(
            "SELECT COUNT(*) FROM page_views WHERE viewed_at >= NOW() - INTERVAL '1 day'") or 0)
        out['last7'] = int(await conn.fetchval(
            "SELECT COUNT(*) FROM page_views WHERE viewed_at >= NOW() - INTERVAL '7 days'") or 0)
        out['visitors'] = int(await conn.fetchval(
            f"SELECT COUNT(DISTINCT visitor) FROM page_views WHERE viewed_at >= {_win}") or 0)
        _day = await conn.fetch(
            f"SELECT to_char(date_trunc('day', viewed_at), 'YYYY-MM-DD') AS d, "
            f"COUNT(*) AS n, COUNT(DISTINCT visitor) AS v "
            f"FROM page_views WHERE viewed_at >= {_win} GROUP BY 1 ORDER BY 1")
        out['by_day'] = [(r['d'], int(r['n']), int(r['v'])) for r in _day]
        _path = await conn.fetch(
            f"SELECT path, COUNT(*) AS n FROM page_views WHERE viewed_at >= {_win} "
            f"GROUP BY path ORDER BY n DESC LIMIT 20")
        out['by_path'] = [((r['path'] or '/'), int(r['n'])) for r in _path]
        _ref = await conn.fetch(
            f"SELECT referrer FROM page_views WHERE viewed_at >= {_win}")
    # Referrer hosts are bucketed in Python so URLs collapse to bare domains.
    _rc = {}
    for r in _ref:
        _rc[_referrer_label(r['referrer'])] = _rc.get(_referrer_label(r['referrer']), 0) + 1
    out['by_referrer'] = sorted(_rc.items(), key=lambda kv: kv[1], reverse=True)[:15]
    return out


async def record_ai_usage(batch):
    """Bulk-insert buffered AI usage rows. `batch` = list of
    (provider, model, purpose, prompt_tokens, completion_tokens, reasoning_tokens)."""
    if not batch:
        return
    try:
        pool = _pool_check()
    except Exception:
        return
    try:
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO ai_usage "
                "(provider, model, purpose, prompt_tokens, completion_tokens, reasoning_tokens) "
                "VALUES ($1, $2, $3, $4, $5, $6)", batch)
    except Exception as e:
        print(f"[AI_USAGE] insert failed: {e}")


async def get_ai_usage(days: int = 30):
    """AI token usage over the last `days`: totals, per-provider, per-model, per-day,
    per-purpose. completion excludes reasoning; reasoning is billed at the output
    rate by the dashboard."""
    pool = _pool_check()
    days = max(1, min(int(days or 30), 365))
    win = f"NOW() - INTERVAL '{days} days'"
    out = {'days': days, 'requests': 0, 'prompt': 0, 'completion': 0, 'reasoning': 0,
           'by_provider': [], 'by_model': [], 'by_day': [], 'by_purpose': []}
    async with pool.acquire() as conn:
        _t = await conn.fetchrow(
            f"SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens),0) p, "
            f"COALESCE(SUM(completion_tokens),0) c, COALESCE(SUM(reasoning_tokens),0) r "
            f"FROM ai_usage WHERE ts >= {win}")
        if _t:
            out['requests'], out['prompt'], out['completion'], out['reasoning'] = (
                int(_t['n']), int(_t['p']), int(_t['c']), int(_t['r']))
        _prov = await conn.fetch(
            f"SELECT provider, COUNT(*) n, COALESCE(SUM(prompt_tokens),0) p, "
            f"COALESCE(SUM(completion_tokens),0) c, COALESCE(SUM(reasoning_tokens),0) r "
            f"FROM ai_usage WHERE ts >= {win} GROUP BY provider ORDER BY p DESC")
        out['by_provider'] = [dict(provider=x['provider'], requests=int(x['n']),
                                   prompt=int(x['p']), completion=int(x['c']),
                                   reasoning=int(x['r'])) for x in _prov]
        _mod = await conn.fetch(
            f"SELECT provider, model, COUNT(*) n, COALESCE(SUM(prompt_tokens),0) p, "
            f"COALESCE(SUM(completion_tokens),0) c, COALESCE(SUM(reasoning_tokens),0) r "
            f"FROM ai_usage WHERE ts >= {win} GROUP BY provider, model "
            f"ORDER BY (COALESCE(SUM(prompt_tokens),0)+COALESCE(SUM(completion_tokens),0)"
            f"+COALESCE(SUM(reasoning_tokens),0)) DESC")
        out['by_model'] = [dict(provider=x['provider'], model=x['model'], requests=int(x['n']),
                                prompt=int(x['p']), completion=int(x['c']),
                                reasoning=int(x['r'])) for x in _mod]
        _day = await conn.fetch(
            f"SELECT to_char(date_trunc('day', ts),'YYYY-MM-DD') d, provider, "
            f"COALESCE(SUM(prompt_tokens+completion_tokens+reasoning_tokens),0) t "
            f"FROM ai_usage WHERE ts >= {win} GROUP BY 1,2 ORDER BY 1")
        out['by_day'] = [dict(day=x['d'], provider=x['provider'], tokens=int(x['t'])) for x in _day]
        _pur = await conn.fetch(
            f"SELECT purpose, COUNT(*) n, "
            f"COALESCE(SUM(prompt_tokens+completion_tokens+reasoning_tokens),0) t "
            f"FROM ai_usage WHERE ts >= {win} GROUP BY purpose ORDER BY t DESC LIMIT 15")
        out['by_purpose'] = [dict(purpose=(x['purpose'] or '?'), requests=int(x['n']),
                                  tokens=int(x['t'])) for x in _pur]
    return out


async def create_join_request(token: str, ign: str, note: str,
                              discord_id=None, discord_username=None, avatar=None) -> int:
    """Insert a pending website join request; returns its id."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            "INSERT INTO join_requests (token, ign, note, discord_id, discord_username, avatar) "
            "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            token, (ign or '')[:80], (note or '')[:500],
            (str(discord_id) if discord_id else None),
            ((discord_username or '')[:100] or None), ((avatar or '')[:200] or None)))


def _jr_dict(r):
    if not r:
        return None
    return {"id": int(r["id"]), "token": r["token"], "ign": r["ign"], "note": r["note"],
            "status": r["status"], "invite_url": r["invite_url"], "message_id": r["message_id"],
            "decided_by": r["decided_by"], "created_at": r["created_at"], "decided_at": r["decided_at"],
            "discord_id": r.get("discord_id") if hasattr(r, "get") else r["discord_id"],
            "discord_username": r.get("discord_username") if hasattr(r, "get") else r["discord_username"],
            "avatar": r.get("avatar") if hasattr(r, "get") else r["avatar"]}


async def has_pending_join_request(discord_id) -> bool:
    pool = _pool_check()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM join_requests WHERE discord_id=$1 AND status='pending' LIMIT 1",
            str(discord_id)))


async def get_join_request(req_id: int):
    pool = _pool_check()
    async with pool.acquire() as conn:
        return _jr_dict(await conn.fetchrow("SELECT * FROM join_requests WHERE id=$1", req_id))


async def set_join_request_message(req_id: int, message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE join_requests SET message_id=$1 WHERE id=$2",
                           str(message_id), req_id)


async def get_join_request_by_message(message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        return _jr_dict(await conn.fetchrow(
            "SELECT * FROM join_requests WHERE message_id=$1", str(message_id)))


async def decide_join_request(req_id: int, status: str, decided_by: str, invite_url: str = None) -> bool:
    """Atomically move a request from pending -> accepted/denied. Returns True only if
    THIS call made the transition, so two mods can't double-decide the same request."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE join_requests SET status=$1, decided_by=$2, invite_url=$3, "
            "decided_at=NOW() WHERE id=$4 AND status='pending' RETURNING id",
            status, str(decided_by)[:80], invite_url, req_id)
        return row is not None


async def create_bounty_suggestion(discord_id, name: str, text: str) -> int:
    pool = _pool_check()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            "INSERT INTO bounty_suggestions (discord_id, name, text) VALUES ($1, $2, $3) RETURNING id",
            str(discord_id or ''), (name or '')[:80], (text or '')[:500]))


def _bs_dict(r):
    if not r:
        return None
    return {"id": int(r["id"]), "discord_id": r["discord_id"], "name": r["name"], "text": r["text"],
            "status": r["status"], "message_id": r["message_id"], "decided_by": r["decided_by"],
            "created_at": r["created_at"], "decided_at": r["decided_at"]}


async def set_bounty_suggestion_message(sid: int, message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE bounty_suggestions SET message_id=$1 WHERE id=$2",
                           str(message_id), sid)


async def get_bounty_suggestion_by_message(message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        return _bs_dict(await conn.fetchrow(
            "SELECT * FROM bounty_suggestions WHERE message_id=$1", str(message_id)))


async def set_bounty_suggestion_status(sid: int, status: str, decided_by: str) -> bool:
    """Move a suggestion to open/shortlisted/used/dismissed. Returns True if it changed."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE bounty_suggestions SET status=$1, decided_by=$2, decided_at=NOW() "
            "WHERE id=$3 AND status IS DISTINCT FROM $1 RETURNING id",
            status, str(decided_by)[:80], sid)
        return row is not None


async def list_bounty_suggestions(statuses=None, limit: int = 25):
    pool = _pool_check()
    async with pool.acquire() as conn:
        if statuses:
            rows = await conn.fetch(
                "SELECT * FROM bounty_suggestions WHERE status = ANY($1::text[]) "
                "ORDER BY created_at DESC LIMIT $2", list(statuses), limit)
        else:
            rows = await conn.fetch(
                "SELECT * FROM bounty_suggestions ORDER BY created_at DESC LIMIT $1", limit)
        return [_bs_dict(r) for r in rows]


async def count_open_bounty_suggestions(discord_id) -> int:
    pool = _pool_check()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            "SELECT COUNT(*) FROM bounty_suggestions WHERE discord_id=$1 AND status IN ('open','shortlisted')",
            str(discord_id or '')) or 0)


async def get_suggestion_board():
    """(channel_id, message_id) of the pinned suggestions leaderboard, or None."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow("SELECT channel_id, message_id FROM suggestion_board WHERE id=1")
        return (r["channel_id"], r["message_id"]) if r else None


async def set_suggestion_board(channel_id, message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO suggestion_board (id, channel_id, message_id) VALUES (1, $1, $2) "
            "ON CONFLICT (id) DO UPDATE SET channel_id=$1, message_id=$2",
            str(channel_id), str(message_id))


async def get_submission_by_link(message_link: str):
    """Indexed lookup by message_link: (weapon, map, faction, kills,
    team_kill_share). None if not found. kills + share let the edit flow
    re-derive the lobby's team kill total (a lobby constant)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT weapon, map, faction, kills, team_kill_share "
            "FROM submissions WHERE message_link=$1 LIMIT 1",
            message_link)
    if not r:
        return None
    return (r['weapon'] or '', r['map'] or '', r['faction'] or '',
            r['kills'], float(r['team_kill_share']) if r['team_kill_share'] is not None else None)


async def get_full_submission_by_link(message_link: str):
    """The FULL submission row (list-of-strings, standard column indices) for one
    message_link, or None. Used by the reparse tool, which needs the id + discord_id +
    every field, unlike the reduced get_submission_by_link."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM submissions WHERE message_link=$1 LIMIT 1", message_link)
    return _row_to_submission(r) if r else None


async def get_lobbymates(discord_id: str, message_link: str, window_min: int = 45) -> list[dict]:
    """Find OTHER players who submitted the SAME match as this run.

    Fingerprint: the faction banner kill totals (the big "AGATHA 642 / MASON 604"
    numbers). These read reliably and are identical for everyone in the lobby, so the
    sorted (min,max) PAIR is a strong match — two different games rarely share both
    team totals. We require the same map, a tight time window (lobbymates upload
    within minutes), and both banner totals within a small tolerance.

    Rows logged before banner totals were stored fall back to the old roster-sum
    (total_lobby_kills) match, which is looser — but new rows use the reliable pair,
    which is what stops the false positives (e.g. crediting someone who merely played
    the same popular map around the same time).

    Returns dicts (player_name, discord_id, weapon, takedowns, kills, deaths,
    same_team, link), newest first."""
    def _team_total(kills, share):
        if kills and share and share > 0:
            return kills * 100.0 / float(share)
        return None

    def _pair(a, b):  # sorted (min,max) banner totals, side-invariant
        vals = [v for v in (a, b) if isinstance(v, int) and v > 0]
        return (min(vals), max(vals)) if len(vals) == 2 else None

    pool = _pool_check()
    async with pool.acquire() as conn:
        me = await conn.fetchrow(
            "SELECT submitted_at, map, total_lobby_kills, kills, team_kill_share, "
            "team_total_kills, enemy_total_kills "
            "FROM submissions WHERE message_link=$1 LIMIT 1", message_link)
        if not me or not me['map']:
            print("[LOBBYMATE] no row/map for this run — cannot match")
            return []
        _my_pair = _pair(me['team_total_kills'], me['enemy_total_kills'])
        _my_total = me['total_lobby_kills']
        if _my_pair is None and _my_total is None:
            print("[LOBBYMATE] no banner totals and no roster total — cannot match")
            return []
        from datetime import timedelta as _td
        _lo = me['submitted_at'] - _td(minutes=window_min)
        _hi = me['submitted_at'] + _td(minutes=window_min)
        rows = await conn.fetch(
            "SELECT player_name, discord_id, weapon, takedowns, kills, deaths, "
            "total_lobby_kills, team_kill_share, team_total_kills, enemy_total_kills, "
            "message_link FROM submissions "
            "WHERE map = $1 AND discord_id <> $2 AND submitted_at BETWEEN $3 AND $4 "
            "ORDER BY submitted_at DESC",
            me['map'], str(discord_id), _lo, _hi)

    _my_team = _team_total(me['kills'], me['team_kill_share'])
    out = []
    seen = set()
    _rej = 0
    for r in rows:
        if r['discord_id'] in seen:
            continue
        _their_pair = _pair(r['team_total_kills'], r['enemy_total_kills'])
        matched = False
        if _my_pair and _their_pair:
            # Both have reliable banner totals: require BOTH team totals close (±4%
            # or ±12). A different game would have to coincidentally share both.
            _tolp = max(12, int(_my_pair[1] * 0.04))
            matched = (abs(_my_pair[0] - _their_pair[0]) <= _tolp
                       and abs(_my_pair[1] - _their_pair[1]) <= _tolp)
        elif _my_total is not None and r['total_lobby_kills'] is not None:
            # Legacy fallback: roster-sum match (looser, pre-banner rows only).
            _tol = max(30, int(_my_total * 0.06))
            matched = abs(r['total_lobby_kills'] - _my_total) <= _tol
        if not matched:
            _rej += 1
            continue
        seen.add(r['discord_id'])
        _their_team = _team_total(r['kills'], r['team_kill_share'])
        # Side detection from the banner totals, which are stored ORIENTED (your team's
        # total + the enemy total). Teammates report the SAME (team, enemy) pair;
        # opponents report it SWAPPED. Pick whichever orientation fits better — robust
        # even in a close match, where comparing team-vs-team alone read two opponents
        # as allies ("alongside" when it should be "against"; Mack/boomhauer 2026-07-26).
        # If the two totals are too symmetric to tell the sides apart, stay neutral.
        _myt, _mye = me['team_total_kills'], me['enemy_total_kills']
        _tht, _the = r['team_total_kills'], r['enemy_total_kills']
        if all(isinstance(x, int) and x > 0 for x in (_myt, _mye, _tht, _the)):
            _same_fit = abs(_myt - _tht) + abs(_mye - _the)
            _opp_fit = abs(_myt - _the) + abs(_mye - _tht)
            if abs(_same_fit - _opp_fit) <= max(6, int(max(_myt, _mye) * 0.03)):
                same_team = None
            else:
                same_team = _same_fit < _opp_fit
        elif _my_team and _their_team:
            same_team = abs(_my_team - _their_team) <= max(_my_team, _their_team) * 0.10
        else:
            same_team = None
        out.append({
            'player_name': r['player_name'], 'discord_id': r['discord_id'],
            'weapon': r['weapon'] or '', 'takedowns': r['takedowns'],
            'kills': r['kills'], 'deaths': r['deaths'],
            'same_team': same_team, 'link': r['message_link'] or '',
        })
    print(f"[LOBBYMATE] map={me['map']} pair={_my_pair} total={_my_total} window=±{window_min}m "
          f"-> {len(rows)} same-map candidates, {_rej} rejected, {len(out)} mates matched")
    return out


async def get_submission_feats(submission_id: int) -> str:
    """Return the feats string for a submission by id (empty string if not found)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        val = await conn.fetchval("SELECT feats FROM submissions WHERE id=$1", submission_id)
    return val or ''


async def update_submission_feats(submission_id: int, feats: str):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE submissions SET feats=$1 WHERE id=$2", feats, submission_id
        )
    # Invalidate AFTER the write commits: clearing the cache before the await lets a
    # concurrent reader re-cache the pre-write rows for the full TTL (and poison the
    # un-TTL'd season/titles memo). Matches add_submission's post-commit invalidation.
    _cache_invalidate('submissions')


async def update_submission_fields(submission_id: int, weapon: str, cls: str,
                                   map_name: str, faction: str, takedowns: int,
                                   kills: int, deaths: int, vip: bool, feats: str,
                                   team_kill_share=None, score=None):
    """Update all editable fields on a submission row (used by edit flow).
    team_kill_share: pass a recomputed value when a stats edit changes kills
    (it feeds the weekly ratings and used to stay frozen at submit-time).
    score: pass a corrected scoreboard-points value when the edit changes it (the
    Pacifist and Score boards rank on it, and vision sometimes misses it entirely,
    so it must be editable). Only written when not None, so a stats-only edit that
    doesn't touch score leaves the stored value alone."""
    pool = _pool_check()
    vip_bool = vip if isinstance(vip, bool) else str(vip).upper() in ('YES', 'TRUE', '1')
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE submissions
            SET weapon=$1, subclass=$2, map=$3, faction=$4,
                takedowns=$5, kills=$6, deaths=$7, vip=$8, feats=$9
            WHERE id=$10
        """, weapon, cls, map_name, faction, takedowns, kills, deaths, vip_bool, feats, submission_id)
        if team_kill_share is not None:
            await conn.execute(
                "UPDATE submissions SET team_kill_share=$1 WHERE id=$2",
                team_kill_share, submission_id)
        if score is not None:
            await conn.execute(
                "UPDATE submissions SET score=$1 WHERE id=$2",
                int(score), submission_id)
    # Invalidate AFTER commit (see update_submission_feats) so a concurrent reader can't
    # re-cache the pre-edit row during the write window.
    _cache_invalidate('submissions')


async def check_duplicate_submission(discord_id: str, takedowns: int, kills: int,
                                     deaths: int, map_name: str, faction: str,
                                     cutoff_minutes: int = 5):
    """Return the weapon of a matching duplicate submission within the last N
    minutes, or None if no duplicate exists. (Used to return a plain bool — now
    returns the original weapon too, since callers need it to tell a genuine
    re-submission-with-corrected-weapon apart from an exact accidental repeat;
    see log_submission()/finalise_submission's dedup branch.)
    """
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT weapon FROM submissions
            WHERE discord_id=$1
              AND takedowns=$2 AND kills=$3 AND deaths=$4
              AND LOWER(map)=$5 AND LOWER(faction)=$6
              AND submitted_at > NOW() - ($7 || ' minutes')::INTERVAL
            LIMIT 1
        """, str(discord_id), takedowns, kills, deaths,
             (map_name or '').lower(), (faction or '').lower(),
             str(cutoff_minutes))
    return row['weapon'] if row else None


async def delete_submission_by_link(message_link: str):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM submissions WHERE message_link=$1", message_link
        )
        # A removed run must stop feeding marks / personal bests from the archive too.
        await conn.execute("DELETE FROM leaderboard_archive WHERE message_link=$1", message_link)
    _cache_invalidate('submissions', 'leaderboard_archive')  # after commit (see update_submission_feats)


# ── Players ───────────────────────────────────────────────────────────────────

async def get_all_players() -> list[list]:
    cached = _cache_get('players')
    if cached is not None:
        return cached
    _ver = _data_versions.get('players', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM players ORDER BY player_name")
    data = [_row_to_player(r) for r in rows]
    _cache_set('players', data, _ver)
    return data


async def set_player_pref(discord_id, pref_key: str, pref_value: str):
    """Upsert one VALIDATED player preference (favourite weapon/map/faction/subclass) from
    a Butler poll. The caller MUST have validated pref_value against a config enum first —
    this table never stores free text, which is the whole point (the old free-form memory
    was abused)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO butler_prefs (discord_id, pref_key, pref_value, updated_at) "
            "VALUES ($1,$2,$3,NOW()) "
            "ON CONFLICT (discord_id, pref_key) DO UPDATE SET pref_value=$3, updated_at=NOW()",
            str(discord_id), pref_key, pref_value)


async def get_player_prefs(discord_id) -> dict:
    """A player's declared preferences as {pref_key: pref_value}, or {} if none."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT pref_key, pref_value FROM butler_prefs WHERE discord_id=$1", str(discord_id))
    return {r['pref_key']: r['pref_value'] for r in rows}


async def get_player(discord_id: str) -> list | None:
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM players WHERE discord_id=$1", str(discord_id))
    return _row_to_player(r) if r else None


@_invalidates('players')
async def upsert_player(discord_id, player_name, forum_thread_id=None,
                         total_marks=0, submission_count=0, last_submission=None,
                         weapon_marks=None, class_marks=None):
    _cache_invalidate('players')
    pool = _pool_check()
    if isinstance(last_submission, str):
        try: last_submission = datetime.strptime(last_submission, '%Y-%m-%d %H:%M:%S')
        except Exception: last_submission = None
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO players
            (discord_id, player_name, forum_thread_id, total_marks, submission_count,
             last_submission, weapon_marks, class_marks)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT (discord_id) DO UPDATE SET
                player_name=EXCLUDED.player_name,
                forum_thread_id=COALESCE(EXCLUDED.forum_thread_id, players.forum_thread_id),
                total_marks=EXCLUDED.total_marks,
                submission_count=EXCLUDED.submission_count,
                last_submission=EXCLUDED.last_submission,
                weapon_marks=EXCLUDED.weapon_marks,
                class_marks=EXCLUDED.class_marks
        """,
            str(discord_id), player_name, forum_thread_id, total_marks,
            submission_count, last_submission, weapon_marks, class_marks
        )


async def get_player_igns(discord_id: str) -> list[str]:
    """Return all known in-game names for this player."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        try:
            val = await conn.fetchval(
                "SELECT igns FROM players WHERE discord_id=$1", str(discord_id)
            )
            return list(val) if val else []
        except Exception:
            return []


async def alt_name_leaderboard(limit: int = 10) -> list[dict]:
    """Rank players by how many distinct in-game names they've been seen under.
    Counts the registered name plus every learned IGN, de-duplicated
    case-insensitively so 'Ck NJ' and 'ck nj' don't both count."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, igns FROM players "
            "WHERE player_name IS NOT NULL")
    out = []
    for r in rows:
        names = {}
        for n in [r['player_name']] + list(r['igns'] or []):
            if n and n.strip():
                names.setdefault(n.strip().lower(), n.strip())
        if len(names) > 1:  # only players with at least one alt beyond their name
            out.append({'player_name': r['player_name'],
                        'count': len(names),
                        'names': list(names.values())})
    out.sort(key=lambda x: -x['count'])
    return out[:limit]


# Common gamer-name homoglyphs -> the Latin letter they stand in for. Safe to be
# aggressive: IGN dedup only ever compares names belonging to the SAME player, so
# over-folding can merge a player's own variants but never two different people.
_HOMOGLYPHS = str.maketrans({
    'Σ': 'e', 'Ξ': 'e', '3': 'e', '€': 'e',
    'Ø': 'o', 'Ө': 'o', 'Ɵ': 'o', 'ø': 'o', '0': 'o', 'Θ': 'o', 'о': 'o',
    'Я': 'r', 'Ʀ': 'r',
    'Ƭ': 't', '†': 't', 'Т': 't', '7': 't',
    'И': 'n', 'Π': 'n',
    'Ł': 'l', '£': 'l', '1': 'l', '|': 'l',
    'ß': 'b', 'Ƨ': 's', '$': 's', '5': 's',
    'А': 'a', '@': 'a', '4': 'a',
    'Е': 'e', 'Р': 'p', 'С': 'c', 'Х': 'x', 'К': 'k', 'М': 'm',
    '™': '', '®': '', '~': '', '_': '', '-': '',
})


def _normalize_ign(s: str) -> str:
    """Fold an in-game name to a comparable core: map common homoglyphs to their
    Latin stand-ins, NFKD ascii-fold the accents, drop everything non-alphanumeric,
    lowercase. 'Massive Σggplant'/'Massive Eggplant' and 'D~Ƭ~Я~Ө'/'D~T~R~O' each
    collapse to the same core so a fuzzy compare sees them as one name."""
    import unicodedata as _ud
    mapped = (s or '').translate(_HOMOGLYPHS)
    folded = _ud.normalize('NFKD', mapped).encode('ascii', 'ignore').decode('ascii')
    return ''.join(c for c in folded.lower() if c.isalnum())


def _ign_is_duplicate(candidate: str, existing: list[str], threshold: float = 0.85) -> bool:
    """True if `candidate` is really a misspelling/variant of a name we already have.
    Exact (case-insensitive) match, normalized-equal, or fuzzy >= threshold all count.
    0.85 catches special-character misreads without merging genuinely distinct aliases
    (a clan-tag form like 'Ck NJ' vs 'NJ' scores well below it)."""
    from difflib import SequenceMatcher as _SM
    cl = (candidate or '').strip().lower()
    cn = _normalize_ign(candidate)
    if not cn:
        return True  # nothing usable to store
    for e in existing:
        if (e or '').strip().lower() == cl:
            return True
        en = _normalize_ign(e)
        if not en:
            continue
        if en == cn:
            return True
        if _SM(None, cn, en).ratio() >= threshold:
            return True
    return False


async def insert_bot_events(rows):
    """Batch-write buffered events to the persistent log. rows: iterable of
    (category, level, message). Best-effort — logging must never crash the bot."""
    rows = [(str(c or 'misc')[:40], str(l or 'inf')[:8], (str(m) if m is not None else '')[:1500])
            for (c, l, m) in (rows or [])]
    if not rows:
        return
    try:
        pool = _pool_check()
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO bot_events (category, level, message) VALUES ($1, $2, $3)", rows)
    except Exception as e:
        print(f"[EVENTS] insert failed: {e}")


async def get_bot_events(category=None, hours=168, limit=200):
    """Recent events for /logs review — newest first, optionally by category, within a
    window (default 7 days). Returns list of dicts."""
    try:
        pool = _pool_check()
        clauses = ["ts >= NOW() - ($1 || ' hours')::interval"]
        args = [str(int(hours))]
        if category:
            args.append(str(category)); clauses.append(f"category = ${len(args)}")
        args.append(int(limit))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ts, category, level, message FROM bot_events WHERE "
                + " AND ".join(clauses) + f" ORDER BY ts DESC LIMIT ${len(args)}", *args)
        return [dict(r) for r in rows]
    except Exception as e:
        print(f"[EVENTS] query failed: {e}")
        return []


async def get_bot_event_counts(hours=168):
    """Counts per category over a window — for the weekly rollup. {} on failure."""
    try:
        pool = _pool_check()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT category, COUNT(*) AS n FROM bot_events "
                "WHERE ts >= NOW() - ($1 || ' hours')::interval GROUP BY category",
                str(int(hours)))
        return {r['category']: int(r['n']) for r in rows}
    except Exception as e:
        print(f"[EVENTS] counts failed: {e}")
        return {}


async def prune_bot_events(days=30):
    """Retention: drop events older than `days`. Called periodically."""
    try:
        pool = _pool_check()
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM bot_events WHERE ts < NOW() - ($1 || ' days')::interval", str(int(days)))
    except Exception as e:
        print(f"[EVENTS] prune failed: {e}")


async def bump_ign_pending(discord_id: str, name: str) -> int:
    """Count sightings of a vision-read name for a player; returns the new count.
    The auto-learn only promotes a name to igns once it recurs (>=2 sightings), so a
    one-off misread can't poison the player's identity."""
    try:
        pool = _pool_check()
    except Exception:
        return 1
    try:
        async with pool.acquire() as conn:
            n = await conn.fetchval(
                "INSERT INTO ign_pending (discord_id, name, seen) VALUES ($1, $2, 1) "
                "ON CONFLICT (discord_id, name) DO UPDATE SET seen = ign_pending.seen + 1 "
                "RETURNING seen", str(discord_id), name)
        return int(n or 1)
    except Exception as e:
        print(f"[IGN] pending bump failed: {e}")
        return 2   # fail-open: on error, allow the learn rather than block forever


@_invalidates('players')
async def save_player_ign(discord_id: str, ign: str):
    """Append a new in-game name alias — unless it's really a variant of a name we
    already have. In-game names carry special characters vision reads inconsistently,
    so exact-match dedup let one player accumulate six spellings of one name; a fuzzy
    guard collapses those to the first spelling learned."""
    _cache_invalidate('players')
    pool = _pool_check()
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                "SELECT player_name, igns FROM players WHERE discord_id=$1", str(discord_id))
            if not row:
                return
            existing = [row['player_name']] + list(row['igns'] or [])
            if _ign_is_duplicate(ign, existing):
                print(f"[IGN] Skipped '{ign}' for discord_id={discord_id} "
                      f"(variant of an existing name)")
                return
            await conn.execute(
                """UPDATE players SET igns = array_append(igns, $1)
                   WHERE discord_id=$2 AND NOT ($1 = ANY(COALESCE(igns, '{}')))""",
                ign, str(discord_id))
            print(f"[IGN] Appended alias '{ign}' for discord_id={discord_id}")
        except Exception as e:
            print(f"[IGN] save failed: {e}")


async def dedupe_all_aliases(dry_run: bool = True) -> list[dict]:
    """Collapse existing near-duplicate IGNs across all players. For each player,
    keep the registered name plus one representative per fuzzy cluster (the spelling
    closest to the registered name wins, ties broken by length then alphabetically).
    Returns per-player before/after for a report. dry_run leaves the DB untouched."""
    from difflib import SequenceMatcher as _SM
    pool = _pool_check()
    changes = []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT discord_id, player_name, igns FROM players "
            "WHERE array_length(igns, 1) >= 1")
        # Registered identities: an ign that IS a DIFFERENT player's registered name is a
        # squatted misread (kc holding 'canada dry'), and it poisons name->id resolution.
        _allp = await conn.fetch("SELECT discord_id, player_name FROM players")
        _reg_owner = {}
        for _p in _allp:
            _pn = _normalize_ign(_p['player_name'] or '')
            if _pn:
                _reg_owner.setdefault(_pn, str(_p['discord_id'] or ''))
        for r in rows:
            _did = str(r['discord_id'] or '')
            _orig = [i for i in (r['igns'] or []) if i and i.strip()]
            if not _orig:
                continue
            base = r['player_name'] or ''
            base_n = _normalize_ign(base)
            # Drop igns that are another registered player's name, then collapse variants.
            igns = [ig for ig in _orig if _reg_owner.get(_normalize_ign(ig)) in (None, '', _did)]
            kept = []          # representative IGNs we keep
            for ign in igns:
                n = _normalize_ign(ign)
                if base_n and (n == base_n or (n and _SM(None, n, base_n).ratio() >= 0.85)):
                    continue
                dup_of = next((k for k in kept
                               if _normalize_ign(k) == n
                               or _SM(None, n, _normalize_ign(k)).ratio() >= 0.85), None)
                if dup_of is None:
                    kept.append(ign)
                elif base_n and _SM(None, n, base_n).ratio() > _SM(None, _normalize_ign(dup_of), base_n).ratio():
                    kept[kept.index(dup_of)] = ign
            if kept != _orig:
                changes.append({'discord_id': r['discord_id'], 'player_name': base,
                                'before': _orig, 'after': kept,
                                'removed': len(_orig) - len(kept)})
                if not dry_run:
                    await conn.execute(
                        "UPDATE players SET igns = $1 WHERE discord_id = $2",
                        kept, r['discord_id'])
    if not dry_run:
        _cache_invalidate('players')
    return changes


@_invalidates('players')
async def increment_manual_feat_count(discord_id: str, feat: str):
    """Increment a manual feat count by 1 — only if the column is already set (not NULL).
    If NULL, does nothing so auto-detection continues to work for untracked players."""
    _cache_invalidate('players')
    col_map = {
        '100 kills':      'kills_100_count',
        '200 takedowns':  'takedowns_200_count',
        'triple':         'triple_count',
    }
    col = col_map.get(feat.lower().strip())
    if not col:
        return
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE players SET {col}={col}+1 WHERE discord_id=$1 AND {col} IS NOT NULL",
            str(discord_id)
        )


@_invalidates('players')
async def set_manual_feat_count(discord_id: str, feat: str, count: int):
    """Set a manual override count for 100 Kills, 200 Takedowns, or Triple on a player row."""
    _cache_invalidate('players')
    col_map = {
        '100 kills':      'kills_100_count',
        '200 takedowns':  'takedowns_200_count',
        'triple':         'triple_count',
    }
    col = col_map.get(feat.lower().strip())
    if not col:
        raise ValueError(f"Unknown feat '{feat}'. Use: 100 Kills, 200 Takedowns, Triple")
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE players SET {col}=$1 WHERE discord_id=$2",
            count, str(discord_id)
        )


async def get_card_featured_boards(discord_id: str) -> list:
    """Ordered board names a player has PINNED to their card's Best Placements
    ('|'-delimited in the column). Empty list means use the auto-ranked default."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        v = await conn.fetchval(
            "SELECT card_featured_boards FROM players WHERE discord_id=$1", str(discord_id))
    return [b for b in (v or '').split('|') if b.strip()]


@_invalidates('players')
async def set_card_featured_boards(discord_id: str, boards: list):
    """Pin an ordered list of board names to a player's card (pass [] to clear and
    fall back to the auto-ranked top placements)."""
    _cache_invalidate('players')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE players SET card_featured_boards=$1 WHERE discord_id=$2",
            '|'.join(boards), str(discord_id))


@_invalidates('players')
async def clear_registry_thread(discord_id: str):
    """Null the stored card-thread id in BOTH tables. Used when a no-marks
    card is skipped/deleted — a stale id here turns every blurb name-link
    into Discord's 'you don't have access' popup."""
    _cache_invalidate('players')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE registry_cards SET forum_thread_id=NULL WHERE discord_id=$1", str(discord_id))
        await conn.execute(
            "UPDATE players SET forum_thread_id=NULL WHERE discord_id=$1", str(discord_id))


@_invalidates('players')
async def update_player_thread(discord_id: str, thread_id: str):
    _cache_invalidate('players')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE players SET forum_thread_id=$1 WHERE discord_id=$2",
            thread_id, str(discord_id)
        )


# ── Leaderboards ──────────────────────────────────────────────────────────────

async def get_all_leaderboards() -> list[list]:
    # Cached: this near-static setup table (board -> thread/message ids) is read
    # several times per submission (blurb links, update loop, edit flow).
    cached = _cache_get('leaderboards')
    if cached is not None:
        return cached
    _ver = _data_versions.get('leaderboards', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM leaderboards ORDER BY id")
    data = [[r['board_name'], r['thread_id'] or '', r['message_ids'] or '', r['board_type'] or ''] for r in rows]
    _cache_set('leaderboards', data, _ver)
    return data


@_invalidates('leaderboards')
async def upsert_leaderboard(board_name, thread_id, message_ids, board_type):
    _cache_invalidate('leaderboards')
    pool = _pool_check()
    async with pool.acquire() as conn:
        # UPDATE-first, INSERT on zero rows
        res = await conn.execute(
            "UPDATE leaderboards SET thread_id=$1, message_ids=$2, board_type=$3 WHERE board_name=$4",
            thread_id, message_ids, board_type, board_name
        )
        if res.split()[-1] == '0':
            await conn.execute(
                "INSERT INTO leaderboards (board_name, thread_id, message_ids, board_type) VALUES ($1,$2,$3,$4)",
                board_name, thread_id, message_ids, board_type
            )


@_invalidates('leaderboards')
async def update_leaderboard_messages(board_name: str, message_ids: str):
    _cache_invalidate('leaderboards')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE leaderboards SET message_ids=$1 WHERE board_name=$2",
            message_ids, board_name
        )


@_invalidates('leaderboards')
async def delete_leaderboard(board_name: str):
    """Remove a leaderboard record entirely (used to clear a stray board so the
    generic renderer stops touching it)."""
    _cache_invalidate('leaderboards')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM leaderboards WHERE board_name=$1", board_name)


async def get_peasant_board():
    """(channel_id, message_id) strings for the Peasant board post, or None."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT channel_id, message_id FROM peasant_board WHERE id=1")
    return (row['channel_id'], row['message_id']) if row else None


async def set_peasant_board(channel_id, message_id):
    """Point the Peasant board at a specific message (any channel/thread)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO peasant_board (id, channel_id, message_id) VALUES (1, $1, $2) "
            "ON CONFLICT (id) DO UPDATE SET channel_id=EXCLUDED.channel_id, message_id=EXCLUDED.message_id",
            str(channel_id), str(message_id))


async def get_titles_board():
    """(channel_id, message_id) strings for the All-Time Titles board post, or None."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT channel_id, message_id FROM titles_board WHERE id=1")
    return (row['channel_id'], row['message_id']) if row else None


async def set_titles_board(channel_id, message_id):
    """Point the All-Time Titles board at a specific message (any channel/thread)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO titles_board (id, channel_id, message_id) VALUES (1, $1, $2) "
            "ON CONFLICT (id) DO UPDATE SET channel_id=EXCLUDED.channel_id, message_id=EXCLUDED.message_id",
            str(channel_id), str(message_id))


# ── LeaderboardData ───────────────────────────────────────────────────────────

async def get_all_leaderboard_data() -> list[list]:
    cached = _cache_get('leaderboard_data')
    if cached is not None:
        return cached
    _ver = _data_versions.get('leaderboard_data', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM leaderboard_data ORDER BY id")
    data = [
        [r['board_name'], r['player_name'], r['discord_id'] or '',
         str(r['score']) if r['score'] is not None else '', r['message_link'] or '', r['weapon'] or '']
        for r in rows
    ]
    _cache_set('leaderboard_data', data, _ver)
    return data


async def get_leaderboard_by_board(board_name: str) -> list[list]:
    """Targeted fetch: a single board's entries, highest score first — uses the
    leaderboard_data(board_name) index instead of scanning every board.
    Same row shape as get_all_leaderboard_data()."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM leaderboard_data WHERE board_name=$1 ORDER BY score DESC NULLS LAST",
            board_name)
    return [
        [r['board_name'], r['player_name'], r['discord_id'] or '',
         str(r['score']) if r['score'] is not None else '', r['message_link'] or '', r['weapon'] or '']
        for r in rows
    ]


async def count_board_scores_at_least(board_name: str, min_score: int) -> int:
    """Count entries on a board with score >= min_score (case-insensitive,
    whitespace-tolerant board match). One COUNT instead of fetching + filtering
    the entire leaderboard_data table in Python."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT COUNT(*) FROM leaderboard_data "
            "WHERE LOWER(TRIM(board_name)) = LOWER(TRIM($1)) AND score >= $2",
            board_name, min_score)
    return n or 0


async def get_leaderboard_position(board_name: str, score: int) -> int:
    """1-based rank a given score holds on a board = (entries strictly higher) + 1.
    One indexed COUNT instead of fetching the board and sorting in Python."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        higher = await conn.fetchval(
            "SELECT COUNT(*) FROM leaderboard_data WHERE board_name=$1 AND score > $2",
            board_name, score)
    return (higher or 0) + 1


async def get_name_to_id_map() -> dict:
    """Lowercased display/in-game name -> discord_id, from players.player_name + igns.
    Used to attach real ids to legacy (blank-id) leaderboard rows."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT discord_id, player_name, igns FROM players")
    m = {}
    for r in rows:
        did = (r['discord_id'] or '').strip()
        if not did:
            continue
        if r['player_name'] and r['player_name'].strip():
            m.setdefault(r['player_name'].strip().lower(), did)
        for ign in (r['igns'] or []):
            if ign and str(ign).strip():
                m.setdefault(str(ign).strip().lower(), did)
    return m


async def set_legacy_discord_id(player_name: str, discord_id: str) -> int:
    """Stamp discord_id onto every blank-id leaderboard_data row for this name.
    Returns the number of rows updated."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE leaderboard_data SET discord_id=$1 "
            "WHERE (discord_id IS NULL OR TRIM(discord_id)='') "
            "AND LOWER(TRIM(player_name))=LOWER(TRIM($2))",
            str(discord_id), player_name)
    _cache_invalidate('leaderboard_data')
    try:
        return int(str(res).split()[-1])
    except Exception:
        return 0


@_invalidates('leaderboard_data')
async def upsert_leaderboard_entry(board_name, player_name, discord_id, score, message_link, weapon):
    _cache_invalidate('leaderboard_data')
    score = _as_int(score)
    pool = _pool_check()
    async with pool.acquire() as conn:
        # UPDATE-first, INSERT on zero rows (updates every matching row)
        res = await conn.execute("""
            UPDATE leaderboard_data
            SET player_name=$1, score=$2, message_link=$3, weapon=$4
            WHERE board_name=$5 AND discord_id=$6
        """, player_name, score, message_link, weapon, board_name, str(discord_id))
        if res.split()[-1] == '0':
            await conn.execute("""
                INSERT INTO leaderboard_data (board_name, player_name, discord_id, score, message_link, weapon)
                VALUES ($1,$2,$3,$4,$5,$6)
            """, board_name, player_name, str(discord_id), score, message_link, weapon)


@_invalidates('leaderboard_data')
async def delete_leaderboard_entry(entry_id: int):
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM leaderboard_data WHERE id=$1", entry_id)


# ── Bounties ──────────────────────────────────────────────────────────────────

async def get_all_bounties() -> list[list]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM bounties ORDER BY id")
    return [
        [r['title'], r['channel_id'] or '', r['message_id'] or '', r['theme_emoji'] or '',
         r['weapons'] or '', r['special_challenge'] or '', '1' if r['special_done'] else '0',
         r['completions'] or '', 'TRUE' if r['active'] else 'FALSE', r['role_id'] or '',
         r['forum_channel_id'] or '', r['completions_msg_id'] or '', r['bonus_msg_id'] or '',
         r['progress_msg_id'] or '', str(r['start_date']) if r['start_date'] else '',
         str(r['id']), r['bonus_completions'] or '[]']
        for r in rows
    ]


# Columns a breakdown may group by. Whitelisted because the name is interpolated
# into SQL (asyncpg can't parameterise an identifier). Never widen this from user
# input without adding the value here.
def _orientation_sql(next_param: int):
    """(sql_expression, params, next_param) for attack/defense.

    Orientation is not a column: it is (map, faction) resolved through
    config.MAP_ATTACK_DEFENSE, which is the one place that mapping lives. Built
    as parameterised arrays rather than interpolated literals so map names can
    never reach the query as SQL text.
    """
    am, af, dm, df = [], [], [], []
    for _map, _pair in (getattr(config, 'MAP_ATTACK_DEFENSE', {}) or {}).items():
        if not _pair or len(_pair) < 2:
            continue
        am.append(_map); af.append(_pair[0])
        dm.append(_map); df.append(_pair[1])
    i = next_param
    expr = (f"CASE WHEN (map, faction) IN (SELECT m, f FROM unnest(${i}::text[], ${i+1}::text[]) AS _a(m, f)) THEN 'Attack' "
            f"     WHEN (map, faction) IN (SELECT m, f FROM unnest(${i+2}::text[], ${i+3}::text[]) AS _d(m, f)) THEN 'Defense' "
            f"     ELSE NULL END")
    return expr, [am, af, dm, df], i + 4


_BREAKDOWN_COLUMNS = {
    'weapon': 'weapon', 'player': 'player_name', 'map': 'map',
    'subclass': 'subclass', 'faction': 'faction',
}


def _tilt_baseline_case_inline():
    """Inline CASE returning the role's tilt baseline (attack/defence) from
    config.MAP_ATTACK_DEFENSE. Trusted config, never user input, safe to
    interpolate. Used only inside the difficulty metric expressions."""
    aw, dw = [], []
    for _map, _pair in (getattr(config, 'MAP_ATTACK_DEFENSE', {}) or {}).items():
        if not _pair or len(_pair) < 2:
            continue
        _m = str(_map).replace("'", "''")
        _a = str(_pair[0]).replace("'", "''")
        _d = str(_pair[1]).replace("'", "''")
        aw.append(f"('{_m}','{_a}')")
        dw.append(f"('{_m}','{_d}')")
    _atk = int(getattr(config, 'TILT_BASELINE_ATTACK', 23))
    _def = int(getattr(config, 'TILT_BASELINE_DEFENSE', 8))
    a = ",".join(aw) or "(NULL,NULL)"
    d = ",".join(dw) or "(NULL,NULL)"
    return (f"CASE WHEN (map, faction) IN ({a}) THEN {_atk} "
            f"WHEN (map, faction) IN ({d}) THEN {_def} ELSE 0 END")


_ADJ_TILT_SQL = ("(100.0 * (team_total_kills - enemy_total_kills)::numeric "
                 "/ NULLIF(LEAST(team_total_kills, enemy_total_kills), 0) - ("
                 + _tilt_baseline_case_inline() + "))")


def _valor_marks_case_sql(tilt_expr):
    """CASE mapping an adjusted-tilt expression to the valor marks it pays, taken
    straight from config.TILT_BANDS so it tracks any band retune. A run in the
    hard tail (Slightly Uphill +1, Outmatched +2, Brutal +3) sums its marks; the
    rest contribute 0."""
    bands = sorted(getattr(config, 'TILT_BANDS', []), key=lambda b: b[0])  # ascending low edge
    whens = []
    for i, b in enumerate(bands):
        marks = b[3]
        upper = bands[i + 1][0] if i + 1 < len(bands) else None
        if marks and marks > 0 and upper is not None:
            whens.append(f"WHEN {tilt_expr} < {int(upper)} THEN {int(marks)}")
    return ("CASE " + " ".join(whens) + " ELSE 0 END") if whens else "0"


_VALOR_MARKS_SQL = _valor_marks_case_sql(_ADJ_TILT_SQL)


# metric -> (SQL aggregate over the group, is_rate, unit, needs_min_sample).
# Rate metrics get a HAVING floor so one lucky game can't top the chart.
_EXPLORE_METRICS = {
    'runs':        ("COUNT(*)",                                          False, "runs",  False),
    'lethality':   ("AVG(kills::float / NULLIF(takedowns,0)) * 100",     True,  "% lethality", True),
    'kill_share':  ("AVG(team_kill_share)",                              True,  "% kill share", True),
    'warlord':     ("AVG(takedowns * team_kill_share / NULLIF(kills,0))", True, "% warlord", True),
    'total_td':    ("SUM(takedowns)",                                    False, "takedowns", False),
    'total_kills': ("SUM(kills)",                                        False, "kills", False),
    # Per-run averages. SUM metrics conflate volume with performance (attack
    # "leads" total takedowns only because more attack runs get submitted), so
    # these are the honest "how good is it" numbers. Rate-style: they get the
    # min-runs floor and the sample-size display.
    'avg_td':      ("AVG(takedowns)",                                    True,  "avg takedowns", True),
    'avg_kills':   ("AVG(kills)",                                        True,  "avg kills", True),
    # Weapon-relative lethality: your lethality minus that weapon's average,
    # averaged over your games. +8 means "8 points above par for the weapons you
    # played". This is Llama's Lethality Score. The baseline currently INCLUDES
    # the player (small bias with many players per weapon); noted for later.
    'leth_vs_avg': (
        "AVG((kills::numeric / NULLIF(takedowns,0) * 100) - ("
        "  SELECT AVG(w2.kills::numeric / NULLIF(w2.takedowns,0) * 100) "
        "  FROM submissions w2 WHERE w2.weapon = s.weapon "
        "    AND w2.takedowns > 0 AND w2.kills > 0 "
        "    AND w2.feats NOT ILIKE '%Resubmit%' AND w2.feats NOT ILIKE '%Unlisted%'))",
        True, "pts vs weapon avg", True),
    'best_td':     ("MAX(takedowns)",                                    False, "best TD", False),
    'best_kills':  ("MAX(kills)",                                        False, "best K", False),
    # Difficulty (orientation-adjusted tilt). avg_tilt is signed: negative = the
    # group tends to play HARDER lobbies. hard_carries counts Outmatched/Brutal
    # runs (adjusted tilt <= -30), carries against the odds.
    'avg_tilt':    (f"AVG({_ADJ_TILT_SQL})", True, "avg lobby tilt (adj)", True),
    'valor_marks': (f"SUM({_VALOR_MARKS_SQL})", False, "valor marks", False),
}


# Feats whose membership is decided by RAW STATS, not the feats string. The
# feats column is deliberately exclusive (a Triple is tagged Triple instead of
# 100 Kills / 200 Takedowns), but the boards count inclusively — these keep
# /explore consistent with the boards. Pacifist is never written at all.
# Training Grounds is the top tilt band (a runaway win); it carries no feats tag, so
# filter it from the adjusted kill-gap band, threshold pulled from config.TILT_BANDS so
# it tracks any band retune. (Brutal already filters via its written 'Brutal' tag.)
_TG_LOW = max((int(b[0]) for b in getattr(config, 'TILT_BANDS', []) if b), default=40)

_FEAT_STAT_CONDITION = {
    "100 Kills":     "COALESCE(kills,0) >= 100",
    "200 Takedowns": "COALESCE(takedowns,0) >= 200",
    "Pacifist":      "COALESCE(kills,0) = 0 AND COALESCE(takedowns,0) <= 10",
    "Training Grounds": f"({_ADJ_TILT_SQL}) >= {_TG_LOW}",
}


async def get_explore(metric: str, group_by: str, *, feat: str = None,
                      season_start=None, orientation: str = None,
                      player_id: str = None, player_names: list = None,
                      min_runs: int = 3, limit: int = 12) -> list[list]:
    """General breakdown engine behind /explore.

    metric      one of _EXPLORE_METRICS
    group_by    one of _BREAKDOWN_COLUMNS (weapon/player/map/subclass/faction/feat*)
    feat        optional: only runs carrying this feat
    season_start optional datetime: only runs since then (this-season view)
    Returns [[label, value], ...] sorted desc. Resubmit/Unlisted always excluded.

    *group_by='feat' is special-cased by the caller (a run can carry several
     feats), so it is NOT handled here.
    """
    agg, is_rate, _unit, needs_min = _EXPLORE_METRICS.get(metric, (None,) * 4)
    if not agg:
        raise ValueError(f"metric {metric!r} not allowed")

    args, n = [], 0
    where = ["feats NOT ILIKE '%Resubmit%'", "feats NOT ILIKE '%Unlisted%'"]
    _player_join = False
    _group_expr = None   # player grouping sets this to a separate key expression

    # Grouping column, or the derived orientation expression.
    if group_by == 'orientation':
        col, _oargs, n = _orientation_sql(n + 1)
        n -= 1  # _orientation_sql returns the NEXT free slot
        args.extend(_oargs)
        where.append(f"({col}) IS NOT NULL")
    elif group_by == 'player':
        # Collapse renames. GROUP BY a stable identity (discord_id when present,
        # else the lowercased name for legacy rows), and take the label as an
        # AGGREGATE — pl.player_name is constant within an id group, so MAX just
        # picks it; for id-less legacy rows MAX(s.player_name) is stable enough.
        # Group key and label are kept separate so no correlated subquery lands
        # in GROUP BY (that can error at runtime).
        col = "COALESCE(MAX(pl.player_name), MAX(s.player_name))"
        _group_expr = "COALESCE(NULLIF(s.discord_id, ''), 'name:' || LOWER(s.player_name))"
        _player_join = True
        where.append("COALESCE(s.player_name, '') <> ''")
    elif group_by == 'side':
        # A "side" is the specific map + faction, e.g. "Coxwell · Mason" — the real
        # unit that gets stomped or dominates, not a whole faction.
        col = "map || ' · ' || faction"
        where.append("COALESCE(map, '') <> '' AND COALESCE(faction, '') <> ''")
    elif group_by in ('week', 'month'):
        _tr = 'week' if group_by == 'week' else 'month'
        col = f"TO_CHAR(DATE_TRUNC('{_tr}', submitted_at), 'YYYY-MM-DD')"
        where.append("submitted_at IS NOT NULL")
    else:
        col = _BREAKDOWN_COLUMNS.get(group_by)
        if not col:
            raise ValueError(f"group_by {group_by!r} not allowed")
        where.append(f"COALESCE({col}, '') <> ''")

    if feat:
        # Pacifist is DERIVED, never written to feats (submissions.py computes it
        # as kills==0 and td<=10 at render time), so a feats LIKE can never match
        # it. Express the condition instead.
        _cond = _FEAT_STAT_CONDITION.get(feat)
        if _cond:
            where.append(f"({_cond})")
        else:
            n += 1; args.append(feat); where.append(f"feats ILIKE '%' || ${n} || '%'")
    if season_start is not None:
        n += 1; args.append(season_start); where.append(f"submitted_at >= ${n}")
    if orientation in ('Attack', 'Defense'):
        _oexpr, _oargs2, n2 = _orientation_sql(n + 1)
        args.extend(_oargs2); n = n2 - 1
        n += 1; args.append(orientation); where.append(f"({_oexpr}) = ${n}")
    if player_id or player_names:
        # Scope to one player: post-launch runs match by discord_id, legacy
        # (blank-id) rows match by any known name/IGN. Qualify with s. because
        # players is join-aliased pl and both carry discord_id/player_name.
        _pc = []
        if player_id:
            n += 1; args.append(str(player_id)); _pc.append(f"s.discord_id = ${n}")
        if player_names:
            n += 1; args.append([str(x).lower() for x in player_names])
            _pc.append(f"LOWER(s.player_name) = ANY(${n}::text[])")
        where.append("(" + " OR ".join(_pc) + ")")
    if is_rate:
        where.append("takedowns > 0 AND kills > 0")

    having = f"HAVING COUNT(*) >= {int(min_runs)}" if needs_min else ""
    n += 1; args.append(int(limit))
    _from = "submissions s LEFT JOIN players pl ON pl.discord_id = s.discord_id" if _player_join else "submissions s"
    _grp = _group_expr or col
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {col} AS label, {agg} AS value, COUNT(*) AS n FROM {_from} "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY {_grp} {having} "
            f"ORDER BY {'label DESC' if group_by in ('week','month') else 'value DESC NULLS LAST, label ASC'} LIMIT ${n}",
            *args)
    _res = [[r['label'], float(r['value']) if r['value'] is not None else 0.0,
             int(r['n'])] for r in rows]
    if group_by in ('week', 'month'):
        _res.reverse()
    return _res


async def get_explore_by_feat(metric: str, *, feat_names: list,
                              season_start=None, player_id: str = None,
                              player_names: list = None, limit: int = 12) -> list[list]:
    """group_by='feat': one bar per feat. A run carries several feats, so this
    counts each feat separately rather than grouping on a single column."""
    agg, _is_rate, _unit, _nm = _EXPLORE_METRICS.get(metric, (None,) * 4)
    if not agg or metric != 'runs':
        # Only run-count makes sense per-feat (a rate 'per feat' isn't meaningful).
        metric = 'runs'
    base = ["feats NOT ILIKE '%Resubmit%'", "feats NOT ILIKE '%Unlisted%'"]
    args, n = [], 0
    if season_start is not None:
        n += 1; args.append(season_start); base.append(f"submitted_at >= ${n}")
    if player_id or player_names:
        _pc = []
        if player_id:
            n += 1; args.append(str(player_id)); _pc.append(f"discord_id = ${n}")
        if player_names:
            n += 1; args.append([str(x).lower() for x in player_names])
            _pc.append(f"LOWER(player_name) = ANY(${n}::text[])")
        base.append("(" + " OR ".join(_pc) + ")")
    pool = _pool_check()
    out = []
    async with pool.acquire() as conn:
        for _f in feat_names:
            # Count the way the BOARDS do (leaderboards.py: "Triples also qualify
            # for 100 Kills / 200 Takedowns boards if stats meet threshold").
            # The feats column is exclusive — a Triple is tagged Triple INSTEAD of
            # 100 Kills — which made Triple out-count 100 Kills on the chart even
            # though every Triple is a 100-kill game. Count on raw stats instead.
            _extra = _FEAT_STAT_CONDITION.get(_f)
            if _extra:
                _v = await conn.fetchval(
                    f"SELECT COUNT(*) FROM submissions WHERE {' AND '.join(base)} "
                    f"AND ({_extra})", *args)
            else:
                _v = await conn.fetchval(
                    f"SELECT COUNT(*) FROM submissions WHERE {' AND '.join(base)} "
                    f"AND feats ILIKE '%' || ${n + 1} || '%'", *args, _f)
            if _v:
                out.append([_f, float(_v), int(_v)])
    out.sort(key=lambda r: -r[1])
    return out[:limit]


async def get_feat_breakdown(feat: str, group_by: str,
                             min_count: int = 1, limit: int = 12) -> list[list]:
    """Back-compat wrapper: runs carrying `feat`, grouped, as [[label, count], ...]."""
    rows = await get_explore('runs', group_by, feat=feat, limit=limit)
    return [[r[0], int(r[1])] for r in rows if r[1] >= min_count]


async def get_feat_total(feat: str) -> int:
    """Total non-resubmit runs carrying a feat (the denominator for a breakdown)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            "SELECT COUNT(*) FROM submissions "
            "WHERE feats ILIKE '%' || $1 || '%' "
            "  AND feats NOT ILIKE '%Resubmit%' AND feats NOT ILIKE '%Unlisted%'",
            feat) or 0)


async def get_weapon_avg_lethality(weapon: str, min_runs: int = 15):
    """Average lethality (kills/takedowns %) for a weapon across all players.

    Returns (avg, n) or (None, n) when there aren't enough runs to be meaningful
    (or the weapon has none). Used to annotate the submission blurb with how a run
    compares to par for its weapon (Llama's Lethality Score). Resubmit/Unlisted
    excluded so it matches the boards and /explore. Baseline INCLUDES the player;
    bias is negligible at this volume and keeps the blurb consistent with the
    /explore chart.
    """
    if not weapon or str(weapon).strip() in ('', 'Hybrid', 'Multiple Weapons', 'Other'):
        return None, 0
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT AVG(kills::numeric / NULLIF(takedowns,0) * 100) AS avg, "
            "       COUNT(*) AS n FROM submissions "
            "WHERE weapon = $1 AND takedowns > 0 AND kills > 0 "
            "  AND feats NOT ILIKE '%Resubmit%' AND feats NOT ILIKE '%Unlisted%'",
            weapon)
    _n = int(row['n']) if row and row['n'] is not None else 0
    if _n < int(min_runs) or row['avg'] is None:
        return None, _n
    return float(row['avg']), _n


async def get_weapon_lethality_percentile(weapon: str, lethality: float, min_runs: int = 15):
    """Fraction of this weapon's runs whose lethality is BELOW `lethality`, plus the
    sample size. 0.86 means the run beats 86% of that weapon's runs (a top-14% game).
    Returns (None, n) when the sample is too thin. Same filters as
    get_weapon_avg_lethality so the two agree."""
    if not weapon or str(weapon).strip() in ('', 'Hybrid', 'Multiple Weapons', 'Other'):
        return None, 0
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) FILTER (WHERE kills::numeric / NULLIF(takedowns,0) * 100 < $2) AS below, "
            "       COUNT(*) AS n FROM submissions "
            "WHERE weapon = $1 AND takedowns > 0 AND kills > 0 "
            "  AND feats NOT ILIKE '%Resubmit%' AND feats NOT ILIKE '%Unlisted%'",
            weapon, float(lethality))
    _n = int(row['n']) if row and row['n'] is not None else 0
    if _n < int(min_runs):
        return None, _n
    _below = int(row['below']) if row and row['below'] is not None else 0
    return ((_below / _n) if _n else None), _n


async def get_submissions_since(minutes: int = 60) -> list[list]:
    """Submissions logged in the last N minutes, newest first.

    The nerve-centre digest used an in-memory buffer that was wiped by every
    deploy, so any submission before a restart vanished from the hourly report.
    Reading the table instead makes the count survive restarts.
    """
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT submitted_at, player_name, weapon, feats, "
            "       takedowns, kills, map FROM submissions "
            "WHERE submitted_at > NOW() - ($1 || ' minutes')::INTERVAL "
            "ORDER BY submitted_at DESC", str(int(minutes)))
    return [[r['submitted_at'], r['player_name'] or '', r['weapon'] or '',
             r['feats'] or '', r['takedowns'] or 0, r['kills'] or 0,
             r['map'] or ''] for r in rows]


async def update_submission_lobby(submission_id: int, team_kill_share=None, team_td_share=None,
                                  second_place_td=None, total_lobby_kills=None,
                                  team_total_kills=None, enemy_total_kills=None,
                                  best_teammate_kill=None, team_size=None, team_rank=None,
                                  team_td_ratio=None):
    """Write the whole-lobby / rating columns onto a submission — the fields that only a
    full scoreboard read produces (Kill Share, Warlord, TUFF, lobby difficulty). Used by
    the reparse tool to restore ratings that manual entry never captured. Only non-None
    values are written, so a partial re-read never wipes a good stored value."""
    _sets, _vals = [], []
    for _col, _v in (('team_kill_share', team_kill_share), ('team_td_share', team_td_share),
                     ('second_place_td', second_place_td), ('total_lobby_kills', total_lobby_kills),
                     ('team_total_kills', team_total_kills), ('enemy_total_kills', enemy_total_kills),
                     ('best_teammate_kill', best_teammate_kill), ('team_size', team_size),
                     ('team_rank', team_rank), ('team_td_ratio', team_td_ratio)):
        if _v is not None:
            _vals.append(_v)
            _sets.append(f"{_col}=${len(_vals)}")
    if not _sets:
        return
    pool = _pool_check()
    _vals.append(int(submission_id))
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE submissions SET {', '.join(_sets)} WHERE id=${len(_vals)}", *_vals)
    _cache_invalidate('submissions')  # after commit (see update_submission_feats)


async def get_recent_submitter_ids(minutes: int = 20) -> list[list]:
    """Distinct (discord_id, player_name) for players who submitted in the last N
    minutes, newest name first. Used by the startup bounty reconcile: only a player
    who submitted just before a restart can have had their background bounty-credit
    interrupted, so this bounds the heal to them. Blank discord_id (legacy Sheets
    rows) is skipped — there is no live player to credit."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT ON (discord_id) discord_id, player_name "
            "FROM submissions "
            "WHERE submitted_at > NOW() - ($1 || ' minutes')::INTERVAL "
            "  AND discord_id IS NOT NULL AND discord_id <> '' "
            "ORDER BY discord_id, submitted_at DESC", str(int(minutes)))
    return [[str(r['discord_id']), r['player_name'] or ''] for r in rows]


async def set_submission_finished(submission_id, finished: bool):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE submissions SET finished=$2 WHERE id=$1",
                           int(submission_id), finished)


async def get_unfinished_submissions(min_age_minutes: int = 4, max_age_hours: int = 48) -> list[list]:
    """Saved runs whose boards / card / post never got done, oldest first."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM submissions WHERE finished = FALSE "
            "AND submitted_at < (NOW() AT TIME ZONE 'utc') - $1 * INTERVAL '1 minute' "
            "AND submitted_at > (NOW() AT TIME ZONE 'utc') - $2 * INTERVAL '1 hour' "
            "ORDER BY submitted_at", min_age_minutes, max_age_hours)
    return [_row_to_submission(r) for r in rows]


async def get_recent_submissions(minutes: int = 20) -> list[list]:
    """Full submission rows (same shape as get_all_submissions) logged in the last N
    minutes, newest first. Used by the startup board reconcile to find which boards a
    just-interrupted run should touch. Uncached: it must see the very latest rows on
    boot, and it's called once per process."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM submissions "
            "WHERE submitted_at > NOW() - ($1 || ' minutes')::INTERVAL "
            "ORDER BY submitted_at DESC", str(int(minutes)))
    return [_row_to_submission(r) for r in rows]


async def update_bounty_field(bounty_id: int, field: str, value):
    pool = _pool_check()
    allowed = {'weapons', 'special_done', 'completions', 'bonus_completions', 'active', 'message_id',
               'completions_msg_id', 'bonus_msg_id', 'progress_msg_id', 'channel_id', 'special_challenge'}
    if field not in allowed:
        raise ValueError(f"Field {field} not allowed")
    # `active` is a real BOOLEAN column and asyncpg will not coerce a string.
    # Callers have historically passed 'FALSE'/'TRUE', so normalise here.
    if field == 'active' and isinstance(value, str):
        value = value.strip().upper() in ('TRUE', 'T', '1', 'YES', 'Y')
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE bounties SET {field}=$1 WHERE id=$2", value, bounty_id)


async def set_bounty_grace_delete(bounty_id: int, when):
    """Persist WHEN an ended bounty's channel/role should be deleted. Survives a
    restart, unlike an in-handler asyncio.sleep. `when` must be naive UTC."""
    pool = _pool_check()
    if isinstance(when, str):
        try:
            when = datetime.strptime(when, '%Y-%m-%d %H:%M:%S')
        except Exception:
            when = None
    async with pool.acquire() as conn:
        await conn.execute("UPDATE bounties SET grace_delete_at=$1 WHERE id=$2", when, bounty_id)


async def get_bounties_pending_deletion() -> list[dict]:
    """Ended bounties whose grace period has elapsed and still have a channel/role
    to clean up. Returns dicts: id, title, channel_id, role_id."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, title, channel_id, role_id FROM bounties "
            "WHERE active = FALSE AND grace_delete_at IS NOT NULL "
            "AND grace_delete_at <= (NOW() AT TIME ZONE 'utc') "
            "AND (channel_id IS NOT NULL OR role_id IS NOT NULL)")
        return [dict(r) for r in rows]


async def clear_bounty_grace(bounty_id: int):
    """After the channel/role are deleted, clear the pointers so the sweep never
    retries this bounty. NEVER deletes the bounties row itself (it holds the
    completions/season history)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bounties SET grace_delete_at=NULL, channel_id=NULL, role_id=NULL WHERE id=$1",
            bounty_id)


async def add_bounty(title, channel_id, message_id, theme_emoji, weapons,
                     special_challenge, active, role_id, forum_channel_id, start_date) -> int:
    pool = _pool_check()
    # start_date is a DATE column; asyncpg will not coerce a formatted string.
    if isinstance(start_date, str):
        _s = start_date.replace('UTC', '').strip()
        start_date = None
        for _fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                start_date = datetime.strptime(_s, _fmt).date()
                break
            except ValueError:
                continue
    elif isinstance(start_date, datetime):
        start_date = start_date.date()
    async with pool.acquire() as conn:
        return await conn.fetchval("""
            INSERT INTO bounties
            (title, channel_id, message_id, theme_emoji, weapons, special_challenge,
             active, role_id, forum_channel_id, start_date)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            RETURNING id
        """, title, channel_id, message_id, theme_emoji, weapons, special_challenge,
             active, role_id, forum_channel_id, start_date)


# ── BountyPlayers ─────────────────────────────────────────────────────────────

async def get_all_bounty_players() -> list[list]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM bounty_players ORDER BY id")
    return [[r['bounty_title'] or '', r['discord_id'] or '', r['player_name'] or '',
             r['forum_post_id'] or '', r['progress'] or ''] for r in rows]


async def get_all_bounty_progress(bounty_title: str) -> list:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, progress FROM bounty_players WHERE bounty_title=$1",
            bounty_title
        )
    return [{'player_name': r['player_name'], 'progress': r['progress']} for r in rows]


async def upsert_bounty_player(bounty_title, discord_id, player_name, forum_post_id, progress):
    pool = _pool_check()
    async with pool.acquire() as conn:
        # UPDATE-first, INSERT on zero rows
        res = await conn.execute("""
            UPDATE bounty_players SET player_name=$1, forum_post_id=$2, progress=$3
            WHERE bounty_title=$4 AND discord_id=$5
        """, player_name, forum_post_id, progress, bounty_title, str(discord_id))
        if res.split()[-1] == '0':
            await conn.execute("""
                INSERT INTO bounty_players (bounty_title, discord_id, player_name, forum_post_id, progress)
                VALUES ($1,$2,$3,$4,$5)
            """, bounty_title, str(discord_id), player_name, forum_post_id, progress)


# ── RegistryCards ─────────────────────────────────────────────────────────────

async def get_all_registry_cards() -> list[list]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM registry_cards ORDER BY player_name")
    return [[r['discord_id'], r['player_name'] or '', r['forum_thread_id'] or ''] for r in rows]


async def upsert_registry_card(discord_id, player_name, forum_thread_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO registry_cards (discord_id, player_name, forum_thread_id)
            VALUES ($1,$2,$3)
            ON CONFLICT (discord_id) DO UPDATE SET
                player_name=EXCLUDED.player_name,
                forum_thread_id=COALESCE(EXCLUDED.forum_thread_id, registry_cards.forum_thread_id)
        """, str(discord_id), player_name, forum_thread_id)


# ── SpecialOps ────────────────────────────────────────────────────────────────

async def get_all_special_ops() -> list[list]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM special_ops ORDER BY id")
    return [[r['discord_id'], r['player_name'] or '', r['achievement'] or ''] for r in rows]


# ── IndexPosts ────────────────────────────────────────────────────────────────

async def get_all_index_posts() -> list[list]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM index_posts")
    return [[r['forum_name'], r['channel_id'] or '', r['message_id'] or ''] for r in rows]


async def upsert_index_post(forum_name, channel_id, message_id):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO index_posts (forum_name, channel_id, message_id)
            VALUES ($1,$2,$3)
            ON CONFLICT (forum_name) DO UPDATE SET
                channel_id=EXCLUDED.channel_id,
                message_id=EXCLUDED.message_id
        """, forum_name, channel_id, message_id)


# ── Snapshots ─────────────────────────────────────────────────────────────────

@_invalidates('leaderboard_data')
async def add_leaderboard_entry(board_name, player_name, discord_id, score, message_link, weapon):
    """Always insert a new row (used for unlimited boards like 100 Kills / 200 Takedowns)."""
    _cache_invalidate('leaderboard_data')
    score = _as_int(score)
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO leaderboard_data (board_name, player_name, discord_id, score, message_link, weapon)
            VALUES ($1,$2,$3,$4,$5,$6)
        """, board_name, player_name, str(discord_id), score, message_link, weapon)


@_invalidates('leaderboard_data')
async def delete_leaderboard_entry_by_board_and_player(board_name: str, discord_id: str):
    """Delete the oldest entry for a player on a board (top-10 pruning)."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            DELETE FROM leaderboard_data
            WHERE id = (
                SELECT id FROM leaderboard_data
                WHERE board_name=$1 AND discord_id=$2
                ORDER BY id ASC LIMIT 1
            )
        """, board_name, str(discord_id))


@_invalidates('leaderboard_data')
async def delete_leaderboard_entries_by_board_and_discord(board_name: str, discord_id: str) -> int:
    """Delete a player's rows on one board, matched by discord_id (exact). Returns
    how many were removed. Used by the submission-edit rollback to reliably clear a
    pre-edit weapon/map board even when the row's message_link differs."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM leaderboard_data WHERE board_name=$1 AND discord_id=$2",
            board_name, str(discord_id)
        )
    try:
        return int(str(res).split()[-1])
    except Exception:
        return 0


@_invalidates('leaderboard_data')
async def delete_leaderboard_entries_by_board_and_name(board_name: str, player_name: str) -> int:
    """Delete every row on a board whose player_name matches (case-insensitive),
    regardless of discord_id. Returns how many rows were removed. Used by the
    /remove_board_score mod command to undo a manual add."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM leaderboard_data WHERE board_name=$1 AND lower(player_name)=lower($2)",
            board_name, player_name
        )
    try:
        return int(str(res).split()[-1])
    except Exception:
        return 0


@_invalidates('leaderboard_data')
async def delete_junk_leaderboard_rows() -> int:
    """Delete leaderboard_data rows with a junk board name (missing map/weapon):
    empty, 'None', 'None - X', ' - X', 'X - '. Returns how many rows were removed."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM leaderboard_data WHERE "
            "board_name IS NULL OR trim(board_name)='' "
            "OR lower(trim(board_name))='none' "
            "OR lower(board_name) LIKE 'none - %' "
            "OR board_name LIKE ' - %' OR board_name LIKE '% - '"
        )
    try:
        return int(str(res).split()[-1])
    except Exception:
        return 0


@_invalidates('leaderboard_data')
async def clear_leaderboard_boards(board_names) -> int:
    """Delete ALL leaderboard_data rows for the given board names. Used by the
    seasonal reset to wipe weapon/map boards while leaving feat boards and
    everything else intact. Returns how many rows were removed."""
    names = [b for b in (board_names or []) if b]
    if not names:
        return 0
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM leaderboard_data WHERE board_name = ANY($1::text[])", names)
    try:
        return int(str(res).split()[-1])
    except Exception:
        return 0


@_invalidates('leaderboard_data')
async def delete_blank_id_entries_by_name(board_name: str, player_name: str):
    """Delete blank/null-discord_id rows on a board matching a player name
    (case-insensitive). Used to clean stale legacy rows before re-inserting a
    name-keyed entry, so rebuilds stay dupe-free and idempotent."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM leaderboard_data WHERE board_name=$1 "
            "AND (discord_id IS NULL OR discord_id='') "
            "AND lower(player_name)=lower($2)",
            board_name, player_name
        )


@_invalidates('leaderboard_data')
async def delete_lowest_leaderboard_entry(board_name: str):
    """Delete the single lowest-scoring row on a board (tie-break: oldest id).

    Origin-agnostic top-10 trimming. Replaces the old delete-by-discord_id
    eviction, which deleted the *oldest blank-id* row when the 10th entry was a
    legacy (no discord_id) one — silently nuking high legacy scores instead of
    the actual lowest entry."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            DELETE FROM leaderboard_data
            WHERE id = (
                SELECT id FROM leaderboard_data
                WHERE board_name=$1
                ORDER BY score ASC NULLS FIRST, id ASC
                LIMIT 1
            )
        """, board_name)


@_invalidates('leaderboard_data')
async def trim_board_to_top(board_name: str, limit: int = 10) -> int:
    """Delete all but the top `limit` rows on a board (highest score first, oldest id on
    ties). A fixed-size top-N board (weapon / map / weapon-kills) is only ever trimmed ONE
    row at a time by the incremental insert path, so a board that is already bloated with
    stale or duplicate rows stays bloated — and the stale low rows below the visible top-10
    corrupt the insert-time qualification (a sub-par score beats the fake low '10th' and
    fires a false High Score). Calling this before the qualification keeps the stored board
    equal to the true top-N, so the check is always computed against real entries. Returns
    the number of rows deleted. Idempotent: a no-op on a board already at or under the cap."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute("""
            DELETE FROM leaderboard_data
            WHERE board_name = $1
              AND id NOT IN (
                SELECT id FROM leaderboard_data
                WHERE board_name = $1
                ORDER BY score DESC NULLS LAST, id ASC
                LIMIT $2
              )
        """, board_name, limit)
    try:
        return int(res.split()[-1])
    except (ValueError, IndexError):
        return 0


@_invalidates('leaderboard_data')
async def delete_leaderboard_entry_by_link(board_name: str, message_link: str):
    """Delete one entry on a specific board by message link (for deduplication)."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM leaderboard_data WHERE board_name=$1 AND message_link=$2 AND id = "
            "(SELECT id FROM leaderboard_data WHERE board_name=$1 AND message_link=$2 ORDER BY id ASC LIMIT 1)",
            board_name, message_link
        )


@_invalidates('leaderboard_data')
async def delete_leaderboard_entries_by_link(message_link: str) -> list[str]:
    """Delete all leaderboard_data rows matching a message_link; return affected board names."""
    _cache_invalidate('leaderboard_data')
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT board_name FROM leaderboard_data WHERE message_link=$1", message_link
        )
        board_names = [r['board_name'] for r in rows]
        await conn.execute("DELETE FROM leaderboard_data WHERE message_link=$1", message_link)
    return board_names


async def update_submission_feats_by_link(message_link: str, feats: str):
    """Update feats string for a submission identified by message_link."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE submissions SET feats=$1 WHERE message_link=$2", feats, message_link
        )
    _cache_invalidate('submissions')  # after commit (see update_submission_feats)


# ── Players extras ────────────────────────────────────────────────────────────

@_invalidates('players')
async def update_player_stats(discord_id, total_marks, submission_count, last_submission_str,
                               weapon_marks_str, class_marks_str, forum_thread_id=None):
    """Update stats columns on the players table."""
    _cache_invalidate('players')
    pool = _pool_check()
    last_sub = None
    if last_submission_str:
        try:
            last_sub = datetime.strptime(str(last_submission_str).strip(), '%Y-%m-%d %H:%M:%S')
        except Exception:
            pass
    async with pool.acquire() as conn:
        if forum_thread_id:
            await conn.execute("""
                UPDATE players
                SET total_marks=$1, submission_count=$2, last_submission=$3,
                    weapon_marks=$4, class_marks=$5,
                    forum_thread_id=COALESCE($6, forum_thread_id)
                WHERE discord_id=$7
            """, total_marks, submission_count, last_sub,
                 weapon_marks_str, class_marks_str,
                 str(forum_thread_id), str(discord_id))
        else:
            await conn.execute("""
                UPDATE players
                SET total_marks=$1, submission_count=$2, last_submission=$3,
                    weapon_marks=$4, class_marks=$5
                WHERE discord_id=$6
            """, total_marks, submission_count, last_sub,
                 weapon_marks_str, class_marks_str, str(discord_id))


async def get_registry_card(discord_id: str) -> list | None:
    """Get [discord_id, player_name, forum_thread_id] for one player, or None."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT * FROM registry_cards WHERE discord_id=$1", str(discord_id)
        )
    return [r['discord_id'], r['player_name'] or '', r['forum_thread_id'] or ''] if r else None


# ── Legacy tables ─────────────────────────────────────────────────────────────

async def get_legacy_marks_for_player(player_name: str, discord_id: str = None) -> list[list]:
    """Match by discord_id (rename-proof, when stamped) OR by name (old rows /
    callers without the id). Pass discord_id whenever you have it."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM legacy_marks "
            "WHERE ($2::text IS NOT NULL AND discord_id = $2) "
            "   OR LOWER(player_name) = LOWER($1)",
            player_name, str(discord_id) if discord_id else None
        )
    # 5th element is the stamped discord_id (may be None on un-backfilled rows).
    # Existing consumers only index 0-3, so appending is backward compatible.
    return [[r['player_name'], r['weapon'] or '', r['subclass'] or '',
             str(r['marks']) if r['marks'] is not None else '0',
             r['discord_id'] or ''] for r in rows]


async def add_legacy_mark(player_name: str, weapon: str, subclass: str, marks: int,
                          discord_id: str = None):
    """Add (or accumulate onto) a legacy mark for player+weapon+subclass.

    Previously this only checked player_name+weapon for an existing row, ignoring
    subclass — so a second award on the same weapon under a *different* subclass
    silently did nothing (no insert, no error). It also never accumulated: a repeat
    award on the exact same (player, weapon, subclass) was just dropped instead of
    adding to the existing total. Both fixed here by keying on the full triple and
    incrementing on conflict. (OctoLemon Sword/Man-at-Arms, 2026-06-30.)
    """
    pool = _pool_check()
    subclass = subclass or ''
    marks = _as_int(marks)
    async with pool.acquire() as conn:
        _did = str(discord_id) if discord_id else None
        # Find by id first (survives a rename), then fall back to name.
        existing = await conn.fetchrow(
            "SELECT id FROM legacy_marks "
            "WHERE (($4::text IS NOT NULL AND discord_id = $4) OR LOWER(player_name)=LOWER($1)) "
            "  AND weapon=$2 AND subclass=$3 LIMIT 1",
            player_name, weapon, subclass, _did
        )
        if existing:
            await conn.execute(
                "UPDATE legacy_marks SET marks = marks + $1, "
                "discord_id = COALESCE(discord_id, $3) WHERE id = $2",
                marks, existing['id'], _did
            )
        else:
            await conn.execute(
                "INSERT INTO legacy_marks (player_name, weapon, subclass, marks, discord_id) "
                "VALUES ($1,$2,$3,$4,$5)",
                player_name, weapon, subclass, marks, _did
            )


async def get_legacy_feats_for_player(player_name: str, discord_id: str = None) -> list[list]:
    """Match by discord_id (rename-proof, when the row is stamped) OR by name (old
    rows, and callers that don't know the id). Pass discord_id whenever you have it."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM legacy_feats "
            "WHERE ($2::text IS NOT NULL AND discord_id = $2) "
            "   OR LOWER(player_name) = LOWER($1)",
            player_name, str(discord_id) if discord_id else None)
    return [[r['player_name'], r['emojis'] or '', r['message_link'] or ''] for r in rows]


async def add_legacy_feat(player_name: str, emojis: str, link: str, discord_id: str = None):
    pool = _pool_check()
    async with pool.acquire() as conn:
        exists = await conn.fetchrow(
            "SELECT id FROM legacy_feats WHERE LOWER(player_name)=LOWER($1) AND message_link=$2 LIMIT 1",
            player_name, link or ''
        )
        if not exists:
            await conn.execute(
                "INSERT INTO legacy_feats (player_name, emojis, message_link, discord_id) "
                "VALUES ($1,$2,$3,$4)",
                player_name, emojis, link or '', str(discord_id) if discord_id else None
            )


async def get_legacy_bounties_for_player(player_name: str, discord_id: str = None) -> list[list]:
    """Match by discord_id (rename-proof, when stamped) OR by name (old rows / callers
    without the id). Pass discord_id whenever you have it so a rename can't hide credit."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM legacy_bounties "
            "WHERE ($2::text IS NOT NULL AND discord_id = $2) "
            "   OR LOWER(player_name) = LOWER($1)",
            player_name, str(discord_id) if discord_id else None)
    return [[r['player_name'], r['bounty_title'] or '',
             str(r['completed']) if r['completed'] is not None else ''] for r in rows]


async def add_legacy_bounty(player_name: str, bounty_title: str, placement, discord_id: str = None):
    pool = _pool_check()
    placement_int = None
    if placement:
        try:
            placement_int = int(placement)
        except (ValueError, TypeError):
            pass
    async with pool.acquire() as conn:
        exists = await conn.fetchrow(
            "SELECT id FROM legacy_bounties WHERE LOWER(player_name)=LOWER($1) AND LOWER(bounty_title)=LOWER($2) LIMIT 1",
            player_name, bounty_title
        )
        if not exists:
            await conn.execute(
                "INSERT INTO legacy_bounties (player_name, bounty_title, completed, discord_id) "
                "VALUES ($1,$2,$3,$4)",
                player_name, bounty_title, placement_int, str(discord_id) if discord_id else None
            )


# ── ChallengeRules ────────────────────────────────────────────────────────────

async def get_challenge_rule_msg_ids() -> list[int]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT message_id FROM challenge_rules ORDER BY id")
    result = []
    for r in rows:
        try:
            result.append(int(r['message_id']))
        except (ValueError, TypeError):
            pass
    return result


async def save_challenge_rules(msg_ids: list, labels: list):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM challenge_rules")
        for msg_id, label in zip(msg_ids, labels):
            await conn.execute(
                "INSERT INTO challenge_rules (message_id, section) VALUES ($1,$2)",
                str(msg_id), label
            )


# ── Hundred Handed ────────────────────────────────────────────────────────────

async def add_hundred_handed(discord_id: str, player_name: str, subclass: str, weapon: str) -> bool:
    """Insert a subclass+weapon completion. Returns True if it was new."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        existing = await conn.fetchval(
            "SELECT COUNT(*) FROM hundred_handed WHERE discord_id=$1 AND subclass=$2 AND weapon=$3",
            str(discord_id), subclass, weapon
        )
        if existing:
            return False
        await conn.execute(
            "INSERT INTO hundred_handed (discord_id, player_name, subclass, weapon) VALUES ($1,$2,$3,$4)",
            str(discord_id), player_name, subclass, weapon
        )
        return True


async def get_hundred_handed_progress(discord_id: str) -> list:
    """Return list of (subclass, weapon) tuples completed by this player."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT subclass, weapon FROM hundred_handed WHERE discord_id=$1 ORDER BY achieved_at",
            str(discord_id)
        )
    return [(r['subclass'], r['weapon']) for r in rows]


async def get_hh_done_combos(discord_id, player_name: str = None) -> set:
    """Completed Hundred-Handed (subclass, weapon) PRIMARY combos for a player,
    sourced from the SAME data the registry card shows: a submission with 100+
    takedowns on that primary combo, OR a legacy per-weapon mark. This is the
    authoritative source and cannot drift from the card the way the standalone
    hundred_handed table did (which never read legacy marks)."""
    from utils.ranks import HH_PRIMARIES
    required = {(sc, w) for sc, ws in HH_PRIMARIES.items() for w in ws}
    did = str(discord_id)
    done = set()
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT subclass, weapon FROM submissions "
            "WHERE discord_id = $1 AND takedowns >= 100", did)
    for r in rows:
        key = ((r['subclass'] or '').strip(), (r['weapon'] or '').strip())
        if key in required:
            done.add(key)
    # Legacy imported history (keyed by weapon + subclass). Matches by stamped
    # discord_id or by name, so it catches pre-bot completions the table missed.
    try:
        for row in await get_legacy_marks_for_player(player_name or '', did):
            _w = (row[1] or '').strip() if len(row) > 1 else ''
            _sc = (row[2] or '').strip() if len(row) > 2 else ''
            try:
                _m = int(row[3]) if len(row) > 3 and row[3] else 0
            except (ValueError, TypeError):
                _m = 0
            if _m >= 1 and (_sc, _w) in required:
                done.add((_sc, _w))
    except Exception as _hhe:
        print(f"[HH] legacy-mark merge failed for {did}: {_hhe}")
    return done


async def get_all_hundred_handed() -> list:
    """Return all (discord_id, player_name, subclass, weapon) rows across every player."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT discord_id, player_name, subclass, weapon FROM hundred_handed")
    return [(r['discord_id'], r['player_name'], r['subclass'], r['weapon']) for r in rows]


async def get_hundred_handed_leaderboard() -> list:
    """Return [(discord_id, player_name, count)]. Completers first (earliest
    completion), then in-progress by count desc.

    Collapses duplicate identities — the same person split across id/name
    spellings (a rename, or a legacy-backfill id vs their live id) — so nobody
    shows twice, e.g. in both the completed and in-progress lists. Keeps their
    highest count. Purely a display fix; the underlying rows are untouched."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT discord_id, player_name, COUNT(*) as cnt, MAX(achieved_at) as last_entry "
            "FROM hundred_handed GROUP BY discord_id, player_name"
        )

    recs = [((r['discord_id'] or '').strip(), (r['player_name'] or '').strip(),
             int(r['cnt']), r['last_entry']) for r in rows]

    def _collapse(records, keyfn):
        best = {}
        for did, name, cnt, last in records:
            k = keyfn(did, name)
            cur = best.get(k)
            if cur is None or cnt > cur[2] or (cnt == cur[2] and name and not cur[1]):
                best[k] = (did, name, cnt, last)
        return list(best.values())

    recs = _collapse(recs, lambda did, name: did or name.lower())   # merge name variants under one id
    recs = _collapse(recs, lambda did, name: name.lower() or did)   # merge one name across ids
    recs.sort(key=lambda x: (-x[2], x[3] or datetime.min))
    return [(did, name, cnt) for did, name, cnt, last in recs]


async def get_all_hh_progress() -> list:
    """[(discord_id, player_name, matched_count)] for EVERY player, computed from the
    SAME authoritative source as the registry card: a submission with 100+ takedowns
    on a required primary combo, OR a legacy per-weapon mark. Aggregated across all
    players in one pass (two queries) so the Hundred-Handed board can never drift from
    the cards the way the standalone hundred_handed table did. Identity variants (id vs
    name spellings) are collapsed to one row, unioning their done-sets. Sorted by
    matched count desc (completers first), then name."""
    from utils.ranks import HH_PRIMARIES
    required = {(sc, w) for sc, ws in HH_PRIMARIES.items() for w in ws}
    pool = _pool_check()
    async with pool.acquire() as conn:
        subs = await conn.fetch(
            "SELECT DISTINCT discord_id, player_name, subclass, weapon "
            "FROM submissions WHERE takedowns >= 100")
        legs = await conn.fetch(
            "SELECT discord_id, player_name, weapon, subclass, marks FROM legacy_marks")

    raw = {}   # (did, name_lower) -> [did, name, set(done required combos)]

    def _add(did, name, sc, w):
        combo = ((sc or '').strip(), (w or '').strip())
        if combo not in required:
            return
        did = (did or '').strip(); name = (name or '').strip()
        if not (did or name):
            return
        ent = raw.setdefault((did, name.lower()), [did, name, set()])
        ent[2].add(combo)

    for r in subs:
        _add(r['discord_id'], r['player_name'], r['subclass'], r['weapon'])
    for r in legs:
        try:
            _m = int(r['marks']) if r['marks'] is not None else 0
        except (ValueError, TypeError):
            _m = 0
        if _m >= 1:
            _add(r['discord_id'], r['player_name'], r['subclass'], r['weapon'])

    def _collapse(entries, keyfn):
        best = {}
        for did, name, pairs in entries:
            k = keyfn(did, name)
            cur = best.get(k)
            if cur is None:
                best[k] = [did, name, set(pairs)]
            else:
                cur[2] |= pairs
                if name and not cur[1]:
                    cur[1] = name
                if did and not cur[0]:
                    cur[0] = did
        return [(v[0], v[1], v[2]) for v in best.values()]

    entries = [(d, n, p) for d, n, p in raw.values()]
    entries = _collapse(entries, lambda did, name: did or name.lower())   # merge name variants under one id
    entries = _collapse(entries, lambda did, name: name.lower() or did)   # merge one name across ids
    result = [(d, n, len(p)) for d, n, p in entries]
    result.sort(key=lambda x: (-x[2], (x[1] or '').lower()))
    return result


async def consolidate_hundred_handed(dry_run: bool = False) -> dict:
    """Merge duplicate Hundred Handed identities — the same player split across
    different discord_id / player_name spellings — into a single canonical
    id+name, deduping (subclass, weapon) combos and keeping the earliest
    achieved_at per combo. Canonical id/name come from the players table when the
    name matches, else the most common id / non-empty name in the group.
    Returns {'players', 'removed', 'details'}. dry_run computes but writes nothing."""
    from collections import Counter
    pool = _pool_check()
    async with pool.acquire() as conn:
        prows = await conn.fetch("SELECT discord_id, player_name FROM players")
        canon = {}
        for r in prows:
            nm = (r['player_name'] or '').strip()
            if nm:
                canon[nm.lower()] = (str(r['discord_id']), nm)
        hh = await conn.fetch("SELECT discord_id, player_name, subclass, weapon, achieved_at FROM hundred_handed")

        groups = {}
        for r in hh:
            nm = (r['player_name'] or '').strip()
            did = (r['discord_id'] or '').strip()
            groups.setdefault(nm.lower() or did, []).append(r)

        details, merged_players, removed = [], 0, 0
        for key, rows in groups.items():
            ids = {(r['discord_id'] or '').strip() for r in rows}
            names = {(r['player_name'] or '').strip() for r in rows}
            if len(ids) <= 1 and len(names) <= 1:
                continue  # single clean identity — nothing to merge
            if key in canon:
                canon_id, canon_name = canon[key]
            else:
                id_counts = Counter(i for i in ((r['discord_id'] or '').strip() for r in rows) if i)
                canon_id = id_counts.most_common(1)[0][0] if id_counts else ''
                nonempty = [(r['player_name'] or '').strip() for r in rows if (r['player_name'] or '').strip()]
                canon_name = Counter(nonempty).most_common(1)[0][0] if nonempty else ''
            if not canon_id:
                continue  # can't consolidate without a real id
            combo = {}
            for r in rows:
                ck = (r['subclass'], r['weapon'])
                at = r['achieved_at']
                if ck not in combo:
                    combo[ck] = at
                elif at is not None and (combo[ck] is None or at < combo[ck]):
                    combo[ck] = at
            removed += len(rows) - len(combo)
            merged_players += 1
            details.append(f"{canon_name or canon_id}: {len(rows)} rows / {len(ids)} id(s) -> {len(combo)} combos")
            if not dry_run:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM hundred_handed WHERE LOWER(TRIM(player_name)) = $1 OR discord_id = ANY($2::text[])",
                        key, list(ids)
                    )
                    for (sub, wpn), at in combo.items():
                        await conn.execute(
                            "INSERT INTO hundred_handed (discord_id, player_name, subclass, weapon, achieved_at) "
                            "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (discord_id, subclass, weapon) DO NOTHING",
                            canon_id, canon_name, sub, wpn, at
                        )
    return {"players": merged_players, "removed": removed, "details": details}


# ── Snapshots ─────────────────────────────────────────────────────────────────

async def add_snapshot(snapshot_date, total_subs, weekly_subs, active_players,
                        top_weapons, top_maps, avg_td, avg_kills,
                        highscores_set, boards_updated, trend_direction, previous_subs):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO snapshots
            (snapshot_date, total_subs, weekly_subs, active_players,
             top_weapons, top_maps, avg_td, avg_kills,
             highscores_set, boards_updated, trend_direction, previous_subs)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
            ON CONFLICT (snapshot_date) DO UPDATE SET
                total_subs=EXCLUDED.total_subs,
                weekly_subs=EXCLUDED.weekly_subs,
                active_players=EXCLUDED.active_players,
                top_weapons=EXCLUDED.top_weapons,
                top_maps=EXCLUDED.top_maps,
                avg_td=EXCLUDED.avg_td,
                avg_kills=EXCLUDED.avg_kills,
                highscores_set=EXCLUDED.highscores_set,
                boards_updated=EXCLUDED.boards_updated,
                trend_direction=EXCLUDED.trend_direction,
                previous_subs=EXCLUDED.previous_subs
        """,
            snapshot_date, total_subs, weekly_subs, active_players,
            top_weapons, top_maps, avg_td, avg_kills,
            highscores_set, boards_updated, trend_direction, previous_subs
        )


async def get_snapshots(limit: int = 52) -> list[dict]:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM snapshots ORDER BY snapshot_date DESC LIMIT $1", limit
        )
    return [dict(r) for r in rows]


# ── Health report ─────────────────────────────────────────────────────────────

async def health_report(recent_n: int = 100) -> dict:
    """Data-driven self-check: query the DB for the invariants we keep debugging by
    hand, so the bot can flag its own problems instead of us grepping logs. Each
    entry is (value, is_problem, note). Cheap enough to run daily or on demand."""
    pool = _pool_check()
    out = {}
    async with pool.acquire() as conn:
        # Vision roster reads: total_lobby_kills is NULL when vision skipped the
        # roster rows (which also kills TUFF + lobbymate + team ratings). Track the
        # miss rate over the most recent runs.
        vis = await conn.fetchrow(
            "SELECT COUNT(*) AS n, "
            "COUNT(*) FILTER (WHERE total_lobby_kills IS NULL) AS no_lobby, "
            "COUNT(*) FILTER (WHERE second_place_td IS NULL) AS no_2nd "
            "FROM (SELECT total_lobby_kills, second_place_td FROM submissions "
            "      ORDER BY id DESC LIMIT $1) s", recent_n)
        _n = vis['n'] or 1
        _miss = vis['no_lobby'] or 0
        _pct = _miss / _n * 100
        out['vision_roster'] = (
            f"{_n - _miss}/{_n} roster reads OK ({_pct:.0f}% missed)",
            _pct > 25,
            "vision skipping rosters -> TUFF/lobbymate/ratings blank" if _pct > 25 else "")
        out['tuff_blockable'] = (
            f"{vis['no_2nd'] or 0}/{_n} recent runs have no 2nd-place TD (TUFF can't score)",
            (vis['no_2nd'] or 0) / _n > 0.30, "")

        # TUFF board liveness — is anything landing there at all?
        _tuff = await conn.fetchval(
            "SELECT COUNT(*) FROM leaderboard_data WHERE board_name = 'TUFF'")
        out['tuff_board'] = (f"{_tuff} entries on the TUFF board", _tuff == 0,
                             "TUFF board empty — nothing has scored" if _tuff == 0 else "")

        # Orphan legacy bounties — a rename hides a bounty credit off the card.
        # Match the way the CARD reader resolves them: by discord_id first (which
        # survives a rename) and only then by name. Otherwise a row correctly
        # linked by id but carrying an old name is falsely flagged every day.
        _orphans = await conn.fetch(
            "SELECT DISTINCT lb.player_name FROM legacy_bounties lb "
            "LEFT JOIN players pid  ON pid.discord_id = lb.discord_id "
            "LEFT JOIN players pnm  ON LOWER(pnm.player_name) = LOWER(lb.player_name) "
            "WHERE pid.discord_id IS NULL AND pnm.player_name IS NULL")
        _on = [r['player_name'] for r in _orphans]
        out['orphan_bounties'] = (
            f"{len(_on)} legacy bounties match no player" + (f": {', '.join(_on[:6])}" if _on else ""),
            len(_on) > 0, "fix with an UPDATE to the current registered name" if _on else "")

        # Boards registered without a Discord thread/message — silent render skips.
        _brokeb = await conn.fetch(
            "SELECT board_name FROM leaderboards "
            "WHERE COALESCE(thread_id,'') = '' OR COALESCE(message_ids,'') = ''")
        _bb = [r['board_name'] for r in _brokeb]
        out['unlinked_boards'] = (
            f"{len(_bb)} boards have no thread/message" + (f": {', '.join(_bb[:6])}" if _bb else ""),
            len(_bb) > 0, "")

        # Players with submissions but zero marks — usually a marks-calc drift.
        # BUT Hybrid and Pacifist runs earn no weapon marks by design, so a player
        # whose runs are ALL exempt legitimately has 0 marks. Only flag drift when
        # they have at least one run that SHOULD have scored a mark.
        _drift = await conn.fetchval(
            "SELECT COUNT(*) FROM players p WHERE COALESCE(p.total_marks,0) = 0 "
            "AND COALESCE(p.submission_count,0) > 3 "
            "AND EXISTS (SELECT 1 FROM submissions s WHERE s.discord_id = p.discord_id "
            "  AND COALESCE(s.weapon,'') NOT IN ('', 'Hybrid', 'Multiple Weapons', 'Other') "
            "  AND NOT (COALESCE(s.kills,0) = 0 AND COALESCE(s.takedowns,0) <= 10) "
            "  AND s.feats NOT ILIKE '%Resubmit%' AND s.feats NOT ILIKE '%Unlisted%')")
        out['marks_drift'] = (f"{_drift} active players show 0 marks", _drift > 0, "")

        # Butler feedback loop — is it collecting anything?
        try:
            fb = await conn.fetchrow(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE positive+negative+replies > 0) AS rated "
                "FROM butler_feedback")
            out['butler_feedback'] = (
                f"{fb['total']} replies logged, {fb['rated']} with feedback", False, "")
        except Exception:
            out['butler_feedback'] = ("feedback table not present yet", False, "")
    return out


# ── Butler feedback ───────────────────────────────────────────────────────────

async def butler_log_reply(message_id: str, player_name: str, trigger: str,
                           response: str, ctx_kind: str):
    """Record a Butler reply so reactions can be attributed to it later. Trigger
    and response are trimmed — this is tuning material, not a transcript."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO butler_feedback (message_id, player_name, trigger, response, ctx_kind) "
            "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (message_id) DO NOTHING",
            str(message_id), player_name, (trigger or '')[:500], (response or '')[:2000], ctx_kind)


async def butler_add_reaction(message_id: str, emoji: str, sentiment: str) -> bool:
    """Attach a reaction to a logged reply. Returns False if the message isn't a
    Butler reply we know about (the common case — most reactions are on player
    messages), so callers can treat it as a cheap membership test."""
    pool = _pool_check()
    _pos = 1 if sentiment == 'positive' else 0
    _neg = 1 if sentiment == 'negative' else 0
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE butler_feedback SET reactions = CASE WHEN reactions = '' THEN $2 "
            "ELSE reactions || ' ' || $2 END, positive = positive + $3, negative = negative + $4 "
            "WHERE message_id = $1",
            str(message_id), emoji, _pos, _neg)
    return res.split()[-1] != '0'


async def butler_add_reply(message_id: str) -> bool:
    """Someone replied to a Butler message — engagement signal."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE butler_feedback SET replies = replies + 1 WHERE message_id = $1",
            str(message_id))
    return res.split()[-1] != '0'


async def butler_feedback_top(order: str = 'best', limit: int = 10,
                              ctx_kind: str = None) -> list[dict]:
    """Best / worst / most-discussed Butler replies for /butler_report.
    'best' ranks by net positive reactions, 'worst' by net negative, 'talked'
    by replies. Only rows with some signal — silence is not evidence."""
    pool = _pool_check()
    _where = "WHERE (positive + negative + replies) > 0"
    _params = []
    if ctx_kind:
        _params.append(ctx_kind)
        _where += f" AND ctx_kind = ${len(_params)}"
    _order = {
        'best':   "(positive - negative) DESC, replies DESC",
        'worst':  "(negative - positive) DESC, replies DESC",
        'talked': "replies DESC, positive DESC",
    }.get(order, "(positive - negative) DESC")
    _params.append(limit)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM butler_feedback {_where} ORDER BY {_order} LIMIT ${len(_params)}",
            *_params)
    return [dict(r) for r in rows]


async def butler_feedback_stats() -> dict:
    """Aggregate counts for the report header."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT COUNT(*) AS total, "
            "COUNT(*) FILTER (WHERE positive + negative + replies > 0) AS rated, "
            "COALESCE(SUM(positive),0) AS pos, COALESCE(SUM(negative),0) AS neg, "
            "COALESCE(SUM(replies),0) AS replies FROM butler_feedback")
    return dict(r) if r else {}


# ── Counting channel ──────────────────────────────────────────────────────────

async def counting_state() -> dict:
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT current, last_user, record, total_counts FROM counting_state WHERE id=1")
    if not r:
        return {'current': 0, 'last_user': None, 'record': 0, 'total_counts': 0}
    return dict(r)


async def counting_save_state(current: int, last_user, record: int, total_counts: int):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO counting_state (id, current, last_user, record, total_counts) "
            "VALUES (1,$1,$2,$3,$4) ON CONFLICT (id) DO UPDATE SET "
            "current=EXCLUDED.current, last_user=EXCLUDED.last_user, "
            "record=EXCLUDED.record, total_counts=EXCLUDED.total_counts",
            current, last_user, record, total_counts)


async def counting_add(discord_id: str, name: str, counts: int = 0, breaks: int = 0):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO counting_users (discord_id, name, counts, breaks) VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (discord_id) DO UPDATE SET name=EXCLUDED.name, "
            "counts=counting_users.counts+EXCLUDED.counts, breaks=counting_users.breaks+EXCLUDED.breaks",
            str(discord_id), name, counts, breaks)


async def counting_top(kind: str = 'counts', limit: int = 5) -> list:
    col = 'breaks' if kind == 'breaks' else 'counts'
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT name, {col} AS v FROM counting_users WHERE {col} > 0 ORDER BY {col} DESC LIMIT $1",
            limit)
    return [(r['name'], int(r['v'])) for r in rows]


async def counting_reset_all():
    """Wipe counting stats (used by /counting_backfill before a full replay)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM counting_users")
        await conn.execute("DELETE FROM counting_state")


# -- Counting referee: all new Postgres access stays in this module. -----------

async def counting_game_init(channel_id, guild_id):
    async with _pool_check().acquire() as conn:
        async with conn.transaction():
            created = await conn.execute('INSERT INTO counting_games(channel_id,guild_id) VALUES($1,$2) ON CONFLICT DO NOTHING',channel_id,guild_id)
            stored = await conn.fetchval('SELECT guild_id FROM counting_games WHERE channel_id=$1',channel_id)
            if stored != guild_id:
                raise ValueError('Counting channel belongs to another guild.')
            if created == 'INSERT 0 1' and channel_id == config.COUNTING_CHANNEL_ID:
                # Import existing lifetime statistics once. The run itself stays
                # paused until a mod checks the last number and explicitly seeds.
                await conn.execute('''UPDATE counting_games SET record=COALESCE((SELECT record FROM counting_state WHERE id=1),0),
                    total_counts=COALESCE((SELECT total_counts FROM counting_state WHERE id=1),0) WHERE channel_id=$1''',channel_id)
                await conn.execute('''INSERT INTO counting_game_users(channel_id,discord_id,name,counts,breaks)
                    SELECT $1,discord_id,COALESCE(name,discord_id),COALESCE(counts,0),COALESCE(breaks,0)
                    FROM counting_users ON CONFLICT DO NOTHING''',channel_id)


@asynccontextmanager
async def _counting_locked(channel_id):
    async with _pool_check().acquire() as conn:
        async with conn.transaction():
            game = await conn.fetchrow('SELECT * FROM counting_games WHERE channel_id=$1 FOR UPDATE',channel_id)
            if not game:
                raise ValueError('Counting game is not initialized.')
            yield conn, game


async def _counting_audit(conn, channel_id, actor, action, details):
    await conn.execute('INSERT INTO counting_audit(channel_id,actor,action,details) VALUES($1,$2,$3,$4)',
                       channel_id,str(actor) if actor is not None else None,action,details)


async def counting_game_status(channel_id):
    async with _pool_check().acquire() as conn:
        row = await conn.fetchrow('SELECT * FROM counting_games WHERE channel_id=$1',channel_id)
        return dict(row) if row else {}


async def counting_game_reset_totals(channel_id, actor):
    """Zero the server RECORD and TOTAL correct counts for a clean-slate server. Keeps the
    current count, turn order and per-player stats. Row-locked and audited like every other
    state change. (Seed deliberately preserves these, so this is the explicit way to clear
    the lifetime figures carried over from the old counting bot's import.)"""
    async with _counting_locked(channel_id) as (conn, game):
        await conn.execute(
            'UPDATE counting_games SET record=0, record_message_id=NULL, total_counts=0 WHERE channel_id=$1',
            channel_id)
        await _counting_audit(conn, channel_id, actor, 'reset_totals',
                              f"record {game['record']}->0, total_counts {game['total_counts']}->0")


async def counting_game_attempt(channel_id, message_id, user_id, name, content, role_id, recovering=False):
    async with _counting_locked(channel_id) as (conn, game):
        if game['paused'] or message_id <= game['last_message']:
            return None
        verdict = judge(game['current'],game['last_user'],user_id,content,game['disruption'],recovering)
        await conn.execute('UPDATE counting_games SET last_message=$2 WHERE channel_id=$1',channel_id,message_id)
        if verdict.kind in ('accepted','failed','disruption'):
            await conn.execute('UPDATE counting_games SET disruption=FALSE WHERE channel_id=$1',channel_id)
        if verdict.kind == 'accepted':
            number = game['current']+1
            await conn.execute('''UPDATE counting_games SET current=$2,last_user=$3,record_message_id=CASE WHEN $2>record THEN $4 ELSE record_message_id END,record=GREATEST(record,$2),
                total_counts=total_counts+1 WHERE channel_id=$1''',channel_id,number,str(user_id),message_id)
            await conn.execute('INSERT INTO counting_messages(message_id,channel_id,generation,discord_id,number,expression) VALUES($1,$2,$3,$4,$5,$6)',
                               message_id,channel_id,game['generation'],str(user_id),number,content)
        elif verdict.kind == 'failed':
            await conn.execute('UPDATE counting_games SET current=0,last_user=NULL,generation=generation+1 WHERE channel_id=$1',channel_id)
            expires = datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(hours=config.COUNTING_PENALTY_HOURS)
            await conn.execute('''INSERT INTO counting_penalties(guild_id,discord_id,role_id,expires_at) VALUES($1,$2,$3,$4)
                ON CONFLICT(guild_id,discord_id,role_id) DO UPDATE SET expires_at=EXCLUDED.expires_at,
                state='pending',error=NULL''',game['guild_id'],str(user_id),role_id,expires)
        if verdict.kind in ('accepted','failed'):
            accepted = int(verdict.kind == 'accepted')
            broken = 1-accepted
            await conn.execute('''INSERT INTO counting_game_users(channel_id,discord_id,name,counts,breaks) VALUES($1,$2,$3,$4,$5)
                ON CONFLICT(channel_id,discord_id) DO UPDATE SET name=EXCLUDED.name,
                counts=counting_game_users.counts+EXCLUDED.counts,breaks=counting_game_users.breaks+EXCLUDED.breaks''',
                channel_id,str(user_id),name,accepted,broken)
            await conn.execute("""UPDATE counting_game_users SET last_active_id=$3,
                idiot_penalties=idiot_penalties+$4,
                highest_message_id=CASE WHEN $5>highest_valid THEN $3 ELSE highest_message_id END,
                highest_valid=GREATEST(highest_valid,$5) WHERE channel_id=$1 AND discord_id=$2""",
                channel_id,str(user_id),message_id,broken,game['current']+1 if accepted else 0)
            if channel_id == config.COUNTING_CHANNEL_ID:
                # Mirror the referee into existing Butler stats in the SAME transaction.
                # Existing lifetime totals/records remain intact, including after seeding.
                number = game['current']+1 if accepted else 0
                await conn.execute('''INSERT INTO counting_state(id,current,last_user,record,total_counts) VALUES(1,$1,$2,$1,$3)
                    ON CONFLICT(id) DO UPDATE SET current=EXCLUDED.current,last_user=EXCLUDED.last_user,
                    record=GREATEST(counting_state.record,EXCLUDED.record),
                    total_counts=counting_state.total_counts+EXCLUDED.total_counts''',number,str(user_id) if accepted else None,accepted)
                await conn.execute('''INSERT INTO counting_users(discord_id,name,counts,breaks) VALUES($1,$2,$3,$4)
                    ON CONFLICT(discord_id) DO UPDATE SET name=EXCLUDED.name,
                    counts=counting_users.counts+EXCLUDED.counts,breaks=counting_users.breaks+EXCLUDED.breaks''',
                    str(user_id),name,accepted,broken)
        if verdict.kind not in ('accepted','ignore'):
            await _counting_audit(conn,channel_id,user_id,verdict.kind,f'Message {message_id}; {verdict.reason}; next={verdict.next_number}')
        return verdict


async def counting_game_seed(channel_id,actor,current,last_user,cursor):
    if not 0 <= current < MAX_COUNT or current and not last_user:
        raise ValueError('Use a count below 2 billion and supply the last player for a nonzero count.')
    async with _counting_locked(channel_id) as (conn, game):
        await conn.execute('''UPDATE counting_games SET current=$2,last_user=$3,record_message_id=CASE WHEN $2>record THEN NULL ELSE record_message_id END,record=GREATEST(record,$2),last_message=$4,
            paused=FALSE,disruption=FALSE,generation=generation+1 WHERE channel_id=$1''',
            channel_id,current,str(last_user) if current else None,cursor)
        if channel_id == config.COUNTING_CHANNEL_ID:
            await conn.execute('''INSERT INTO counting_state(id,current,last_user,record,total_counts) VALUES(1,$1,$2,$1,0)
                ON CONFLICT(id) DO UPDATE SET current=EXCLUDED.current,last_user=EXCLUDED.last_user,
                record=GREATEST(counting_state.record,EXCLUDED.record)''',current,str(last_user) if current else None)
        await _counting_audit(conn,channel_id,actor,'seed',f'Current={current}; last={last_user}; cursor={cursor}')


async def counting_game_pause(channel_id,actor,reason):
    async with _counting_locked(channel_id) as (conn, game):
        await conn.execute('UPDATE counting_games SET paused=TRUE WHERE channel_id=$1',channel_id)
        await _counting_audit(conn,channel_id,actor,'pause',reason)


async def counting_game_disrupt(channel_id,message_ids):
    async with _counting_locked(channel_id) as (conn, game):
        rows = await conn.fetch('''UPDATE counting_messages SET disrupted=TRUE WHERE channel_id=$1 AND generation=$2
            AND message_id=ANY($3::bigint[]) AND disrupted=FALSE RETURNING message_id''',channel_id,game['generation'],list(message_ids))
        if not rows:
            return None
        await conn.execute('UPDATE counting_games SET disruption=TRUE WHERE channel_id=$1',channel_id)
        await _counting_audit(conn,channel_id,None,'disruption',str([r['message_id'] for r in rows]))
        return game['current']+1


async def counting_game_latest(channel_id):
    async with _pool_check().acquire() as conn:
        row = await conn.fetchrow('''SELECT m.* FROM counting_messages m JOIN counting_games g USING(channel_id)
            WHERE m.channel_id=$1 AND m.generation=g.generation ORDER BY message_id DESC LIMIT 1''',channel_id)
        return dict(row) if row else None


async def counting_game_message(channel_id,message_id):
    async with _pool_check().acquire() as conn:
        return await conn.fetchval('SELECT COALESCE(expression,number::text) FROM counting_messages WHERE channel_id=$1 AND message_id=$2',channel_id,message_id)


async def counting_game_top(channel_id):
    async with _pool_check().acquire() as conn:
        return [dict(r) for r in await conn.fetch('SELECT *,counts-breaks AS score,RANK() OVER (ORDER BY counts-breaks DESC) AS place FROM counting_game_users WHERE channel_id=$1 AND counts+breaks>0 ORDER BY score DESC,discord_id LIMIT 10',channel_id)]


async def counting_penalties_list(guild_id):
    async with _pool_check().acquire() as conn:
        return [dict(r) for r in await conn.fetch("SELECT * FROM counting_penalties WHERE guild_id=$1 AND state!='done' ORDER BY expires_at LIMIT 20",guild_id)]


async def counting_penalty_recheck(guild_id,user_id=None):
    async with _pool_check().acquire() as conn:
        await conn.execute("UPDATE counting_penalties SET state='pending' WHERE guild_id=$1 AND state='active' AND ($2::text IS NULL OR discord_id=$2)",
                           guild_id,str(user_id) if user_id is not None else None)


async def counting_penalty_forgive(guild_id,user_id,actor,channel_id):
    async with _pool_check().acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch("UPDATE counting_penalties SET expires_at=$3 WHERE guild_id=$1 AND discord_id=$2 AND state!='done' RETURNING role_id",
                                    guild_id,str(user_id),datetime.now(timezone.utc).replace(tzinfo=None))
            if not rows:
                raise ValueError('No active counting penalty for that member.')
            await _counting_audit(conn,channel_id,actor,'forgive',str(user_id))


async def counting_penalty_sweep(guild_id,apply_role):
    """Row lock spans the bounded Discord callback and commit. A renewal/forgive
    waits, so an expiring worker cannot erase a concurrent new 72-hour deadline.
    SKIP LOCKED avoids duplicate workers during rolling deploy overlap."""
    current_time = datetime.now(timezone.utc).replace(tzinfo=None)
    async with _pool_check().acquire() as conn:
        jobs = await conn.fetch("SELECT discord_id,role_id FROM counting_penalties WHERE guild_id=$1 AND (state='pending' OR (state='active' AND expires_at<=$2)) ORDER BY expires_at LIMIT 50",guild_id,current_time)
    for job in jobs:
        async with _pool_check().acquire() as conn:
            async with conn.transaction():
                penalty = await conn.fetchrow("SELECT * FROM counting_penalties WHERE guild_id=$1 AND discord_id=$2 AND role_id=$3 AND (state='pending' OR (state='active' AND expires_at<=$4)) FOR UPDATE SKIP LOCKED",
                                              guild_id,job['discord_id'],job['role_id'],datetime.now(timezone.utc).replace(tzinfo=None))
                if not penalty:
                    continue
                expired = penalty['expires_at'] <= datetime.now(timezone.utc).replace(tzinfo=None)
                try:
                    import asyncio
                    state = await asyncio.wait_for(apply_role(dict(penalty),expired),timeout=15)
                    if state not in ('pending','active','done'):
                        raise ValueError('Invalid penalty worker result.')
                    await conn.execute('UPDATE counting_penalties SET state=$4,error=NULL WHERE guild_id=$1 AND discord_id=$2 AND role_id=$3',guild_id,job['discord_id'],job['role_id'],state)
                    if state != penalty['state']:
                        await _counting_audit(conn,None,job['discord_id'],'penalty_'+state,f'Role {job["role_id"]}')
                except Exception as exc:
                    await conn.execute('UPDATE counting_penalties SET error=$4 WHERE guild_id=$1 AND discord_id=$2 AND role_id=$3',guild_id,job['discord_id'],job['role_id'],str(exc)[:500] or type(exc).__name__)


# -- Ko-fi --------------------------------------------------------------------

async def kofi_init():
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS kofi_donations (
                id SERIAL PRIMARY KEY,
                kofi_transaction_id TEXT UNIQUE,
                donor_name TEXT,
                amount NUMERIC(10,2),
                currency TEXT,
                received_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS kofi_dashboard (
                id INT PRIMARY KEY DEFAULT 1,
                channel_id BIGINT,
                message_id BIGINT
            )
        """)


async def add_kofi_donation(transaction_id: str, donor_name: str, amount: float, currency: str) -> bool:
    pool = _pool_check()
    from decimal import Decimal as _Dec, InvalidOperation as _InvOp
    try:
        amount = _Dec(str(amount))
    except (_InvOp, ValueError, TypeError):
        amount = _Dec('0')
    async with pool.acquire() as conn:
        # UNIQUE(kofi_transaction_id) dedups webhook retries atomically
        row_id = await conn.fetchval(
            "INSERT INTO kofi_donations (kofi_transaction_id, donor_name, amount, currency) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (kofi_transaction_id) DO NOTHING RETURNING id",
            transaction_id, donor_name, amount, currency
        )
        return row_id is not None


async def get_kofi_total() -> float:
    pool = _pool_check()
    async with pool.acquire() as conn:
        val = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM kofi_donations")
        return float(val)


async def get_kofi_dashboard_message():
    pool = _pool_check()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT channel_id, message_id FROM kofi_dashboard WHERE id=1")
        if row:
            return row['channel_id'], row['message_id']
        return None


async def set_kofi_dashboard_message(channel_id: int, message_id: int):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO kofi_dashboard (id, channel_id, message_id) VALUES (1,$1,$2)
            ON CONFLICT (id) DO UPDATE SET channel_id=EXCLUDED.channel_id, message_id=EXCLUDED.message_id""",
            channel_id, message_id
        )


# -- Season / Hall of Fame: one season per bounty cycle --------------------------
async def season_init():
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS seasons (
                id SERIAL PRIMARY KEY,
                label TEXT,
                started_at TIMESTAMPTZ DEFAULT NOW(),
                ended_at TIMESTAMPTZ,
                thread_id TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS season_bonus (
                id SERIAL PRIMARY KEY,
                season_id INT NOT NULL,
                player_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                points INT NOT NULL,
                awarded_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(season_id, player_name, reason)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS season_features (
                season_id INT NOT NULL,
                slot TEXT NOT NULL,
                value TEXT,
                PRIMARY KEY (season_id, slot)
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS alltime_records (
                board_name TEXT NOT NULL,
                player_name TEXT NOT NULL,
                discord_id TEXT,
                score INT NOT NULL,
                PRIMARY KEY (board_name, player_name)
            )
        """)


@_invalidates('seasons')
async def start_season(label: str) -> int:
    """Open a new season (defensively closing any still-open one). Returns its id."""
    _cache_invalidate('seasons')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE seasons SET ended_at = NOW() WHERE ended_at IS NULL")
        return await conn.fetchval("INSERT INTO seasons (label) VALUES ($1) RETURNING id", label)


async def merge_alltime_records(board_name, entries) -> None:
    """Merge (player_name, discord_id, score) tuples into a board's ALL-TIME top 10.
    Keeps each player's best score ever, then trims to the top 10. Existing records
    are only bumped when a higher score pushes them out — nothing is lost on reset."""
    board_name = (board_name or '').strip()
    if not board_name:
        return
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, discord_id, score FROM alltime_records WHERE board_name=$1", board_name)
        best = {r['player_name']: (r['discord_id'], int(r['score'])) for r in rows}
        for pn, did, sc in entries:
            pn = (pn or '').strip()
            try:
                sc = int(sc)
            except (ValueError, TypeError):
                continue
            if not pn:
                continue
            if pn not in best or sc > best[pn][1]:
                best[pn] = (did or '', sc)
        top = sorted(best.items(), key=lambda kv: -kv[1][1])[:10]
        # One transaction: a restart between the delete and the inserts would otherwise
        # wipe this board's all-time records for good (nothing else can rebuild them).
        async with conn.transaction():
            await conn.execute("DELETE FROM alltime_records WHERE board_name=$1", board_name)
            for pn, (did, sc) in top:
                await conn.execute(
                    "INSERT INTO alltime_records (board_name, player_name, discord_id, score) "
                    "VALUES ($1,$2,$3,$4)", board_name, pn, did or '', sc)


# ── Board resets (/reset_boards) ────────────────────────────────────────────

async def list_board_archives() -> list:
    """[(name, archived_at)] newest first."""
    cached = _cache_get('board_archives')
    if cached is not None:
        return cached
    _ver = _data_versions.get('board_archives', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT name, archived_at FROM board_archives ORDER BY archived_at DESC")
    data = [(r['name'], r['archived_at']) for r in rows]
    _cache_set('board_archives', data, _ver)
    return data


async def get_board_archive(name: str):
    pool = _pool_check()
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT payload FROM board_archives WHERE name=$1", name)


async def boards_started_at():
    """When the current boards began: the last reset as 'YYYY-MM-DD HH:MM:SS', or None."""
    rows = await list_board_archives()
    return rows[0][1].strftime('%Y-%m-%d %H:%M:%S') if rows else None


async def get_board_submissions() -> list[list]:
    """The runs competing for the CURRENT weapon / map / Score boards. Use this, not
    get_all_submissions, for anything that ranks those boards from runs."""
    from utils.board_reset import runs_since
    return runs_since(await get_all_submissions(), await boards_started_at())


async def run_is_on_current_boards(message_link: str) -> bool:
    """False for a run from before the last reset (editing one must not put it on the
    fresh boards) and for a Resubmit after a reset. An unknown link counts as new."""
    from utils.board_reset import runs_since
    start = await boards_started_at()
    if not start:
        return True
    link = (message_link or '').strip()
    mine = [r for r in await get_all_submissions() if (r[12] or '').strip() == link]
    return not mine or bool(runs_since(mine, start))


async def get_archived_board_rows() -> list[list]:
    """Rows moved off the boards by resets, in leaderboard_data shape. Marks, personal
    bests and career counts add these to the live rows."""
    cached = _cache_get('leaderboard_archive')
    if cached is not None:
        return cached
    _ver = _data_versions.get('leaderboard_archive', 0)
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM leaderboard_archive ORDER BY id")
    data = [[r['board_name'], r['player_name'], r['discord_id'] or '',
             str(r['score']) if r['score'] is not None else '', r['message_link'] or '', r['weapon'] or '']
            for r in rows]
    _cache_set('leaderboard_archive', data, _ver)
    return data


async def get_career_board_rows() -> list[list]:
    return await get_all_leaderboard_data() + await get_archived_board_rows()


@_invalidates('leaderboard_data', 'leaderboard_archive', 'board_archives')
async def archive_boards(name: str, boards: list, payload: str) -> int:
    """Move every row of `boards` into the archive and record the reset, all or nothing."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO board_archives (name, archived_at, payload) "
                "VALUES ($1, date_trunc('second', NOW() AT TIME ZONE 'UTC'), $2)", name, payload)
            res = await conn.execute(
                "WITH gone AS (DELETE FROM leaderboard_data WHERE board_name = ANY($2::text[]) RETURNING *) "
                "INSERT INTO leaderboard_archive "
                "(archive_name, board_name, player_name, discord_id, score, message_link, weapon) "
                "SELECT $1, board_name, player_name, discord_id, score, message_link, weapon "
                "FROM gone ORDER BY id", name, boards)
    return int(res.split()[-1])


@_invalidates('leaderboard_data', 'leaderboard_archive', 'board_archives')
async def undo_last_archive(name: str) -> int:
    """Put the most recent reset's rows back beside anything set since, keeping each
    player's best per board. Raises ValueError if `name` isn't the most recent."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        async with conn.transaction():
            last = await conn.fetchval("SELECT name FROM board_archives ORDER BY archived_at DESC LIMIT 1")
            if last is None or last != name:
                raise ValueError(f"only the latest reset can be undone ({last or 'none exist'})")
            boards = [r['board_name'] for r in await conn.fetch(
                "SELECT DISTINCT board_name FROM leaderboard_archive WHERE archive_name=$1", name)]
            res = await conn.execute(
                "WITH back AS (DELETE FROM leaderboard_archive WHERE archive_name=$1 RETURNING *) "
                "INSERT INTO leaderboard_data (board_name, player_name, discord_id, score, message_link, weapon) "
                "SELECT board_name, player_name, discord_id, score, message_link, weapon FROM back ORDER BY id", name)
            await conn.execute(
                "DELETE FROM leaderboard_data WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER ("
                "PARTITION BY board_name, COALESCE(NULLIF(TRIM(discord_id),''), LOWER(TRIM(player_name))) "
                "ORDER BY score DESC NULLS LAST, id) AS n FROM leaderboard_data "
                "WHERE board_name = ANY($1::text[])) d WHERE n > 1)", boards)
            await conn.execute("DELETE FROM board_archives WHERE name=$1", name)
    return int(res.split()[-1])


async def get_alltime_records(board_name):
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT player_name, discord_id, score FROM alltime_records "
            "WHERE board_name=$1 ORDER BY score DESC", board_name)
    return [[r['player_name'], r['discord_id'] or '', int(r['score'])] for r in rows]


async def get_all_alltime_boards():
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT DISTINCT board_name FROM alltime_records")
    return [r['board_name'] for r in rows]


async def get_current_season():
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT id, label, started_at, ended_at, thread_id FROM seasons "
            "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1")
    return dict(r) if r else None


async def get_season(season_id: int):
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT id, label, started_at, ended_at, thread_id FROM seasons WHERE id = $1", season_id)
    return dict(r) if r else None


async def end_current_season():
    _cache_invalidate('seasons')
    pool = _pool_check()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "UPDATE seasons SET ended_at = NOW() WHERE ended_at IS NULL "
            "RETURNING id, label, started_at, ended_at, thread_id")
    return dict(r) if r else None


async def get_all_seasons():
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, label, started_at, ended_at, thread_id FROM seasons ORDER BY id DESC")
    return [dict(r) for r in rows]


async def get_finished_seasons():
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, label, started_at, ended_at, thread_id FROM seasons "
            "WHERE ended_at IS NOT NULL ORDER BY id DESC")
    return [dict(r) for r in rows]


async def set_season_thread(season_id: int, thread_id: str):
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE seasons SET thread_id = $1 WHERE id = $2", str(thread_id), season_id)


@_invalidates('seasons')
async def set_season_start(season_id: int, started_at):
    _cache_invalidate('seasons')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE seasons SET started_at = $1 WHERE id = $2", started_at, season_id)


@_invalidates('seasons')
async def award_season_bonus(season_id: int, player_name: str, points: int, reason: str,
                             discord_id: str = None) -> bool:
    """Idempotent per (season, player, reason) so a resubmission can't farm it.

    Pass discord_id whenever you have it: the row is still deduped on name (that
    is the unique constraint), but the id is what lets standings survive a rename.
    """
    _cache_invalidate('seasons')
    pool = _pool_check()
    points = _as_int(points)
    _did = str(discord_id) if discord_id else None
    async with pool.acquire() as conn:
        # Already awarded under a PREVIOUS name? Then this is the same player
        # completing once, not a second award — don't stack a duplicate.
        if _did:
            _prior = await conn.fetchval(
                "SELECT id FROM season_bonus WHERE season_id=$1 AND discord_id=$2 "
                "AND reason=$3 LIMIT 1", season_id, _did, reason)
            if _prior:
                return False
        # Column order must match the arg order: (points, reason) swapped here
        # once put the int in the TEXT column and every bonus failed (2026-07-14)
        res = await conn.execute(
            "INSERT INTO season_bonus (season_id, player_name, points, reason, discord_id) "
            "VALUES ($1,$2,$3,$4,$5) "
            "ON CONFLICT (season_id, player_name, reason) DO NOTHING",
            season_id, player_name, points, reason, _did)
    return res.split()[-1] == '1'


async def get_season_bonuses(season_id: int) -> dict:
    """{current player_name: points}. Resolves through discord_id where present so
    a player who renamed mid-season keeps one row in the standings instead of
    appearing twice (old name holding the bonus, new name holding the points)."""
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT COALESCE(p.player_name, sb.player_name) AS name, "
            "       SUM(sb.points) AS pts "
            "FROM season_bonus sb "
            "LEFT JOIN players p ON p.discord_id = sb.discord_id "
            "WHERE sb.season_id = $1 "
            "GROUP BY COALESCE(p.player_name, sb.player_name)",
            season_id)
    return {r['name']: int(r['pts']) for r in rows}


@_invalidates('seasons')
async def set_season_feature(season_id: int, slot: str, value: str):
    _cache_invalidate('seasons')
    pool = _pool_check()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO season_features (season_id, slot, value) VALUES ($1,$2,$3) "
            "ON CONFLICT (season_id, slot) DO UPDATE SET value = EXCLUDED.value", season_id, slot, value)


async def get_season_features(season_id: int) -> dict:
    pool = _pool_check()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT slot, value FROM season_features WHERE season_id = $1", season_id)
    return {r['slot']: r['value'] for r in rows}


async def counting_user_stats(channel_id,user_id):
    async with _counting_locked(channel_id) as (conn,game):
        player=await conn.fetchrow("""WITH ranked AS (
            SELECT *,counts AS successes,breaks AS mistakes,counts-breaks AS score,
            RANK() OVER (ORDER BY counts-breaks DESC) AS place FROM counting_game_users
            WHERE channel_id=$1 AND counts+breaks>0) SELECT * FROM ranked WHERE discord_id=$2""",channel_id,str(user_id))
        server=dict(game)
        server['high_score']=server['record']
        server['players']=await conn.fetchval('SELECT COUNT(*) FROM counting_game_users WHERE channel_id=$1 AND counts+breaks>0',channel_id)
        return (dict(player) if player else dict(successes=0,mistakes=0,score=0,place=None,
            idiot_penalties=0,highest_valid=0,highest_message_id=None,last_active_id=None)),server


async def counting_member_action(channel_id,user_id,actor,apply_role,reset=False,reason=""):
    import asyncio
    """Serialize eligibility, role changes and resets with incoming counts across workers."""
    async with _counting_locked(channel_id) as (conn,game):
        player=await conn.fetchrow('SELECT * FROM counting_game_users WHERE channel_id=$1 AND discord_id=$2',channel_id,str(user_id))
        correct=player['counts'] if player else 0
        mistakes=player['breaks'] if player else 0
        total=correct+mistakes
        desired=False if reset else (correct*1000>=total*985 if total>=50 else None)
        # Callback changes only the specific Discord role; bounded network operation.
        change=await asyncio.wait_for(apply_role(desired),timeout=20)
        if reset:
            await conn.execute('DELETE FROM counting_game_users WHERE channel_id=$1 AND discord_id=$2',channel_id,str(user_id))
            if channel_id==config.COUNTING_CHANNEL_ID:
                await conn.execute('DELETE FROM counting_users WHERE discord_id=$1',str(user_id))
        if reset or change:
            await _counting_audit(conn,channel_id,actor,'reset_user' if reset else 'bean_'+change,
                f'Target {user_id}; reason={reason}; previous {dict(player) if player else None}; role change={change}')
        return change


async def counting_import_sommelier(channel_id,guild_id,snapshot):
    """One-time cutover into a never-seeded referee, preserving Sommelier resets."""
    if snapshot.get('format') != 'sommelier-counting-v1' or snapshot.get('guild_id')!=guild_id or snapshot.get('channel_id')!=channel_id:
        raise ValueError('Snapshot format, guild or channel does not match configuration.')
    async with _counting_locked(channel_id) as (conn,game):
        imported=await conn.fetchval("SELECT 1 FROM counting_audit WHERE channel_id=$1 AND action='sommelier_import' LIMIT 1",channel_id)
        if not game['paused'] or game['last_message'] or game['generation'] or imported:
            raise ValueError('Import requires a never-seeded referee and can only run once.')
        state=snapshot['state']
        if not 0<=state['current']<MAX_COUNT or not 0<=state['high_score']<=MAX_COUNT:
            raise ValueError('Snapshot count exceeds supported range.')
        await conn.execute('DELETE FROM counting_game_users WHERE channel_id=$1',channel_id)
        if channel_id==config.COUNTING_CHANNEL_ID:
            await conn.execute('DELETE FROM counting_users')
        for p in snapshot['players']:
            await conn.execute("""INSERT INTO counting_game_users(channel_id,discord_id,name,counts,breaks,
                highest_valid,highest_message_id,last_active_id,idiot_penalties) VALUES($1,$2,$2,$3,$4,$5,$6,$7,$8)""",
                channel_id,str(p['user_id']),p['successes'],p['mistakes'],p['highest_valid'],
                p['highest_message_id'],p['last_active_id'],p['idiot_penalties'])
            if channel_id==config.COUNTING_CHANNEL_ID:
                await conn.execute('INSERT INTO counting_users(discord_id,name,counts,breaks) VALUES($1,$1,$2,$3)',str(p['user_id']),p['successes'],p['mistakes'])
        await conn.execute("""UPDATE counting_games SET current=$2,last_user=$3,record=$4,total_counts=$5,
            record_message_id=$6 WHERE channel_id=$1""",channel_id,state['current'],
            str(state['last_user']) if state['last_user'] else None,state['high_score'],snapshot['total_counts'],state.get('record_message_id'))
        if channel_id==config.COUNTING_CHANNEL_ID:
            await conn.execute("""INSERT INTO counting_state(id,current,last_user,record,total_counts) VALUES(1,$1,$2,$3,$4)
                ON CONFLICT(id) DO UPDATE SET current=EXCLUDED.current,last_user=EXCLUDED.last_user,
                record=EXCLUDED.record,total_counts=EXCLUDED.total_counts""",state['current'],
                str(state['last_user']) if state['last_user'] else None,state['high_score'],snapshot['total_counts'])
        for p in snapshot['penalties']:
            expiry=datetime.fromisoformat(p['expires_at']).astimezone(timezone.utc).replace(tzinfo=None)
            await conn.execute("""INSERT INTO counting_penalties(guild_id,discord_id,role_id,expires_at,state)
                VALUES($1,$2,$3,$4,'pending') ON CONFLICT(guild_id,discord_id,role_id)
                DO UPDATE SET expires_at=GREATEST(counting_penalties.expires_at,EXCLUDED.expires_at),state='pending'""",
                guild_id,str(p['user_id']),p['role_id'],expiry)
        await _counting_audit(conn,channel_id,None,'sommelier_import',f"Imported {len(snapshot['players'])} players; {len(snapshot['penalties'])} penalties. Explicit seed still required.")
