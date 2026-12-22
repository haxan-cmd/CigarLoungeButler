"""Check or restore a Butler database backup (clb_backup_*.json.gz from the nerve centre).

  Check a file (read-only, no database needed):
      python tools/restore_backup.py clb_backup_2026-12-22_0400.json.gz

  Restore into a NEW, EMPTY database:
      python tools/restore_backup.py <file> --into "postgresql://user:pass@host/db"

The target is always given by hand, never read from DATABASE_URL, and the restore refuses
to run if that database already holds submissions or players, so it can't overwrite the
live one. Everything loads in one transaction: it all lands or none of it does. Ko-fi
donations are left out of backups on purpose (donor details), so they are not restored.
"""
import argparse
import asyncio
import gzip
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CORE = ("submissions", "players", "leaderboards", "leaderboard_data", "bounties", "bounty_players")


def load(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def check(data):
    """(usable {table: rows}, problems [str])."""
    tables, problems = {}, []
    for name, rows in data.items():
        if not isinstance(rows, list):
            continue                                   # a deliberately excluded table
        if rows and isinstance(rows[0], dict) and "__error__" in rows[0]:
            problems.append(f"{name}: failed to dump ({rows[0]['__error__'][:80]})")
            continue
        tables[name] = rows
    problems += [f"{t}: missing or empty" for t in CORE if not tables.get(t)]
    return tables, problems


async def restore(tables, dsn):
    import asyncpg
    import utils.db as db
    os.environ["DATABASE_URL"] = dsn
    conn = await asyncpg.connect(dsn)
    try:
        for t in ("submissions", "players"):
            if await conn.fetchval("SELECT to_regclass($1)", t) and await conn.fetchval(f"SELECT COUNT(*) FROM {t}"):
                raise SystemExit(f"STOPPED: the target already has rows in '{t}'. Use a new, empty database.")
        await conn.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
    finally:
        await conn.close()
    # Let the bot's own startup code add every later column and table.
    await db.db_init()
    await db.kofi_init()
    await db.season_init()
    done, skipped = {}, []
    async with db._pool.acquire() as conn:
        async with conn.transaction():
            have = {r["table_name"] for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='public' AND table_type='BASE TABLE'")}
            fks = await conn.fetch(
                "SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent "
                "FROM pg_constraint WHERE contype='f'")
            parents = {}
            for r in fks:
                parents.setdefault(r["child"], set()).add(r["parent"])
            todo, order = [t for t in tables if t in have], []
            while todo:                                # parents before children
                ready = [t for t in todo if not (parents.get(t, set()) - {t}) & set(todo)] or todo[:]
                order += ready
                todo = [t for t in todo if t not in ready]
            skipped = [t for t in tables if t not in have and tables[t]]
            for t in order:
                rows = tables[t]
                await conn.execute(f'DELETE FROM "{t}"')   # bootstrap rows only (target was empty)
                cols = {r["column_name"] for r in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=$1", t)}
                if rows:
                    lost = set(rows[0]) - cols
                    if lost:
                        raise SystemExit(f"STOPPED: '{t}' has no column(s) {sorted(lost)} in this version.")
                    use = [c for c in rows[0] if c in cols]
                    collist = ", ".join(f'"{c}"' for c in use)
                    for i in range(0, len(rows), 1000):
                        await conn.execute(
                            f'INSERT INTO "{t}" ({collist}) SELECT {collist} '
                            f'FROM json_populate_recordset(NULL::"{t}", $1::json)',
                            json.dumps(rows[i:i + 1000]), timeout=300)
                    # Move the id counter past the restored rows, or the next insert collides.
                    if "id" in cols:
                        seq = await conn.fetchval("SELECT pg_get_serial_sequence($1, 'id')", f'"{t}"')
                        if seq:
                            await conn.execute(
                                f'SELECT setval($1::text::regclass, (SELECT COALESCE(MAX(id), 1) FROM "{t}"))', seq)
                done[t] = await conn.fetchval(f'SELECT COUNT(*) FROM "{t}"')
                if done[t] != len(rows):
                    raise SystemExit(f"STOPPED: '{t}' loaded {done[t]} of {len(rows)} rows.")
    await db.db_close()
    return done, skipped


def main():
    ap = argparse.ArgumentParser(description="Check or restore a Butler backup.")
    ap.add_argument("file")
    ap.add_argument("--into", metavar="DATABASE_URL", help="restore into this NEW, EMPTY database")
    a = ap.parse_args()
    tables, problems = check(load(a.file))
    for t, rows in sorted(tables.items()):
        print(f"  {t:28} {len(rows):>7} rows")
    subs = tables.get("submissions") or []
    if subs:
        print(f"\nNewest submission in this backup: {max(str(r.get('submitted_at')) for r in subs)}")
    for p in problems:
        print(f"PROBLEM  {p}")
    if not a.into:
        print("\nThis backup looks complete." if not problems else "\nThis backup has problems (above).")
        raise SystemExit(1 if problems else 0)
    done, skipped = asyncio.run(restore(tables, a.into))
    print(f"\nRestored {sum(done.values())} rows across {len(done)} tables.")
    if skipped:
        print("Skipped (no such table in this version): " + ", ".join(skipped))


if __name__ == "__main__":
    main()
