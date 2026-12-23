import asyncio
import hashlib
import hmac
import json
import traceback
import os
import signal
import sys
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands

import config

# --- public-facing ID anonymizer ---------------------------------------------
# The public web payloads (Stats Lab, player cards) must NEVER leak a raw Discord
# snowflake — that would publish a name->Discord-ID map to the open web. The client
# only needs a STABLE per-player key to group a player's runs, so we emit a salted
# hash instead of the real id. The salt makes the public value un-linkable to the
# real snowflake; set LAB_ID_SALT in the environment to rotate it.
_ID_SALT = os.environ.get('LAB_ID_SALT', 'cigar-lounge-public-v1').encode()

def _anon_id(did):
    s = (str(did) if did is not None else '').strip()
    if not s:
        return ''
    return 'p' + hashlib.blake2s(s.encode(), key=_ID_SALT, digest_size=6).hexdigest()

def _scrub_ids(obj):
    """Recursively replace any 'did' value in a nested dict/list with its anon hash."""
    if isinstance(obj, dict):
        return {k: (_anon_id(v) if k == 'did' else _scrub_ids(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_ids(x) for x in obj]
    return obj

# Graceful-shutdown state lives in utils.helpers. Don't move it here: cogs
# can't `import bot` (this file runs as __main__, so importing it re-executes
# everything under a second module name with separate globals).
from utils import helpers as _shared


_web_app = web.Application()
_WEB_TASKS = {}   # strong refs: asyncio only keeps weak ones to background tasks


async def run_healthcheck():
    """Healthcheck server. Returns 503 when the gateway is dead so Railway
    restarts the container. Gated on first on_ready so boot still passes."""
    async def handle(request):
        try:
            if getattr(bot, "_synced", False) and (bot.is_closed() or bot.latency > 60):
                return web.Response(text="unhealthy: gateway down", status=503)
        except Exception:
            pass
        # A real browser hitting the bare domain should land on the site, not read "ok".
        # Railway's healthcheck probe doesn't ask for HTML, so it still gets the plain
        # 200 below and the restart-on-503 behaviour is preserved.
        if "text/html" in (request.headers.get("Accept") or ""):
            try:
                _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "home.html")
                with open(_p, encoding="utf-8") as f:
                    html = f.read()
                return web.Response(text=html, content_type="text/html",
                                    headers={"Cache-Control": "no-cache, must-revalidate"})
            except Exception:
                # Landing page missing? Fall back to the Stats Lab so the domain still works.
                raise web.HTTPFound("/lab")
        return web.Response(text="ok")

    async def kofi_webhook(request):
        # Must be registered here: aiohttp freezes the router when the site
        # starts, and cogs load after that. Dispatches to the cog per request.
        cog = bot.get_cog("KofiCog")
        if cog is None:
            return web.Response(status=503, text="kofi cog not loaded")
        return await cog.handle_webhook(request)

    async def export_submissions(request):
        # Read-only cursor export of the submissions table, for community
        # mirrors (leaderboard sites and the like). Callers page forward by id:
        # pass the highest id already held as after_id, get the next batch in
        # insertion order, repeat until nextCursor comes back null. Rows are
        # serialized exactly like the scheduled backup (raw column dicts,
        # datetimes as naive-UTC strings), so a consumer of one can consume
        # the other. Off unless EXPORT_TOKEN is set.
        token = os.environ.get("EXPORT_TOKEN", "")
        if not token:
            return web.Response(status=503, text="export disabled")
        auth = request.headers.get("Authorization", "")
        # compare_digest, not ==: string equality short-circuits on the first
        # differing byte, which leaks the token a byte at a time to anyone who
        # can measure response times.
        if not hmac.compare_digest(auth, f"Bearer {token}"):
            return web.Response(status=403, text="forbidden")
        try:
            after_id = int(request.query.get("after_id", 0))
            limit = int(request.query.get("limit", 500))
        except ValueError:
            return web.Response(status=400, text="after_id and limit must be integers")
        if after_id < 0 or not (1 <= limit <= 1000):
            return web.Response(status=400, text="after_id must be >= 0, limit 1 to 1000")
        try:
            from utils.db import get_submissions_after
            rows = await get_submissions_after(after_id, limit)
        except RuntimeError:
            # Pool not initialised (DATABASE_URL unset or boot still in progress).
            return web.Response(status=503, text="database unavailable")
        # A full page may end exactly on the last row; the follow-up call then
        # returns an empty page and nextCursor null, which is fine.
        next_cursor = rows[-1]["id"] if len(rows) == limit else None
        return web.json_response(
            {"rows": rows, "nextCursor": next_cursor},
            dumps=lambda d: json.dumps(d, default=str, ensure_ascii=False))

    async def lab_page(request):
        # The interactive web Stats Lab. PUBLIC read-only — it shows the same community
        # game stats already visible on the Discord boards, so it needs no gate. (Was
        # token-gated via a /correlate-minted link; now one model with the Hall of Fame.)
        # Record an anonymous open for the usage counter; a public URL has no per-user id.
        try:
            from utils.db import record_lab_open
            await record_lab_open(None, None)
        except Exception:
            pass
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "lab.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="lab page missing")
        # no-cache so a deploy's page changes reach everyone without a hard refresh
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    _lab_data_cache = {"body": None, "ts": 0.0}

    async def lab_data(request):
        # Per-run numeric+categorical records for the Lab to filter and correlate
        # client-side. PUBLIC (same as the page). The serialized payload is cached ~30s
        # so reloads can't hammer the DB/CPU, and every visitor's first paint is cheap.
        import time as _t
        now = _t.time()
        if _lab_data_cache["body"] is not None and (now - _lab_data_cache["ts"]) < 30:
            return web.Response(text=_lab_data_cache["body"], content_type="application/json")
        try:
            from utils.db import get_all_submissions, get_all_players, get_name_to_id_map
            rows = await get_all_submissions()
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        # Condense IGN variants: resolve every run to the player's canonical registry
        # name (by discord_id, or by IGN for legacy blank-id runs), so name changes
        # and "Name, Title" variants collapse into one entry across the whole Lab.
        _did2canon, _name2did, _pmarks = {}, {}, []
        try:
            for _pr in await get_all_players():
                if not _pr or len(_pr) < 2:
                    continue
                _d, _n = (_pr[0] or '').strip(), (_pr[1] or '').strip()
                if _d and _n:
                    _did2canon[_d] = _n
                # players.total_marks (index 3) — the stored all-time career marks tally,
                # for the Lab's Career-marks ranking. Keyed by id + name so the client
                # can match either a did-backed run or a name-keyed legacy one.
                try:
                    _mk = int(_pr[3]) if len(_pr) > 3 and _pr[3] not in (None, '') else 0
                except (ValueError, TypeError):
                    _mk = 0
                if _mk > 0 and (_d or _n):
                    _pmarks.append([_anon_id(_d), _n, _mk])
            _name2did = await get_name_to_id_map()
        except Exception as _ce:
            print(f"[LAB] canonical-name map failed: {_ce}")
        import utils.stats_engine as _SE
        fields = _SE.RECORD_FIELDS
        recs = _SE.records(rows)
        for _rec in recs:
            _d = _rec.get('did') or _name2did.get((_rec.get('name') or '').strip().lower())
            _canon = _did2canon.get(_d)
            if _canon:
                _rec['name'] = _canon
                if _d:
                    _rec['did'] = _d   # backfill id so galaxy/filter merge legacy runs too
        # Emit the anon hash for did (never the raw snowflake); every other field verbatim.
        data = [[(_anon_id(_rec.get(f)) if f == 'did' else _rec.get(f)) for f in fields] for _rec in recs]
        # Leaderboard boards (weapon/map/feat) for the web Boards tab — a 1:1 mirror of the
        # Discord boards: stored Takedowns entries + the same live Kills / Lethality /
        # Warlord sections, computed by the board cog's own functions.
        import config as _cfg
        _boards = {}
        try:
            from cogs.leaderboards import build_boards_payload
            _boards = await build_boards_payload()
        except Exception as _be:
            print(f"[LAB] boards build failed: {_be}")
        try:
            _emoji = {"factions": _cfg.FACTION_EMOJIS,
                      "titles": {"Lethality": _cfg.TITLE_EMOJIS.get("Lethality", ""),
                                 "Warlord": _cfg.TITLE_EMOJIS.get("Warlord", "")}}
        except Exception:
            _emoji = {}
        # Saved board sets from /reset_boards, for the switcher on the Boards tabs.
        _sets = []
        try:
            from utils.db import list_board_archives
            _sets = [n for n, _ in await list_board_archives()]
        except Exception as _ye:
            print(f"[LAB] board archives failed: {_ye}")
        body = json.dumps({"fields": fields, "rows": data, "player_marks": _pmarks, "board_sets": _sets,
                           "stat_labels": {k: v[1] for k, v in _SE.STAT_EXTRACTORS.items()},
                           "boards": _scrub_ids(_boards), "emoji": _emoji},
                          default=str, ensure_ascii=False)
        _lab_data_cache["body"], _lab_data_cache["ts"] = body, now
        return web.Response(text=body, content_type="application/json")

    async def board_set_data(request):
        # One saved board set (?set=2026), or every set merged (?set=all-time). Same shape
        # as "boards" in /lab/data, which carries the current boards.
        name = (request.query.get("set") or "").strip()
        try:
            from utils.db import get_board_archive, list_board_archives
            known = {n.lower(): (n, at) for n, at in await list_board_archives()}
            saved = None
            if name.lower() == "all-time" and known:
                from cogs.leaderboards import build_alltime_boards_payload
                boards = await build_alltime_boards_payload()
            elif name.lower() in known:
                real, at = known[name.lower()]
                boards, saved = json.loads(await get_board_archive(real)), at.strftime("%Y-%m-%d")
            else:
                return web.Response(status=404, text="no such boards")
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        return web.Response(text=json.dumps({"saved": saved, "boards": _scrub_ids(boards)},
                                            default=str, ensure_ascii=False),
                            content_type="application/json")

    _hof_cache = {"body": None, "ts": 0.0}

    async def hof_data(request):
        # Public Hall of Fame JSON: every season's champions/standings/category winners.
        # Read-only, cached ~60s. Numbers come from the SAME season_total path as the
        # bot embeds, so the page and Discord can never disagree.
        import time as _t
        now = _t.time()
        if _hof_cache["body"] is not None and (now - _hof_cache["ts"]) < 60:
            return web.Response(text=_hof_cache["body"], content_type="application/json")
        try:
            from cogs.favourites import build_hof_payload
            payload = await build_hof_payload()
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[HOF] data build error: {_e}")
            return web.Response(status=500, text="hall of fame unavailable")
        body = json.dumps(payload, default=str, ensure_ascii=False)
        _hof_cache["body"], _hof_cache["ts"] = body, now
        return web.Response(text=body, content_type="application/json")

    _card_cache = {}   # player-name (lower) -> (body, ts)

    async def card_data(request):
        # One player's registry card as markdown — the SAME content build_registry_messages
        # produces for Discord, so the web card mirrors the Discord card. Cached ~60s/player.
        p = (request.query.get("p") or "").strip()
        if not p:
            return web.Response(status=400, text="?p= (player name) required")
        import time as _t
        now = _t.time()
        _hit = _card_cache.get(p.lower())
        if _hit and (now - _hit[1]) < 300:
            return web.Response(text=_hit[0], content_type="application/json")
        try:
            from utils.db import (get_name_to_id_map, get_all_players, get_all_submissions,
                                   get_all_leaderboard_data, get_all_bounty_players, get_all_bounties)
            from cogs.registry import build_registry_messages
            n2i = await get_name_to_id_map()
            did = n2i.get(p.lower(), "")
            name = p
            # Known-player set from data we already have to hand. Fast-404 an unknown
            # name BEFORE the expensive registry build, so an attacker can't bust the
            # per-name cache with junk ?p= values and force a build on every request.
            player_rows = await get_all_players()
            known = set(n2i.keys())
            for _pr in player_rows:
                if not _pr or len(_pr) < 2:
                    continue
                _pn = (_pr[1] or "").strip()
                if _pn:
                    known.add(_pn.lower())
                if (_pr[0] or "").strip() == did and did and _pn:
                    name = _pn
            if p.lower() not in known:
                return web.Response(status=404, text="no such player")
            # Preload the big tables ONCE so build_registry_messages' ~20 helpers reuse them
            # instead of each re-scanning submissions/leaderboard_data/etc. — this is what
            # took a cold card build from ~5-10s down to well under a second.
            cached = {
                'players': player_rows,
                'name_to_id': n2i,
                'submissions': await get_all_submissions(),
                'leaderboard_data': await get_all_leaderboard_data(),
                'bounty_players': await get_all_bounty_players(),
                'bounties': await get_all_bounties(),
            }
            guild = bot.get_guild(config.GUILD_ID)
            msgs = await build_registry_messages(name, did, cached_data=cached, guild=guild)
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[CARD] web card error for {p!r}: {_e}")
            return web.Response(status=500, text="card unavailable")
        # did is anonymized (hash) — the public card never carries a raw snowflake.
        body = json.dumps({"name": name, "did": _anon_id(did), "messages": msgs},
                          default=str, ensure_ascii=False)
        if len(_card_cache) > 200:
            _card_cache.clear()
        _card_cache[p.lower()] = (body, now)
        return web.Response(text=body, content_type="application/json")

    _profile_cache = {}   # player-name (lower) -> (body, ts)

    async def profile_data(request):
        # One player's web profile as STRUCTURED JSON (marks, ranks, mastery, feats,
        # placements, PBs, percentiles, maps, form, activity, rivals, chivgamis) —
        # built by registry.build_profile_payload from the same helpers as the Discord
        # card, so the two agree. Public + read-only; no raw discord ids. Cached ~300s.
        p = (request.query.get("p") or "").strip()
        if not p:
            return web.Response(status=400, text="?p= (player name) required")
        import time as _t
        now = _t.time()
        _hit = _profile_cache.get(p.lower())
        if _hit and (now - _hit[1]) < 300:
            return web.Response(text=_hit[0], content_type="application/json")
        try:
            from utils.db import (get_name_to_id_map, get_all_players, get_all_submissions,
                                   get_all_leaderboard_data, get_all_bounty_players, get_all_bounties)
            from cogs.registry import build_profile_payload
            from utils.db import data_version
            _ver = data_version('submissions', 'players')   # before the reads, so it can't be newer
            n2i = await get_name_to_id_map()
            did = n2i.get(p.lower(), "")
            name = p
            player_rows = await get_all_players()
            known = set(n2i.keys())
            for _pr in player_rows:
                if not _pr or len(_pr) < 2:
                    continue
                _pn = (_pr[1] or "").strip()
                if _pn:
                    known.add(_pn.lower())
                if (_pr[0] or "").strip() == did and did and _pn:
                    name = _pn
            # Fast-404 unknown names before the expensive build (cache-busting guard).
            if p.lower() not in known:
                return web.Response(status=404, text="no such player")
            cached = {
                'version': _ver,
                'players': player_rows,
                'name_to_id': n2i,
                'submissions': await get_all_submissions(),
                'leaderboard_data': await get_all_leaderboard_data(),
                'bounty_players': await get_all_bounty_players(),
                'bounties': await get_all_bounties(),
            }
            guild = bot.get_guild(config.GUILD_ID)
            _t0 = _t.time()
            payload = await build_profile_payload(name, did, cached_data=cached, guild=guild)
            print(f"[PROFILE] built {name!r} in {_t.time() - _t0:.2f}s "
                  f"(total incl. loads {_t.time() - now:.2f}s)")
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[PROFILE] web profile error for {p!r}: {_e}")
            return web.Response(status=500, text="profile unavailable")
        payload["did"] = _anon_id(did)
        body = json.dumps(payload, default=str, ensure_ascii=False)
        if len(_profile_cache) > 200:
            _profile_cache.clear()
        _profile_cache[p.lower()] = (body, now)
        return web.Response(text=body, content_type="application/json")

    _rivals_cache = {}   # player-name (lower) -> (body, ts)

    async def rivals_data(request):
        # Lazy rivals block for the web profile (the roster engine is too slow to sit in
        # /lab/profile). Names + meeting counts only. Cached ~15 min per player.
        p = (request.query.get("p") or "").strip()
        if not p:
            return web.Response(status=400, text="?p= (player name) required")
        import time as _t
        now = _t.time()
        _hit = _rivals_cache.get(p.lower())
        if _hit and (now - _hit[1]) < 900:
            return web.Response(text=_hit[0], content_type="application/json")
        try:
            from utils.db import get_name_to_id_map
            from cogs.registry import build_rivals_payload
            did = (await get_name_to_id_map()).get(p.lower(), "")
            if not did:
                return web.Response(status=404, text="no such player")
            _t0 = _t.time()
            payload = await build_rivals_payload(did)
            print(f"[PROFILE] rivals {p!r} in {_t.time() - _t0:.2f}s")
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[PROFILE] rivals error for {p!r}: {_e}")
            return web.Response(status=500, text="rivals unavailable")
        body = json.dumps(payload, default=str, ensure_ascii=False)
        if len(_rivals_cache) > 200:
            _rivals_cache.clear()
        _rivals_cache[p.lower()] = (body, now)
        return web.Response(text=body, content_type="application/json")

    _players_cache = {"body": None, "ts": 0.0}

    async def players_data(request):
        # Public player directory: registry name, marks, run count, last active. No ids.
        import time as _t
        now = _t.time()
        if _players_cache["body"] is not None and (now - _players_cache["ts"]) < 120:
            return web.Response(text=_players_cache["body"], content_type="application/json")
        try:
            from utils.db import get_all_players
            rows = await get_all_players()
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[PLAYERS] directory error: {_e}")
            return web.Response(status=500, text="players unavailable")

        def _n(v):
            try:
                return int(float(str(v).strip()))
            except (ValueError, TypeError):
                return 0
        out, seen = [], set()
        for r in rows:
            nm = (r[1] or "").strip() if len(r) > 1 and r[1] else ""
            if not nm or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            out.append({"name": nm,
                        "marks": _n(r[3]) if len(r) > 3 else 0,
                        "runs": _n(r[4]) if len(r) > 4 else 0,
                        "last": (str(r[5]).strip()[:10] if len(r) > 5 and r[5] else "")})
        body = json.dumps({"players": out}, ensure_ascii=False)
        _players_cache["body"], _players_cache["ts"] = body, now
        return web.Response(text=body, content_type="application/json")

    async def players_page(request):
        # Public player directory page (search + sort, links to /player/<name>).
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "players.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="players page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def player_page(request):
        # Public web player profile: /player/<name>. The page fetches /lab/profile itself;
        # the server only stamps the (escaped) name into the title / link-preview tags so
        # a pasted link previews as "<name> — Cigar Lounge" in Discord.
        import html as _html
        from urllib.parse import quote as _q
        name = (request.match_info.get("name") or "").strip()[:64]
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "player.html")
            with open(_p, encoding="utf-8") as f:
                page = f.read()
        except Exception:
            return web.Response(status=500, text="player page missing")
        page = (page.replace("__PNAME__", _html.escape(name or "Player"))
                    .replace("__PURL__", _html.escape(_q(name))))
        return web.Response(text=page, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def hof_page(request):
        # Public Hall of Fame page. No token — it's a showcase of season champions.
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "hof.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="hall of fame page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def chivgami_page(request):
        # Public CHIVGAMI ledger page. No token — same read-only community stats as /lab.
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "chivgami.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="chivgami page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    _chivgami_cache = {"body": None, "ts": 0.0}

    async def chivgami_data(request):
        # All CHIVGAMI first-occurrences as compact [td,k,d,minter,iso] arrays. Cached ~60s.
        import time as _t
        now = _t.time()
        if _chivgami_cache["body"] is not None and (now - _chivgami_cache["ts"]) < 60:
            return web.Response(text=_chivgami_cache["body"], content_type="application/json")
        try:
            from datetime import datetime as _dt
            from utils import db as _db
            cgs = await _db.chivgamis_since(_dt(1970, 1, 1))
            most = await _db.most_recorded_statlines(20)
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[CHIVGAMI] web data error: {_e}")
            return web.Response(status=500, text="chivgami unavailable")
        minted = [[c["td"], c["k"], c["d"], c.get("name") or "?",
                   c["ts"].isoformat() if c.get("ts") else ""] for c in cgs]
        most_recorded = [[m["td"], m["k"], m["d"], m["count"]] for m in most]
        body = json.dumps({"minted": minted, "most_recorded": most_recorded},
                          default=str, ensure_ascii=False)
        _chivgami_cache["body"], _chivgami_cache["ts"] = body, now
        return web.Response(text=body, content_type="application/json")

    async def chivgami_line_data(request):
        # Every occurrence of one exact statline (?line=td/k/d): who + when, oldest first.
        import re as _re
        _nums = _re.findall(r"\d+", request.query.get("line", ""))
        if len(_nums) < 3:
            return web.Response(text=json.dumps({"error": "line must be td/k/d"}),
                                content_type="application/json")
        try:
            from utils import db as _db
            hist = await _db.statline_history(int(_nums[0]), int(_nums[1]), int(_nums[2]))
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[CHIVGAMI] web line error: {_e}")
            return web.Response(status=500, text="chivgami line unavailable")
        out = [{"name": h.get("name") or "?", "ts": h["ts"].isoformat() if h.get("ts") else ""}
               for h in hist]
        return web.Response(
            text=json.dumps({"line": f"{int(_nums[0])}/{int(_nums[1])}/{int(_nums[2])}",
                             "occurrences": out}, default=str, ensure_ascii=False),
            content_type="application/json")

    _bounty_cache = {"body": None, "ts": 0.0}

    async def bounty_data(request):
        # Slim public snapshot of the active monthly bounty for the landing page.
        # Completion names are already public in Discord; we return just a count.
        # Cached ~60s so the landing page can't hammer the DB.
        import time as _t
        now = _t.time()
        if _bounty_cache["body"] is not None and (now - _bounty_cache["ts"]) < 60:
            return web.Response(text=_bounty_cache["body"], content_type="application/json")
        try:
            from cogs.bounty import get_active_bounty
            b = await get_active_bounty()
        except RuntimeError:
            return web.Response(status=503, text="database unavailable")
        except Exception as _e:
            print(f"[BOUNTY] web data error: {_e}")
            return web.Response(status=500, text="bounty unavailable")
        if not b:
            payload = {"active": False}
        else:
            _w = b.get("weapons") or {}
            payload = {
                "active": True,
                "title": b.get("title") or "",
                "theme_emoji": b.get("theme_emoji") or "",
                # Just the objective target per weapon — no internal tracking fields.
                "weapons": {k: (v.get("total") if isinstance(v, dict) else v) for k, v in _w.items()},
                "special_challenge": b.get("special_challenge") or "",
                "completions": len(b.get("completions") or []),
                "start_date": b.get("start_date"),
            }
        body = json.dumps(payload, default=str, ensure_ascii=False)
        _bounty_cache["body"], _bounty_cache["ts"] = body, now
        return web.Response(text=body, content_type="application/json")

    # "Apply to join": public form -> pending request posted to the admin channel for
    # mod accept/deny -> applicant's status page reveals a single-use invite on accept.
    _join_rl = {"t": [], "ip": {}}   # global bucket + per-IP last-apply time
    _oauth_sessions = {}             # sid -> {did, uname, handle, avatar, ts}

    def _oauth_conf():
        cid = getattr(config, "DISCORD_CLIENT_ID", 0)
        sec = os.environ.get("DISCORD_CLIENT_SECRET", "")
        redir = os.environ.get("OAUTH_REDIRECT_URI", "") or getattr(config, "OAUTH_REDIRECT_URI", "")
        return (str(cid) if cid else ""), sec, redir

    def _oauth_ready():
        cid, sec, redir = _oauth_conf()
        return bool(cid and sec and redir)

    def _current_oauth(request):
        import time as _t
        s = _oauth_sessions.get(request.cookies.get("join_sid", ""))
        if not s:
            return None
        if _t.time() - s["ts"] > 3600:
            return None
        return s

    async def join_page(request):
        # Serves both the application form and (with ?id=&t=) the status view — one file.
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "join.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="join page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def join_login(request):
        import secrets as _secrets
        from urllib.parse import quote as _q
        cid, sec, redir = _oauth_conf()
        if not (cid and sec and redir):
            raise web.HTTPFound("/join")
        state = _secrets.token_urlsafe(16)
        url = ("https://discord.com/oauth2/authorize?response_type=code&scope=identify"
               f"&client_id={cid}&redirect_uri={_q(redir, safe='')}&state={state}")
        resp = web.HTTPFound(url)
        resp.set_cookie("oauth_state", state, max_age=600, httponly=True, samesite="Lax",
                        secure=redir.startswith("https://"))
        raise resp

    async def join_callback(request):
        import secrets as _secrets, time as _t
        cid, sec, redir = _oauth_conf()
        if not (cid and sec and redir):
            raise web.HTTPFound("/join")
        code = request.query.get("code", "")
        state = request.query.get("state", "")
        if not code or not state or state != request.cookies.get("oauth_state", ""):
            raise web.HTTPFound("/join?e=oauth")
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post("https://discord.com/api/oauth2/token", data={
                        "client_id": cid, "client_secret": sec, "grant_type": "authorization_code",
                        "code": code, "redirect_uri": redir}) as tr:
                    if tr.status != 200:
                        raise web.HTTPFound("/join?e=oauth")
                    access = (await tr.json()).get("access_token")
                async with sess.get("https://discord.com/api/users/@me",
                                    headers={"Authorization": f"Bearer {access}"}) as ur:
                    if ur.status != 200:
                        raise web.HTTPFound("/join?e=oauth")
                    u = await ur.json()
        except web.HTTPException:
            raise
        except Exception as _e:
            print(f"[OAUTH] callback error: {_e}")
            raise web.HTTPFound("/join?e=oauth")
        _now = _t.time()
        for _k in [k for k, v in _oauth_sessions.items() if _now - v["ts"] > 3600]:
            _oauth_sessions.pop(_k, None)
        sid = _secrets.token_urlsafe(24)
        _oauth_sessions[sid] = {
            "did": str(u.get("id") or ""),
            "uname": (u.get("global_name") or u.get("username") or "")[:100],
            "handle": (u.get("username") or "")[:100],
            "avatar": (u.get("avatar") or ""),
            "ts": _now}
        resp = web.HTTPFound("/join")
        resp.del_cookie("oauth_state")
        resp.set_cookie("join_sid", sid, max_age=3600, httponly=True, samesite="Lax",
                        secure=redir.startswith("https://"))
        raise resp

    async def join_me(request):
        if not _oauth_ready():
            return web.json_response({"oauth": False})
        s = _current_oauth(request)
        if not s:
            return web.json_response({"oauth": True, "signed_in": False})
        av = (f"https://cdn.discordapp.com/avatars/{s['did']}/{s['avatar']}.png"
              if s.get("avatar") else "")
        return web.json_response({"oauth": True, "signed_in": True,
                                  "username": s["uname"], "avatar": av})

    async def join_apply(request):
        import time as _t, secrets as _secrets
        now = _t.time()
        ip = (request.headers.get("X-Forwarded-For", "") or request.remote or "").split(",")[0].strip()
        _join_rl["ip"] = {k: v for k, v in _join_rl["ip"].items() if now - v < 3600}
        if ip and now - _join_rl["ip"].get(ip, 0) < 30:
            return web.json_response({"error": "Please wait a moment before applying again."}, status=429)
        _join_rl["t"] = [x for x in _join_rl["t"] if now - x < 600]
        if len(_join_rl["t"]) >= 30:
            return web.json_response({"error": "Too many applications right now — try again shortly."}, status=429)
        try:
            data = await request.post()
        except Exception:
            return web.json_response({"error": "bad form"}, status=400)
        ign = (data.get("ign") or "").strip()[:80]
        note = (data.get("note") or "").strip()[:500]
        if not ign:
            return web.json_response({"error": "Please enter a name or in-game name."}, status=400)
        # When OAuth is configured, the applicant must be signed in with Discord; the
        # verified identity comes from the server-side session, never from the client.
        did = uname = avatar = None
        if _oauth_ready():
            s = _current_oauth(request)
            if not s:
                return web.json_response({"error": "Please sign in with Discord first.", "signin": True}, status=401)
            did, uname, avatar = s["did"], s["uname"], s.get("avatar")
        token = _secrets.token_urlsafe(16)
        try:
            from utils.db import create_join_request, has_pending_join_request
            # One open request per Discord account, so nobody can flood the mod channel.
            if did and await has_pending_join_request(did):
                return web.json_response(
                    {"error": "You already have a request waiting. A mod will get to it soon."}, status=409)
            req_id = await create_join_request(token, ign, note,
                                               discord_id=did, discord_username=uname, avatar=avatar)
        except RuntimeError:
            return web.json_response({"error": "database unavailable — try again shortly"}, status=503)
        except Exception as _e:
            print(f"[JOIN] apply failed: {_e}")
            return web.json_response({"error": "couldn't file your request"}, status=500)
        cog = bot.get_cog("JoinCog")
        if cog is not None:
            try:
                await cog.post_request(req_id, ign, note, discord_id=did, discord_username=uname)
            except Exception as _pe:
                print(f"[JOIN] post_request error: {_pe}")
        _join_rl["t"].append(now)
        if ip:
            _join_rl["ip"][ip] = now
        return web.json_response({"id": req_id, "token": token})

    async def join_state(request):
        try:
            rid = int(request.query.get("id", 0))
        except ValueError:
            return web.json_response({"error": "bad id"}, status=400)
        tok = request.query.get("t", "")
        try:
            from utils.db import get_join_request
            req = await get_join_request(rid)
        except Exception:
            return web.json_response({"error": "unavailable"}, status=503)
        if not req or not hmac.compare_digest(str(req["token"]).encode(), tok.encode()):
            return web.json_response({"status": "unknown"}, status=404)
        out = {"status": req["status"]}
        if req["status"] == "accepted" and req.get("invite_url"):
            out["invite"] = req["invite_url"]
        return web.json_response(out)

    async def traffic_data(request):
        # JSON feed for the /traffic dashboard. Token-gated (query ?token=), off
        # unless ANALYTICS_TOKEN is set — same disabled-by-default model as the export.
        token = os.environ.get("ANALYTICS_TOKEN", "")
        if not token:
            return web.json_response({"error": "disabled"}, status=503)
        if not hmac.compare_digest(request.query.get("token", ""), token):
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            days = int(request.query.get("days", 30))
        except ValueError:
            days = 30
        try:
            from utils.db import get_traffic
            data = await get_traffic(days)
        except RuntimeError:
            return web.json_response({"error": "database unavailable"}, status=503)
        return web.json_response(data, dumps=lambda d: json.dumps(d, default=str))

    async def traffic_page(request):
        # The private traffic dashboard. Token in the URL so it opens in a browser.
        token = os.environ.get("ANALYTICS_TOKEN", "")
        if not token:
            return web.Response(status=503, text="traffic dashboard disabled (set ANALYTICS_TOKEN)")
        if not hmac.compare_digest(request.query.get("token", ""), token):
            return web.Response(status=403, text="forbidden")
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "traffic.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="traffic page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    async def dev_data(request):
        # Consolidated developer dashboard feed: AI usage + cost, web traffic, and bot
        # health. Token-gated (same ANALYTICS_TOKEN as /traffic), off unless set.
        token = os.environ.get("ANALYTICS_TOKEN", "")
        if not token:
            return web.json_response({"error": "disabled"}, status=503)
        if not hmac.compare_digest(request.query.get("token", ""), token):
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            days = int(request.query.get("days", 30))
        except ValueError:
            days = 30
        out = {"days": days}
        # AI usage + cost (prices from config.AI_PRICES; reasoning billed at output rate)
        try:
            from utils.db import get_ai_usage
            ai = await get_ai_usage(days)
            prices = getattr(config, "AI_PRICES", {}) or {}
            def _cost(model, prompt, output):
                pr = prices.get(model, {})
                return (prompt / 1e6) * pr.get("input", 0) + (output / 1e6) * pr.get("output", 0)
            total_cost = 0.0
            _prov_cost = {}
            for m in ai["by_model"]:
                m["output"] = m["completion"] + m["reasoning"]
                m["cost"] = round(_cost(m["model"], m["prompt"], m["output"]), 4)
                total_cost += m["cost"]
                _prov_cost[m["provider"]] = _prov_cost.get(m["provider"], 0.0) + m["cost"]
            for p in ai["by_provider"]:
                p["output"] = p["completion"] + p["reasoning"]
                p["cost"] = round(_prov_cost.get(p.get("provider"), 0.0), 4)
            ai["total_cost"] = round(total_cost, 4)
            out["ai"] = ai
        except Exception as e:
            out["ai_error"] = str(e)
        # Web traffic
        try:
            from utils.db import get_traffic
            out["traffic"] = await get_traffic(days)
        except Exception as e:
            out["traffic_error"] = str(e)
        # Bot health
        try:
            from utils.db import get_bot_events, get_submissions_since
            ev = await get_bot_events(hours=days * 24, limit=200)
            cat = {}
            for e in ev:
                cat[e["category"]] = cat.get(e["category"], 0) + 1
            out["health"] = {
                "events_recent": [{"ts": str(e["ts"]), "category": e["category"],
                                   "level": e["level"], "message": (e["message"] or "")[:300]}
                                  for e in ev[:25]],
                "events_by_category": sorted(cat.items(), key=lambda kv: -kv[1]),
                "subs_24h": len(await get_submissions_since(60 * 24)),
                "subs_7d": len(await get_submissions_since(60 * 24 * 7)),
            }
        except Exception as e:
            out["health_error"] = str(e)
        try:
            import utils.db as _dbmod
            _pool = _dbmod._pool
            out["db_pool"] = {"size": _pool.get_size(), "max": _pool.get_max_size(),
                              "idle": _pool.get_idle_size()}
        except Exception:
            out["db_pool"] = None
        return web.json_response(out, dumps=lambda d: json.dumps(d, default=str))

    async def dev_page(request):
        token = os.environ.get("ANALYTICS_TOKEN", "")
        if not token:
            return web.Response(status=503, text="dev dashboard disabled (set ANALYTICS_TOKEN)")
        if not hmac.compare_digest(request.query.get("token", ""), token):
            return web.Response(status=403, text="forbidden")
        try:
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "dev.html")
            with open(_p, encoding="utf-8") as f:
                html = f.read()
        except Exception:
            return web.Response(status=500, text="dev page missing")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    # Human-facing pages to count. Data/asset/API/OAuth routes are deliberately
    # excluded so the numbers reflect real visits, not the pages' own fetches.
    _ANALYTICS_PAGES = {"/", "/lab", "/hof", "/join", "/join/status", "/players", "/chivgami"}

    @web.middleware
    async def _traffic_logger(request, handler):
        # Privacy-first page-view counter. Only logs a GET to a human page that
        # actually rendered HTML (status 200 + the browser asked for text/html) —
        # which naturally skips Railway's healthcheck probe on "/" (it doesn't send
        # Accept: text/html) and every JSON/asset fetch. 'visitor' is a salted,
        # daily-rotating hash of ip+ua: enough to collapse same-day repeat loads,
        # impossible to trace to a person or link across days. Fire-and-forget so it
        # never adds latency to the page.
        resp = await handler(request)
        try:
            if (request.method == "GET"
                    and request.path in _ANALYTICS_PAGES
                    and getattr(resp, "status", 200) == 200
                    and "text/html" in (request.headers.get("Accept") or "")):
                from datetime import datetime, timezone
                ip = (request.headers.get("X-Forwarded-For", "")
                      or request.remote or "").split(",")[0].strip()
                ua = request.headers.get("User-Agent", "") or ""
                ref = request.headers.get("Referer", "") or ""
                salt = (os.environ.get("ANALYTICS_SALT")
                        or os.environ.get("LAB_ID_SALT") or "cigar-lounge")
                day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                visitor = hashlib.sha256(
                    f"{ip}|{ua}|{day}|{salt}".encode()).hexdigest()[:16]
                from utils.db import record_page_view
                asyncio.create_task(record_page_view(request.path, ref, ua, visitor))
        except Exception as _te:
            print(f"[TRAFFIC] log skipped: {_te}")
        return resp

    @web.middleware
    async def _security_headers(request, handler):
        # Baseline hardening on every response. (No CSP: the pages use inline scripts,
        # so a strict policy would need nonces for little gain on a read-only stats site.)
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        # Let browsers keep static files instead of re-checking each one on every page.
        # Versioned URLs (?v=N) are safe to keep for a week: bump N when the file changes.
        if request.path.startswith("/assets/") and resp.status in (200, 304):
            resp.headers.setdefault(
                "Cache-Control",
                "public, max-age=604800" if request.query.get("v") else "public, max-age=3600")
        return resp

    # Stale-while-revalidate for the JSON the pages load. Building one takes seconds of
    # Python, so once a payload exists nobody should wait on it again: a visitor gets the
    # last copy at once and, if it's past `ttl`, a rebuild runs behind them. Simultaneous
    # requests for the same payload share one build. Copies older than _SWR_MAX_STALE are
    # not served (a page nobody has opened in an hour is rebuilt first).
    _SWR_MAX_STALE = 3600
    _swr_store = {}    # key -> (body, content_type, built_at)
    _swr_tasks = {}    # key -> in-flight build

    def _swr(handler, ttl):
        import time as _t

        async def _build(key, request):
            resp = await handler(request)
            if resp.status == 200:
                if len(_swr_store) > 300:
                    _swr_store.clear()
                _swr_store[key] = (resp.body, resp.content_type, _t.monotonic())
            return resp.status, resp.body, resp.content_type

        def _start(key, request):
            task = _swr_tasks.get(key)
            if task is None:
                task = asyncio.create_task(_build(key, request))
                _swr_tasks[key] = task

                def _done(t):
                    _swr_tasks.pop(key, None)
                    if not t.cancelled() and t.exception():
                        print(f"[WEB] {key} build failed: {t.exception()}")
                task.add_done_callback(_done)
            return task

        async def wrapped(request):
            _arg = request.query.get('p') or request.query.get('set') or ''
            key = f"{handler.__name__}|{_arg.strip().lower()}"
            hit = _swr_store.get(key)
            if hit:
                age = _t.monotonic() - hit[2]
                if age <= _SWR_MAX_STALE:
                    if age > ttl:
                        _start(key, request)
                    return web.Response(body=hit[0], content_type=hit[1], charset="utf-8")
            # shield: one visitor leaving mustn't cancel a build others are waiting on
            status, body, ctype = await asyncio.shield(_start(key, request))
            return web.Response(status=status, body=body, content_type=ctype, charset="utf-8")

        wrapped.warm = lambda: _start(f"{handler.__name__}|", None)
        return wrapped

    # These four ignore the request object, so they can be pre-built with none.
    _hof_swr = _swr(hof_data, 60)
    _lab_swr = _swr(lab_data, 60)
    _players_swr = _swr(players_data, 120)
    _chivgami_swr = _swr(chivgami_data, 60)

    async def _warm_web():
        # Build the main payloads shortly after boot (every deploy empties the caches)
        # and keep them warm, so no visitor pays for a cold build.
        await asyncio.sleep(45)
        while True:
            ok = True
            for h in (_players_swr, _hof_swr, _chivgami_swr, _lab_swr):
                try:
                    status, _b, _c = await asyncio.shield(h.warm())
                    ok = ok and status == 200
                except Exception as _we:
                    print(f"[WEB] warm-up error: {_we}")
                    ok = False
                await asyncio.sleep(3)
            await asyncio.sleep(1200 if ok else 60)

    app = _web_app
    app.middlewares.append(_security_headers)
    app.middlewares.append(_traffic_logger)
    app.router.add_get("/", handle)
    app.router.add_get("/traffic", traffic_page)
    app.router.add_get("/traffic/data", traffic_data)
    app.router.add_get("/dev", dev_page)
    app.router.add_get("/dev/data", dev_data)
    app.router.add_post("/kofi", kofi_webhook)
    app.router.add_get("/export/submissions", export_submissions)
    app.router.add_get("/lab", lab_page)
    app.router.add_get("/lab/data", _lab_swr)
    app.router.add_get("/lab/boards", _swr(board_set_data, 60))
    app.router.add_get("/hof", hof_page)
    app.router.add_get("/hof/data", _hof_swr)
    app.router.add_get("/lab/card", card_data)
    app.router.add_get("/lab/profile", _swr(profile_data, 300))
    app.router.add_get("/player/{name}", player_page)
    app.router.add_get("/lab/profile/rivals", _swr(rivals_data, 900))
    app.router.add_get("/players", players_page)
    app.router.add_get("/players/data", _players_swr)
    app.router.add_get("/chivgami", chivgami_page)
    app.router.add_get("/chivgami/data", _chivgami_swr)
    app.router.add_get("/chivgami/line", chivgami_line_data)
    app.router.add_get("/bounty/data", bounty_data)
    app.router.add_get("/join", join_page)
    app.router.add_get("/join/status", join_page)
    app.router.add_get("/join/login", join_login)
    app.router.add_get("/join/callback", join_callback)
    app.router.add_get("/join/me", join_me)
    app.router.add_post("/join/apply", join_apply)
    app.router.add_get("/join/state", join_state)
    # Static assets (weapon PNGs, decorative board borders) for the web Boards tab.
    try:
        _assets_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
        if os.path.isdir(_assets_dir):
            app.router.add_static("/assets", _assets_dir, show_index=False)
    except Exception as _ae:
        print(f"[WEB] static assets route failed: {_ae}")
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    _WEB_TASKS["warm"] =asyncio.create_task(_warm_web())
    print(f"✅ Healthcheck server running on port {port}")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.reactions = True

# Safe mention default: the Butler's AI replies echo user-influenced text, so a
# prompt-injected "@everyone" must never actually ping. everyone/roles OFF blocks
# the mass-ping vector; users ON keeps legitimate <@id> references working.
class ButlerBot(commands.Bot):
    """While an old copy finishes its last runs before a restart, the new copy is already
    connected. Both receive every event, so the old one stops taking new messages and
    commands; otherwise it would answer everything twice."""

    def dispatch(self, event_name, /, *args, **kwargs):
        if _shared.is_shutting_down() and event_name in (
                'message', 'raw_reaction_add', 'reaction_add', 'member_join'):
            return
        super().dispatch(event_name, *args, **kwargs)


bot = ButlerBot(
    command_prefix="!", intents=intents,
    # Discord caps edits to older messages. Without this the bot sleeps until the cap lifts,
    # however long, while holding locks everything else needs. Past a minute, fail instead.
    max_ratelimit_timeout=60,
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
)


async def _not_shutting_down(interaction):
    return not _shared.is_shutting_down()

bot.tree.interaction_check = _not_shutting_down

COGS = [
    "cogs.registry",
    "cogs.leaderboards",
    "cogs.bounty",
    "cogs.submissions",
    "cogs.recovery",
    "cogs.favourites",
    "cogs.personality",
    "cogs.admin",
    "cogs.kofi",
    "cogs.join",
    "cogs.suggestions",
]
if config.COUNTING_REFEREE_ENABLED:
    COGS.append("cogs.counting")


@bot.event
async def on_ready():
    from datetime import datetime, timezone
    # on_ready also fires on reconnects. Only sync commands (rate-limited API)
    # and stamp session_start on the FIRST ready of the process.
    if getattr(bot, "_synced", False):
        print("↻ Reconnected — skipping command re-sync.")
        return
    bot._synced = True
    bot.session_start = datetime.now(timezone.utc)
    print(f"✅ Session started at {bot.session_start.isoformat()}")
    try:
        from utils.helpers import set_bot_ref
        set_bot_ref(bot)
    except Exception as _sbe:
        print(f"[STARTUP] set_bot_ref failed: {_sbe}")
    try:
        guild = discord.Object(id=config.GUILD_ID)
        # Sync all commands to the guild only (global list already cleared)
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
        print(f"✅ Synced {len(synced)} slash commands to guild")
    except Exception as e:
        print(f"❌ Command sync failed: {e}")


@bot.event
async def on_error(event_method, *args, **kwargs):
    """Any unhandled error in an event handler → nerve centre, so crashes surface
    in seconds instead of going unnoticed."""
    err = traceback.format_exc()
    print(f"[ON_ERROR] {event_method}:\n{err}")
    try:
        from utils.helpers import nerve_alert
        await nerve_alert(bot, f"event:{event_method}", err)
    except Exception:
        pass
    # Also record it as an EVENT so /logs shows crashes — the event log had no error
    # category, which meant a genuine crash-loop looked identical to fast deploys.
    try:
        from utils.helpers import record_event
        _last = (err.strip().splitlines() or ['?'])[-1]
        record_event('error', f"event:{event_method} — {_last[:200]}", 'err')
    except Exception:
        pass


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: discord.app_commands.AppCommandError,
):
    if interaction.extras.get('counting_error_handled'):
        return
    if isinstance(error, discord.app_commands.CommandNotFound):
        # Benign and self-resolving: a client invoked a command the running instance
        # hasn't synced yet — normal right after a deploy while clients hold a stale
        # command cache (Ctrl+R fixes it). Do NOT nerve-alert or log an error for it,
        # or every deploy spams a fake failure into the nerve centre + event log.
        print(f"[CMD] ignored stale/unknown command invocation: {error}")
        return
    if isinstance(error, discord.app_commands.CommandOnCooldown):
        retry = int(error.retry_after)
        minutes, seconds = divmod(retry, 60)
        time_str = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
        await interaction.response.send_message(
            f"Easy — your card was just refreshed. Try again in {time_str}.",
            ephemeral=True,
        )
    elif isinstance(error, discord.app_commands.MissingPermissions):
        await interaction.response.send_message(
            "You don't have permission to use this command.",
            ephemeral=True,
        )
    else:
        # Unexpected command failure — surface it to the nerve centre immediately
        # and let the user know, instead of failing silently.
        from utils.helpers import nerve_alert
        _cmd = getattr(interaction.command, "name", "?")
        try:
            await nerve_alert(interaction.client, f"/{_cmd}", error)
        except Exception:
            pass
        try:
            from utils.helpers import record_event
            record_event('error', f"/{_cmd}: {str(error)[:200]}", 'err')
        except Exception:
            pass
        try:
            _msg = "Something went wrong there — the Butler has made a note of it."
            if interaction.response.is_done():
                await interaction.followup.send(_msg, ephemeral=True)
            else:
                await interaction.response.send_message(_msg, ephemeral=True)
        except Exception:
            pass
        traceback.print_exc()


async def _graceful_shutdown():
    _shared.set_shutting_down()
    print("[SHUTDOWN] SIGTERM received — draining active submissions...")
    # Also wait for the detached work behind each run (boards, bounty credit). Only helps
    # if Railway allows it: RAILWAY_DEPLOYMENT_DRAINING_SECONDS must be above the 30s here.
    _subs = sys.modules.get('cogs.submissions')
    def _left():
        return (_shared.active_submissions() + len(getattr(_subs, '_bg_task_refs', ()))
                + len(getattr(_subs, '_queued_msgs', ())))
    for _ in range(60):
        if _left() == 0:
            break
        await asyncio.sleep(0.5)
    # Boards still queued for drawing: the data is saved, so the next copy just draws them.
    try:
        _names = sys.modules['cogs.leaderboards'].pending_draws()
        if _names:
            from utils import db as _sdb
            await asyncio.wait_for(_sdb.upsert_index_post('draw_leftover', json.dumps(_names), ''), 5)
    except Exception as e:
        print(f"[SHUTDOWN] could not save pending draws: {e!r}")
    print(f"[SHUTDOWN] Drained ({_left()} remaining). Closing bot.")
    await bot.close()


async def main():
    loop = asyncio.get_event_loop()
    try:
        loop.add_signal_handler(
            signal.SIGTERM,
            lambda: asyncio.ensure_future(_graceful_shutdown())
        )
    except NotImplementedError:
        # Windows (local dev) has no loop signal handlers — Railway/Linux does.
        print("⚠️  SIGTERM handler unavailable on this platform — skipping graceful drain.")
    await run_healthcheck()
    # Initialise Postgres pool if DATABASE_URL is configured
    if os.environ.get('DATABASE_URL'):
        from utils.db import db_init, db_close
        await db_init()
        bot._db_close = db_close
    else:
        bot._db_close = None
        print("⚠️  DATABASE_URL not set — Postgres pool skipped")
    async with bot:
        for cog in COGS:
            try:
                await bot.load_extension(cog)
                print(f"✅ Loaded {cog}")
            except Exception as e:
                print(f"❌ Failed to load {cog}: {e}")
                traceback.print_exc()
        try:
            await bot.start(config.TOKEN)
        except discord.HTTPException as e:
            # 429 at login means Discord/Cloudflare rate-limited the token — usually
            # from rapid redeploys/restarts. Back off hard instead of exiting fast, so
            # we don't crash-loop into a Cloudflare 1015 IP ban. The healthcheck server
            # is already running, so Railway keeps the container alive during the wait
            # rather than restarting straight into another login attempt.
            if getattr(e, "status", None) == 429:
                print("[LOGIN] 429 rate limited on login — backing off 15 min before exit "
                      "to let the rate limit / Cloudflare ban clear.")
                await asyncio.sleep(900)
            raise
        finally:
            if bot._db_close:
                await bot._db_close()


if __name__ == "__main__":
    asyncio.run(main())
