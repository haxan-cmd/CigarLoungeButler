"""
cogs/registry.py — Player registry card system: rank calculations, card builder,
                   sheet helpers, archive index, and registry slash commands.
"""
import re
import json
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime

import config
from config import (
    WEAPONS_1H_FORUM_ID, WEAPONS_2H_FORUM_ID,
    MAP_RECORDS_FORUM_ID, FEATS_FORUM_ID, BOUNTY_CARDS_FORUM_ID,
)
import utils.db as _db
import utils.tilt as _tiltmod
from utils.feats import run_marks as _run_marks
from utils.helpers import format_weapon_marks, nerve_log_error, is_mod
from utils.archetype import derive_archetype, derive_damage_style


async def _player_name_ac(interaction: discord.Interaction, current: str):
    """Autocomplete a player param from known player names."""
    cur = current.lower()
    try:
        rows = await _db.get_all_players()
        names = sorted({r[1].strip() for r in rows if r and len(r) > 1 and r[1].strip()})
    except Exception:
        names = []
    return [app_commands.Choice(name=n, value=n) for n in names if cur in n.lower()][:25]

# Local lock for registry card updates (was imported from utils.sheets)
_registry_lock = asyncio.Lock()

# Short aliases for config constants
REGISTRY_WEAPON_MAP    = config.REGISTRY_WEAPON_MAP
REGISTRY_CLASS_MAP     = config.REGISTRY_CLASS_MAP
_SUBCLASS_PRIMARIES    = config._SUBCLASS_PRIMARIES
WEAPON_RANK_THRESHOLDS = config.WEAPON_RANK_THRESHOLDS
PRESTIGE_THRESHOLDS    = config.PRESTIGE_THRESHOLDS
PLAYER_TITLES          = config.PLAYER_TITLES
SUBCLASS_RANKS         = config.SUBCLASS_RANKS
CLASS_RANKS            = config.CLASS_RANKS
FEAT_EMOJIS            = config.FEAT_EMOJIS
SPECIAL_OPS_EMOJIS     = config.SPECIAL_OPS_EMOJIS
WEAPON_RANK_EMOJIS     = config.WEAPON_RANK_EMOJIS
SUBCLASS_RANK_EMOJIS   = config.SUBCLASS_RANK_EMOJIS
CLASS_RANK_EMOJIS      = config.CLASS_RANK_EMOJIS
REGISTRY_FORUM_CHANNEL_ID = config.REGISTRY_FORUM_CHANNEL_ID
FEAT_WEAPONS           = config.FEAT_WEAPONS
WEAPONS_2H             = config.WEAPONS_2H
WEAPONS_1H             = config.WEAPONS_1H
CLASS_WEAPON_MAP       = config.CLASS_WEAPON_MAP

# Rank / title math now lives in utils.ranks (dependency-free + unit-tested).
from utils.ranks import (
    get_weapon_rank, get_subclass_rank, get_class_rank, get_player_title,
)

async def calculate_weapon_marks_for_player(discord_id, cached_data=None):
    """
    Count weapon marks per weapon for a player.
    Sources: Submissions + LeaderboardData + LegacyMarks.
    1 mark per submission + 1 bonus for 200 Takedowns feat + 1 for 100 Kills + 1 for Triple.
    LeaderboardData entries count as 1 mark each (historical pre-Submissions data).
    Returns dict: weapon_name -> total_marks
    """
    discord_id_str = str(discord_id)
    weapon_marks = {}
    # Attribute a run by discord_id OR by one of the player's registered names (the same
    # name map the boards use). A run logged under a player's IGN but with a blank or
    # mismatched id (e.g. someone else clicked Submit on their scorecard) still lands on
    # their card, instead of showing on the boards yet vanishing from the card.
    try:
        _nmap = (cached_data or {}).get('name_to_id') or await _db.get_name_to_id_map()
    except Exception:
        _nmap = {}
    _my_names = {nm for nm, d in _nmap.items() if str(d) == discord_id_str}

    def _owns(row):
        _rid = row[2].strip() if len(row) > 2 and row[2] else ''
        _rn = row[1].strip().lower() if len(row) > 1 and row[1] else ''
        return _rid == discord_id_str or (_rn and _rn in _my_names)

    # --- Source 1: Submissions ---
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    for row in subs:
        if len(row) < 13:
            continue
        if not _owns(row):
            continue
        weapon = config.canonical_weapon(row[3].strip()) if len(row) > 3 else ''
        submitted_class = row[4].strip() if len(row) > 4 else ''
        feats_str = row[11].strip() if len(row) > 11 else ''
        feats = [f.strip() for f in feats_str.split(',')] if feats_str and feats_str != 'None' else []
        if not weapon or weapon in ('Other', 'Multiple Weapons', 'Hybrid'):
            continue
        # A pacifist run (0 kills and <=10 takedowns) is a scoreboard feat, not a
        # takedown game — no weapon marks, and ignore any feats stored on it.
        try:
            _pm_td = int(row[7]) if len(row) > 7 and row[7] else 0
            _pm_k = int(row[8]) if len(row) > 8 and row[8] else 0
        except (ValueError, TypeError):
            _pm_td = _pm_k = 0
        # Valor bonus from the run's tilt tag (tilt.py single-sources the amount);
        # the full base+feat+valor tally is now single-sourced in feats.run_marks.
        _valor = 0
        for _dtag, _dm in _tiltmod.tag_marks().items():
            if _dtag in feats:
                _valor = _dm
                break
        marks = _run_marks(weapon, _pm_k, _pm_td, feats, _valor)

        # Use submitted subclass to disambiguate shared weapons (e.g. Messer in Raider vs Crusader)
        # Key: (weapon, subclass) if subclass known, else plain weapon name
        subclass_key = None
        if submitted_class:
            for subclass, weapons in REGISTRY_WEAPON_MAP.items():
                if weapon in weapons and submitted_class == subclass:
                    subclass_key = (weapon, subclass)
                    break
        key = subclass_key if subclass_key else weapon
        if marks <= 0:
            continue
        weapon_marks[key] = weapon_marks.get(key, 0) + marks

    # --- Source 2: LeaderboardData (historical entries, 1 mark each) ---
    # Only add plain weapon key if no subclass-keyed entry already exists for this weapon
    # (avoids double-counting shared weapons like Greatsword across Knight/Vanguard)
    try:
        ld_rows = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
        from utils.boards import non_weapon_feat_boards as _nwfb
        _NON_WEAPON = _nwfb()
        for row in ld_rows:
            if len(row) < 6:
                continue
            if not _owns(row):
                continue
            # Non-weapon feat boards (Pacifist, Score, TUFF, Triple, Flawless, Hybrid,
            # Healing) also store the weapon used, but a placement there is NOT weapon
            # skill and must not credit a weapon mark. A pacifist run on Pickaxe was
            # wrongly adding a Pickaxe mark (Meowssiah, 2026-08-10).
            if (row[0] or '').strip() in _NON_WEAPON:
                continue
            weapon = config.canonical_weapon(row[5].strip()) if len(row) > 5 else ''
            if not weapon or weapon in ('Other', 'Multiple Weapons', 'Hybrid'):
                continue
            # Skip plain key if any subclass-keyed entry exists for this weapon
            has_subclass_key = any(
                isinstance(k, tuple) and k[0] == weapon
                for k in weapon_marks
            )
            if not has_subclass_key:
                weapon_marks[weapon] = weapon_marks.get(weapon, 0) + 1
    except Exception as e:
        print(f"LeaderboardData mark read error: {e}")

    # --- Source 3: LegacyMarks ---
    try:
        player_rows = (cached_data or {}).get('players') or await _db.get_all_players()
        player_name = None
        for row in player_rows:
            if row and row[0].strip() == discord_id_str:
                player_name = row[1].strip() if len(row) > 1 else None
                break
        if player_name:
            if cached_data and 'legacy_marks' in cached_data:
                legacy_rows = cached_data['legacy_marks']
                # A shared cache holds EVERY player's rows, so it still has to be
                # filtered. Match on id when the row carries one, else on name.
                legacy_rows = [
                    r for r in legacy_rows
                    if (len(r) > 4 and str(r[4] or '') == discord_id_str)
                    or (r and r[0].strip().lower() == player_name.lower())
                ]
            else:
                # Query filters by id OR name, so a renamed player keeps their marks.
                legacy_rows = await _db.get_legacy_marks_for_player(
                    player_name, discord_id=discord_id_str)
            for row in legacy_rows:
                if len(row) < 4:
                    continue
                weapon = config.canonical_weapon(row[1].strip())
                subclass = row[2].strip() if len(row) > 2 else ''
                try:
                    marks = int(row[3])
                except ValueError:
                    continue
                if subclass:
                    key = (weapon, subclass)
                else:
                    key = weapon
                weapon_marks[key] = weapon_marks.get(key, 0) + marks
    except Exception as e:
        print(f"[MARKS] legacy-mark aggregation failed for {player_name}: {e}")

    return weapon_marks

async def calculate_weapon_shares_for_player(discord_id, cached_data=None):
    """Return per-weapon avg Kill Share % (kills/team kills) and avg Warlord %
    (takedowns/team kills) from submissions. Warlord = td * kill-share / kills."""
    discord_id_str = str(discord_id)
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    kill_shares = {}   # weapon -> [kill share %]
    warlord     = {}   # weapon -> [warlord %]
    lethality   = {}   # weapon -> [kills/td %]
    for row in subs:
        if len(row) < 4 or row[2].strip() != discord_id_str:
            continue
        weapon = row[3].strip()
        if not weapon:
            continue
        try:
            _td = int(row[7]); _k = int(row[8])
        except (ValueError, TypeError):
            _td = _k = 0
        if _td > 0 and _k > 0:
            lethality.setdefault(weapon, []).append(_k / _td * 100)  # kills / takedowns %
        try:
            ks = float(row[20]) if len(row) > 20 and row[20] else None
        except (ValueError, TypeError):
            ks = None
        if ks and 0 < ks <= 100:
            kill_shares.setdefault(weapon, []).append(ks)
            if _td > 0 and _k > 0:
                warlord.setdefault(weapon, []).append(_td * ks / _k)  # takedowns / team kills %
    avg_kill      = {w: round(sum(v)/len(v), 1) for w, v in kill_shares.items() if len(v) >= 2}
    avg_warlord   = {w: round(sum(v)/len(v), 1) for w, v in warlord.items()     if len(v) >= 2}
    avg_lethality = {w: round(sum(v)/len(v), 1) for w, v in lethality.items()   if len(v) >= 2}
    return avg_kill, avg_warlord, avg_lethality


async def calculate_registry_stats(discord_id, cached_data=None):
    """Calculate all progression stats for a player."""
    weapon_marks = await calculate_weapon_marks_for_player(discord_id, cached_data)
    avg_kill_shares, avg_warlords, avg_leths = await calculate_weapon_shares_for_player(discord_id, cached_data)

    class_stats = {}
    for cls, subclasses in REGISTRY_CLASS_MAP.items():
        subclass_stats = {}
        class_marks_total = 0

        for subclass in subclasses:
            all_weapons = REGISTRY_WEAPON_MAP.get(subclass, [])
            primary_weapons = set(_SUBCLASS_PRIMARIES.get(subclass, all_weapons))
            num_weapons = len(primary_weapons)

            # Count subclass marks = sum of weapon rank-ups across PRIMARY weapons only
            subclass_marks = 0
            weapon_details = {}
            for w in all_weapons:
                # Check subclass-specific key first, fall back to plain weapon name
                marks = weapon_marks.get((w, subclass), weapon_marks.get(w, 0))
                rank_name, _, _ = get_weapon_rank(marks) if marks > 0 else ("Unranked", 0, 1)
                # Count how many rank tiers this weapon has achieved
                tiers_achieved = sum(1 for threshold, _ in WEAPON_RANK_THRESHOLDS if marks >= threshold)
                # Only primary weapons count toward the subclass meter
                if w in primary_weapons:
                    subclass_marks += tiers_achieved
                weapon_details[w] = {
                    'marks': marks,
                    'rank': rank_name,
                    'tiers': tiers_achieved,
                    'avg_kill_share': avg_kill_shares.get(w),
                    'avg_warlord': avg_warlords.get(w),
                    'avg_lethality': avg_leths.get(w),
                }

            sub_rank, sub_level = get_subclass_rank(subclass_marks, num_weapons)
            class_marks_total += sub_level

            subclass_stats[subclass] = {
                'rank': sub_rank,
                'level': sub_level,
                'marks': subclass_marks,
                'num_weapons': num_weapons,
                'weapons': weapon_details,
            }

        cls_rank, _ = get_class_rank(class_marks_total)
        class_stats[cls] = {
            'rank': cls_rank,
            'class_marks': class_marks_total,
            'subclasses': subclass_stats,
        }

    return class_stats, weapon_marks


def archetype_label(class_stats, weapon_marks):
    """Descriptive playstyle label (e.g. 'Knight Main', 'Generalist', 'Messer
    Specialist') from a player's marks distribution. Pure — takes the already
    computed registry stats, so the card path adds no extra I/O. Returns None
    when there aren't enough marks to characterise.

    Class weight uses RAW weapon marks summed per class, not the class *level*
    count. Levels only tick when a whole subclass meter fills, so a genuinely
    active one-weapon player scored 0 levels and got no label; raw marks reflect
    real activity, so anyone with a handful of marks gets an accurate label."""
    def _raw_class_marks(cd):
        return sum(wd.get('marks', 0)
                   for sd in ((cd or {}).get('subclasses') or {}).values()
                   for wd in ((sd or {}).get('weapons') or {}).values())
    class_marks = {c: _raw_class_marks(d) for c, d in (class_stats or {}).items()}
    return derive_archetype(class_marks, weapon_marks, min_total=5)


def damage_style_label(weapon_marks):
    """Descriptive damage-type label (e.g. 'Blunt specialist', 'Chop-leaning',
    'Mixed damage') from where a player's weapon marks land. None when too few."""
    return derive_damage_style(weapon_marks, getattr(config, 'WEAPON_DAMAGE_TYPES', {}))


async def get_player_archetype(discord_id, cached_data=None):
    """Async convenience wrapper for callers that only have a discord_id (the
    Butler). Computes registry stats then the label; None on any failure."""
    try:
        class_stats, weapon_marks = await calculate_registry_stats(discord_id, cached_data)
        return archetype_label(class_stats, weapon_marks)
    except Exception:
        return None


async def get_player_descriptors(discord_id, cached_data=None):
    """(class_archetype, damage_style) from a single registry-stats pass — used
    by the Butler so it can mention both. (None, None) on any failure."""
    try:
        class_stats, weapon_marks = await calculate_registry_stats(discord_id, cached_data)
        return archetype_label(class_stats, weapon_marks), damage_style_label(weapon_marks)
    except Exception:
        return None, None

async def get_player_bounties_completed(discord_id):
    """Count distinct bounties completed by player."""
    try:
        rows = await _db.get_all_bounty_players()
        discord_id_str = str(discord_id)
        completed = set()
        bounty_rows = await _db.get_all_bounties()
        for row in rows:
            if len(row) < 5:
                continue
            if row[1].strip() == discord_id_str:
                progress_str = row[4].strip() if len(row) > 4 else '{}'
                try:
                    progress = json.loads(progress_str)
                    # Find target for this bounty
                    target = {}
                    for brow in bounty_rows:
                        if brow and brow[0].strip() == row[0].strip() and len(brow) > 4 and brow[4]:
                            try:
                                target = json.loads(brow[4])
                            except Exception:
                                pass
                            break
                    # Complete only if ALL weapons hit their target
                    if target and all(progress.get(w, 0) >= (t['total'] if isinstance(t, dict) else t) for w, t in target.items()):
                        completed.add(row[0].strip())
                except Exception:
                    pass
        return len(completed)
    except Exception:
        return 0


async def build_self_dossier(discord_id, name, member_role_ids=None, cached_data=None, guild_id=None):
    """Deterministic, emoji-rich registry-card dossier as a discord.Embed, for the
    Butler's "give me my stats" reply (custom emoji tokens can't be reproduced by
    the chat model). The Butler adds a one-line closing quip as the message content.
    Best-effort: any section that fails is skipped so one bad datum never blanks the
    dossier. Returns a discord.Embed (or None on total failure).
    """
    import config as _cfg
    from utils.ranks import get_weapon_rank, get_player_title
    did = str(discord_id)
    roles = set(member_role_ids or [])
    emb = discord.Embed(title=f"\U0001F5C2\uFE0F  {name} — Dossier",
                        colour=discord.Colour.from_str("#C9A24B"))

    # --- Standing: title + bounties (description) ---
    try:
        _bdone = await get_bounty_completions_for_player(did, cached_data)
        _nb = len(_bdone)
    except Exception:
        _nb = 0
    emb.description = (f"\U0001F396\uFE0F  **{get_player_title(_nb)}**  ·  {_nb} "
                       f"{'bounty' if _nb == 1 else 'bounties'} completed")

    # --- Tally: marks / runs / boards ---
    total_marks = n_runs = 0
    _thread_id = None
    try:
        for _p in await _db.get_all_players():
            if _p and _p[0].strip() == did:
                total_marks = int(_p[3]) if len(_p) > 3 and _p[3] else 0
                n_runs = int(_p[4]) if len(_p) > 4 and _p[4] else 0
                _thread_id = (_p[2].strip() if len(_p) > 2 and _p[2] else None)
                break
    except Exception:
        pass
    # Hyperlink the dossier title to the player's registry card thread.
    if _thread_id and guild_id:
        emb.url = f"https://discord.com/channels/{guild_id}/{_thread_id}"
    boards = 0
    try:
        _nm = (name or '').strip().lower()
        _seen = set()
        for _r in (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data():
            if len(_r) < 3:
                continue
            if _r[2].strip() == did or ((_r[1] or '').strip().lower() == _nm):
                _seen.add((_r[0] or '').strip())
        boards = len(_seen)
    except Exception:
        pass
    emb.add_field(name="\U0001F4CA Tally",
                  value=f"\U0001F4A0 {total_marks} marks\n\U0001F4E5 {n_runs} runs\n\U0001F4CB {boards} boards",
                  inline=True)

    # --- One pass over runs: best game, feats, career totals, curio ---
    best = None
    feat_counts = {}
    tot_td = tot_k = 0
    wc = {}; mc = {}; fc = {}
    best_score = 0
    _feat_src = {**getattr(_cfg, 'FEAT_EMOJIS', {}), **getattr(_cfg, 'SPECIAL_OPS_EMOJIS', {})}
    try:
        for r in await _db.get_submissions_by_player(did):
            if len(r) < 9:
                continue
            if 'Unlisted' in (r[11] or '') or 'Resubmit' in (r[11] or ''):
                continue
            try:
                td = int(r[7]); k = int(r[8]); d = int(r[9]) if r[9] else 0
            except (ValueError, TypeError):
                continue
            tot_td += td; tot_k += k
            _w = (r[3] or '').strip(); _m = (r[5] or '').strip(); _f = (r[6] or '').strip()
            if _w: wc[_w] = wc.get(_w, 0) + 1
            if _m: mc[_m] = mc.get(_m, 0) + 1
            if _f: fc[_f] = fc.get(_f, 0) + 1
            try:
                _sc = int(r[24]) if len(r) > 24 and r[24] else 0
            except (ValueError, TypeError):
                _sc = 0
            if _sc > best_score: best_score = _sc
            if best is None or td > best[0]:
                best = (td, k, d, _w, _m)
            _tags = [t.strip() for t in (r[11] or '').split(',')] if len(r) > 11 else []
            for _ft in _feat_src:
                if _ft in _tags:
                    feat_counts[_ft] = feat_counts.get(_ft, 0) + 1
    except Exception:
        pass

    # --- Best game + lethality (side by side with Tally) ---
    if best and best[3]:
        emb.add_field(name="\u2694\uFE0F Best Game",
                      value=f"{best[0]} TD / {best[1]} K / {best[2]} D\n{best[3]}"
                            + (f" · {best[4]}" if best[4] else ""),
                      inline=True)
    _ls = None
    try:
        _pb = await get_personal_bests(did, cached_data)
        _ls = await get_lobby_stats_for_player(did, cached_data)
        _bl = _pb.get('lethality') if _pb else None
        _lw = _pb.get('lethality_weapon') if _pb else None
        if _bl:
            _lv = f"best {_bl:.0f}%"
            if _lw:
                _lv += f" on {_lw}"
                try:
                    _lavg, _ln = await _db.get_weapon_avg_lethality(_lw)
                    if _lavg:
                        _d = _bl - _lavg
                        _lv += f"\nlounge avg {_lavg:.0f}% ({'+' if _d >= 0 else ''}{_d:.0f})"
                except Exception:
                    pass
            emb.add_field(name="\U0001FA78 Lethality", value=_lv, inline=True)
    except Exception:
        pass

    # --- Signature arms: top weapon/subclass combos with rank badges ---
    try:
        _wm = await calculate_weapon_marks_for_player(did, cached_data)
        _top = sorted(((w, m) for w, m in (_wm or {}).items() if m), key=lambda kv: -kv[1])[:4]
        _lines = []
        for _key, _m in _top:
            _wname = _key[0] if isinstance(_key, tuple) else _key
            _sub = _key[1] if isinstance(_key, tuple) and len(_key) > 1 else None
            _rank = get_weapon_rank(_m)[0]
            _badge = _cfg.WEAPON_RANK_EMOJIS.get(_rank, '')
            _label = _wname + (f" ({_sub})" if _sub else "")
            _lines.append(f"{_badge} {_label} · {_m}".strip())
        if _lines:
            emb.add_field(name="\U0001F5E1️ Signature Arms", value="\n".join(_lines), inline=False)
    except Exception:
        pass

    # --- Feats: authoritative counts from the SAME source as the card's "Feats of
    # Legend" (feat-board row counts + manual overrides), not a submission-tag scan
    # which misses legacy/board feats like Flawless and TUFF. ---
    try:
        _hh_tok = "<:hhanded:1430199468246044772>"
        _tuff_tok = "<a:TUFF2:1520779243879927898>"
        _named, _fsubs, _bcounts, _flink = await get_feats_for_player(did, cached_data)
        _feat_emoji = {
            '100 Kills':     _cfg.FEAT_EMOJIS.get('100 Kills', ''),
            '200 Takedowns': _cfg.FEAT_EMOJIS.get('200 Takedowns', ''),
            'Triple':        _cfg.FEAT_EMOJIS.get('Triple', ''),
            'Flawless':      _cfg.FEAT_EMOJIS.get('Flawless', ''),
            'TUFF':          _tuff_tok,
            'Pacifist':      _cfg.FEAT_EMOJIS.get('Pacifist', ''),
        }
        _order = ['Flawless', '100 Kills', '200 Takedowns', 'Triple', 'TUFF', 'Pacifist']
        _fp = []
        for _fk in _order:
            _c = (_bcounts or {}).get(_fk, 0)
            if _c:
                _e = _feat_emoji.get(_fk, '')
                _fp.append(f"{_e}×{_c}" if _e else f"{_fk}×{_c}")
        if _fp:
            emb.add_field(name="\U0001F3DB️ Feats", value="  ".join(_fp), inline=False)
    except Exception:
        pass

    # --- Playstyle (archetype + damage) ---
    try:
        _arch, _dmg = await get_player_descriptors(did, cached_data)
        if _arch:
            emb.add_field(name="\U0001F3AD Archetype",
                          value=_arch + (f"\n{_dmg}" if _dmg else ""), inline=True)
    except Exception:
        pass

    # --- Lobby gauntlet ---
    try:
        _fire = "\U0001F525"
        _dotmap = {t: e for t, e in _tiltmod.card_badges()}
        _diff = (_ls or {}).get('difficulty') or {}
        if _diff:
            _order = ['Brutal', 'Outmatched', 'Uphill']
            _keys = [t for t in _order if _diff.get(t)] + [t for t in _diff if t not in _order and _diff[t]]
            _dp = [f"{_dotmap.get(t, _fire)} {t} ×{_diff[t]}" for t in _keys]
            if _dp:
                emb.add_field(name=f"{_fire} Lobby Ratings", value="\n".join(_dp), inline=True)
    except Exception:
        pass

    # --- Hundred-Handed ---
    try:
        from cogs.leaderboards import _HH_PRIMARIES, HH_TOTAL
        _req = {(sc, w) for sc, ws in _HH_PRIMARIES.items() for w in ws}
        _done = await _db.get_hh_done_combos(did, name) & _req
        if _req and _req.issubset(_done):
            _hhv = f"COMPLETE {HH_TOTAL}/{HH_TOTAL} \u2705"
        else:
            _hhv = f"{len(_done)}/{HH_TOTAL}"
        emb.add_field(name="<:hhanded:1430199468246044772> Hundred-Handed", value=_hhv, inline=True)
    except Exception:
        pass

    # --- Titles currently held (role-based) ---
    _title_roles = [
        (getattr(_cfg, 'GRAND_MARSHAL_ROLE_ID', 0),  _cfg.TITLE_EMOJIS.get('Grand Marshal', ''),  'Grand Marshal'),
        (getattr(_cfg, 'WEAPONS_MASTER_ROLE_ID', 0), _cfg.TITLE_EMOJIS.get('Weapons Master', ''), 'Weapons Master'),
        (getattr(_cfg, 'CAMPAIGN_MASTER_ROLE_ID', 0),_cfg.TITLE_EMOJIS.get('Campaign Master', ''),'Campaign Master'),
        (getattr(_cfg, 'MOST_LETHAL_ROLE_ID', 0),   '\U0001F947', 'Most Dominant'),
        (getattr(_cfg, 'WARLORD_ROLE_ID', 0),       '\u2694\uFE0F', 'Warlord'),
        (getattr(_cfg, 'HUNDRED_HANDED_ROLE_ID', 0),'<:hhanded:1430199468246044772>', 'Hundred-Handed'),
    ]
    _held = [f"{_e} {_n}".strip() for _rid, _e, _n in _title_roles if _rid and _rid in roles]
    if _held:
        emb.add_field(name="\U0001F451 Titles Held", value="  ·  ".join(_held), inline=False)

    # --- Curio: an obscure, player-unique stat ---
    # "Haunts": pick the map the player is most OVER-indexed on vs the lounge, so it's
    # distinctive to them (Falmire is nearly everyone's most-played, so that alone says
    # nothing). Restricted to maps that are a real chunk of their play (>=12%, >=3 games)
    # so it stays representative; falls back to plain most-played if none stand out.
    _haunt = None
    try:
        if mc:
            _pl_tot = sum(mc.values())
            _comm = {}
            _comm_tot = 0
            for _s in await _db.get_all_submissions():
                if len(_s) < 6 or 'Unlisted' in (_s[11] or '') or 'Resubmit' in (_s[11] or ''):
                    continue
                _mm = (_s[5] or '').strip()
                if _mm:
                    _comm[_mm] = _comm.get(_mm, 0) + 1
                    _comm_tot += 1
            _best_r = 0.0
            if _comm_tot and _pl_tot:
                for _mm, _n in mc.items():
                    _pl_share = _n / _pl_tot
                    if _n < 3 or _pl_share < 0.12:
                        continue
                    _cs = _comm.get(_mm, 0) / _comm_tot
                    _r = (_pl_share / _cs) if _cs else _pl_share
                    if _r > _best_r:
                        _best_r, _haunt = _r, _mm
            if not _haunt:
                _haunt = max(mc.items(), key=lambda kv: kv[1])[0]
    except Exception:
        _haunt = (max(mc.items(), key=lambda kv: kv[1])[0] if mc else None)

    try:
        _bits = []
        if tot_td or tot_k:
            _bits.append(f"career {tot_td:,} takedowns / {tot_k:,} kills")
        if fc:
            _ff = sorted(fc.items(), key=lambda kv: -kv[1]); _ftot = sum(fc.values())
            _fce = (getattr(_cfg, 'FACTION_EMOJIS', {}) or {}).get(_ff[0][0], '')
            _bits.append((f"{_fce} " if _fce else "") + f"{round(_ff[0][1] * 100 / _ftot)}% {_ff[0][0]}" if _ftot else "")
        if _haunt:
            _bits.append(f"haunts {_haunt}")
        if best_score:
            _bits.append(f"peak match score {best_score:,}")
        _bits = [b for b in _bits if b]
        if _bits:
            emb.add_field(name="\U0001F50E Curio", value=", ".join(_bits) + ".", inline=False)
    except Exception:
        pass

    return emb

async def _season_score_bests(cached_data=None):
    """Per-player 100+kill and 200+TD run scores DURING THE CURRENT SEASON. Apex &
    Frenzied are season (bounty) stats that reset each month, so they are built from
    this season's submissions rather than the all-time boards."""
    from datetime import datetime, timezone
    season = await _db.get_current_season()
    sstart = season['started_at'].timestamp() if season else 0
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    kills_best, td_best = {}, {}
    for row in subs:
        if len(row) < 9:
            continue
        try:
            ts = datetime.strptime(row[0].strip()[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
        if ts < sstart:
            continue
        pn = row[1].strip()
        try:
            k = int(row[8]); t = int(row[7])
        except (ValueError, IndexError):
            continue
        if k >= 100:
            kills_best.setdefault(pn, []).append(k)
        if t >= 200:
            td_best.setdefault(pn, []).append(t)
    return kills_best, td_best


def _season_title_holder(best, min_runs=3):
    el = {p: s for p, s in best.items() if len(s) >= min_runs}
    return max(el, key=lambda p: sum(el[p]) / len(el[p])) if el else None


async def _alltime_title_holders(cached_data=None):
    """All-time holders of the five board titles, computed IDENTICALLY to the
    /stats "Title Standings" so the card's Current Titles can never disagree.
    (Grand Marshal/Weapons Master/Campaign Master = board-breadth leaders;
    Apex/Frenzied = highest average on the 100 Kills / 200 Takedowns boards.)"""
    ld = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
    from utils.boards import non_weapon_feat_boards, is_kills_board
    SKIP_LB = {"100 Kills", "200 Takedowns"}
    # Non-weapon feat boards must not count as weapon boards (Weapons Master).
    # Single source in utils.boards (tested).
    NON_WEAPON_FEAT_BOARDS = non_weapon_feat_boards()
    lb_groups = {}
    for row in ld:
        if len(row) < 4:
            continue
        lb_groups.setdefault(row[0].strip(), []).append(row[1].strip())
    holder_weapon, holder_map, holder_combined = {}, {}, {}
    for lb_name, players_on_board in lb_groups.items():
        if lb_name in SKIP_LB or is_kills_board(lb_name):
            continue   # Kills companion boards don't count as separate weapon boards
        is_map = " - " in lb_name
        is_nwf = lb_name in NON_WEAPON_FEAT_BOARDS
        for p in players_on_board[:10]:
            if is_map:
                holder_map[p] = holder_map.get(p, 0) + 1
                holder_combined[p] = holder_combined.get(p, 0) + 1
            elif is_nwf:
                holder_combined[p] = holder_combined.get(p, 0) + 1
            else:
                holder_weapon[p] = holder_weapon.get(p, 0) + 1
                holder_combined[p] = holder_combined.get(p, 0) + 1
    def breadth_leader(d, min_boards):
        q = {p: v for p, v in d.items() if v >= min_boards}
        return max(q, key=lambda p: q[p]) if q else None
    # Apex/Frenzied are SEASON (bounty) stats — they reset each month — so they come
    # from this season's runs, not the all-time 100 Kills / 200 Takedowns boards.
    kills_best, td_best = await _season_score_bests(cached_data)
    return {
        'grand_marshal':   breadth_leader(holder_combined, 15),
        'weapons_master':  breadth_leader(holder_weapon, 9),
        'campaign_master': breadth_leader(holder_map, 6),
        'apex':            _season_title_holder(kills_best),
        'frenzied':        _season_title_holder(td_best),
    }


async def get_butler_titles_for_player(discord_id, stats=None, cached_data=None):
    """Titles this player currently holds, derived from the all-time standings
    (via _alltime_title_holders) so the card and /stats agree. `stats` is kept
    for signature compatibility but no longer determines holder identity."""
    discord_id_str = str(discord_id)
    rows = (cached_data or {}).get('players') or await _db.get_all_players()
    player_name = None
    for row in rows:
        if row and row[0].strip() == discord_id_str:
            player_name = (row[1].strip() if len(row) > 1 else None)
            break
    if not player_name:
        return []
    holders = await _alltime_title_holders(cached_data)
    _te = config.TITLE_EMOJIS
    labels = [
        ('grand_marshal',   f"{_te['Grand Marshal']} Grand Marshal"),
        ('weapons_master',  f"{_te['Weapons Master']} Weapons Master"),
        ('campaign_master', f"{_te['Campaign Master']} Campaign Master"),
        ('apex',            f"{_te['apex_title']} Apex"),
        ('frenzied',        f"{_te['frenzied_title']} Frenzied"),
    ]
    return [label for key, label in labels if holders.get(key) == player_name]

async def get_special_ops_for_player(discord_id, cached_data=None):
    """Find qualifying Special Ops submissions (feat weapons with 100+ TD)."""
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    discord_id_str = str(discord_id)
    special_ops = {}  # weapon -> best submission link
    feat_weapons = {"Fist and Shield", "Healing Horn", "Mallet", "Knife"}
    for row in subs:
        if len(row) < 13:
            continue
        if row[2].strip() != discord_id_str:
            continue
        weapon = row[3].strip()
        if weapon not in feat_weapons:
            continue
        try:
            td = int(row[7])
        except (ValueError, IndexError):
            continue
        if td >= 100:
            link = row[12].strip() if len(row) > 12 else ''
            if weapon not in special_ops:
                special_ops[weapon] = link

    # Also check SpecialOps DB table for manually awarded achievements
    try:
        rows = (cached_data or {}).get('special_ops') or await _db.get_all_special_ops()
        for row in rows:
            if len(row) < 3 or row[0].strip() != discord_id_str:
                continue
            achievement = row[2].strip()
            if achievement == 'KnifeOp' and 'Knife' not in special_ops:
                special_ops['Knife'] = ''
            elif achievement == 'FistAndShieldOp' and 'Fist and Shield' not in special_ops:
                special_ops['Fist and Shield'] = ''
            elif achievement == 'MalletOp' and 'Mallet' not in special_ops:
                special_ops['Mallet'] = ''
    except Exception as e:
        print(f"SpecialOps DB read error: {e}")

    return special_ops

async def get_feats_for_player(discord_id, cached_data=None):
    """Get all feat submissions (200TD, 100K, Triple, Predator, Flawless) with links."""
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    discord_id_str = str(discord_id)
    # Attribute a run by discord_id OR one of the player's registered names (like the
    # boards) so a run under their IGN with a blank/mismatched id still shows its feats.
    try:
        _nmap = (cached_data or {}).get('name_to_id') or await _db.get_name_to_id_map()
    except Exception:
        _nmap = {}
    _my_names = {nm for nm, d in _nmap.items() if str(d) == discord_id_str}

    def _owns(row):
        _rid = row[2].strip() if len(row) > 2 and row[2] else ''
        _rn = row[1].strip().lower() if len(row) > 1 and row[1] else ''
        return _rid == discord_id_str or (_rn and _rn in _my_names)

    feats = []  # list of (feat_combo_emojis, link)
    seen_links = set()  # deduplicate across all sources by link
    named_feats = set()

    # Check for Hundred-Handed — one submission per (subclass, weapon) pair for all non-archer subclasses
    try:
        from cogs.leaderboards import _HH_PRIMARIES, HH_TOTAL
        _hh_done = await _db.get_hh_done_combos(discord_id_str)
        _hh_required = {(sc, w) for sc, ws in _HH_PRIMARIES.items() for w in ws}
        # Progress counts only the required PRIMARY (subclass, weapon) slots — the
        # table can hold secondary-weapon combos too, which don't count toward /46.
        _hh_matched = _hh_done & _hh_required
        if _hh_required and _hh_required.issubset(_hh_done):
            named_feats.add('hhanded')  # only the COMPLETED feat counts here
    except Exception as e:
        print(f"[HH] hundred-handed match failed for {discord_id_str}: {e}")

    # Collect feat submissions from Submissions sheet
    _vip_tuff_count = 0  # VIP TUFFs are kept OFF the ranked board but still RECORDED on the card
    for row in subs:
        if len(row) < 13 or not _owns(row):
            continue
        feats_str = row[11].strip() if len(row) > 11 else ''
        row_feats = [f.strip() for f in feats_str.split(',')] if feats_str and feats_str != 'None' else []
        link = row[12].strip() if len(row) > 12 else ''
        feat_emojis = ''.join(FEAT_EMOJIS[f] for f in ['200 Takedowns', '100 Kills', 'Triple', 'Predator'] if f in row_feats)
        if feat_emojis:
            if link and link not in seen_links:
                seen_links.add(link)
            feats.append((feat_emojis, link))
        # Pacifist Feat of Legend stacks per qualifying run (0 kills, <=10 takedowns),
        # counted from the Submissions sheet so it reflects total pacifist submissions
        # (the Pacifist board only keeps top entries, so it undercounts specialists).
        try:
            if int(row[8]) == 0 and int(row[7]) <= 10:
                feats.append((FEAT_EMOJIS['Pacifist'], link))
        except (ValueError, IndexError):
            pass
        # Hybrid run: a weapon-swap game. Stacks as its own feat, like Pacifist.
        try:
            if (row[3] or '').strip() == 'Hybrid' and 'Hybrid' in FEAT_EMOJIS:
                feats.append((FEAT_EMOJIS['Hybrid'], link))
        except (ValueError, IndexError):
            pass
        # Flawless stacks per qualifying run (a no-death game), counted from the
        # Submissions sheet like Pacifist so the card reflects EVERY flawless, not
        # just the board's best. Deduped against legacy board rows by link below.
        if 'Flawless' in row_feats:
            feats.append((FEAT_EMOJIS['Flawless'], link))
        # VIP TUFF: a VIP run whose kills beat the best teammate's takedowns. VIP is kept
        # OFF the ranked TUFF board (its inflated kills would skew the margin ranking), but
        # the carry is still RECORDED on the player's card. Non-VIP TUFFs are counted from
        # the board rows below; count the VIP ones here so they aren't lost. (col 10 vip,
        # col 22 second_place_td.)
        try:
            _sptd = int(row[22]) if len(row) > 22 and str(row[22]).strip() not in ('', 'None') else None
            if _sptd is not None and str(row[10]).strip().lower() == 'yes' and int(row[8]) > _sptd:
                _vip_tuff_count += 1
        except (ValueError, IndexError):
            pass

    # Also pull legacy feat entries from LeaderboardData
    FEAT_BOARD_EMOJIS = {
        '200 Takedowns': FEAT_EMOJIS['200 Takedowns'],
        '100 Kills':     FEAT_EMOJIS['100 Kills'],
        'Triple':        FEAT_EMOJIS['Triple'],
        'Flawless':      FEAT_EMOJIS['Flawless'],
        'Pacifist':      FEAT_EMOJIS['Pacifist'],
    }
    board_counts = {}  # lb_name -> count of entries on that board for this player
    flawless_pb_link = ''  # authoritative PB link from the Flawless board (personal-best)
    try:
        ld_rows = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
        for row in ld_rows:
            if len(row) < 5 or not _owns(row):
                continue
            lb_name = row[0].strip()
            if lb_name == 'TUFF':
                # TUFF is a margin board, not a per-run screenshot feat, so tally its
                # entries for the card badge but keep it out of the per-run feat emoji
                # groups (feat_submissions).
                board_counts['TUFF'] = board_counts.get('TUFF', 0) + 1
                continue
            if lb_name in FEAT_BOARD_EMOJIS:
                board_counts[lb_name] = board_counts.get(lb_name, 0) + 1
                link = row[4].strip() if len(row) > 4 else ''
                # The Flawless board keeps ONE row per player — their best flawless —
                # and upserts the link on a new PB. Capture it here (before the
                # seen_links skip) so the card links to the PB, not the oldest flawless.
                if lb_name == 'Flawless' and link:
                    flawless_pb_link = link
                if link and link in seen_links:
                    continue
                emoji = FEAT_BOARD_EMOJIS[lb_name]
                # Don't add to seen_links — LegacyFeats may have a richer combo for same game
                feats.append((emoji, link))
    except Exception as e:
        print(f"LeaderboardData feats read error: {e}")

    # Fold in VIP TUFFs (recorded on the card, absent from the ranked board above).
    if _vip_tuff_count:
        board_counts['TUFF'] = board_counts.get('TUFF', 0) + _vip_tuff_count

    # Apply manual feat count overrides from players table (indices 8, 9, 10).
    # If a manual value is set, it wins — ignores auto-detected leaderboard counts.
    try:
        player_rows_for_override = (cached_data or {}).get('players') or await _db.get_all_players()
        for p in player_rows_for_override:
            if p and p[0].strip() == discord_id_str:
                if len(p) > 8 and p[8] is not None:
                    board_counts['100 Kills'] = int(p[8])
                if len(p) > 9 and p[9] is not None:
                    board_counts['200 Takedowns'] = int(p[9])
                # triple_count manual override removed — Triple now auto-counted from leaderboard_data
                break
    except Exception as e:
        nerve_log_error("Feats manual override", e)

    # Also pull from LegacyFeats DB table
    try:
        player_rows = (cached_data or {}).get('players') or await _db.get_all_players()
        player_name = None
        for row in player_rows:
            if row and row[0].strip() == discord_id_str:
                player_name = row[1].strip() if len(row) > 1 else None
                break
        if player_name:
            lf_rows = (cached_data or {}).get('legacy_feats') or await _db.get_legacy_feats_for_player(player_name, discord_id_str)
            # No name-equality gate below: get_legacy_feats_for_player already scoped this
            # to the player by id-or-name. Gating on the CURRENT name would drop an
            # id-matched row that still carries the player's OLD name (the rename bug).
            for row in lf_rows:
                if len(row) < 2:
                    continue
                emojis = row[1].strip()
                link = row[2].strip() if len(row) > 2 else ''
                if emojis:
                    feats.append((emojis, link))
    except Exception as e:
        print(f"LegacyFeats DB read error: {e}")

    # Deduplicate by link — keep the entry with the most emojis (richest combo) per link
    link_to_best = {}  # link -> (emojis, link)
    no_link_feats = []
    for emojis, link in feats:
        if not link:
            no_link_feats.append((emojis, link))
            continue
        if link not in link_to_best or len(emojis) > len(link_to_best[link][0]):
            link_to_best[link] = (emojis, link)
    feats = list(link_to_best.values()) + no_link_feats

    try:
        _pex = await _db.get_peasant_extraction_count(discord_id_str)
        if _pex:
            board_counts['Peasant Extractions'] = _pex
    except Exception:
        pass
    return named_feats, feats, board_counts, flawless_pb_link


async def get_legendary_games_for_player(discord_id, cached_data=None, cap=6):
    """A capped, variety-balanced 'trophy cabinet' of a player's most impressive feat
    games. Best game of each feat TYPE first (so it shows range, not just their best
    night), then fill remaining slots by impressiveness; deduped by game (a Triple that
    is also a 200-TD game shows once). Each line links to the actual game with its
    stats. Returns rendered card lines, or [] when the player has no feat games.
    Selection lives in get_legendary_games_items (shared with the web profile).
    """
    out = []
    for g in await get_legendary_games_items(discord_id, cached_data, cap):
        _e = g['emoji']
        if g['td'] or g['k']:
            _stat = f"{g['td']} TD / {g['k']} K" + (f" · {g['map']}" if g['map'] else "")
        else:
            _unit = 'K' if g['feat'] == '100 Kills' else ('margin' if g['feat'] == 'TUFF' else 'TD')
            _stat = f"{g['score']} {_unit}" + (f" · {g['weapon']}" if g['weapon'] else "")
        out.append(f"• {_e} [{_stat}]({g['link']})" if g['link'] else f"• {_e} {_stat}")
    return out


async def get_legendary_games_items(discord_id, cached_data=None, cap=6):
    """Structured legendary games: [{feat, emoji, td, k, map, weapon, score, link}],
    most impressive first. [] when none. Single source for card + web profile."""
    did = str(discord_id)
    _emoji = {
        'Triple':        FEAT_EMOJIS.get('Triple', ''),
        'Flawless':      FEAT_EMOJIS.get('Flawless', ''),
        '200 Takedowns': FEAT_EMOJIS.get('200 Takedowns', ''),
        '100 Kills':     FEAT_EMOJIS.get('100 Kills', ''),
        'TUFF':          '<a:TUFF2:1520779243879927898>',
    }
    _priority = ['Triple', 'Flawless', '200 Takedowns', '100 Kills', 'TUFF']
    try:
        ld = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
        subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    except Exception:
        return []
    _by_link = {(s[12] or '').strip(): s for s in subs if len(s) > 12 and (s[12] or '').strip()}
    _nm = ''
    try:
        for _p in (cached_data or {}).get('players') or await _db.get_all_players():
            if _p and _p[0].strip() == did:
                _nm = (_p[1].strip().lower() if len(_p) > 1 else '')
                break
    except Exception:
        pass
    _cand = {t: [] for t in _emoji}
    for r in ld:
        if len(r) < 5:
            continue
        _bn = (r[0] or '').strip()
        if _bn not in _emoji:
            continue
        if not (r[2].strip() == did or (_nm and (r[1] or '').strip().lower() == _nm)):
            continue
        _link = (r[4] or '').strip()
        try:
            _score = int(r[3])
        except (ValueError, TypeError):
            _score = 0
        _sub = _by_link.get(_link)
        if _sub:
            try:
                _td = int(_sub[7]); _k = int(_sub[8]); _d = int(_sub[9]) if _sub[9] else 0
            except (ValueError, TypeError):
                _td = _k = _d = 0
            _map = (_sub[5] or '').strip(); _wpn = (_sub[3] or '').strip()
        else:
            _td = _k = _d = 0
            _map = ''; _wpn = (r[5] or '').strip() if len(r) > 5 else ''
        _cand[_bn].append({'imp': (_td or _score), 'link': _link, 'td': _td, 'k': _k,
                           'map': _map, 'weapon': _wpn, 'score': _score, 'feat': _bn})
    for t in _cand:
        _cand[t].sort(key=lambda g: -g['imp'])
    # Variety fill: round 0 = best of each type, round 1 = second-best, ... dedup by game.
    chosen, seen, seen_stats = [], set(), set()
    _round = 0
    while len(chosen) < cap:
        added = False
        for t in _priority:
            if _round < len(_cand[t]) and len(chosen) < cap:
                g = _cand[t][_round]
                # Dedup by game link, and (safety net for legacy rows with mismatched
                # links) by resolved stats — a Triple that's also a 200-TD game shows once.
                _st = (g['td'], g['k'], g['map']) if g['td'] else None
                if (g['link'] and g['link'] in seen) or (_st and _st in seen_stats):
                    continue
                if g['link']:
                    seen.add(g['link'])
                if _st:
                    seen_stats.add(_st)
                chosen.append(g)
                added = True
        if not added:
            break
        _round += 1
    if not chosen:
        return []
    chosen.sort(key=lambda g: -g['imp'])
    out = []
    for g in chosen[:cap]:
        g = dict(g)
        g['emoji'] = _emoji.get(g['feat'], '')
        out.append(g)
    return out

# NOTE: _SUBCLASS_PRIMARIES is defined once, at module top (line ~27), as an alias
# of config._SUBCLASS_PRIMARIES. A second hardcoded copy used to live here and was
# stale relative to config.py (e.g. missing Falchion for Man-at-Arms after config.py
# was updated) — because it was assigned AFTER the top-of-file alias, it silently
# shadowed config's version for every primary/secondary split and Mastered Weapon
# check in this file, with no error. Removed; this file now always reflects
# whatever config._SUBCLASS_PRIMARIES says. (Falchion/Man-at-Arms bug, 2026-06-30.)

def is_primary_weapon(weapon, subclass):
    """Return True if weapon is a primary for the given subclass."""
    primaries = _SUBCLASS_PRIMARIES.get(subclass)
    if primaries is None:
        return True  # Unknown subclass — allow by default
    return weapon in primaries


async def get_mastered_weapons_for_player(discord_id, cached_data=None):
    """Weapons with MASTERY_THRESHOLD+ total weapon marks, summed across ALL
    classes/subclasses that wield the weapon. Marks are the same currency the
    weapon-rank system uses (1 per submission + feat bonuses + legacy + board
    entries). Returns dict: weapon -> total marks across classes."""
    marks = await calculate_weapon_marks_for_player(discord_id, cached_data)
    flat = {}
    for k, v in marks.items():
        w = k[0] if isinstance(k, tuple) else k
        if not w or w in ('Other', 'Multiple Weapons', 'Hybrid'):
            continue
        flat[w] = flat.get(w, 0) + v
    return {w: c for w, c in flat.items() if c >= config.MASTERY_THRESHOLD}

async def get_lobby_stats_for_player(discord_id, cached_data=None):
    """Return avg team TD/kill share percentages from submissions with lobby data."""
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    discord_id_str = str(discord_id)
    td_shares = []    # team_td_share values (0–100) — legacy
    lethalities = []  # kills / TD as a % — weapon-board lethality
    kill_shares = []  # kills / team kills — Kill Share
    warlord_vals = [] # takedowns / team kills — Warlord
    _diff = {}        # difficulty-badge counts: tag -> n (Outmatched, Brutal)
    _badge_tags = [_bt for _bt, _be in _tiltmod.card_badges()]
    for row in subs:
        if not row or row[2].strip() != discord_id_str:
            continue
        try:
            td_share = float(row[21]) if len(row) > 21 and row[21] else None
            if td_share is not None:
                td_shares.append(td_share)
        except (ValueError, TypeError):
            pass
        try:
            td = int(row[7]) if len(row) > 7 and row[7] else 0
            kills = int(row[8]) if len(row) > 8 and row[8] else 0
            if td > 0 and kills > 0:
                lethalities.append(kills / td * 100)
        except (ValueError, TypeError):
            pass
        try:
            _tks = float(row[20]) if len(row) > 20 and row[20] else None
            _ltd = int(row[7]) if len(row) > 7 and row[7] else 0
            _lk = int(row[8]) if len(row) > 8 and row[8] else 0
            if _tks and 0 < _tks <= 100:
                kill_shares.append(_tks)
                if _lk > 0 and _ltd > 0:
                    warlord_vals.append(_ltd * _tks / _lk)
        except (ValueError, TypeError):
            pass
        try:
            _rf = [f.strip() for f in (row[11] or '').split(',')] if len(row) > 11 else []
            for _bt in _badge_tags:
                if _bt in _rf:
                    _diff[_bt] = _diff.get(_bt, 0) + 1
        except (ValueError, TypeError, IndexError):
            pass
    if not td_shares and not lethalities and not kill_shares and not _diff:
        return None
    return {
        'avg_td_share':   (sum(td_shares) / len(td_shares)) if td_shares else None,
        'avg_lethality':  (sum(lethalities) / len(lethalities)) if lethalities else None,
        'avg_kill_share': (sum(kill_shares) / len(kill_shares)) if kill_shares else None,
        'avg_warlord':    (sum(warlord_vals) / len(warlord_vals)) if warlord_vals else None,
        'games':          max(len(td_shares), len(lethalities), len(kill_shares)),
        'difficulty':     _diff,
    }


async def get_personal_bests(discord_id, cached_data=None):
    """Return dict with highest kills, highest TDs, and best lethality from all submissions."""
    subs = (cached_data or {}).get('submissions') or await _db.get_all_submissions()
    discord_id_str = str(discord_id)
    try:
        _nmap = (cached_data or {}).get('name_to_id') or await _db.get_name_to_id_map()
    except Exception:
        _nmap = {}
    _my_names = {nm for nm, d in _nmap.items() if str(d) == discord_id_str}
    best_kills = 0
    best_td = 0
    best_lethality = 0.0
    best_lethality_weapon = None  # weapon of the best-lethality game (for lounge-avg compare)
    best_executioner = 0.0   # highest single-game kills / team kills %
    best_warlord = 0.0       # highest single-game takedowns / team kills %
    hundos = 0               # career count of 100+ kill games ("hundos dropped")
    total_subs = 0           # total genuine submissions (resubmit re-uploads excluded)
    # message_link of the run that set each PB, so the card can link them to the game
    # (like Best Placements does). '' when unknown (older rows without a link).
    kills_link = td_link = leth_link = exec_link = warlord_link = ''
    for row in subs:
        if len(row) < 9:
            continue
        _rid0 = row[2].strip()
        _rn0 = row[1].strip().lower() if row[1] else ''
        if not (_rid0 == discord_id_str or (_rn0 and _rn0 in _my_names)):
            continue
        if 'Resubmit' not in ((row[11] or '') if len(row) > 11 else ''):
            total_subs += 1
        try:
            td = int(row[7])
            kills = int(row[8])
        except (ValueError, IndexError):
            continue
        _lnk = (row[12] or '').strip() if len(row) > 12 else ''
        # Career hundos: every 100+ kill game, counted ONCE (resubmits are re-uploads
        # of the same game, so they'd double-count).
        if kills >= 100 and 'Resubmit' not in ((row[11] or '') if len(row) > 11 else ''):
            hundos += 1
        if kills > best_kills:
            best_kills = kills; kills_link = _lnk
        if td > best_td:
            best_td = td; td_link = _lnk
        if td >= 100 and kills > 0:
            lethality = round((kills / td) * 100, 1)
            if lethality > best_lethality:
                best_lethality = lethality
                best_lethality_weapon = (row[3] or '').strip() if len(row) > 3 and row[3] else None
                leth_link = _lnk
        try:
            _tks = float(row[20]) if len(row) > 20 and row[20] else None
        except (ValueError, TypeError):
            _tks = None
        if _tks and 0 < _tks <= 100:
            if _tks > best_executioner:
                best_executioner = _tks; exec_link = _lnk
            if kills > 0 and td > 0:
                _wl = td * _tks / kills
                if _wl > best_warlord:
                    best_warlord = _wl; warlord_link = _lnk
    # Recover bests from board entries too: a legacy 200-TD run can sit on the
    # 200 Takedowns / weapon board with NO matching submission, which showed a 176 PB
    # next to a x2 200 Takedowns feat. Board score is TDs for weapon/map/feat-TD boards,
    # kills for the 100 Kills board and the weapon Kills companions.
    try:
        from utils.boards import board_unit, is_kills_board
        _ld = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
        for _r in _ld:
            if len(_r) < 4 or not _r[3]:
                continue
            _rid = (_r[2] or '').strip()
            _rn = (_r[1] or '').strip().lower()
            if not (_rid == discord_id_str or (_rn and _rn in _my_names)):
                continue
            try:
                _sc = int(_r[3])
            except (ValueError, TypeError):
                continue
            _bn = (_r[0] or '').strip()
            _blnk = (_r[4] or '').strip() if len(_r) > 4 else ''
            if is_kills_board(_bn) or _bn == '100 Kills':
                if _sc > best_kills:
                    best_kills = _sc; kills_link = _blnk
            elif board_unit(_bn) == 'TDs':
                if _sc > best_td:
                    best_td = _sc; td_link = _blnk
    except Exception as _pbe:
        print(f"[PB] board-best merge failed: {_pbe}")
    return {
        'kills': best_kills,
        'td': best_td,
        'lethality': best_lethality,
        'lethality_weapon': best_lethality_weapon,
        'executioner': round(best_executioner, 1),
        'warlord': round(best_warlord, 1),
        'hundos': hundos,
        'total_subs': total_subs,
        'kills_link': kills_link, 'td_link': td_link, 'lethality_link': leth_link,
        'executioner_link': exec_link, 'warlord_link': warlord_link,
    }


async def get_best_placements_for_player(discord_id, top_n=5, cached_data=None, featured=None):
    """Best leaderboard placements for a player across all boards.

    featured: an ordered list of board names the player has PINNED — when given, only
    those (that they still hold) are returned, in the pinned order. Otherwise the top
    placements are auto-ranked by dominance. top_n=None returns ALL placements (used to
    build the pin picker)."""
    discord_id_str = str(discord_id)
    try:
        all_rows = (cached_data or {}).get('leaderboard_data') or await _db.get_all_leaderboard_data()
    except Exception:
        return []

    # Build board -> all scores, and find player's score on each board
    board_scores = {}   # board_name -> sorted list of scores (desc)
    player_scores = {}  # board_name -> player's score
    # A board row is credited to this player by discord_id OR — for legacy/renamed
    # rows that stored a BLANK id under a name — by one of their known names. Without
    # this, a #1 logged before they registered (or under an old IGN) never shows on
    # the card (the '#1 rapier kills missing from my profile' bug).
    try:
        _nmap = (cached_data or {}).get('name_to_id') or await _db.get_name_to_id_map()
    except Exception:
        _nmap = {}
    _my_names = {nm for nm, d in _nmap.items() if str(d) == discord_id_str}

    for row in all_rows:
        if len(row) < 4 or not row[3]:
            continue
        lb_name = row[0].strip()
        # Skip junk boards (missing map/weapon name): "", "None - Agatha", " - X".
        _lo = lb_name.lower()
        if (not lb_name or _lo == 'none' or _lo.startswith('none -')
                or lb_name.startswith(' - ') or lb_name.endswith(' - ')):
            continue
        try:
            score = int(row[3])
        except ValueError:
            continue
        _rid = row[2].strip()
        _rname = row[1].strip().lower() if len(row) > 1 and row[1] else ''
        board_scores.setdefault(lb_name, []).append((score, _rid))
        _mine = (_rid == discord_id_str) or (_rname and _rname in _my_names)
        if _mine:
            if lb_name not in player_scores or score > player_scores[lb_name]:
                player_scores[lb_name] = score

    # Feat boards (100 Kills, 200 Takedowns, TUFF, Triple…) store MANY rows per player,
    # so rank + gap must be computed against each player's BEST, deduped by discord_id —
    # otherwise "+gap" measures the distance to your own 2nd entry, not the next player.
    _FEAT_BOARD_EMOJI = dict(config.FEAT_EMOJIS)
    _FEAT_BOARD_EMOJI.update({
        "TUFF":         "<a:TUFF2:1520779243879927898>",
        "Healing Horn": SPECIAL_OPS_EMOJIS.get("Healing Horn", ""),
        "Mallet":       SPECIAL_OPS_EMOJIS.get("Mallet", "🔨"),
        "Knife":        SPECIAL_OPS_EMOJIS.get("Knife", "🔪"),
    })

    placements = []
    for lb_name, player_score in player_scores.items():
        best_per_player = {}
        for _sc, _did in board_scores.get(lb_name, []):
            if _did not in best_per_player or _sc > best_per_player[_did]:
                best_per_player[_did] = _sc
        scores = sorted(best_per_player.values(), reverse=True)
        pos = next((i + 1 for i, s in enumerate(scores) if s <= player_score), len(scores))
        is_map = ' - ' in lb_name
        emoji = _FEAT_BOARD_EMOJI.get(lb_name) or ('🏆' if is_map else '<:weapon_hs:1350656128635375698>')
        # "Best Placements" shows your rank and, at #1, the lead over the next
        # player. This applies to TUFF too: the card shows how far ahead of #2 you
        # are, not your raw carry margin (that lives on the TUFF board and blurb).
        gap = None
        if pos == 1 and len(scores) >= 2:
            gap = player_score - scores[1]
        placements.append((pos, lb_name, emoji, gap))

    # Sort: #1 entries by gap descending (bigger gap = more dominant), others by placement
    def sort_key(p):
        pos, _, _, gap = p
        if pos == 1:
            return (0, -(gap or 0))  # #1 first, sorted by gap desc
        return (1, pos)              # others sorted by placement

    placements.sort(key=sort_key)
    if featured:
        by_name = {p[1]: p for p in placements}     # p = (pos, lb_name, emoji, gap)
        chosen = [by_name[b] for b in featured if b in by_name]
        return chosen if top_n is None else chosen[:top_n]
    return placements if top_n is None else placements[:top_n]


async def get_bounty_completions_for_player(discord_id, cached_data=None):
    """Return list of (bounty_name, placement) tuples completed by player, including legacy."""
    try:
        rows = (cached_data or {}).get('bounty_players') or await _db.get_all_bounty_players()
        discord_id_str = str(discord_id)
        completions = []  # list of (title, placement)
        bounty_rows = (cached_data or {}).get('bounties') or await _db.get_all_bounties()

        # Build emoji lookup from Bounty sheet
        bounty_emoji = {}
        for brow in bounty_rows:
            if brow and len(brow) > 3:
                bounty_emoji[brow[0].strip()] = brow[3].strip()

        for row in rows:
            if len(row) < 5 or row[1].strip() != discord_id_str:
                continue
            bounty_title = row[0].strip()
            progress_str = row[4].strip() if len(row) > 4 else '{}'
            try:
                progress = json.loads(progress_str)
                target = {}
                for brow in bounty_rows:
                    if brow and brow[0].strip() == bounty_title and len(brow) > 4 and brow[4]:
                        try:
                            target = json.loads(brow[4])
                        except Exception:
                            pass
                        break
                if target and all(progress.get(w, 0) >= (t['total'] if isinstance(t, dict) else t) for w, t in target.items()):
                    placement = None
                    for brow in bounty_rows:
                        if brow and brow[0].strip() == bounty_title and len(brow) > 7 and brow[7]:
                            try:
                                comp_list = json.loads(brow[7])
                                # Support both plain ID list and object list formats
                                def _find_placement(comp_list, discord_id_str):
                                    for i, entry in enumerate(comp_list):
                                        if isinstance(entry, dict):
                                            if str(entry.get('id', '')) == discord_id_str:
                                                return i + 1
                                        elif str(entry) == discord_id_str:
                                            return i + 1
                                    return None
                                placement = _find_placement(comp_list, discord_id_str)
                            except Exception:
                                pass
                            break
                    emoji = bounty_emoji.get(bounty_title, '')
                    completions.append((bounty_title, placement, emoji))
            except Exception:
                pass

        # Also pull from LegacyBounties DB table
        try:
            player_rows = (cached_data or {}).get('players') or await _db.get_all_players()
            player_name = None
            for r in player_rows:
                if r and r[0].strip() == discord_id_str:
                    player_name = r[1].strip() if len(r) > 1 else None
                    break
            lb_rows = (await _db.get_legacy_bounties_for_player(player_name, discord_id_str)) if player_name else []
            if player_name:
                existing_titles = {t.lower() for t, _, _ in completions}
                # Build emoji lookup from bounty sheet
                bounty_emoji_lookup = {}
                for brow in bounty_rows:
                    if brow and len(brow) > 3:
                        bounty_emoji_lookup[brow[0].strip().lower()] = brow[3].strip()
                for r in lb_rows:
                    # Scoped by id-or-name in SQL already; no CURRENT-name gate here or a
                    # renamed player's id-matched row (old name) would be dropped.
                    if len(r) < 2:
                        continue
                    raw_title = r[1].strip()
                    import re as _re
                    # Extract discord emoji if present
                    discord_emoji_match = _re.search(r'<a?:[^:]+:\d+>', raw_title)
                    extracted_emoji = discord_emoji_match.group(0) if discord_emoji_match else ''
                    # Extract unicode emoji if no discord emoji
                    if not extracted_emoji:
                        unicode_match = _re.match(r'([\U00010000-\U0010ffff])', raw_title)
                        if unicode_match:
                            extracted_emoji = unicode_match.group(1)
                    # Clean the name
                    bounty_name = _re.sub(r'<[^>]+>', '', raw_title)
                    bounty_name = _re.sub(r'\*+', '', bounty_name)
                    bounty_name = _re.sub(r'#\d+', '', bounty_name)
                    bounty_name = _re.sub(r'[\U00010000-\U0010ffff]', '', bounty_name)
                    bounty_name = bounty_name.strip()
                    if not bounty_name or bounty_name.lower() in existing_titles:
                        continue
                    placement = None
                    try:
                        placement = int(r[2]) if len(r) > 2 and r[2] else None
                    except (ValueError, TypeError):
                        pass
                    # Use extracted emoji, fall back to bounty sheet lookup
                    emoji = extracted_emoji or bounty_emoji_lookup.get(bounty_name.lower(), '')
                    completions.append((bounty_name, placement, emoji))
                    existing_titles.add(bounty_name.lower())
        except Exception:
            pass

        return completions
    except Exception:
        return []

# format_weapon_marks: imported from utils.helpers (top of file). A local,
# behaviourally-identical copy used to live here and shadow the import — one
# source of truth now so the two can't drift.


async def _board_url_map(guild):
    """{board_name: deep-link URL} for hyperlinking placements / feats / mastery.
    Empty when guild is None or the leaderboard records cannot be read."""
    out = {}
    if guild is None:
        return out
    try:
        import re as _re_bu
        from cogs.leaderboards import _get_lb_records as _glr
        for _rec in await _glr():
            _bn = (_rec.get('Leaderboard Name') or '').strip()
            _tid = str(_rec.get('Thread ID') or '').strip()
            if not (_bn and _tid):
                continue
            _mm = _re_bu.search(r'\d{17,20}', str(_rec.get('Message ID') or ''))
            out[_bn] = (f"https://discord.com/channels/{guild.id}/{_tid}/{_mm.group(0)}"
                        if _mm else f"https://discord.com/channels/{guild.id}/{_tid}")
    except Exception as _bue:
        print(f"[CARD] board-url map failed: {_bue}")
    return out


def _feats_of_legend_lines(named_feats, feat_submissions, board_counts, flawless_pb_link='', board_url=None):
    """Feats of Legend bullet lines — shared by the registry card and /stats so
    the two renderings can never drift. Returns [] when the player has none.
    The counting lives in _feats_of_legend_items (also used by the web profile);
    this only renders those items as Discord markdown."""
    lines = []
    for it in _feats_of_legend_items(named_feats, feat_submissions, board_counts):
        if it['kind'] == 'hhanded':
            lines.append(f"• {it['emoji']} The Hundred-Handed")
            continue
        label, count = it['label'], it['count']
        _bu = (board_url or {}).get(label)
        _lbl = f"[{label}]({_bu})" if _bu else label
        label_str = f"**{_lbl}**" if count >= 5 else f"*{_lbl}*"
        suffix = f" ×{count}" if count > 1 else ""
        lines.append(f"• {it['emoji']}{suffix} {label_str}")
    return lines


def _feats_of_legend_items(named_feats, feat_submissions, board_counts):
    """Structured Feats of Legend: [{kind, emoji, label, count}] in card order.
    kind is 'hhanded' (the completed Hundred-Handed feat) or 'feat'. THE single
    source of the feat counts for both the Discord card and the web profile."""
    import re
    items = []
    board_counts = board_counts or {}
    if not (named_feats or feat_submissions or board_counts.get('TUFF')
            or board_counts.get('Peasant Extractions')):
        return items
    if 'hhanded' in named_feats:
        items.append({'kind': 'hhanded', 'emoji': '<:hhanded:1430199468246044772>',
                      'label': 'The Hundred-Handed', 'count': 1})
    # Flawless shows with link as PB; everything else groups with ×N count
    flawless_emoji = FEAT_EMOJIS['Flawless']
    flawless_entry = None
    feat_counts = {}
    feat_display = {}
    FEAT_DISPLAY_ORDER = [
        FEAT_EMOJIS['200 Takedowns'],
        FEAT_EMOJIS['100 Kills'],
        FEAT_EMOJIS['Triple'],
        FEAT_EMOJIS['Predator'],
    ]
    for emojis, link in feat_submissions:
        parts = re.findall(r'<a?:[^>]+>|[\U0001F000-\U0010FFFF]', emojis)
        normalized = ''.join(sorted(parts))
        if FEAT_EMOJIS['Triple'] in normalized:
            if not (FEAT_EMOJIS['200 Takedowns'] in normalized and FEAT_EMOJIS['100 Kills'] in normalized):
                continue
        feat_counts[normalized] = feat_counts.get(normalized, 0) + 1
        if normalized not in feat_display:
            ordered = [e for e in FEAT_DISPLAY_ORDER if e in normalized]
            remaining = [p for p in parts if p not in FEAT_DISPLAY_ORDER]
            feat_display[normalized] = ''.join(ordered + remaining)

    _e = FEAT_EMOJIS
    FEAT_LABELS = {
        ''.join(sorted([_e['Hybrid']])) if 'Hybrid' in _e else '\x00hybrid':            "Hybrid",
        ''.join(sorted([_e['Pacifist']])):                                               "Pacifist",
        ''.join(sorted([_e['200 Takedowns']])):                                          "200 Takedowns",
        ''.join(sorted([_e['100 Kills']])):                                              "100 Kills",
        ''.join(sorted([_e['Flawless']])):                                               "Flawless",
        ''.join(sorted([_e['Triple']])):                                                 "Triple",
        ''.join(sorted([_e['Predator']])):                                               "Predator",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills']])):                         "200 TD / 100 Kills",
        ''.join(sorted([_e['200 Takedowns'], _e['Triple']])):                            "Triple",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills'], _e['Triple']])):           "Triple",
        ''.join(sorted([_e['200 Takedowns'], _e['Predator']])):                          "Predator",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills'], _e['Predator']])):         "Predator",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills'], _e['Triple'], _e['Predator']])): "Triple + Predator",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills'], _e['Triple'], _e['Flawless']])): "Hundred-Handed",
        ''.join(sorted([_e['200 Takedowns'], _e['100 Kills'], _e['Triple'], _e['Flawless'], _e['Predator']])): "Hundred-Handed + Predator",
    }

    _board_count_map = {
        ''.join(sorted([_e['100 Kills']])):     board_counts.get('100 Kills', 0),
        ''.join(sorted([_e['200 Takedowns']])): board_counts.get('200 Takedowns', 0),
    }
    _triple_db = board_counts.get('Triple') or None
    _rendered_labels = set()
    for normalized, count in feat_counts.items():
        hhanded_emoji = "<:hhanded:1430199468246044772>"
        has_hhanded = hhanded_emoji in normalized
        lookup_key = normalized.replace(hhanded_emoji, '')
        if has_hhanded:
            if 'hhanded' in named_feats:
                continue
            label = "Hundred-Handed"
        else:
            label = FEAT_LABELS.get(lookup_key, FEAT_LABELS.get(normalized, "Feat"))
        if label == "Triple" and _triple_db is not None:
            display_count = _triple_db
        elif label == "200 Takedowns" and board_counts.get('200 Takedowns'):
            display_count = board_counts['200 Takedowns']
        elif label == "100 Kills" and board_counts.get('100 Kills'):
            display_count = board_counts['100 Kills']
        else:
            _db_override = _board_count_map.get(normalized)
            display_count = _db_override if _db_override is not None else count
        display_emojis = feat_display.get(normalized, normalized)
        items.append({'kind': 'feat', 'emoji': display_emojis, 'label': label,
                      'count': display_count})
        _rendered_labels.add(label)
    _fallback_feats = [
        ('200 Takedowns', FEAT_EMOJIS['200 Takedowns']),
        ('100 Kills',     FEAT_EMOJIS['100 Kills']),
        ('Triple',        FEAT_EMOJIS['Triple']),
        ('TUFF',          "<a:TUFF2:1520779243879927898>"),
        ('Peasant Extractions', getattr(config, 'PEASANT_EMOJI', '👨')),
    ]
    for _fb_label, _fb_emoji in _fallback_feats:
        if _fb_label in _rendered_labels:
            continue
        _fb_count = board_counts.get(_fb_label, 0)
        if _fb_count == 0:
            continue
        items.append({'kind': 'feat', 'emoji': _fb_emoji, 'label': _fb_label,
                      'count': _fb_count})
    return items


async def _apply_hhanded_role(named_feats, guild, discord_id):
    """Hundred-Handed is authoritative via the ROLE (the curated source of truth): the
    card shows it iff the player holds the role, regardless of logged-combo data.
    Mutates named_feats in place. No-op without a guild."""
    if guild is None:
        return
    try:
        _hhrole = guild.get_role(config.HUNDRED_HANDED_ROLE_ID)
        _member = guild.get_member(int(discord_id))
        if _member is None:
            try:
                _member = await guild.fetch_member(int(discord_id))
            except Exception:
                _member = None
        if _hhrole is not None and _member is not None:
            if _hhrole in _member.roles:
                named_feats.add('hhanded')
            else:
                named_feats.discard('hhanded')
    except (ValueError, TypeError):
        pass


def _split_emoji_label(s):
    """'<:x:1> Grand Marshal' -> ('<:x:1>', 'Grand Marshal'). Titles are built as
    f'{emoji} {name}', and neither Discord tokens nor unicode emoji contain spaces."""
    s = (s or '').strip()
    if s.startswith('<') or (s and ord(s[0]) > 0x2000):
        head, _, tail = s.partition(' ')
        return head, tail.strip()
    return '', s


async def build_profile_payload(player_name, discord_id, cached_data=None, guild=None):
    """Structured data for the web player profile (/lab/profile). The SAME helpers the
    Discord card uses (marks, ranks, feats, placements, PBs, bounties, titles,
    legendary games), returned as plain data instead of markdown, plus web-only
    extras from utils.profile (percentiles, weapon usage, map records, form,
    activity, chivgamis) and rivalries. Never includes a raw discord id."""
    from utils import profile as _prof
    from utils.aggregates import Identity
    from utils.ranks import HH_PRIMARIES, HH_TOTAL
    cd = cached_data or {}
    did = str(discord_id or '')
    subs = cd.get('submissions') or await _db.get_all_submissions()
    players = cd.get('players') or await _db.get_all_players()
    n2i = cd.get('name_to_id') or await _db.get_name_to_id_map()
    ident = Identity(players, n2i, getattr(config, 'LEADERBOARD_NAME_OVERRIDES', {}))
    key, display = ident.resolve(player_name, did)

    class_stats, weapon_marks = await calculate_registry_stats(did, cd)

    def _class_total_marks(c):
        return sum(wd.get('marks', 0) for sd in (c.get('subclasses') or {}).values()
                   for wd in (sd.get('weapons') or {}).values())

    combined = {}
    for _wk, _wv in (weapon_marks or {}).items():
        _wn = _wk[0] if isinstance(_wk, tuple) else _wk
        if _wn and _wn not in ('Other', 'Multiple Weapons', 'Hybrid'):
            combined[_wn] = combined.get(_wn, 0) + _wv

    classes = []
    for cls, c in sorted(class_stats.items(), key=lambda kv: -_class_total_marks(kv[1])):
        subs_out = []
        for sc, sd in c['subclasses'].items():
            prim = set(_SUBCLASS_PRIMARIES.get(sc, []))
            nw = sd['num_weapons']
            weapons = []
            for w, wd in sorted(sd['weapons'].items(), key=lambda kv: -kv[1]['marks']):
                _, _, nxt = get_weapon_rank(wd['marks'])
                weapons.append({
                    'name': w, 'marks': wd['marks'], 'rank': wd['rank'],
                    'emoji': WEAPON_RANK_EMOJIS.get(wd['rank'], WEAPON_RANK_EMOJIS.get('Unranked', '')),
                    'next': nxt, 'primary': w in prim,
                    'total': combined.get(w, wd['marks']),
                    'avg_kill_share': wd.get('avg_kill_share'),
                    'avg_warlord': wd.get('avg_warlord'),
                    'avg_lethality': wd.get('avg_lethality'),
                })
            subs_out.append({
                'name': sc, 'rank': sd['rank'],
                'emoji': SUBCLASS_RANK_EMOJIS.get(sd['rank'], ''),
                'marks': sd['marks'], 'num_weapons': nw,
                'progress': (sd['marks'] % nw) if nw else 0,
                'weapons': weapons,
            })
        classes.append({'name': cls, 'rank': c['rank'],
                        'emoji': CLASS_RANK_EMOJIS.get(c['rank'], ''),
                        'class_marks': c['class_marks'],
                        'raw_marks': _class_total_marks(c), 'subclasses': subs_out})

    _M, _V = config.MASTERY_THRESHOLD, config.VIRTUOSO_THRESHOLD
    mastery = []
    for w, m in sorted(combined.items(), key=lambda t: -t[1]):
        if m >= _V:
            st, em = 'virtuoso', config.VIRTUOSO_WEAPON_EMOJIS.get(w, getattr(config, 'VIRTUOSO_DEFAULT_EMOJI', ''))
        elif m >= _M:
            st, em = 'mastery', getattr(config, 'MASTERY_WEAPON_EMOJIS', {}).get(w, '')
        else:
            st, em = 'progress', ''
        mastery.append({'weapon': w, 'marks': m, 'status': st, 'emoji': em})

    named_feats, feat_subs, board_counts, _flp = await get_feats_for_player(did, cd)
    await _apply_hhanded_role(named_feats, guild, did)
    feats = _feats_of_legend_items(named_feats, feat_subs, board_counts)
    hh = {'done': 0, 'total': HH_TOTAL, 'complete': 'hhanded' in named_feats}
    try:
        _req = {(sc, w) for sc, ws in HH_PRIMARIES.items() for w in ws}
        hh['done'] = len((await _db.get_hh_done_combos(did)) & _req)
    except Exception as _hhe:
        print(f"[PROFILE] hh progress failed: {_hhe}")

    bounties = await get_bounty_completions_for_player(did, cd)
    _board_url = await _board_url_map(guild)
    try:
        _featured = await _db.get_card_featured_boards(did)
    except Exception:
        _featured = []
    placements = await get_best_placements_for_player(did, top_n=None, cached_data=cd)
    pbs = await get_personal_bests(did, cd)
    if pbs.get('lethality_weapon'):
        try:
            _lavg, _ = await _db.get_weapon_avg_lethality(pbs['lethality_weapon'])
            pbs['lethality_lounge_avg'] = round(_lavg, 1) if _lavg else None
        except Exception:
            pbs['lethality_lounge_avg'] = None
    lobby = await get_lobby_stats_for_player(did, cd)
    special_ops = await get_special_ops_for_player(did, cd)
    try:
        legendary = await get_legendary_games_items(did, cd)
    except Exception as _lge:
        print(f"[PROFILE] legendary games error: {_lge}")
        legendary = []
    try:
        from cogs.favourites import calculate_butler_stats
        _titles = await get_butler_titles_for_player(did, await calculate_butler_stats(), cd)
    except Exception:
        _titles = []

    rows = _prof.own_rows(subs, key, ident)
    # Rivalries are deliberately NOT built here: the roster engine fuzzy-matches every
    # stored lobby roster and is far too slow for the main profile request. They'll be
    # served by a separate, lazily-fetched endpoint in the second pass.

    peasant = []
    try:
        for _pr in await _db.get_peasant_runs():
            if did and str(_pr.get('discord_id') or '') == did:
                peasant.append({k: _pr.get(k) for k in ('map', 'faction', 'score', 'takedowns',
                                                        'kills', 'deaths', 'kind', 'message_link')})
    except Exception as _pe:
        print(f"[PROFILE] peasant runs error: {_pe}")

    return {
        'name': display or player_name,
        'title': get_player_title(len(bounties)),
        'total_submissions': pbs.get('total_subs', 0),
        'archetype': archetype_label(class_stats, weapon_marks),
        'damage_style': damage_style_label(weapon_marks),
        'titles': [dict(zip(('emoji', 'label'), _split_emoji_label(t))) for t in _titles],
        'classes': classes,
        'mastery': {'threshold': _M, 'virtuoso': _V, 'weapons': mastery},
        'feats': feats,
        'hundred_handed': hh,
        'special_ops': [{'weapon': w, 'emoji': SPECIAL_OPS_EMOJIS.get(w, ''), 'link': l}
                        for w, l in special_ops.items()],
        'placements': [{'board': b, 'place': p, 'emoji': e, 'lead': g,
                        'url': _board_url.get(b, ''), 'featured': b in (_featured or [])}
                       for p, b, e, g in placements],
        'personal_bests': pbs,
        'legendary_games': [{k: g.get(k) for k in ('feat', 'emoji', 'td', 'k', 'map',
                                                    'weapon', 'score', 'link')}
                            for g in legendary],
        'bounties': [{'name': b, 'place': p, 'emoji': e} for b, p, e in bounties],
        'lobby': lobby,
        'career': _prof.career_stats(rows),
        'percentiles': _prof.lounge_percentiles(subs, key, ident),
        'weapon_usage': _prof.weapon_usage(rows),
        'maps': _prof.map_records(rows),
        'recent': _prof.recent_form(rows, 15),
        'activity': _prof.activity(rows),
        'chivgamis': _prof.player_chivgamis(subs, key, ident),
        'peasant_runs': peasant,
    }


async def build_rivals_payload(discord_id, subs=None):
    """Web profile rivals (lazy-loaded, separate from build_profile_payload because the
    roster engine is slow). Goes through rivalry_service, like every rivalry caller.
    Names + counts only: the engine's keys are discord ids and are dropped here."""
    from utils.rivalry_service import rivalries_for
    rv = await rivalries_for(str(discord_id), subs) or {}

    def _pub(e, *fields):
        return {f: e.get(f) for f in ('name',) + fields} if e else None
    return {
        'nemesis': _pub(rv.get('nemesis'), 'meetings', 'my_td', 'my_k', 'their_td', 'their_k'),
        'ally': _pub(rv.get('ally'), 'matches'),
        'foes': [_pub(e, 'meetings', 'my_td', 'my_k', 'their_td', 'their_k')
                 for e in (rv.get('foes') or [])[:6]],
        'allies': [_pub(e, 'matches') for e in (rv.get('allies') or [])[:6]],
    }


async def build_registry_messages(player_name, discord_id, cached_data=None, guild=None):
    """Build list of message strings for a player's registry card (one per class + header)."""
    class_stats, weapon_marks = await calculate_registry_stats(discord_id, cached_data)

    def _class_total_marks(cd):
        return sum(wd.get('marks', 0)
                   for sd in (cd.get('subclasses') or {}).values()
                   for wd in (sd.get('weapons') or {}).values())
    bounties_done = await get_bounty_completions_for_player(discord_id, cached_data)
    player_title = get_player_title(len(bounties_done))
    mastered = await get_mastered_weapons_for_player(discord_id, cached_data)
    named_feats, feat_submissions, board_counts, flawless_pb_link = await get_feats_for_player(discord_id, cached_data)
    await _apply_hhanded_role(named_feats, guild, discord_id)
    special_ops = await get_special_ops_for_player(discord_id, cached_data)
    try:
        _featured = await _db.get_card_featured_boards(discord_id)
    except Exception:
        _featured = []
    best_placements = await get_best_placements_for_player(
        discord_id, cached_data=cached_data, featured=_featured or None)
    personal_bests = await get_personal_bests(discord_id, cached_data)
    lobby_stats = await get_lobby_stats_for_player(discord_id, cached_data)

    try:
        from cogs.favourites import calculate_butler_stats  # lazy to avoid circular
        butler_stats = await calculate_butler_stats()
        butler_titles = await get_butler_titles_for_player(discord_id, butler_stats, cached_data)
    except Exception:
        butler_titles = []

    messages = []

    # --- Message 1: Header card ---
    lines = []
    # Italic subtitle at the very top: their all-time submission count (a quiet vanity
    # line). Discord markdown can't right-align, so it rides the title line.
    _tsub = personal_bests.get('total_subs', 0)
    _tsub_tag = f" · {_tsub} total submissions" if _tsub else ""
    lines.append(f"*{player_title}{_tsub_tag}*")
    # Archetype is its own labelled section (like Titles) so it reads as the
    # Archetype system rather than floating loose above the badges.
    _arch = archetype_label(class_stats, weapon_marks)
    _dmg = damage_style_label(weapon_marks)
    if _arch or _dmg:
        _val = f"**{_arch}** · {_dmg}" if (_arch and _dmg) else f"**{_arch or _dmg}**"
        lines.append("")
        lines.append("**🎭 Archetype**")
        lines.append(_val)
    lines.append("")
    lines.append("**Titles:**")
    for cls, cdata in sorted(class_stats.items(), key=lambda kv: -_class_total_marks(kv[1])):
        cls_emoji = CLASS_RANK_EMOJIS.get(cdata['rank'], '')
        lines.append(f"• {cls}: {cls_emoji} — {cdata['rank']}")
    # The all-time titles (Grand Marshal / Weapons Master / Campaign Master) sit
    # under the same Titles heading, separated by a blank line so they read as
    # their own group — only shown when the player actually holds one.
    if butler_titles:
        lines.append("")
        for t in butler_titles:
            lines.append(f"• {t}")
    lines.append("")

    if bounties_done:
        lines.append("**Bounties Completed:**")
        for b, placement, emoji in bounties_done:
            placement_str = f" **#{placement}**" if placement else ""
            prefix = f"{emoji} " if emoji else ""
            lines.append(f"• {prefix}{b}{placement_str}")
        lines.append("")

    # Board deep-links for placements / feats / mastery. Guarded: without a guild
    # we fall back to plain text. One records fetch, reused across sections.
    _board_url = await _board_url_map(guild)

    # Feats of Legend rendering lives in _feats_of_legend_lines (shared with /stats)
    _fol_lines = _feats_of_legend_lines(named_feats, feat_submissions, board_counts, flawless_pb_link, board_url=_board_url)
    if _fol_lines:
        lines.append("**Feats of Legend:**")
        lines.extend(_fol_lines)
        lines.append("")

    # Legendary Games: a capped, variety-balanced trophy cabinet linking to the actual
    # feat games (best of each feat type first). The ladder above is the counts; this is
    # the games themselves.
    try:
        _legend_lines = await get_legendary_games_for_player(discord_id, cached_data)
    except Exception as _lge:
        print(f"[CARD] legendary games error: {_lge}")
        _legend_lines = []
    if _legend_lines:
        lines.append("**⭐ Legendary Games:**")
        lines.extend(_legend_lines)
        lines.append("")

    if best_placements:
        lines.append("**Best Placements:**")
        for pos, lb_name, emoji, gap in best_placements:
            gap_str = f" (+{gap})" if gap is not None else ""
            _pu = _board_url.get(lb_name)
            _pn = f"[{lb_name}]({_pu})" if _pu else lb_name
            lines.append(f"• {emoji} {_pn} — #{pos}{gap_str}")
        lines.append("")

    if personal_bests['kills'] > 0 or personal_bests['td'] > 0:
        lines.append("**Personal Bests:**")
        # Link each PB to the game that set it (like Best Placements), when we know it.
        def _pbl(txt, link):
            return f"[{txt}]({link})" if link else f"{txt}"
        if personal_bests['kills'] > 0:
            lines.append(f"• <a:topkill:1360314538364240024> Kills — **{_pbl(personal_bests['kills'], personal_bests.get('kills_link'))}**")
        if personal_bests.get('hundos', 0) > 0:
            lines.append(f"• <a:100kill:1361412390339608686> Hundos dropped — **{personal_bests['hundos']}** (career 100+ kill games)")
        if personal_bests['td'] > 0:
            lines.append(f"• <a:200tkd:1363648828414230538> Takedowns — **{_pbl(personal_bests['td'], personal_bests.get('td_link'))}**")
        if personal_bests.get('warlord', 0) > 0:
            _wv = f"{personal_bests['warlord']:.0f}%"
            lines.append(f"• {config.TITLE_EMOJIS['Warlord']} Warlord — **{_pbl(_wv, personal_bests.get('warlord_link'))}**")
        if personal_bests.get('executioner', 0) > 0:
            _ev = f"{personal_bests['executioner']:.0f}%"
            lines.append(f"• {config.TITLE_EMOJIS['Lethality']} Kill Share — **{_pbl(_ev, personal_bests.get('executioner_link'))}**")
        # Best lethality vs the lounge average on the SAME weapon (kills/TD conversion).
        if personal_bests.get('lethality', 0) > 0:
            _lw = personal_bests.get('lethality_weapon')
            _cmp = ''
            if _lw:
                try:
                    _lavg, _ln = await _db.get_weapon_avg_lethality(_lw)
                    if _lavg:
                        _ld = personal_bests['lethality'] - _lavg
                        _cmp = f" on {_lw} · lounge avg {_lavg:.0f}% ({'+' if _ld >= 0 else ''}{_ld:.0f})"
                    else:
                        _cmp = f" on {_lw}"
                except Exception:
                    _cmp = f" on {_lw}"
            _lv = f"{personal_bests['lethality']:.0f}%"
            lines.append(f"• <a:mostlethal:1520490418817601658> Best Lethality — **{_pbl(_lv, personal_bests.get('lethality_link'))}**{_cmp}")
        lines.append("")

    lines.append("**Weapon Mastery:**")
    _MASTER = config.MASTERY_THRESHOLD
    _VIRT = config.VIRTUOSO_THRESHOLD
    _counts = mastered if isinstance(mastered, dict) else {w: _MASTER for w in (mastered or [])}
    _done = sorted(((w, c) for w, c in _counts.items() if c >= _MASTER), key=lambda t: -t[1])
    if _done:
        for w, c in _done:
            _wu = _board_url.get(w)
            _wl = f"[{w}]({_wu})" if _wu else w
            if c >= _VIRT:
                _vemoji = config.VIRTUOSO_WEAPON_EMOJIS.get(w, getattr(config, "VIRTUOSO_DEFAULT_EMOJI", "💎"))
                lines.append(f"• {_vemoji} **{_wl}** ×{c} — *Virtuoso*")
            else:
                _me = getattr(config, "MASTERY_WEAPON_EMOJIS", {}).get(w, "👑")
                lines.append(f"• {_me} {_wl} ×{c}")
    else:
        lines.append("• None yet")
    # Progress toward the next mastery (closest weapon still under the threshold).
    _near = sorted(((w, c) for w, c in _counts.items() if c < _MASTER), key=lambda t: -t[1])
    if _near:
        _w, _c = _near[0]
        lines.append(f"• *Closest: {_w} — {_c}/{_MASTER}*")
    lines.append("")

    if special_ops:
        lines.append(f"<:special_ops:1361410852686921788> **Special Ops**")
        for w, link in special_ops.items():
            emoji = SPECIAL_OPS_EMOJIS.get(w, '')
            lines.append(f"• {emoji} {w} —[Link]({link})" if link else f"• {emoji} {w}")

    # ── Recent match history (last 5), at the end of the header card, just
    # before the per-class sections. ──
    _recent = []
    try:
        _rg_src = (cached_data or {}).get('submissions')
        if _rg_src:
            _mine = [r for r in _rg_src if len(r) > 9 and (r[2] or '').strip() == str(discord_id)]
            _mine = list(reversed(_mine))  # get_all_submissions is oldest-first
        else:
            _mine = await _db.get_submissions_by_player(discord_id, limit=15)  # newest-first
        for _r in _mine:
            if 'Resubmit' in ((_r[11] or '') if len(_r) > 11 else ''):
                continue
            _w = (_r[3] or '').strip()
            if not _w:
                continue
            _c = (_r[4] or '').strip(); _m = (_r[5] or '').strip()
            _td = (_r[7] or '?').strip(); _k = (_r[8] or '?').strip(); _d = (_r[9] or '?').strip()
            _lnk = (_r[12] or '').strip() if len(_r) > 12 else ''
            _rtxt = f"{_c} \u00b7 {_w} \u00b7 {_m} \u2014 {_td}/{_k}/{_d}"
            _recent.append(f"[{_rtxt}]({_lnk})" if _lnk else _rtxt)
            if len(_recent) >= 5:
                break
    except Exception as _e_rg:
        print(f"[CARD] recent-games error: {_e_rg}")
    if _recent:
        lines.append("")
        lines.append("**Recent games**")
        for _g in _recent:
            lines.append(f"\u2022 {_g}")

    messages.append("\n".join(lines))

    # Combined per-weapon mark totals across ALL subclasses. Shared weapons (Greatsword,
    # Messer, ...) are tracked per class, so one subclass line undersells the weapon — show
    # the true total beside it when a weapon's marks are spread across more than one class,
    # so a per-class "2/5" isn't mistaken for the whole tally (the bug that led to a bad
    # manual mark award).
    _weapon_combined = {}
    for _wk, _wv in (weapon_marks or {}).items():
        _wn = _wk[0] if isinstance(_wk, tuple) else _wk
        _weapon_combined[_wn] = _weapon_combined.get(_wn, 0) + _wv

    # --- Messages 2-5: One per class ---
    for cls, cdata in sorted(class_stats.items(), key=lambda kv: -_class_total_marks(kv[1])):
        cls_emoji = CLASS_RANK_EMOJIS.get(cdata['rank'], '')
        lines = []
        lines.append(f"## {cls}: {cls_emoji} — {cdata['rank']}")
        lines.append("")

        for subclass, sdata in cdata['subclasses'].items():
            sub_emoji = SUBCLASS_RANK_EMOJIS.get(sdata['rank'], '')
            num_weapons = sdata['num_weapons']

            # Subclass meter: tracks weapon rank-ups toward next subclass level-up
            # Each weapon rank-up = 1 subclass mark; meter fills when marks = num_weapons
            subclass_marks = sdata['marks']
            progress_in_current_level = subclass_marks % num_weapons if num_weapons else 0
            meter = '▰' * progress_in_current_level + '▱' * (num_weapons - progress_in_current_level)
            lines.append(f"**{sub_emoji} {subclass}: {sdata['rank']}** `[{meter}]`")

            primary_set = set(_SUBCLASS_PRIMARIES.get(subclass, []))
            def _weapon_line(w, wdata):
                w_emoji = WEAPON_RANK_EMOJIS.get(wdata['rank'], WEAPON_RANK_EMOJIS['Unranked'])
                marks = wdata['marks']
                _, _, next_threshold = get_weapon_rank(marks)
                mark_str = format_weapon_marks(marks)
                progress_str = f"{mark_str}/{next_threshold}" if next_threshold else mark_str
                # Shared-weapon combined total: only when this weapon's marks are split
                # across classes (combined beats this subclass's own count). Keeps the
                # per-class breakdown, just annotates the real per-weapon tally.
                _wc_total = _weapon_combined.get(w, marks)
                _total_suffix = f" ({_wc_total} total)" if (marks > 0 and _wc_total > marks) else ""
                share_parts = []
                if wdata.get('avg_kill_share') is not None:
                    share_parts.append(f"<a:mostlethal:1520490418817601658> {wdata['avg_kill_share']}%")
                if wdata.get('avg_warlord') is not None:
                    share_parts.append(f"<:warlord:1520490364039860347> {wdata['avg_warlord']}%")
                if wdata.get('avg_lethality') is not None:
                    share_parts.append(f"\U0001fa78 {wdata['avg_lethality']}%")
                share_str = (" " + " ".join(share_parts)) if share_parts else ""
                return f"• {w_emoji} {w} — {progress_str}{_total_suffix}{share_str}"

            primaries = sorted(
                [(w, d) for w, d in sdata['weapons'].items() if w in primary_set],
                key=lambda x: -x[1]['marks']
            )
            secondaries = sorted(
                [(w, d) for w, d in sdata['weapons'].items() if w not in primary_set],
                key=lambda x: -x[1]['marks']
            )
            for w, wdata in primaries:
                lines.append(_weapon_line(w, wdata))
            if secondaries:
                lines.append("*Secondary*")
                for w, wdata in secondaries:
                    lines.append(_weapon_line(w, wdata))
            lines.append("")

        messages.append("\n".join(lines))

    return messages

async def get_registry_thread_id(discord_id):
    """Get existing forum thread ID for player, or None."""
    try:
        record = await _db.get_registry_card(str(discord_id))
        if record and len(record) > 2 and record[2]:
            return int(record[2])
    except Exception:
        pass
    return None

async def save_registry_thread_id(discord_id, player_name, thread_id):
    """Save or update the registry thread ID for a player."""
    try:
        await _db.upsert_registry_card(str(discord_id), player_name, str(thread_id))
    except Exception as e:
        print(f"Registry thread ID save error: {e}")


async def update_butlers_archive_row(discord_id, player_name, thread_id, total_marks,
                                      submission_count, last_submission,
                                      weapon_marks_str, class_marks_str):
    """Write snapshot stats into the Players table row for this player."""
    try:
        await _db.update_player_stats(
            discord_id=str(discord_id),
            total_marks=total_marks,
            submission_count=submission_count,
            last_submission_str=str(last_submission) if last_submission else '',
            weapon_marks_str=weapon_marks_str,
            class_marks_str=class_marks_str,
            forum_thread_id=str(thread_id) if thread_id else None,
        )
    except Exception as e:
        nerve_log_error("ButlersArchive", e)
        print(f"update_butlers_archive_row error: {e}")


# ---------------------------------------------------------------------------
# Milestone detection lives in utils.helpers (detect_weapon_milestones /
# build_milestone_message) — dead duplicates were removed from here; the
# submission flow already used the helpers versions.
# ---------------------------------------------------------------------------


async def update_archive_index(guild):
    """Build or update the pinned index post in butlers-archive."""
    try:
        forum = guild.get_channel(REGISTRY_FORUM_CHANNEL_ID)
        if not forum:
            return

        # Build entries from registry_cards table (anyone with a thread)
        registry_rows = await _db.get_all_registry_cards()
        entries = []
        for row in registry_rows:
            if len(row) < 3 or not row[2] or not row[2].strip():
                continue
            player_name = row[1].strip() if len(row) > 1 else ''
            try:
                thread_id = int(row[2].strip())
            except (ValueError, TypeError):
                continue
            if player_name:
                entries.append((player_name, thread_id))

        entries.sort(key=lambda x: x[0].lower())

        # Build per-letter inline fields (3-column grid layout)
        def _make_letter_fields(letter, letter_entries):
            """One inline field per letter, splitting at 1000 chars."""
            links = [f"[{n}](https://discord.com/channels/{guild.id}/{t})" for n, t in letter_entries]
            fields = []
            current_links = []
            for link in links:
                candidate = "\n".join(current_links + [link])
                if len(candidate) > 950:
                    fields.append((letter if not fields else f"{letter} (cont.)", "\n".join(current_links), True))
                    current_links = [link]
                else:
                    current_links.append(link)
            if current_links:
                fields.append((letter if not fields else f"{letter} (cont.)", "\n".join(current_links), True))
            return fields

        embed_fields = []
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            letter_entries = [(n, t) for n, t in entries if n and n[0].upper() == letter]
            if letter_entries:
                embed_fields.extend(_make_letter_fields(letter, letter_entries))
        other = [(n, t) for n, t in entries if not n or n[0].upper() not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ']
        if other:
            embed_fields.extend(_make_letter_fields("#", other))

        # Build embed(s) — max 25 fields per embed
        EMBED_TITLE = "📋 Player Registry Index"
        EMBED_DESC = "Jump to a player's card"
        EMBED_OVERHEAD = len(EMBED_TITLE) + len(EMBED_DESC)
        EMBED_CHAR_LIMIT = 5800

        _BLANK = ("​", "​", True)

        def _pad_to_3(fields):
            """Pad with blank inline fields so every row of 3 is complete — no gaps."""
            remainder = len(fields) % 3
            if remainder:
                fields = fields + [_BLANK] * (3 - remainder)
            return fields

        def _build_embeds(fields):
            embeds = []
            current_fields = []
            current_chars = EMBED_OVERHEAD
            for fname, fval, finline in fields:
                cost = len(fname) + len(fval)
                if current_fields and (current_chars + cost > EMBED_CHAR_LIMIT or len(current_fields) >= 24):
                    padded = _pad_to_3(current_fields)
                    e = discord.Embed(
                        title=EMBED_TITLE,
                        description=EMBED_DESC,
                        colour=discord.Colour.from_str("#2b2d31"),
                    )
                    for fn, fv, fi in padded:
                        e.add_field(name=fn, value=fv, inline=fi)
                    embeds.append(e)
                    current_fields = []
                    current_chars = EMBED_OVERHEAD
                current_fields.append((fname, fval, finline))
                current_chars += cost
            if current_fields:
                padded = _pad_to_3(current_fields)
                e = discord.Embed(
                    title=EMBED_TITLE,
                    description=EMBED_DESC,
                    colour=discord.Colour.from_str("#2b2d31"),
                )
                for fn, fv, fi in padded:
                    e.add_field(name=fn, value=fv, inline=fi)
                embeds.append(e)
            return embeds

        embeds = _build_embeds(embed_fields)
        content = None  # using embeds instead of text

        # Find existing index thread by searching Discord directly
        existing_thread_id = None
        for t in forum.threads:
            if t.name == "📋 Player Index":
                existing_thread_id = t.id
                break
        if not existing_thread_id:
            async for t in forum.archived_threads(limit=None):
                if t.name == "📋 Player Index":
                    existing_thread_id = t.id
                    break

        if existing_thread_id:
            try:
                thread = guild.get_thread(existing_thread_id)
                if not thread:
                    thread = await guild.fetch_channel(existing_thread_id)
                msgs = []
                async for msg in thread.history(limit=50, oldest_first=True):
                    msgs.append(msg)
                print(f"Archive index: found {len(msgs)} messages in index thread")
                # Delete all non-starter messages and resend fresh embeds
                for msg in msgs[1:]:
                    try:
                        await msg.delete()
                        await asyncio.sleep(0.3)
                    except Exception:
                        pass
                for embed in embeds:
                    await asyncio.sleep(0.5)
                    await thread.send(embed=embed)
                print("Archive index updated")
                return
            except Exception as e:
                print(f"Index edit error: {e}")
                return  # found thread but failed to update — don't create a duplicate

        # Thread not found at all — create new

        result = await forum.create_thread(name="📋 Player Index", content="**➜ GUIDANCE HERE**")
        await asyncio.sleep(0.5)

        for embed in embeds:
            await asyncio.sleep(0.5)
            await result.thread.send(embed=embed)

        _index_thread_id = result.thread.id

        await asyncio.sleep(0.5)
        readme = (
            "📌 **How Your Registry Card Works**\n\n"
            "Your card is built from your submitted runs. If something looks missing or outdated, run `/refreshcard` to regenerate it.\n\n"
            "**Common reasons data may be missing:**\n"
            "• Your run was never reacted to by a mod — unreacted posts are not logged\n"
            "• You submitted before the bot was tracking that stat\n"
            "• Your name changed since your legacy card was created\n\n"
            "**Legacy data** (pre-bot runs) was imported from the old registry. If your legacy marks are missing or wrong, contact a mod.\n\n"
            "**Special Ops** entries (Knife, Mallet, Fist and Shield) — some are awarded manually, some come from the leaderboards under Feats of War. Contact a mod if yours is missing."
        )
        await result.thread.send(readme)

        print("Archive index created")

    except Exception as e:
        print(f"Archive index error: {e}")


def _chunk_message(msg_text, limit=1900):
    """Split a message into Discord-safe chunks (<= limit chars), breaking on blank lines."""
    if len(msg_text) <= limit:
        return [msg_text]
    chunks = []
    current = ""
    for block in msg_text.split("\n\n"):
        if len(current) + len(block) + 2 > limit:
            if current:
                chunks.append(current.strip())
            current = block
        else:
            current += ("\n\n" if current else "") + block
    if current:
        chunks.append(current.strip())
    return chunks


_bot_ref = None  # set in RegistryCog.__init__; lets module-level card fns raise nerve alerts


async def create_or_update_registry_card(guild, discord_id, player_name, cached_data=None, skip_index=False):
    """Create or update a player's registry card in the butlers-archive forum."""
    import os
    # Display-name override by discord_id (the same map the boards use), so clan tags /
    # messy names stay off the card, e.g. "Ck Massive Σggplant" -> "massive egglant".
    _ov = getattr(config, 'LEADERBOARD_NAME_OVERRIDES', {}) or {}
    player_name = _ov.get(str(discord_id), player_name)
    # No marks -> no card. A roster-wide refresh was spawning blank cards for people
    # who've never submitted. Marks only ever increase, so a 0-mark card is always an
    # erroneous one: skip creation, and delete any blank card that already slipped in.
    try:
        _wm = await calculate_weapon_marks_for_player(discord_id, cached_data)
        _has_marks = any(v for v in (_wm or {}).values())
        if _has_marks:
            _no_marks = False
        else:
            # Zero WEAPON marks isn't the same as "never submitted": Hybrid and
            # Pacifist runs earn no weapon marks but still deserve a card (feats,
            # board placements). Only skip when there are truly no submissions.
            # Targeted, indexed query (limit 1) — NOT the shared cache, which holds
            # every player's rows and would create a card for the whole roster.
            _mine = await _db.get_submissions_by_player(str(discord_id), limit=1)
            _no_marks = not bool(_mine)
    except Exception:
        _no_marks = False
    if _no_marks:
        try:
            _tid = await get_registry_thread_id(discord_id)
            if _tid:
                _th = guild.get_thread(_tid)
                if not _th:
                    try:
                        _th = await guild.fetch_channel(_tid)
                    except Exception:
                        _th = None
                if _th:
                    try:
                        await _th.delete()
                    except Exception:
                        pass
        except Exception:
            pass
        # Clear the stored thread id too — leaving it made blurbs link the
        # player's name to a deleted/never-created thread ("no access" popup)
        try:
            await _db.clear_registry_thread(str(discord_id))
        except Exception as _e_clr:
            print(f"[CARD] stale thread-id clear error: {_e_clr}")
        print(f"Skipping registry card for {player_name} — no marks")
        return
    try:
        await asyncio.wait_for(_registry_lock.acquire(), timeout=60)
    except asyncio.TimeoutError:
        print(f"Registry lock timeout for {player_name} — skipping card update")
        return
    try:
        forum = guild.get_channel(REGISTRY_FORUM_CHANNEL_ID)
        if not forum:
            print(f"Registry forum channel not found: {REGISTRY_FORUM_CHANNEL_ID}")
            return

        messages = await build_registry_messages(player_name, discord_id, cached_data, guild=guild)
        import re as _re2
        # Strip leading "• " bullets — in embed fields they only add indent/width.
        messages = [_re2.sub(r"(?m)^•\s*", "", m or "") for m in messages]
        # Subtitle on the card's first message so the forum preview shows an emoji
        # instead of Discord's "Click to see attachment" fallback.
        _subtitle = "🗂️"
        _CARD_COL = discord.Colour.from_str("#C9A24B")

        def _split_desc(text, limit=4000):
            out, cur = [], ""
            for blk in text.split("\n\n"):
                if cur and len(cur) + len(blk) + 2 > limit:
                    out.append(cur.strip()); cur = blk
                else:
                    cur += ("\n\n" if cur else "") + blk
            if cur.strip():
                out.append(cur.strip())
            return out or [""]

        # --- Header card (messages[0]) -> embed FIELDS (compact stat sections inline) ---
        _INLINE = {"titles", "personal bests", "lobby stats"}
        header_embeds = [discord.Embed(title=player_name, colour=_CARD_COL)]
        _cur_e = header_embeds[0]
        _cur_chars = 0
        _desc_lines = []
        for _blk in (messages[0] if messages else "").split("\n\n"):
            _blk = _blk.strip()
            if not _blk:
                continue
            _first, _, _rest = _blk.partition("\n")
            _m = _re2.search(r"\*\*(.+?)\*\*", _first)
            _body = _rest.strip()
            if _m and _body:
                # field name: strip bold markdown (field names don't render it), keep emoji
                _name = _re2.sub(r"\*\*", "", _first).strip().rstrip(":").strip()[:256] or "\u200b"
                _inline = _name.lower() in _INLINE
                _nm = _name
                while _body:
                    _piece = _body[:1024]
                    if len(_body) > 1024:
                        _cut = _piece.rfind("\n")
                        if _cut > 400:
                            _piece = _body[:_cut]
                    _v = _piece.strip()[:1024] or "\u200b"
                    if len(_cur_e.fields) >= 24 or _cur_chars + len(_nm) + len(_v) > 5200:
                        _cur_e = discord.Embed(colour=_CARD_COL); header_embeds.append(_cur_e); _cur_chars = 0
                    _cur_e.add_field(name=_nm, value=_v, inline=_inline)
                    _cur_chars += len(_nm) + len(_v)
                    _body = _body[len(_piece):].strip()
                    _nm = "\u200b"
            else:
                _desc_lines.append(_blk)
        if _desc_lines:
            header_embeds[0].description = ("\n".join(_desc_lines))[:4096]

        # --- Class breakdowns (messages[1:]) -> one embed each (keeps ## headers + meters) ---
        class_embeds = []
        for _cm in messages[1:]:
            _cm = _cm.strip()
            if not _cm:
                continue
            for _chunk in _split_desc(_cm, 4000):
                class_embeds.append(discord.Embed(colour=_CARD_COL, description=_chunk[:4096]))

        embeds = header_embeds + class_embeds

        # --- Pack embeds into messages (<=~6000 chars, <=10 embeds each) ---
        def _elen(e):
            n = len(e.title or "") + len(e.description or "")
            for f in e.fields:
                n += len(f.name or "") + len(f.value or "")
            return n
        _groups, _g, _glen = [], [], 0
        for _e in embeds:
            _el = _elen(_e)
            if _g and (_glen + _el > 5600 or len(_g) >= 10):
                _groups.append(_g); _g, _glen = [], 0
            _g.append(_e); _glen += _el
        if _g:
            _groups.append(_g)
        if not _groups:
            _groups = [[discord.Embed(title=player_name, colour=_CARD_COL, description="\u200b")]]

        def _sig(embs):
            return [((e.title or ""), (e.description or ""),
                     tuple((f.name, f.value) for f in e.fields)) for e in embs]

        thread_id = await get_registry_thread_id(discord_id)
        if thread_id:
            thread = guild.get_thread(thread_id)
            if not thread:
                try:
                    thread = await guild.fetch_channel(thread_id)
                except Exception:
                    thread = None
            if thread:
                try:
                    # Forum posts auto-archive after inactivity; editing a message in an
                    # archived thread 400s (50083 "Thread is archived") and skipped the
                    # whole card update. Unarchive our own card thread to edit it, then
                    # RE-archive at the end — the short auto-archive is set on purpose to
                    # keep the registry sidebar tidy, so we leave the card collapsed.
                    _was_archived = bool(getattr(thread, 'archived', False))
                    if _was_archived:
                        try:
                            await thread.edit(archived=False)
                        except Exception as _unarch_err:
                            print(f"Registry unarchive failed for {player_name}: {_unarch_err}")
                    _meid = guild.me.id if guild.me else None
                    # Skip system messages (pin notices etc.) — editing/deleting them
                    # 403s (50021) and aborted the whole card update for the player
                    existing = [m async for m in thread.history(limit=50, oldest_first=True)
                                if (_meid is None or m.author.id == _meid) and not m.is_system()]
                    from cogs.leaderboards import _nav_view as _card_nav
                    for i, group in enumerate(_groups):
                        _content = _subtitle if i == 0 else None
                        _is_last = (i == len(_groups) - 1)
                        if i < len(existing):
                            _changed = (_sig(existing[i].embeds) != _sig(group)
                                        or (existing[i].content or None) != (_content or None))
                            # last card message carries the nav row; add it even
                            # when the card content itself is unchanged
                            _needs_nav = _is_last and not existing[i].components
                            _stale_nav = (not _is_last) and bool(existing[i].components)
                            if _changed or _needs_nav or _stale_nav:
                                _kw = {'content': _content, 'embeds': group, 'attachments': []}
                                if _is_last:
                                    _kw['view'] = _card_nav(guild.id, context='card')
                                elif _stale_nav:
                                    _kw['view'] = None
                                await existing[i].edit(**_kw)
                        else:
                            await asyncio.sleep(0.4)
                            if _is_last:
                                await thread.send(content=_content, embeds=group,
                                                  view=_card_nav(guild.id, context='card'))
                            else:
                                await thread.send(content=_content, embeds=group)
                    for extra in existing[len(_groups):]:
                        try:
                            if extra.id == thread.id:
                                await extra.edit(content="\u200b", embeds=[], attachments=[])
                            else:
                                await extra.delete(); await asyncio.sleep(0.3)
                        except Exception:
                            pass
                    if thread.name != player_name:
                        await thread.edit(name=player_name)
                    await save_registry_thread_id(discord_id, player_name, thread.id)
                    # Re-collapse the card if it was archived before, so updating it
                    # doesn't clutter the sidebar (the forum's short auto-archive is
                    # deliberate). Content is now current; the thread just re-archives.
                    if _was_archived:
                        try:
                            await thread.edit(archived=True)
                        except Exception:
                            pass
                    print(f"Registry card updated for {player_name}")
                    if not skip_index:
                        asyncio.create_task(update_archive_index(guild))
                    return
                except Exception as e:
                    print(f"Registry thread edit error for {player_name}: {e}")
                    return

        from cogs.leaderboards import _nav_view as _card_nav2
        if len(_groups) == 1:
            thread_with_msg = await forum.create_thread(
                name=player_name, content=_subtitle, embeds=_groups[0],
                view=_card_nav2(guild.id, context='card'))
            thread = thread_with_msg.thread
        else:
            thread_with_msg = await forum.create_thread(name=player_name, content=_subtitle, embeds=_groups[0])
            thread = thread_with_msg.thread
            for _gi, group in enumerate(_groups[1:], 1):
                await asyncio.sleep(0.4)
                if _gi == len(_groups) - 1:
                    await thread.send(embeds=group, view=_card_nav2(guild.id, context='card'))
                else:
                    await thread.send(embeds=group)
        await save_registry_thread_id(discord_id, player_name, thread.id)
        print(f"Registry card created for {player_name}")
        if not skip_index:
            asyncio.create_task(update_archive_index(guild))

    except Exception as e:
        print(f"Registry card error for {player_name}: {e}")
        try:
            _bi = _bot_ref or (guild._state._get_client() if guild else None)
            if _bi:
                from utils.helpers import nerve_alert
                await nerve_alert(_bi, f"registry card render ({player_name})", e)
        except Exception:
            pass
    finally:
        _registry_lock.release()


def get_classes_for_category(category):
    weapon_list = WEAPONS_2H if category == "2h" else WEAPONS_1H
    result = []
    for cls, weapons in CLASS_WEAPON_MAP.items():
        if any(w in weapon_list for w in weapons):
            result.append(cls)
    return sorted(set(result))

def get_weapons_for_class_and_category(selected_class, category):
    weapon_list = WEAPONS_2H if category == "2h" else WEAPONS_1H
    class_weapons = CLASS_WEAPON_MAP.get(selected_class, [])
    return sorted([w for w in class_weapons if w in weapon_list])

def get_all_weapons_for_class(selected_class):
    """Return all weapons for a subclass regardless of 1H/2H category."""
    class_weapons = CLASS_WEAPON_MAP.get(selected_class, [])
    return sorted([w for w in class_weapons if w not in FEAT_WEAPONS])

# upsert_player and log_submission are now in utils.db as _db.upsert_player / _db.add_submission


async def _process_registry_thread(guild, thread, cached_data=None, player_name=None, discord_id=None):
    """Parse an old registry thread and extract weapon marks and bounty completions."""
    import re
    if player_name is None:
        player_name = thread.name.strip()

    # Read all messages in the thread
    messages = []
    async for msg in thread.history(limit=50, oldest_first=True):
        if msg.content:
            messages.append(msg.content)

    full_text = "\n".join(messages)


    # --- Parse weapon marks ---
    # Actual format:
    #   Subclass header: "### :veteran2: Devastator: Veteran [■□□□□□]"
    #   Weapon line:     "- :level6_15: Battle Axe: [✦✦✦✦✧]"
    #   level emoji format: :levelTIER_THRESHOLD: where THRESHOLD = marks at start of current tier
    legacy_marks = {}
    current_subclass = None

    for line in full_text.split("\n"):
        line = line.strip()

        # Detect subclass header: contains a known subclass name followed by colon and a rank
        matched_subclass = None
        for subclass in REGISTRY_WEAPON_MAP.keys():
            if re.search(rf'\b{re.escape(subclass)}:\s*(?:Novice|' + '|'.join(SUBCLASS_RANKS) + r')\b', line):
                matched_subclass = subclass
                break
        if matched_subclass:
            current_subclass = matched_subclass
            continue

        if not current_subclass:
            continue

        # Detect weapon line: "- :levelTIER_THRESHOLD: WeaponName: [✦✧...]"
        level_match = re.search(r':level\d+_(\d+):', line)
        bracket_match = re.search(r'\[([✦✧]+)\]', line)

        if not (level_match and bracket_match):
            continue

        threshold = int(level_match.group(1))
        filled = bracket_match.group(1).count('✦')
        total_marks = threshold + filled

        # Extract weapon name between level emoji and bracket
        name_match = re.search(r':level\d+_\d+:\s*(.+?):\s*\[', line)
        if not name_match:
            continue

        weapon_raw = name_match.group(1).strip()
        # Strip any leading discord emoji from weapon name
        weapon_raw = re.sub(r'^(<[^>]+>|[\U0001F000-\U0010FFFF])\s*', '', weapon_raw).strip()

        if total_marks == 0:
            continue

        for w in REGISTRY_WEAPON_MAP.get(current_subclass, []):
            if w.lower() in weapon_raw.lower() or weapon_raw.lower() in w.lower():
                key = (w, current_subclass)
                legacy_marks[key] = max(legacy_marks.get(key, 0), total_marks)
                break

    if not legacy_marks:
        print(f"No legacy marks found for {player_name}, skipping")
        return

    # --- Parse legacy bounty completions ---
    KNOWN_SECTIONS = ["Feats of Legend", "Weapon Mastery", "Mastered Weapons", "Special Ops", "Titles:", "Vanguard:", "Knight:", "Footman:", "Archer:", "Marksman:"]
    legacy_bounties = []
    in_bounties_section = False
    for line in full_text.split("\n"):
        line = line.strip()
        if "Bounties Completed" in line:
            in_bounties_section = True
            continue
        if in_bounties_section:
            # Stop at any known next section
            if any(s in line for s in KNOWN_SECTIONS):
                in_bounties_section = False
                continue
            if not line:
                continue
            if line.startswith("•") or line.startswith("*") or line.startswith("-"):
                bounty_line = re.sub(r'^[•*\-]\s*', '', line).strip()
                # Skip weapon lines (contain bracket pattern like [✦✧] or emoji patterns)
                if not bounty_line or bounty_line.lower() == "none":
                    continue
                if re.search(r'\[.*\]|:level\d+', bounty_line):
                    continue
                # Extract placement if present (#1, #2 etc)
                placement_match = re.search(r'#(\d+)', bounty_line)
                placement = int(placement_match.group(1)) if placement_match else None
                bounty_name = re.sub(r'\s*#\d+\s*$', '', bounty_line).strip()
                # Remove any trailing emoji/discord formatting
                bounty_name = re.sub(r'<[^>]+>', '', bounty_name).strip()
                if bounty_name:
                    legacy_bounties.append((bounty_name, placement))

    # --- Parse legacy feats of legend ---
    legacy_feats = []
    in_feats_section = False
    FEAT_STOP_SECTIONS = ["Weapon Mastery", "Mastered Weapons", "Special Ops", "Bounties Completed", "Titles:", "Vanguard:", "Knight:", "Footman:", "Archer:", "Marksman:"]
    for line in full_text.split("\n"):
        line = line.strip()
        if "Feats of Legend" in line:
            in_feats_section = True
            continue
        if in_feats_section:
            if any(s in line for s in FEAT_STOP_SECTIONS):
                in_feats_section = False
                continue
            if not line:
                continue
            if line.startswith("•") or line.startswith("*") or line.startswith("-"):
                feat_line = re.sub(r'^[•*\-]\s*', '', line).strip()
                if not feat_line or feat_line.lower() == "none":
                    continue
                # Extract link
                link_match = re.search(r'\[.*?\]\((https?://[^\)]+)\)', feat_line)
                link = link_match.group(1) if link_match else ''
                # Extract emoji string (custom discord emojis + unicode emojis before the dash/link)
                emoji_part = re.split(r'—|\[', feat_line)[0].strip()
                # Keep only discord custom emoji tags and unicode emoji
                emojis = ''.join(re.findall(r'<a?:[^>]+>|[\U0001F000-\U0010FFFF]', emoji_part))
                if emojis:
                    legacy_feats.append((emojis, link))

    await _save_legacy_marks(player_name, guild, legacy_marks)
    await asyncio.sleep(1)

    # Save legacy bounties
    if legacy_bounties:
        await _save_legacy_bounties(player_name, legacy_bounties)
        await asyncio.sleep(1)

    # Save legacy feats
    if legacy_feats:
        await _save_legacy_feats(player_name, legacy_feats)
        await asyncio.sleep(1)

    # Use passed discord_id, or fall back to name lookup
    if discord_id is None:
        player_rows_data = (cached_data or {}).get('players') or await _db.get_all_players()
        for row in player_rows_data:
            if len(row) > 1 and row[1].strip().lower() == player_name.lower():
                try:
                    discord_id = int(row[0].strip())
                except ValueError:
                    pass
                break

    if discord_id:
        await create_or_update_registry_card(guild, discord_id, player_name, cached_data, skip_index=True)
        print(f"Registry card created for {player_name} (discord_id={discord_id})")
    else:
        print(f"No Discord ID found for {player_name}, skipping card creation")


async def _save_legacy_marks(player_name, guild, legacy_marks):
    """Save legacy weapon marks to LegacyMarks DB, avoiding duplicates."""
    try:
        existing = await _db.get_legacy_marks_for_player(player_name)
        existing_keys = {(r[0].strip(), r[1].strip()) for r in existing if len(r) >= 2}
        for (weapon, subclass), marks in legacy_marks.items():
            key = (player_name, weapon)
            if key not in existing_keys:
                await _db.add_legacy_mark(player_name, weapon, subclass, marks)
    except Exception as e:
        print(f"Legacy marks save error for {player_name}: {e}")


async def _save_legacy_bounties(player_name, legacy_bounties):
    """Save legacy bounty completions to LegacyBounties DB, avoiding duplicates."""
    try:
        existing = await _db.get_legacy_bounties_for_player(player_name)
        existing_keys = {(r[0].strip(), r[1].strip()) for r in existing if len(r) >= 2}
        for bounty_name, placement in legacy_bounties:
            import re as _re
            clean_name = _re.sub(r'<[^>]+>', '', bounty_name)
            clean_name = _re.sub(r'\*+', '', clean_name)
            clean_name = _re.sub(r'#\d+', '', clean_name)
            clean_name = _re.sub(r'[\U00010000-\U0010ffff]', '', clean_name)
            clean_name = clean_name.strip()
            if not clean_name:
                continue
            key = (player_name, clean_name)
            if key not in existing_keys:
                await _db.add_legacy_bounty(player_name, clean_name, placement or '')
    except Exception as e:
        print(f"Legacy bounties save error for {player_name}: {e}")


async def _save_legacy_feats(player_name, legacy_feats):
    """Save legacy feats of legend to LegacyFeats DB, avoiding duplicates."""
    try:
        existing = await _db.get_legacy_feats_for_player(player_name)
        existing_keys = {(r[0].strip(), r[2].strip()) for r in existing if len(r) >= 3}
        for emojis, link in legacy_feats:
            key = (player_name, link)
            if key not in existing_keys:
                await _db.add_legacy_feat(player_name, emojis, link)
    except Exception as e:
        print(f"Legacy feats save error for {player_name}: {e}")



class _PinPlacementsSelect(discord.ui.Select):
    """Multi-select of a player's board placements; saving pins them to their card."""
    def __init__(self, uid, all_placements, current):
        self.uid = uid
        _cur = set(current or [])
        opts = []
        for pos, lb, _emoji, gap in all_placements[:25]:
            _desc = (f"#{pos}" + (f" (+{gap})" if gap else ""))[:100]
            opts.append(discord.SelectOption(label=lb[:100], value=lb[:100],
                                             description=_desc, default=(lb in _cur)))
        super().__init__(placeholder="Placements to feature (pick any; none = automatic)…",
                         min_values=0, max_values=len(opts), options=opts)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        chosen = list(self.values)
        try:
            await _db.set_card_featured_boards(str(self.uid), chosen)
            _m = interaction.guild.get_member(self.uid) if interaction.guild else None
            _name = _m.display_name if _m else interaction.user.display_name
            await create_or_update_registry_card(interaction.guild, self.uid, _name)
        except Exception as _ce:
            print(f"[CARD] pin refresh error: {_ce}")
            await interaction.followup.send(f"Saved, but the card refresh hiccuped: {_ce}", ephemeral=True)
            return
        if chosen:
            await interaction.followup.send(
                f"Pinned {len(chosen)} placement(s) to your card.", ephemeral=True)
        else:
            await interaction.followup.send(
                "Cleared your pins — your card is back to the automatic top placements.", ephemeral=True)


class _PinPlacementsView(discord.ui.View):
    def __init__(self, uid, all_placements, current):
        super().__init__(timeout=180)
        self.add_item(_PinPlacementsSelect(uid, all_placements, current))


class RegistryCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        global _bot_ref
        _bot_ref = bot
        # USER context menu — a separate pool from the 100 slash-command cap, so it
        # costs no slot. Right-click any player -> pin the Best Placements shown on
        # YOUR OWN card (the right-clicked target is ignored; it always edits yours).
        self._pin_ctx = app_commands.ContextMenu(
            name="Pin Card Placements", callback=self._pin_placements_ctx)
        self.bot.tree.add_command(self._pin_ctx)

    async def cog_unload(self):
        self.bot.tree.remove_command(self._pin_ctx.name, type=self._pin_ctx.type)

    async def _pin_placements_ctx(self, interaction: discord.Interaction, member: discord.Member):
        """Customize the INVOKER's own card placements (target member ignored)."""
        await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        try:
            all_p = await get_best_placements_for_player(uid, top_n=None)
        except Exception as _pe:
            await interaction.followup.send(f"Couldn't load your placements: {_pe}", ephemeral=True)
            return
        if not all_p:
            await interaction.followup.send(
                "You have no board placements to pin yet — land on a board first.", ephemeral=True)
            return
        current = await _db.get_card_featured_boards(str(uid))
        await interaction.followup.send(
            "Pick which placements to feature on **your** card. They show in the order Discord "
            "lists them; choose none and save to go back to the automatic top placements.",
            view=_PinPlacementsView(uid, all_p, current), ephemeral=True)

    @app_commands.command(name="create_card", description="Create or refresh a player's registry card (admin only).")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(member="The player to create/refresh a card for")
    async def create_card(self, interaction: discord.Interaction, member: discord.Member):
        await interaction.response.defer(ephemeral=True)
        try:
            await create_or_update_registry_card(interaction.guild, member.id, member.display_name)
            await interaction.followup.send(f"Registry card created/updated for {member.display_name}.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"Error: {e}", ephemeral=True)

    @app_commands.command(name="refreshcard", description="Refresh your registry card (mods can target another player).")
    @app_commands.describe(player="(Mods only) refresh someone else's card instead of your own.")
    # Cooldown keys on the CARD being refreshed (the target player), not the invoker —
    # so a mod refreshing their own card doesn't lock them out of refreshing someone
    # else's. Same-card spam is still rate-limited.
    @discord.app_commands.checks.cooldown(
        1, 300,
        key=lambda i: (getattr(i.namespace, 'player', None).id
                       if getattr(i.namespace, 'player', None) else i.user.id))
    async def refresh_card(self, interaction: discord.Interaction, player: discord.Member = None):
        await interaction.response.defer(ephemeral=True)
        try:
            # Targeting another player is mod-only; refreshing your own is open.
            target = player or interaction.user
            if player is not None and player.id != interaction.user.id:
                if not is_mod(interaction):
                    await interaction.followup.send("Only mods can refresh another player's card.", ephemeral=True)
                    return

            discord_id_str = str(target.id)

            # Gate on whether the player has actually SUBMITTED runs, not on a
            # players-table row. The card is derived from submissions, and a
            # players row can be missing/mismatched (e.g. a rename or a card that
            # never got a row written). Checking get_all_players here made
            # /refreshcard silently bail for people who had runs but no row, while
            # the admin /create_card (which has no such guard) worked fine.
            # create_or_update_registry_card does its own no-submissions cleanup,
            # so this is just for a friendly early message.
            _mine = await _db.get_submissions_by_player(discord_id_str, limit=1)
            if not _mine:
                who = "You have" if target.id == interaction.user.id else f"{target.display_name} has"
                await interaction.followup.send(f"No card on file. {who} to submit a run first.", ephemeral=True)
                return

            await create_or_update_registry_card(interaction.guild, target.id, target.display_name)
            _who = "Registry card updated." if target.id == interaction.user.id else f"Registry card updated for {target.display_name}."
            await interaction.followup.send(_who, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"Error: {e}", ephemeral=True)

    @app_commands.command(name="versus", description="Your head-to-head history with another player — shared lobbies and typical output.")
    @app_commands.describe(player="The player to compare yourself against.")
    async def versus(self, interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer()
        if player.id == interaction.user.id:
            await interaction.followup.send("Pick someone other than yourself.", ephemeral=True)
            return
        try:
            from utils import rivalry_service as _rivsvc
            subs = await _db.get_all_submissions()
            me_id, foe_id = str(interaction.user.id), str(player.id)
            h = await _rivsvc.head_to_head_for(me_id, foe_id, subs)
            _me = interaction.user.display_name
            _foe = player.display_name
            if not h:
                await interaction.followup.send(
                    f"You and **{_foe}** have never shared a logged lobby — no history to speak of. Yet.")
                return

            _mt = f"{h['meetings']} shared lobb{'y' if h['meetings'] == 1 else 'ies'}"
            _side = []
            if h['opponents']:
                _side.append(f"{h['opponents']} as opponents")
            if h['same_team']:
                _side.append(f"{h['same_team']} as teammates")
            _side_str = (" — " + ", ".join(_side)) if _side else ""

            emb = discord.Embed(
                title=f"⚔️  {_me}  vs  {_foe}",
                colour=discord.Colour.from_str("#C9A24B"),
                description=(f"{_mt}{_side_str}."
                            + (f" Last met {h['last_met']}." if h.get('last_met') else "")))
            # Comparative averages across the SHARED games (apples-to-apples).
            emb.add_field(
                name="Typical output when you meet",
                value=(f"`{_me[:16]:<16}` {h['a_td']} TD · {h['a_k']} K\n"
                       f"`{_foe[:16]:<16}` {h['b_td']} TD · {h['b_k']} K"),
                inline=False)
            _bigger_td = _me if h['a_td'] > h['b_td'] else (_foe if h['b_td'] > h['a_td'] else None)
            if _bigger_td:
                emb.add_field(name="Who shows up bigger",
                              value=f"**{_bigger_td}** tends to post more takedowns in these lobbies.",
                              inline=False)
            if h.get('maps'):
                _mp = " · ".join(f"{m} ({n})" for m, n in list(h['maps'].items())[:5])
                emb.add_field(name="Where you cross paths", value=_mp, inline=False)
            emb.set_footer(text="Shared-lobby history — no win/loss (a scoreboard is a snapshot, not a result).")
            await interaction.followup.send(embed=emb)
        except Exception as e:
            await interaction.followup.send(f"Couldn't build the head-to-head: {e}", ephemeral=True)

    @app_commands.command(name="next", description="Your nearest goal on each track: next rank, mastery, and Hundred-Handed.")
    @app_commands.describe(player="(Optional) look up someone else's goals instead of your own.")
    async def next_goal_cmd(self, interaction: discord.Interaction, player: discord.Member = None):
        await interaction.response.defer()
        target = player or interaction.user
        try:
            from utils.goals import next_goals
            from cogs.leaderboards import _HH_PRIMARIES, HH_TOTAL
            _id = str(target.id)
            _name = target.display_name
            # Flatten marks per weapon (summed across subclasses) for rank/mastery.
            _marks = await calculate_weapon_marks_for_player(target.id)
            flat = {}
            for k, v in (_marks or {}).items():
                w = k[0] if isinstance(k, tuple) else k
                if w and w not in ('Other', 'Multiple Weapons', 'Hybrid'):
                    flat[w] = flat.get(w, 0) + v
            # Hundred-Handed gaps (PRIMARY combos only).
            _req = {(sc, w) for sc, ws in _HH_PRIMARIES.items() for w in ws}
            _done = await _db.get_hh_done_combos(_id, _name) & _req
            _missing = _req - _done
            g = next_goals(
                flat, _missing,
                mastery_threshold=config.MASTERY_THRESHOLD,
                virtuoso_threshold=config.VIRTUOSO_THRESHOLD,
                rank_thresholds=config.WEAPON_RANK_THRESHOLDS,
                hh_total=HH_TOTAL)

            _who = "You have" if target.id == interaction.user.id else f"**{_name}** has"
            if not g['nearest']:
                await interaction.followup.send(f"{_who} no logged runs yet — submit a few and goals will appear.")
                return

            emb = discord.Embed(
                title=f"🎯  What's next for {_name}",
                colour=discord.Colour.from_str("#C9A24B"),
                description=f"**Closest:** {g['nearest']['label']}.")
            if g['rank_up']:
                emb.add_field(name="⚔️ Next rank", value=g['rank_up']['label'], inline=False)
            if g['mastery']:
                emb.add_field(name="👑 Mastery", value=g['mastery']['label'], inline=False)
            if g['hundred_handed']:
                hh = g['hundred_handed']
                _cw = ", ".join(hh['closest_weapons'][:4])
                _prog = f" ({hh['done']}/{hh['total']})" if hh.get('total') else ""
                emb.add_field(
                    name="🖐️ Hundred-Handed",
                    value=(f"{hh['label']}{_prog}. Closest subclass: **{hh['closest_subclass']}** "
                           f"(owe: {_cw})."),
                    inline=False)
            await interaction.followup.send(embed=emb)
        except Exception as e:
            await interaction.followup.send(f"Couldn't chart your goals: {e}", ephemeral=True)

    @app_commands.command(name="update_index", description="Rebuild an index thread in a forum (admin only).")
    @app_commands.describe(forum="Which forum to rebuild the index for (omit for all)")
    @app_commands.choices(forum=[
        discord.app_commands.Choice(name="all",             value="all"),
        discord.app_commands.Choice(name="butlers-archive", value="archive"),
        discord.app_commands.Choice(name="map-records",     value="map_records"),
        discord.app_commands.Choice(name="2h-weapons",      value="weapons_2h"),
        discord.app_commands.Choice(name="1h-weapons",      value="weapons_1h"),
        discord.app_commands.Choice(name="feats-of-war",    value="feats"),
        discord.app_commands.Choice(name="bounty-cards",    value="bounty_cards"),
    ])
    @app_commands.checks.has_permissions(administrator=True)
    async def update_index(self, interaction: discord.Interaction, forum: str = "all"):
        await interaction.response.defer(ephemeral=True)

        # Build blurbs
        weapons_blurb = (
            "**What qualifies?** Your highest kill count with a given weapon on a single submitted run. "
            "VIP map submissions do not count toward weapon high scores."
        )
        map_blurb = (
            "**What qualifies?** Your highest raw takedown count on a single submitted run for each map."
        )

        # Bounty blurb — pull active bounty weapons dynamically
        bounty_blurb = "**What is this?** A roughly monthly community challenge. Only specific weapons count for each bounty."
        # Each bounty gets its OWN ledger forum (stored on the bounty row), so the
        # index has to follow the active bounty rather than the static config id,
        # or it keeps rebuilding the previous bounty's forum.
        bounty_forum_id = BOUNTY_CARDS_FORUM_ID
        try:
            from cogs.bounty import get_active_bounty
            active_bounty = await get_active_bounty()
            if active_bounty:
                bounty_forum_id = active_bounty.get('forum_channel_id') or BOUNTY_CARDS_FORUM_ID
                weapon_list = ', '.join(active_bounty['weapons'].keys())
                bounty_blurb = (
                    f"[{active_bounty['title']}](https://discord.com/channels/{interaction.guild.id}/{active_bounty['channel_id']})\n\n"
                    f"A monthly bounty where select weapons qualify toward completion. Submit the required number of runs per weapon to complete the bounty. Often comes with a bonus challenge.\n\n"
                    f"**Weapons & Requirements:**\n" +
                    "\n".join(f"▸ {w}: {d['total']} runs" for w, d in active_bounty['weapons'].items())
                )
        except Exception as e:
            print(f"Bounty blurb fetch error: {e}")

        from cogs.leaderboards import update_leaderboard_index
        LEADERBOARD_FORUMS = {
            "map_records":  (MAP_RECORDS_FORUM_ID,  "Map Records",  map_blurb),
            "weapons_2h":   (WEAPONS_2H_FORUM_ID,   "2H Weapons",   weapons_blurb),
            "weapons_1h":   (WEAPONS_1H_FORUM_ID,   "1H Weapons",   weapons_blurb),
            "feats":        (FEATS_FORUM_ID,         "Feats of War", None),
            "bounty_cards": (bounty_forum_id,        "Bounty Cards", bounty_blurb),
        }
        if forum == "all":
            await update_archive_index(interaction.guild)
            for channel_id, label, blurb in LEADERBOARD_FORUMS.values():
                await update_leaderboard_index(interaction.guild, channel_id, label, blurb)
        elif forum == "archive":
            await update_archive_index(interaction.guild)
        elif forum in LEADERBOARD_FORUMS:
            channel_id, label, blurb = LEADERBOARD_FORUMS[forum]
            await update_leaderboard_index(interaction.guild, channel_id, label, blurb)
        await interaction.followup.send("Index rebuilt.", ephemeral=True)

    # (slash command 'purge_blank_cards' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.checks.has_permissions(administrator=True)
    async def purge_blank_cards(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            forum = interaction.guild.get_channel(REGISTRY_FORUM_CHANNEL_ID)
            if not forum:
                await interaction.followup.send("Could not find butlers-archive channel.", ephemeral=True)
                return

            rows = await _db.get_all_registry_cards()
            deleted = 0
            skipped = 0

            for row in rows:
                if len(row) < 3 or not row[0].strip() or not row[2] or not row[2].strip():
                    continue
                try:
                    discord_id = int(row[0].strip())
                except ValueError:
                    continue
                try:
                    thread_id = int(row[2].strip())
                except (ValueError, TypeError):
                    continue

                weapon_marks = await calculate_weapon_marks_for_player(discord_id)
                if weapon_marks:
                    skipped += 1
                    continue

                # No marks — delete the thread and clear the thread ID
                try:
                    thread = interaction.guild.get_thread(thread_id)
                    if not thread:
                        thread = await interaction.guild.fetch_channel(thread_id)
                    await thread.delete()
                except Exception as e:
                    print(f"Could not delete thread {thread_id}: {e}")

                await _db.upsert_registry_card(row[0], row[1], '')
                deleted += 1
                print(f"Purged blank card for {row[1].strip()} (discord_id={discord_id})")
                await asyncio.sleep(1)

            await interaction.followup.send(
                f"Purge complete — {deleted} blank cards deleted, {skipped} cards kept.",
                ephemeral=True
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"Purge error: {e}", ephemeral=True)

    @app_commands.checks.has_permissions(administrator=True)
    async def rebuild_archive(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            player_rows = await _db.get_all_players()
            if not player_rows:
                await interaction.followup.send("No players found.", ephemeral=True)
                return

            total = 0
            failed = 0

            for row in player_rows:
                if len(row) < 2 or not row[0].strip() or not row[1].strip():
                    continue
                try:
                    discord_id = int(row[0].strip())
                except ValueError:
                    continue
                player_name = row[1].strip()

                try:
                    weapon_marks = await calculate_weapon_marks_for_player(discord_id)
                    if not weapon_marks:
                        print(f"Skipping {player_name} — no marks data")
                        continue
                    await create_or_update_registry_card(interaction.guild, discord_id, player_name, skip_index=True)
                    total += 1
                    print(f"Rebuilt card for {player_name}")
                except Exception as e:
                    failed += 1
                    print(f"Failed to rebuild card for {player_name}: {e}")

                await asyncio.sleep(15)  # avoid rate limits

            await update_archive_index(interaction.guild)
            await interaction.followup.send(
                f"Rebuild complete — {total} cards created/updated, {failed} failed.",
                ephemeral=True
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"Rebuild error: {e}", ephemeral=True)

    # (slash command 'import_single' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(thread_name="Exact thread name in the-registry (e.g. 'Massive Eggplant')")
    async def import_single(self, interaction: discord.Interaction, thread_name: str):
        await interaction.response.defer(ephemeral=True)
        try:
            old_forum = interaction.guild.get_channel(1362435483061195022)
            if not old_forum:
                await interaction.followup.send("Could not find the-registry channel.", ephemeral=True)
                return

            player_rows = await _db.get_all_players()
            id_to_name = {row[0].strip(): row[1].strip() for row in player_rows if len(row) > 1}
            name_to_id = {row[1].strip().lower(): row[0].strip() for row in player_rows if len(row) > 1}

            cached_data = {
                'players': player_rows,
                'submissions': await _db.get_all_submissions(),
                'leaderboard_data': await _db.get_all_leaderboard_data(),
                'bounty_players': await _db.get_all_bounty_players(),
                'bounties': await _db.get_all_bounties(),
            }

            # Find matching thread
            all_threads = list(old_forum.threads)
            async for thread in old_forum.archived_threads(limit=200):
                all_threads.append(thread)

            target = None
            for thread in all_threads:
                if thread.name.strip().lower() == thread_name.strip().lower():
                    target = thread
                    break

            if not target:
                await interaction.followup.send(f"No thread found named '{thread_name}' in the-registry.", ephemeral=True)
                return

            resolved_name = id_to_name.get(name_to_id.get(thread_name.strip().lower(), ''), thread_name.strip())
            discord_id = None
            id_str = name_to_id.get(thread_name.strip().lower())
            if id_str:
                try:
                    discord_id = int(id_str)
                except ValueError:
                    pass

            await _process_registry_thread(interaction.guild, target, cached_data, resolved_name, discord_id)
            await update_archive_index(interaction.guild)
            await interaction.followup.send(f"Import complete for **{resolved_name}**.", ephemeral=True)
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"Error: {e}", ephemeral=True)

    # (slash command 'import_registry' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.checks.has_permissions(administrator=True)
    async def import_registry(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            old_forum = interaction.guild.get_channel(1362435483061195022)  # the-registry
            if not old_forum:
                await interaction.followup.send("Could not find the-registry channel.", ephemeral=True)
                return

            # Name aliases for players who have renamed since their registry thread was created
            NAME_ALIASES = {
                "makeitrainwater": "Rainwater",
                "[legacy] shieldy": "Shieldy",
            }

            # Build name -> discord_id map from Players DB (lowercase for matching)
            player_rows = await _db.get_all_players()
            id_to_name = {row[0].strip(): row[1].strip() for row in player_rows if len(row) > 1}
            name_to_id = {row[1].strip().lower(): row[0].strip() for row in player_rows if len(row) > 1}

            # All registered player names are eligible
            players_eligible = set(name_to_id.keys())

            # Also add anyone with submissions even if not in Players table
            subs = await _db.get_all_submissions()
            for row in subs:
                discord_id = row[2].strip() if len(row) > 2 else ''
                name = row[1].strip().lower() if len(row) > 1 else ''
                if discord_id and name:
                    players_eligible.add(name)

            # Add alias names as eligible
            for alias in NAME_ALIASES:
                players_eligible.add(alias.lower())

            imported = 0
            skipped = 0

            # Pre-load all data once to avoid repeated DB queries during import
            print("Pre-loading data...")
            cached_data = {
                'players': player_rows,
                'submissions': subs,
                'leaderboard_data': await _db.get_all_leaderboard_data(),
                'bounty_players': await _db.get_all_bounty_players(),
                'bounties': await _db.get_all_bounties(),
            }
            await asyncio.sleep(2)

            all_threads = list(old_forum.threads)
            async for thread in old_forum.archived_threads(limit=200):
                all_threads.append(thread)

            processed_names = set()

            for thread in all_threads:
                thread_name = thread.name.strip()
                thread_name_lower = thread_name.lower()

                # Resolve alias to current name if applicable
                resolved_name = NAME_ALIASES.get(thread_name_lower, thread_name)
                resolved_name_lower = resolved_name.lower()

                if resolved_name_lower in players_eligible and resolved_name_lower not in processed_names:
                    processed_names.add(resolved_name_lower)
                    # Look up discord_id from Players sheet by resolved name
                    discord_id = None
                    resolved_id_str = name_to_id.get(resolved_name_lower)
                    if resolved_id_str:
                        try:
                            discord_id = int(resolved_id_str)
                        except ValueError:
                            pass
                    await _process_registry_thread(interaction.guild, thread, cached_data, resolved_name, discord_id)
                    imported += 1
                    await asyncio.sleep(15)
                else:
                    skipped += 1
                    print(f"Skipping thread '{thread_name}' — already processed or not eligible")

            await update_archive_index(interaction.guild)
            await interaction.followup.send(f"Import complete — {imported} cards created, {skipped} skipped (no submissions).", ephemeral=True)
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"Import error: {e}", ephemeral=True)

    @app_commands.command(name="bulk_refresh_cards", description="Refresh all player registry cards in-place (admin only).")
    @app_commands.checks.has_permissions(administrator=True)
    async def bulk_refresh_cards(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            rows = await _db.get_all_players()
            total = 0
            failed = 0
            for row in rows:
                if not row or not row[0].strip():
                    continue
                try:
                    discord_id = int(row[0].strip())
                except ValueError:
                    continue
                player_name = row[1].strip() if len(row) > 1 else str(discord_id)
                try:
                    await create_or_update_registry_card(interaction.guild, discord_id, player_name, skip_index=True)
                    total += 1
                    await asyncio.sleep(1)  # Avoid rate limits
                except Exception as e:
                    print(f"Bulk refresh error for {player_name}: {e}")
                    failed += 1

            # Rebuild index once at the end
            await update_archive_index(interaction.guild)

            msg = f"✅ Bulk refresh complete — {total} cards updated."
            if failed:
                msg += f" {failed} failed (check logs)."
            await interaction.followup.send(msg, ephemeral=True)

        except Exception as e:
            await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)

    # (slash command 'populate_butlers_archive' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.checks.has_permissions(administrator=True)
    async def populate_butlers_archive(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            players = await _db.get_all_players()
            subs = await _db.get_all_submissions()
            ld_rows = await _db.get_all_leaderboard_data()
            cached_data = {'submissions': subs, 'leaderboard_data': ld_rows, 'players': players}
            total = 0
            failed = 0
            for player_row in players:
                if not player_row or not player_row[0].strip():
                    continue
                discord_id_str = player_row[0].strip()
                player_name = player_row[1].strip() if len(player_row) > 1 else discord_id_str
                try:
                    player_subs = [r for r in subs if len(r) > 2 and r[2].strip() == discord_id_str]
                    submission_count = len(player_subs)
                    last_submission = player_subs[-1][0] if player_subs else ""
                    weapon_marks_data = await calculate_weapon_marks_for_player(int(discord_id_str), cached_data=cached_data)
                    # Flatten tuple keys to weapon name only for display
                    flat_marks = {}
                    for k, v in weapon_marks_data.items():
                        w = k[0] if isinstance(k, tuple) else k
                        flat_marks[w] = flat_marks.get(w, 0) + v
                    weapon_marks_str = ", ".join(f"{w}: {int(v)}" for w, v in sorted(flat_marks.items(), key=lambda x: -x[1]) if v > 0) if flat_marks else ""
                    class_counts = {}
                    for r in player_subs:
                        if len(r) > 4:
                            cls = r[4].strip()
                            base = cls.split("(")[0].strip() if "(" in cls else cls
                            class_counts[base] = class_counts.get(base, 0) + 1
                    class_marks_str = ", ".join(f"{c}: {n}" for c, n in sorted(class_counts.items(), key=lambda x: -x[1]))
                    total_marks = sum(flat_marks.values()) if flat_marks else 0
                    # thread_id comes from the players row itself (col 2)
                    thread_id = player_row[2].strip() if len(player_row) > 2 and player_row[2] else None
                    await update_butlers_archive_row(
                        discord_id_str, player_name, thread_id,
                        total_marks, submission_count, last_submission,
                        weapon_marks_str, class_marks_str
                    )
                    total += 1
                    await asyncio.sleep(0.5)
                except Exception as e:
                    print(f"ButlersArchive prepop error for {player_name}: {e}")
                    failed += 1
            msg = f"✅ ButlersArchive populated — {total} players."
            if failed:
                msg += f" {failed} failed (check logs)."
            await interaction.followup.send(msg, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)

    @app_commands.command(name="playerstats", description="Your all-time profile: title, weapon ranks and marks.")
    @app_commands.describe(member="Pick a player with @ — easiest.",
                           player="…or type a name (leave both blank for your own)")
    @app_commands.autocomplete(player=_player_name_ac)
    async def progress_command(self, interaction: discord.Interaction,
                               member: discord.Member = None, player: str = None):
        await interaction.response.defer()

        # ── Resolve player ────────────────────────────────────────────────────────
        all_players = await _db.get_all_players()
        discord_id_str = None
        resolved_name = None

        if member is not None:
            # @-picker path: canonical registry name if we have one, else display name.
            discord_id_str = str(member.id)
            resolved_name = next((row[1].strip() for row in all_players
                                  if row and row[0].strip() == discord_id_str and len(row) > 1),
                                 member.display_name)
        elif player is None:
            discord_id_str = str(interaction.user.id)
            for row in all_players:
                if row and row[0].strip() == discord_id_str:
                    resolved_name = row[1].strip() if len(row) > 1 else interaction.user.display_name
                    break
            if not resolved_name:
                resolved_name = interaction.user.display_name
        else:
            target = player.lower()
            for row in all_players:
                if len(row) > 1 and row[1].strip().lower() == target:
                    discord_id_str = row[0].strip()
                    resolved_name = row[1].strip()
                    break
            if not discord_id_str:
                await interaction.followup.send(f"Player **{player}** not found.", ephemeral=True)
                return

        # ── Weapon rank progress ──────────────────────────────────────────────────
        weapon_marks_data = await calculate_weapon_marks_for_player(int(discord_id_str))
        flat_marks = {}
        for k, v in weapon_marks_data.items():
            w = k[0] if isinstance(k, tuple) else k
            flat_marks[w] = flat_marks.get(w, 0) + v

        weapon_lines = []
        for weapon, marks in sorted(flat_marks.items(), key=lambda x: -x[1]):
            if marks <= 0:
                continue
            rank_name, _, next_thresh = get_weapon_rank(marks)
            rank_emoji = WEAPON_RANK_EMOJIS.get(rank_name, "")
            marks_fmt = format_weapon_marks(marks)
            if next_thresh is None:
                # Iridescent — check prestige
                prestige = sum(1 for t in PRESTIGE_THRESHOLDS if marks >= t)
                next_prestige = next((t for t in PRESTIGE_THRESHOLDS if marks < t), None)
                if next_prestige:
                    delta = next_prestige - marks
                    weapon_lines.append(f"{rank_emoji} **{weapon}** — {marks_fmt} *(+{delta} to ×{prestige + 1})*")
                else:
                    weapon_lines.append(f"{rank_emoji} **{weapon}** — {marks_fmt} *(max prestige)*")
            else:
                delta = next_thresh - marks
                next_rank = next((name for thresh, name in WEAPON_RANK_THRESHOLDS if thresh == next_thresh), "")
                weapon_lines.append(f"{rank_emoji} **{weapon}** — {marks_fmt} *(+{delta} to {next_rank})*")

        # ── Title standings ───────────────────────────────────────────────────────
        ld = await _db.get_all_leaderboard_data()
        from utils.boards import non_weapon_feat_boards, is_kills_board
        SKIP_LB = {"100 Kills", "200 Takedowns"}
        WEAPON_FEAT_BOARDS = {"Mallet", "Knife"}
        # Non-weapon feat boards count toward Grand Marshal but NOT Weapons Master —
        # single source in utils.boards (tested).
        NON_WEAPON_FEAT_BOARDS = non_weapon_feat_boards()

        lb_groups = {}
        for row in ld:
            if len(row) < 4:
                continue
            lb_name = row[0].strip()
            p_name = row[1].strip()
            if lb_name not in lb_groups:
                lb_groups[lb_name] = []
            lb_groups[lb_name].append(p_name)

        player_weapon_boards = 0
        player_map_boards = 0
        player_combined_boards = 0

        holder_weapon = {}   # player -> count
        holder_map = {}
        holder_combined = {}

        for lb_name, players_on_board in lb_groups.items():
            if lb_name in SKIP_LB or is_kills_board(lb_name):
                continue   # Kills companion boards don't count as separate weapon boards
            is_map = " - " in lb_name
            is_non_weapon_feat = lb_name in NON_WEAPON_FEAT_BOARDS
            for i, p in enumerate(players_on_board[:10]):
                if is_map:
                    holder_map[p] = holder_map.get(p, 0) + 1
                    holder_combined[p] = holder_combined.get(p, 0) + 1
                elif is_non_weapon_feat:
                    holder_combined[p] = holder_combined.get(p, 0) + 1
                else:
                    holder_weapon[p] = holder_weapon.get(p, 0) + 1
                    holder_combined[p] = holder_combined.get(p, 0) + 1

        player_weapon_boards = holder_weapon.get(resolved_name, 0)
        player_map_boards = holder_map.get(resolved_name, 0)
        player_combined_boards = holder_combined.get(resolved_name, 0)

        # Current holders
        def breadth_leader(d, min_boards):
            qualified = {p: v for p, v in d.items() if v >= min_boards}
            if not qualified:
                return None, 0
            top = max(qualified, key=lambda p: qualified[p])
            return top, qualified[top]

        gm_holder, gm_count = breadth_leader(holder_combined, 15)
        wm_holder, wm_count = breadth_leader(holder_weapon, 9)
        cm_holder, cm_count = breadth_leader(holder_map, 6)

        # Apex / Frenzied are SEASON (bounty) stats that reset each month — built from
        # this season's 100-Kill / 200-TD runs, not the all-time boards.
        kills_best, td_best = await _season_score_bests()

        # Highest AVERAGE score among players with enough qualifying runs — a
        # single lucky game shouldn't crown anyone.
        _MIN_QUALIFYING_RUNS = 3

        def _avg(scores):
            return round(sum(scores) / len(scores)) if scores else 0

        def _title_holder(best):
            eligible = {p: s for p, s in best.items() if len(s) >= _MIN_QUALIFYING_RUNS}
            if not eligible:
                return None, 0
            holder = max(eligible, key=lambda p: _avg(eligible[p]))
            return holder, _avg(eligible[holder])

        hh_holder, hh_score = _title_holder(kills_best)
        bt_holder, bt_score = _title_holder(td_best)

        player_kills_best = _avg(kills_best.get(resolved_name, []))
        player_td_best = _avg(td_best.get(resolved_name, []))
        player_kills_runs = len(kills_best.get(resolved_name, []))
        player_td_runs = len(td_best.get(resolved_name, []))

        # Total board counts
        total_combined_boards = len(set(holder_combined.keys()) and holder_combined) and len(holder_combined) or 0
        total_weapon_boards = len(holder_weapon) if holder_weapon else 0
        total_map_boards = len(holder_map) if holder_map else 0
        # More accurate: count unique board names
        from utils.boards import non_weapon_feat_boards, is_kills_board
        # Weapon-board total must exclude non-weapon feat boards (Score, TUFF, etc.)
        # or the Weapons Master denominator is inflated. Single source in utils.boards.
        _NON_WEAPON_PS = non_weapon_feat_boards()
        # Exclude Kills companion boards from the totals too (one board per weapon).
        all_board_names = {b for b in lb_groups
                           if b not in {"100 Kills", "200 Takedowns"} and not is_kills_board(b)}
        total_combined_boards = len(all_board_names)
        total_weapon_boards = len([b for b in all_board_names if " - " not in b and b not in _NON_WEAPON_PS])
        total_map_boards = len([b for b in all_board_names if " - " in b])

        _TITLE_PAD = max(len(l) for l in ["Grand Marshal", "Weapons Master", "Campaign Master", "Apex", "Frenzied"])

        def fmt_title(emoji, label, player_val, holder_name, holder_val, resolved, is_board=True, total=None, player_runs=None):
            padded = f"{label:<{_TITLE_PAD}}"
            if is_board:
                total_str = f"/{total}" if total is not None else ""
                if resolved == holder_name:
                    return f"{emoji} `{padded}` \u2713 ({player_val}{total_str})"
                diff = holder_val - player_val
                return f"{emoji} `{padded}` \u2014 `{player_val}{total_str}` / `{holder_val}{total_str}` {holder_name} **(-{diff})**"
            # Stat titles (Apex / Frenzied): minimalist average display
            if resolved == holder_name and holder_name not in (None, "N/A"):
                return f"{emoji} `{padded}` \u2014 avg {player_val} \U0001f451"
            # Below the qualifying-run minimum: say so, instead of an apples-to-oranges compare
            if player_runs is not None and player_runs < _MIN_QUALIFYING_RUNS:
                you = (f"avg {player_val} ({player_runs}/{_MIN_QUALIFYING_RUNS} runs to qualify)"
                       if player_val else f"{player_runs}/{_MIN_QUALIFYING_RUNS} runs to qualify")
                if holder_name in (None, "N/A") or not holder_val:
                    return f"{emoji} `{padded}` \u2014 {you}"
                return f"{emoji} `{padded}` \u2014 {you} \u00b7 leader {holder_name} ({holder_val})"
            parts = []
            if player_val:
                parts.append(f"avg {player_val}")
            if holder_name not in (None, "N/A") and holder_val:
                parts.append(f"leader {holder_name} ({holder_val})")
            if not parts:
                parts.append("no runs yet")
            return f"{emoji} `{padded}` \u2014 " + " \u00b7 ".join(parts)

        title_lines = [
            fmt_title(config.TITLE_EMOJIS["Grand Marshal"],   "Grand Marshal",   player_combined_boards, gm_holder or "N/A", gm_count, resolved_name, total=total_combined_boards),
            fmt_title(config.TITLE_EMOJIS["Weapons Master"],  "Weapons Master",  player_weapon_boards,   wm_holder or "N/A", wm_count, resolved_name, total=total_weapon_boards),
            fmt_title(config.TITLE_EMOJIS["Campaign Master"], "Campaign Master", player_map_boards,      cm_holder or "N/A", cm_count, resolved_name, total=total_map_boards),
            fmt_title(config.TITLE_EMOJIS["apex_title"],      "Apex",            player_kills_best,      hh_holder or "N/A", hh_score, resolved_name, is_board=False, player_runs=player_kills_runs),
            fmt_title(config.TITLE_EMOJIS["frenzied_title"],         "Frenzied",        player_td_best,         bt_holder or "N/A", bt_score, resolved_name, is_board=False, player_runs=player_td_runs),
        ]

        # Weapon ranks — Gold+ only, top 10
        SHOW_RANKS = {"Gold", "Emerald", "Diamond", "Crimson", "Prestige Bronze", "Prestige Silver",
                      "Prestige Gold", "Prestige Emerald", "Prestige Diamond", "Prestige Crimson", "Iridescent"}
        weapon_lines_filtered = []
        for weapon, marks in sorted(flat_marks.items(), key=lambda x: -x[1]):
            if marks <= 0:
                continue
            rank_name, _, next_thresh = get_weapon_rank(marks)
            if rank_name not in SHOW_RANKS:
                continue
            rank_emoji = WEAPON_RANK_EMOJIS.get(rank_name, "")
            marks_fmt = format_weapon_marks(marks)
            if next_thresh is None:
                prestige = sum(1 for t in PRESTIGE_THRESHOLDS if marks >= t)
                next_prestige = next((t for t in PRESTIGE_THRESHOLDS if marks < t), None)
                if next_prestige:
                    delta = next_prestige - marks
                    weapon_lines_filtered.append(f"{rank_emoji} **{weapon}** \u2014 {marks_fmt} *(+{delta} to \xd7{prestige + 1})*")
                else:
                    weapon_lines_filtered.append(f"{rank_emoji} **{weapon}** \u2014 {marks_fmt} *(max prestige)*")
            else:
                delta = next_thresh - marks
                next_rank = next((name for thresh, name in WEAPON_RANK_THRESHOLDS if thresh == next_thresh), "")
                weapon_lines_filtered.append(f"{rank_emoji} **{weapon}** \u2014 {marks_fmt} *(+{delta} to {next_rank})*")
            if len(weapon_lines_filtered) >= 10:
                break

        # \u2500\u2500 Personal bests from submissions \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        all_subs = await _db.get_all_submissions()
        discord_id_str_for_subs = discord_id_str
        player_subs = [r for r in all_subs if len(r) > 8 and r[2].strip() == discord_id_str_for_subs]
        sub_count = len(player_subs)

        # Add legacy run count from LegacyMarks
        try:
            p_name = None
            for pr in all_players:
                if pr and pr[0].strip() == discord_id_str:
                    p_name = pr[1].strip() if len(pr) > 1 else None
                    break
            if p_name:
                legacy_rows = await _db.get_legacy_marks_for_player(p_name)
                legacy_run_count = sum(
                    int(r[3]) for r in legacy_rows
                    if len(r) > 3 and r[3].strip().isdigit()
                )
                sub_count += legacy_run_count
        except Exception:
            pass

        best_td_row = None
        best_kills_row = None
        pb_td = 0
        pb_kills = 0
        td_list = []
        kill_list = []
        for r in player_subs:
            try:
                rtd = int(r[7]); rk = int(r[8])
            except (ValueError, IndexError):
                continue
            if rk == 0 and rtd <= 10:
                continue  # pacifist runs stay out of the averages and PBs
            td_list.append(rtd); kill_list.append(rk)
            if rtd > pb_td:
                pb_td = rtd; best_td_row = r
            if rk > pb_kills:
                pb_kills = rk; best_kills_row = r

        # Legacy LeaderboardData check for best TD. Only boards whose stored score
        # IS takedowns may feed the TD PB — route through utils.boards.board_unit so
        # Score (points), the weapon Kills companions (kills) and kill-margin boards
        # can't leak in. (A hand-typed exclusion set used to miss Score, which then
        # rendered as e.g. "Score — 27799 TD".)
        from utils.boards import board_unit as _board_unit, is_kills_board as _is_kills
        ld_all = ld  # already fetched above
        for ld_r in ld_all:
            if len(ld_r) < 4:
                continue
            if ld_r[1].strip() != resolved_name:
                continue
            lb = ld_r[0].strip()
            # Only real takedown boards feed the TD PB. board_unit() reports the
            # "{weapon} Kills" companion as 'TDs' (it isn't), so gate on is_kills_board
            # too, or a kills score would be counted as takedowns.
            if _is_kills(lb) or _board_unit(lb) != 'TDs':
                continue
            try:
                ld_td = int(ld_r[3])
            except ValueError:
                continue
            if ld_td > pb_td:
                pb_td = ld_td
                best_td_row = ['legacy', resolved_name, '', lb, '', '', '', str(ld_td), '?', '?']

        def _pb_str(row):
            if row is None:
                return None
            is_legacy = row[0] == 'legacy'
            weapon = row[3].strip() if len(row) > 3 else '?'
            tds = row[7].strip() if len(row) > 7 else '?'
            if is_legacy:
                return f"**{weapon}** \u2014 {tds} TD *(legacy, no map data)*"
            map_ = row[5].strip() if len(row) > 5 else '?'
            kills = row[8].strip() if len(row) > 8 else '?'
            deaths = row[9].strip() if len(row) > 9 else '?'
            # Jump-link to the game that set the PB (row col 12 = message_link).
            _lk = (row[12] or '').strip() if len(row) > 12 else ''
            _jump = f" [\u2197]({_lk})" if _lk else ''
            return f"**{weapon}** \u2014 {tds} TD / {kills} K / {deaths} D on {map_}{_jump}"

        # Biggest lead — largest gap between this player's 1st place score and 2nd place on any board
        biggest_lead_str = ''
        try:
            from collections import defaultdict
            boards: dict = defaultdict(list)
            SKIP_BOARDS = {'100 Kills', '200 Takedowns', 'Flawless', 'Healing Horn', 'Healing Banner'}
            for ld_r in ld_all:
                if len(ld_r) < 4:
                    continue
                lb = ld_r[0].strip()
                if ' - ' in lb or lb in SKIP_BOARDS:
                    continue
                try:
                    score = int(ld_r[3])
                except ValueError:
                    continue
                boards[lb].append((score, ld_r[1].strip()))
            best_gap = 0
            best_gap_board = ''
            best_gap_score = 0
            best_gap_second = 0
            for lb, entries in boards.items():
                entries.sort(key=lambda x: x[0], reverse=True)
                if not entries or entries[0][1] != resolved_name:
                    continue
                if len(entries) < 2:
                    continue
                gap = entries[0][0] - entries[1][0]
                if gap > best_gap:
                    best_gap = gap
                    best_gap_board = lb
                    best_gap_score = entries[0][0]
                    best_gap_second = entries[1][0]
            if best_gap > 0:
                biggest_lead_str = f"+{best_gap} TD lead on {best_gap_board} ({best_gap_score} vs {best_gap_second})"
        except Exception:
            biggest_lead_str = ''


        # ── Special Ops ──────────────────────────────────────────────────
        special_ops = await get_special_ops_for_player(int(discord_id_str))
        # ── Bounties completed ───────────────────────────────────────────
        bounty_completions = await get_bounty_completions_for_player(int(discord_id_str))
        # ── Hundred Handed progress ──────────────────────────────────────
        try:
            from cogs.leaderboards import _HH_PRIMARIES, HH_TOTAL
            _hh_done = await _db.get_hh_done_combos(discord_id_str)
            _hh_required = {(sc, w) for sc, ws in _HH_PRIMARIES.items() for w in ws}
            hh_count = len(_hh_done & _hh_required)
            hh_complete = hh_count >= HH_TOTAL
        except Exception:
            hh_count = 0
            hh_complete = False
        # ── Card page 1 extras: title, class ranks, feats, placements ────
        player_title = get_player_title(len(bounty_completions))
        _ps_board_url = await _board_url_map(interaction.guild)
        try:
            named_feats, feat_submissions, fol_board_counts, fol_flawless_link = await get_feats_for_player(int(discord_id_str))
            # HH progress computed above is authoritative here (no guild role lookup needed)
            if hh_complete:
                named_feats.add('hhanded')
            else:
                named_feats.discard('hhanded')
            fol_lines = _feats_of_legend_lines(named_feats, feat_submissions, fol_board_counts, fol_flawless_link, board_url=_ps_board_url)
        except Exception as _fe:
            print(f"[STATS] feats of legend error: {_fe}")
            fol_lines = []
        try:
            class_stats, _ = await calculate_registry_stats(int(discord_id_str))
            def _cls_total(cd):
                return sum(wd.get('marks', 0)
                           for sd in (cd.get('subclasses') or {}).values()
                           for wd in (sd.get('weapons') or {}).values())
            class_title_lines = [
                f"│ {cls}: {CLASS_RANK_EMOJIS.get(cd['rank'], '')} — {cd['rank']}"
                for cls, cd in sorted(class_stats.items(), key=lambda kv: -_cls_total(kv[1]))
            ]
        except Exception as _ce:
            print(f"[STATS] class titles error: {_ce}")
            class_title_lines = []
        try:
            stats_placements = await get_best_placements_for_player(int(discord_id_str))
        except Exception:
            stats_placements = []
        # ── Lethality ────────────────────────────────────────────────────
        best_lethality = 0.0
        best_lethality_link = ''
        dossier_hundos = 0
        for r in player_subs:
            try:
                rk = int(r[8]); rtd = int(r[7])
                if rk >= 100 and 'Resubmit' not in ((r[11] or '') if len(r) > 11 else ''):
                    dossier_hundos += 1
                if rtd > 0:
                    leth = round(rk / rtd * 100, 1)
                    if leth > best_lethality:
                        best_lethality = leth
                        best_lethality_link = (r[12] or '').strip() if len(r) > 12 else ''
            except (ValueError, IndexError):
                continue
        # Held titles are derived from the SAME holders computed for the standings
        # below, so "Current Titles" can never disagree with "Title Standings"
        # (previously these used calculate_butler_stats, which ranks differently).
        _te2 = config.TITLE_EMOJIS
        butler_titles = []
        if gm_holder and gm_holder == resolved_name: butler_titles.append(f"{_te2['Grand Marshal']} Grand Marshal")
        if wm_holder and wm_holder == resolved_name: butler_titles.append(f"{_te2['Weapons Master']} Weapons Master")
        if cm_holder and cm_holder == resolved_name: butler_titles.append(f"{_te2['Campaign Master']} Campaign Master")
        if hh_holder and hh_holder == resolved_name: butler_titles.append(f"{_te2['apex_title']} Apex")
        if bt_holder and bt_holder == resolved_name: butler_titles.append(f"{_te2['frenzied_title']} Frenzied")

        # -- Total marks
        total_marks = sum(flat_marks.values())

        # ── Season & combat record extras ─────────────────────────────────
        avg_td = round(sum(td_list) / len(td_list)) if td_list else 0
        avg_k = round(sum(kill_list) / len(kill_list)) if kill_list else 0
        kill_rate = round(avg_k / avg_td * 100) if avg_td else 0
        season_line = None
        try:
            _season = await _db.get_current_season()
            if _season:
                from cogs.favourites import season_total, _SEASON_CATEGORIES, _cat_pairs
                _standings, _sstats, _ = await season_total(_season)
                _slabel = _season.get('label') or 'the season'
                if getattr(config, 'SEASON_GP_CHAMPION', True):
                    for _i, (_nm, _pts) in enumerate(_standings, 1):
                        if _nm == resolved_name:
                            season_line = f"#{_i} in the {_slabel} season — {_pts} GP"
                            break
                else:
                    _places = []  # (category, position) for every top-5 they hold
                    for _cat, _key, _plain in _SEASON_CATEGORIES:
                        _pairs = _cat_pairs(_sstats.get(_key), _plain)
                        _pos = next((i for i, (nm, _v) in enumerate(_pairs, 1)
                                     if nm == resolved_name), None)
                        if _pos:
                            _places.append((_cat, _pos))
                    if _places:
                        _best_cat, _best_pos = min(_places, key=lambda cp: cp[1])
                        _ord = {1: '1st', 2: '2nd', 3: '3rd'}.get(_best_pos, f'{_best_pos}th')
                        season_line = (f"top 5 in {len(_places)} of {len(_SEASON_CATEGORIES)} "
                                       f"{_slabel} categories (best: {_best_cat} {_ord})")
        except Exception as _se:
            print(f"[STATS] season line error: {_se}")
        counting_line = None
        try:
            _tc = dict(await _db.counting_top('counts', 500))
            _tb = dict(await _db.counting_top('breaks', 500))
            _cc, _cb = _tc.get(resolved_name, 0), _tb.get(resolved_name, 0)
            if _cc or _cb:
                counting_line = f"🔢 {_cc} counts · {_cb} break{'s' if _cb != 1 else ''}"
        except Exception:
            pass

        # -- Build output as a gold embed (matches boards/cards/blurbs)
        cigar = "<:cigar:1444893851427803298>"
        emb = discord.Embed(
            colour=0xC9A24B,
            description=(f"{cigar} **`{resolved_name}`** — {sub_count} submissions · "
                         f"{total_marks} career marks\n*{player_title}*"))

        def _field(name, lines_):
            v = "\n".join(lines_)
            if len(v) > 1024:
                v = v[:1000].rsplit('\n', 1)[0] + "\n…"
            if v.strip():
                emb.add_field(name=name, value=v, inline=False)

        if class_title_lines:
            _field("Titles", class_title_lines)

        if butler_titles:
            _field("Current Titles", [f"│ {t}" for t in butler_titles])

        _field("Title Standings", [f"│ {t}" for t in title_lines])

        record_lines = []
        if season_line:
            record_lines.append(f"│ 🏁 {season_line}")
        if td_list:
            record_lines.append(f"│ 📊 avg {avg_td} TD / {avg_k} K per run ({kill_rate}% kill rate)")
        if counting_line:
            record_lines.append(f"│ {counting_line}")
        if record_lines:
            _field("Season & Record", record_lines)

        pb_td_str = _pb_str(best_td_row)
        pb_kills_str = _pb_str(best_kills_row) if best_kills_row and _pb_str(best_kills_row) != pb_td_str else None
        pb_lines = []
        if pb_td_str:
            pb_lines.append(f"│ <a:toptkd:1360312666475728958> {pb_td_str}")
        if pb_kills_str:
            pb_lines.append(f"│ <a:topkill:1360314538364240024> {pb_kills_str}")
        if dossier_hundos > 0:
            pb_lines.append(f"│ <a:100kill:1361412390339608686> {dossier_hundos} hundos dropped (100+ kill games)")
        if biggest_lead_str:
            pb_lines.append(f"│ 🏆 {biggest_lead_str}")
        if best_lethality > 0:
            lethal_emoji = "<a:mostlethal:1520490418817601658>" if best_lethality >= 5.0 else "🧪"
            _lethj = f" [↗]({best_lethality_link})" if best_lethality_link else ''
            pb_lines.append(f"│ {lethal_emoji} {best_lethality}% peak lethality{_lethj}")
        if pb_lines:
            _field("Personal Bests", pb_lines)

        if special_ops:
            ops_parts = []
            for feat, link in special_ops.items():
                emoji = SPECIAL_OPS_EMOJIS.get(feat, "")
                if link:
                    ops_parts.append(f"[{emoji} {feat}]({link})")
                else:
                    ops_parts.append(f"{emoji} {feat}")
            _field("Special Ops", ["│ " + "  ".join(ops_parts)])

        if fol_lines:
            _field("Feats of Legend", [l.replace('• ', '│ ', 1) for l in fol_lines])

        if stats_placements:
            _field("Best Placements", [
                f"│ {emoji} " + (f"[{lb_name}]({_ps_board_url[lb_name]})" if lb_name in _ps_board_url else lb_name)
                + f" — #{pos}" + (f" (+{gap})" if gap is not None else "")
                for pos, lb_name, emoji, gap in stats_placements])

        if hh_count > 0:
            _hh_emoji = "<:hhanded:1430199468246044772>"
            hh_suffix = " ✓" if hh_complete else ""
            _field("Hundred Handed", [f"│ {_hh_emoji} {hh_count}/{HH_TOTAL}{hh_suffix}"])

        if bounty_completions:
            def _place(n):
                if n is None:
                    return ""
                suf = {1: "st", 2: "nd", 3: "rd"}.get(n if n <= 3 else 0, "th")
                return f" ({n}{suf})"
            _dart = "🎯"
            _sorted_bounties = sorted(bounty_completions, key=lambda x: x[1] if x[1] is not None else 999)
            bounty_row = "  ".join(
                (emoji or _dart) + _place(pl)
                for _, pl, emoji in _sorted_bounties
            )
            _field("Bounties", [f"│ {bounty_row}"])

        _mcounts = await get_mastered_weapons_for_player(int(discord_id_str))
        if _mcounts:
            _VIRT = config.VIRTUOSO_THRESHOLD
            _vdefault = getattr(config, "VIRTUOSO_DEFAULT_EMOJI", "\U0001f48e")
            mastery_lines = []
            for w, c in sorted(_mcounts.items(), key=lambda t: -t[1]):
                _wl = f"[{w}]({_ps_board_url[w]})" if w in _ps_board_url else w
                if c >= _VIRT:
                    _e = config.VIRTUOSO_WEAPON_EMOJIS.get(w, _vdefault)
                    mastery_lines.append(f"│ {_e} **{_wl}** ×{c} — *Virtuoso*")
                else:
                    _me = getattr(config, "MASTERY_WEAPON_EMOJIS", {}).get(w, "👑")
                    mastery_lines.append(f"│ {_me} {_wl} ×{c}")
            _field("Weapon Mastery", mastery_lines)

        await interaction.followup.send(embed=emb)


async def setup(bot):
    await bot.add_cog(RegistryCog(bot))
