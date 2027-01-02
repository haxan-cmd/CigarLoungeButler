from datetime import datetime, timezone
# Leaderboard read/write, Discord thread management, and the index builder.
# update_leaderboards() is the main entry point — called after every submission.
import asyncio
import collections
import json
import os
import re as _re
import discord
import random
import time
import unicodedata
from discord import app_commands
from discord.ext import commands, tasks

import config
import utils.db as _db
from utils.helpers import nerve_log_error, is_mod
from utils.parsing import md_safe, is_vip


async def _rank_name_ac(interaction: discord.Interaction, current: str):
    """Autocomplete /rank with real board names (weapons, feats, maps). Matches on
    normalized text too, so 'pickaxe' surfaces 'Pick Axe', 'onehanded' -> 'One-Handed Spear'."""
    cur = current.lower()
    curn = _re.sub(r'[^a-z0-9]', '', cur)
    try:
        recs = await _get_lb_records()
        boards = sorted({r['Leaderboard Name'].strip() for r in recs if r.get('Leaderboard Name')})
    except Exception:
        boards = []
    def _hit(b):
        bl = b.lower()
        return cur in bl or (curn and curn in _re.sub(r'[^a-z0-9]', '', bl))
    return [app_commands.Choice(name=b, value=b) for b in boards if _hit(b)][:25]

MOD_ROLE_ID       = config.MOD_ROLE_ID
_ASSETS_DIR       = os.path.join(os.path.dirname(__file__), '..', 'assets')
DECORATION_TOP    = os.path.join(_ASSETS_DIR, 'WMMR_Spacer_Top.png')
DECORATION_BOTTOM = os.path.join(_ASSETS_DIR, 'WMMR_Spacer_Bottom.png')
_SUBCLASS_PRIMARIES = config._SUBCLASS_PRIMARIES
FACTION_EMOJIS     = config.FACTION_EMOJIS
MAP_ATTACK_DEFENSE = config.MAP_ATTACK_DEFENSE

WEAPON_FORUM_1H          = config.WEAPONS_1H_FORUM_ID
WEAPON_FORUM_2H          = config.WEAPONS_2H_FORUM_ID
MAP_RECORDS_FORUM_ID     = config.MAP_RECORDS_FORUM_ID
FEATS_FORUM_ID           = config.FEATS_FORUM_ID
BOUNTY_CARDS_FORUM_ID    = config.BOUNTY_CARDS_FORUM_ID
REGISTRY_FORUM_ID        = config.REGISTRY_FORUM_CHANNEL_ID
LEDGER_ENTRANCE_CHANNEL_ID  = config.LEDGER_ENTRANCE_CHANNEL_ID
REGISTRY_INDEX_THREAD_ID    = config.REGISTRY_INDEX_THREAD_ID
INDEX_THREAD_2H             = config.INDEX_THREAD_2H
INDEX_THREAD_1H             = config.INDEX_THREAD_1H
INDEX_THREAD_FEATS          = config.INDEX_THREAD_FEATS

_WEAPONS_2H = {
    "Greatsword", "Maul", "War Club", "Battle Axe", "Executioner's Axe",
    "Highland Sword", "Dane Axe", "Glaive", "Two-Handed Hammer", "Halberd",
    "Polehammer", "Spear", "Quarterstaff", "Goedendag", "Pole Axe",
    "War Bow", "Crossbow", "Siege Crossbow", "Sledge Hammer", "Shovel",
}
_WEAPONS_1H = {
    "Longsword", "War Axe", "Warhammer", "Falchion", "Heavy Cavalry Sword",
    "Axe", "One-Handed Spear", "Messer", "Rapier", "Morning Star", "Sword",
    "Dagger", "Hatchet", "Cudgel", "Katars", "Short Sword", "Mace",
    "Javelin", "Throwing Axe", "Pick Axe", "Bow",
}

def _weapon_forum_id(weapon):
    if weapon in _WEAPONS_2H:
        return WEAPON_FORUM_2H
    return WEAPON_FORUM_1H

# Persists the entrance message IDs so Butler edits in-place rather than reposting.
_entrance_message_ids: dict = {}


def _lb_rows_to_records(rows):
    """Convert DB leaderboard rows [[name, thread_id, msg_ids, type], ...] to dict format."""
    return [
        {
            'Leaderboard Name': r[0],
            'Thread ID': r[1],
            'Message ID': r[2],
            'Type': r[3] if len(r) > 3 else '',
        }
        for r in rows
    ]


async def _get_lb_records():
    """Fetch all leaderboard rows as dicts."""
    return _lb_rows_to_records(await _db.get_all_leaderboards())


async def _find_index_thread(guild, forum_channel_id: int, index_label: str):
    """Return the index thread object for a forum, or None if not found yet."""
    try:
        forum = guild.get_channel(forum_channel_id)
        if not forum:
            forum = await guild.fetch_channel(forum_channel_id)
        target_name = f"📋 {index_label} Index"
        for t in forum.threads:
            if t.name == target_name:
                return t
        async for t in forum.archived_threads(limit=None):
            if t.name == target_name:
                return t
    except Exception as e:
        print(f"_find_index_thread error ({index_label}): {e}")
    return None


_ENTRANCE_GREETINGS = [
    "The Ledger is open. Mind the ash, and mind your standings.",
    "Welcome back to the lounge. Your betters are already on the boards.",
    "Records don't keep themselves. Fortunately, I do.",
    "Every mark tells a story. Most of them are cautionary tales.",
    "The cigars are lit and the leaderboards are merciless. As it should be.",
    "Another day, another chance to be politely humiliated on the boards.",
    "I have tallied everything. I always tally everything.",
    "Step in, sign the Ledger, and try to leave a mark worth remembering.",
    "The Hall of Fame has standards. The rest of you have potential.",
    "Glory is fleeting. The Ledger is forever.",
]


def _champ(v):
    """Extract a display name from a champion value that may be a str, 'N/A',
    None, or a (name, score) tuple/list."""
    if not v:
        return None
    if isinstance(v, (list, tuple)):
        return str(v[0]).strip() if v else None
    v = str(v).strip()
    return None if v in ('', 'N/A') else v


def _champion_lines(stats, keys=None):
    te = getattr(config, "TITLE_EMOJIS", {})
    rows = {
        'grand_marshal':      (te.get('Grand Marshal', '\U0001f396\ufe0f'),   'Grand Marshal'),
        'weapons_master':     (te.get('Weapons Master', '\u2694\ufe0f'),       'Weapons Master'),
        'campaign_master':    (te.get('Campaign Master', '\U0001f5fa\ufe0f'),  'Campaign Master'),
        'apex':               (te.get('apex_title', '\U0001f480'),              'Apex'),
        'frenzied':           (te.get('frenzied_title', '\U0001fa93'),          'Frenzied'),
        'most_lethal_player': (te.get('Dominance', '\u2694\ufe0f'),             'Most Dominant'),
        'warlord_player':     (te.get('Warlord', '\U0001f6e1\ufe0f'),          'Warlord'),
    }
    order = keys or ['grand_marshal', 'weapons_master', 'campaign_master',
                     'apex', 'frenzied', 'most_lethal_player', 'warlord_player']
    out = []
    for key in order:
        emoji, label = rows[key]
        name = _champ(stats.get(key))
        if name:
            out.append(f"{emoji} **{label}** \u2014 {name}")
    return out


class EntranceView(discord.ui.View):
    """Persistent interactive buttons on the Ledger entrance dashboard."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Grab a Report", emoji="📋",
                       style=discord.ButtonStyle.secondary, custom_id="entrance:mycard")
    async def my_card(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            from cogs.registry import get_registry_thread_id
            tid = await get_registry_thread_id(str(interaction.user.id))
            if tid:
                url = f"https://discord.com/channels/{interaction.guild.id}/{tid}"
                await interaction.response.send_message(f"📋 Your report: {url}", ephemeral=True)
            else:
                await interaction.response.send_message(
                    "You don't have a registry card yet — submit a run and the Butler will draw one up.",
                    ephemeral=True)
        except Exception:
            await interaction.response.send_message("Couldn't pull your card just now. Try again shortly.", ephemeral=True)

    @discord.ui.button(label="Who's Winning", emoji="👑",
                       style=discord.ButtonStyle.secondary, custom_id="entrance:winning")
    async def whos_winning(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
            from cogs.favourites import calculate_butler_stats
            from datetime import datetime, timezone
            season = await _db.get_current_season()
            now = datetime.now(timezone.utc)
            if season:
                s = await calculate_butler_stats(week_start=season['started_at'].timestamp(), week_end=now.timestamp())
            else:
                s = await calculate_butler_stats()
            lines = _champion_lines(s)
            body = "\n".join(lines) if lines else "No champions crowned yet this season."
            await interaction.followup.send("👑 **Reigning champions**\n" + body, ephemeral=True)
        except Exception:
            await interaction.followup.send("Couldn't fetch the standings just now.", ephemeral=True)


_ENTRANCE_LOCK = asyncio.Lock()
_entrance_last_sig = "__init__"


async def build_ledger_entrance(guild, stats=None, force=False):
    """Serialized + change-guarded entry point. Only rebuilds when the active
    bounty changed (or when forced / first run this session), and never
    concurrently \u2014 so the entrance stops re-posting on every submission and
    can't duplicate itself from two rebuilds racing."""
    global _entrance_last_sig
    sig = None
    try:
        for b in await _db.get_all_bounties():
            if len(b) > 8 and b[8] == 'TRUE':
                sig = str(b[1]) if len(b) > 1 else 'active'
                break
    except Exception:
        pass
    async with _ENTRANCE_LOCK:
        if not force and sig == _entrance_last_sig and _entrance_message_ids:
            return
        await _build_ledger_entrance_impl(guild, stats)
        _entrance_last_sig = sig


async def _build_ledger_entrance_impl(guild, stats=None):
    """
    Post or refresh the ledger entrance in LEDGER_ENTRANCE_CHANNEL_ID.
    Mirrors the Discord sidebar structure top-to-bottom with bold hyperlinks.
    """
    try:
        channel = guild.get_channel(LEDGER_ENTRANCE_CHANNEL_ID)
        if not channel:
            channel = await guild.fetch_channel(LEDGER_ENTRANCE_CHANNEL_ID)

        guild_id = guild.id

        # Index threads
        idx_maps  = await _find_index_thread(guild, MAP_RECORDS_FORUM_ID, "Map Records")

        # Active bounty from DB
        bounty_label = "Active Bounty"
        bounty_emoji = "🎯"
        bounty_channel_id = None
        try:
            all_bounties = await _db.get_all_bounties()
            for b in all_bounties:
                if b[8] == 'TRUE':
                    bounty_label = b[0] or "Active Bounty"
                    bounty_emoji = b[3] or "🎯"
                    if b[1]:
                        bounty_channel_id = int(b[1])
                    break
        except Exception as be:
            nerve_log_error("Ledger bounty lookup", be)

        def ch_url(channel_id):
            return f"https://discord.com/channels/{guild.id}/{channel_id}"

        def make_view(*btns):
            """Build a View from (label, channel_id) pairs."""
            v = discord.ui.View(timeout=None)
            for label, cid in btns:
                if cid:
                    v.add_item(discord.ui.Button(
                        label=label, url=ch_url(cid),
                        style=discord.ButtonStyle.link,
                    ))
            return v

        # Each tuple is one message: list of (label, channel_id) buttons
        message_groups = [
            [("⚖️ Information Center",         1460713024082935930)],
            [("🗂️ Member Profiles",          REGISTRY_INDEX_THREAD_ID)],
            [("🏆 Map Records",             idx_maps.id if idx_maps else None),
             ("⚔️ 2H Weapons",             INDEX_THREAD_2H),
             ("🗡️ 1H Weapons",             INDEX_THREAD_1H)],
            [("🏛️ Feats of War",           INDEX_THREAD_FEATS)],
        ]
        if not getattr(config, 'HALL_OF_FAME_WEB', False):
            # HoF moved to the public /hof page; drop the forum entrance button.
            message_groups.append([("🗄️ Hall of Fame", config.HALL_OF_FAME_FORUM_ID)])

        # Delete all previous entrance messages then resend fresh
        bot_id = guild.me.id
        try:
            old_msgs = []
            async for msg in channel.history(limit=30, oldest_first=True):
                if msg.author.id == bot_id:
                    old_msgs.append(msg)
            for om in old_msgs:
                try:
                    await om.delete()
                except Exception:
                    pass
        except Exception as de:
            print(f"Entrance cleanup error: {de}")

        # Themed header so the entrance reads as a designed landing page, not bare buttons.
        header = discord.Embed(
            title="📜  The Archives",
            description="*" + random.choice(_ENTRANCE_GREETINGS) + "*",
            colour=discord.Colour.from_str("#C9A24B"),
        )
        _hbanner = getattr(config, 'LEDGER_ENTRANCE_BANNER_URL', '') or ''
        if _hbanner:
            header.set_image(url=_hbanner)

        _entrance_message_ids.clear()
        try:
            _hs = await channel.send(embed=header)
            _entrance_message_ids['entrance_header'] = _hs.id
        except Exception as _he:
            print(f"Entrance header send error: {_he}")
        for i, group in enumerate(message_groups):
            view = make_view(*group)
            sent = await channel.send(content="​", view=view)
            _entrance_message_ids[f'entrance_{i}'] = sent.id

        print("Ledger entrance updated.")

    except Exception as e:
        print(f"build_ledger_entrance error: {e}")


async def update_leaderboard_index(guild, forum_channel_id: int, index_label: str, blurb: str = None):
    """Rebuild the pinned index thread for a leaderboard forum using embeds."""
    try:
        import config as _cfg
        forum = guild.get_channel(forum_channel_id)
        if not forum:
            print(f"Leaderboard index: forum {forum_channel_id} not found")
            return

        index_thread_name = f"📋 {index_label} Index"

        seen_ids = set()
        threads = []
        try:
            active = await guild._state.http.get_active_threads(guild.id)
            for t_data in active.get('threads', []):
                if int(t_data['parent_id']) == forum_channel_id and t_data['name'] != index_thread_name:
                    t_obj = forum.get_thread(int(t_data['id']))
                    if not t_obj:
                        t_obj = await guild.fetch_channel(int(t_data['id']))
                    threads.append(t_obj)
                    seen_ids.add(int(t_data['id']))
        except Exception as e:
            print(f"Active threads fetch error: {e}")
            for t in forum.threads:
                if t.name != index_thread_name:
                    threads.append(t)
                    seen_ids.add(t.id)
        async for thread in forum.archived_threads(limit=None):
            if thread.name != index_thread_name and thread.id not in seen_ids:
                threads.append(thread)

        seen_base = set()
        deduped = []
        for t in sorted(threads, key=lambda t: t.name.lower()):
            base = t.name.split(' - ')[0].strip() if ' - ' in t.name else t.name
            if base not in seen_base:
                seen_base.add(base)
                deduped.append((base, t))
        deduped.sort(key=lambda x: x[0].lower())

        def make_links(items):
            return ' • '.join(
                f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                for name, t in items
            )

        def _split_field(field_name, items, max_chars=1000):
            fields = []
            current_name = field_name
            current = []
            for item in items:
                candidate = make_links(current + [item])
                if len(candidate) > max_chars and current:
                    fields.append((current_name, make_links(current)))
                    current_name = f"{field_name} (cont.)"
                    current = [item]
                else:
                    current.append(item)
            if current:
                fields.append((current_name, make_links(current)))
            return fields

        embed_fields = []

        is_weapon_index = index_label in ("1H Weapons", "2H Weapons")
        is_map_index    = index_label in ("Map Records",)

        if is_weapon_index:
            # Alphabetical, matching the map + feat indexes. Weapons are deliberately
            # NOT grouped by class: many are shared across classes (e.g. Executioner's
            # Axe = Knight + Vanguard), so a single-class bucket was inaccurate and
            # listing under every class duplicated half the roster. A plain A–Z
            # directory is unambiguous and consistent with the other indexes.
            alpha_groups = [("A – M", "A", "M"), ("N – Z", "N", "Z")]
            placed = set()
            for gname, start, end in alpha_groups:
                grp = [(n, t) for n, t in deduped if n and start <= n[0].upper() <= end]
                if grp:
                    val = "\n".join(
                        f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                        for name, t in grp
                    )
                    embed_fields.append((gname, val))
                    placed.update(n for n, _ in grp)
            other = [(n, t) for n, t in deduped if n not in placed]
            if other:
                val = "\n".join(
                    f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                    for name, t in sorted(other, key=lambda x: x[0])
                )
                embed_fields.append(("#", val))

        elif is_map_index:
            # Alphabetical groups, one map per line
            alpha_groups = [
                ("A – F", "A", "F"),
                ("G – M", "G", "M"),
                ("N – Z", "N", "Z"),
            ]
            placed_maps = set()
            for gname, start, end in alpha_groups:
                grp = [(n, t) for n, t in deduped if n and start[0] <= n[0].upper() <= end[0]]
                if grp:
                    val = "\n".join(
                        f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                        for name, t in grp
                    )
                    embed_fields.append((gname, val))
                    placed_maps.update(n for n, _ in grp)
            other_maps = [(n, t) for n, t in deduped if n not in placed_maps]
            if other_maps:
                val = "\n".join(
                    f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                    for name, t in other_maps
                )
                embed_fields.append(("Other", val))

        else:
            # Feats of War — alphabetical groups, one feat per line
            groups = [('A – D', 'A', 'D'), ('E – K', 'E', 'K'), ('L – R', 'L', 'R'), ('S – Z', 'S', 'Z')]
            for group_name, start, end in groups:
                grp = [(n, t) for n, t in deduped if n and start[0] <= n[0].upper() <= end[0]]
                if grp:
                    val = "\n".join(
                        f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                        for name, t in grp
                    )
                    embed_fields.append((group_name, val))
            other = [(n, t) for n, t in deduped if not n or not n[0].upper().isalpha()]
            if other:
                val = "\n".join(
                    f"[{md_safe(name)}](https://discord.com/channels/{guild.id}/{t.id})"
                    for name, t in other
                )
                embed_fields.append(('#', val))

        def _build_embeds(fields):
            embeds = []
            for i in range(0, max(len(fields), 1), 25):
                chunk = fields[i:i + 25]
                if is_map_index:
                    colour = discord.Colour.from_str("#2b2d31")
                elif is_weapon_index:
                    colour = discord.Colour.from_str("#2b2d31")
                else:
                    colour = discord.Colour.from_str("#2b2d31")
                if is_map_index:
                    _title_icon = "🗺️"
                elif is_weapon_index:
                    _title_icon = "⚔️"
                else:
                    _title_icon = "📋"
                e = discord.Embed(
                    title=f"{_title_icon} {index_label} Index",
                    description=blurb if (i == 0 and blurb) else ("Jump to a board below" if i == 0 else None),
                    colour=colour,
                )
                for fname, fval in chunk:
                    e.add_field(name=fname, value=fval, inline=False)
                embeds.append(e)
            return embeds

        def _safe_fields(fields):
            # Discord rejects an embed (400 / 50035) if any field value is empty or
            # >1024 chars. Split long link-lists on line boundaries; drop empties.
            out = []
            for fname, fval in fields:
                fval = (fval or "").strip()
                if not fval:
                    continue
                fname = (str(fname).strip() or "\u200b")[:256]
                if len(fval) <= 1024:
                    out.append((fname, fval[:1024]))
                    continue
                cur = ""
                first = True
                for ln in fval.split("\n"):
                    add = ln if not cur else "\n" + ln
                    if len(cur) + len(add) > 1024:
                        if cur:
                            out.append((fname if first else f"{fname} (cont.)", cur[:1024]))
                            first = False
                        cur = ln[:1024]
                    else:
                        cur += add
                if cur:
                    out.append((fname if first else f"{fname} (cont.)", cur[:1024]))
            return out or [("No boards yet", "*Nothing here yet.*")]

        if not embed_fields:
            embed_fields = [("No boards yet", "*Nothing here yet.*")]
        embeds = _build_embeds(_safe_fields(embed_fields))

        _known_index_ids = {
            "1H Weapons":  INDEX_THREAD_1H,
            "2H Weapons":  INDEX_THREAD_2H,
            "Feats of War": INDEX_THREAD_FEATS,
        }
        index_thread = None
        if index_label in _known_index_ids:
            try:
                index_thread = guild.get_channel(_known_index_ids[index_label]) or \
                               await guild.fetch_channel(_known_index_ids[index_label])
            except Exception:
                pass
        if not index_thread:
            for t in forum.threads:
                if t.name == index_thread_name:
                    index_thread = t
                    break
        if not index_thread:
            async for t in forum.archived_threads(limit=None):
                if t.name == index_thread_name:
                    index_thread = t
                    break

        if index_thread:
            msgs = []
            async for msg in index_thread.history(limit=50, oldest_first=True):
                msgs.append(msg)
            for msg in msgs[1:]:
                try:
                    await msg.delete()
                    await asyncio.sleep(0.3)
                except Exception:
                    pass
            for embed in embeds:
                await asyncio.sleep(0.5)
                await index_thread.send(embed=embed)
            print(f"Leaderboard index updated: {index_label}")
        else:
            result = await forum.create_thread(name=index_thread_name, content="**➜ INDEX**")
            await asyncio.sleep(0.5)
            for embed in embeds:
                await asyncio.sleep(0.5)
                await result.thread.send(embed=embed)
            print(f"Leaderboard index created: {index_label}")

    except Exception as e:
        print(f"Leaderboard index error ({index_label}): {e}")


def _pack_embeds(embeds, limit=5900, max_per=10):
    """Group embeds into MESSAGES that each stay under Discord's 6000-char and 10-embed
    per-message caps. A map board's two small sections pack into ONE message; a big stacked
    feat board (TUFF, 100 Kills…) spreads across several instead of overflowing. Never drops
    an embed."""
    groups, cur, cur_len = [], [], 0
    for e in embeds:
        try:
            el = len(e)
        except Exception:
            el = 0
        if cur and (cur_len + el > limit or len(cur) >= max_per):
            groups.append(cur); cur, cur_len = [], 0
        cur.append(e); cur_len += el
    if cur:
        groups.append(cur)
    return groups or [list(embeds)]


_repaint_due = {}     # thread id -> when Discord will accept edits there again


async def repaint_rate_limited(guild):
    """Redraw boards whose edit Discord refused for now. Their data was saved regardless."""
    now = time.time()
    for tid in [t for t, at in _repaint_due.items() if at <= now]:
        _repaint_due.pop(tid, None)
        for rec in await _get_lb_records():
            if str(rec.get('Thread ID') or '') == str(tid):
                await _render_board(guild, rec, rec['Leaderboard Name'])


async def _sync_board_messages(thread, embeds, message_ids, msg_content="", close_frame=False):
    """Render a board across as FEW messages as fit Discord's caps: embeds are packed into
    messages that each stay under 6000 chars / 10 embeds, so a map board's Takedowns + Kills
    sections ride ONE message while a big stacked feat board spreads across several instead
    of blowing the 6000-char limit. Edits the tracked messages in place, sends more when the
    board grew, deletes surplus when it shrank. Header content rides the first message only.
    Returns the new message-id list.

    The bottom decoration is its OWN message below the board; for a frame-closing board
    (close_frame=True) we guarantee exactly one standalone bottom-decoration + nav under it.
    """
    if not embeds:
        return list(message_ids)
    embeds = list(embeds)
    # Board threads auto-archive after inactivity. EDITING a message in an archived thread
    # raises "400 Bad Request (50083): Thread is archived", which was caught-and-logged
    # below while the board silently stopped updating — the recurring "record didn't update"
    # report on low-traffic weapon/map threads (e.g. One-Handed Spear). Un-archive first so
    # the edits land. (Sending a message auto-unarchives, but an edit does not.)
    try:
        if getattr(thread, 'archived', False):
            await thread.edit(archived=False)
    except Exception as _unarch_e:
        print(f"[BOARD] could not un-archive thread #{getattr(thread, 'id', '?')}: {_unarch_e}")
    # Strip any legacy baked bottom-decoration image so an in-place edit clears it.
    try:
        embeds[-1].set_image(url=None)
    except Exception:
        pass
    groups = _pack_embeds(embeds)
    new_ids = []
    for i, grp in enumerate(groups):
        _content = msg_content if i == 0 else None
        _mid = message_ids[i] if i < len(message_ids) else None
        if _mid is not None:
            try:
                msg = await thread.fetch_message(_mid)
                # attachments=[]/view=None drop any legacy baked-decoration file + nav row.
                await msg.edit(content=_content, embeds=grp, attachments=[], view=None)
                new_ids.append(_mid)
            except discord.NotFound:
                msg = await thread.send(content=_content, embeds=grp)
                new_ids.append(msg.id)
            except Exception as edit_err:
                print(f"Leaderboard edit failed for msg {_mid} in #{thread.id}, keeping it: {edit_err}")
                if isinstance(edit_err, discord.RateLimited):
                    _repaint_due[thread.id] = time.time() + edit_err.retry_after
                new_ids.append(_mid)
        else:
            # Board grew past its tracked message count -> add a message (the caller reframes
            # on a count change, so this stays framed; this is the belt-and-suspenders path).
            msg = await thread.send(content=_content, embeds=grp)
            new_ids.append(msg.id)
        await asyncio.sleep(0.2)

    # Delete surplus tracked messages (board shrank / old one-embed-per-message scheme).
    for extra_id in message_ids[len(groups):]:
        try:
            _m = await thread.fetch_message(extra_id)
            await _m.delete(); await asyncio.sleep(0.3)
        except Exception:
            pass

    if close_frame:
        await _ensure_bottom_frame(thread, new_ids)
    return new_ids


async def _ensure_bottom_frame(thread, board_ids):
    """Guarantee exactly one standalone bottom-decoration + nav message at the foot of the
    thread (its own message, mirroring the top decoration). The bottom decoration is the
    only bot message carrying BOTH a nav row (components) AND a file (attachment), so it is
    unambiguous; the top decoration has a file but no components and is never touched.
    board_ids = the message ids that ARE the board itself (never deleted)."""
    try:
        me = thread.guild.me.id if thread.guild and thread.guild.me else None
        board_set = set(board_ids)
        deco_msgs = []
        async for m in thread.history(limit=20):
            if m.id in board_set:
                continue
            if (me is None or m.author.id == me) and m.components and m.attachments:
                deco_msgs.append(m)
        if not deco_msgs:
            await thread.send(file=discord.File(DECORATION_BOTTOM), view=_nav_view(thread.guild.id))
        else:
            # Keep the newest, delete any duplicate nav rows.
            for dm in sorted(deco_msgs, key=lambda m: m.created_at, reverse=True)[1:]:
                try:
                    await dm.delete(); await asyncio.sleep(0.3)
                except Exception:
                    pass
    except Exception as e:
        print(f"[SYNC] bottom-frame ensure failed in #{thread.id}: {e}")


_WEAPON_THUMB_URLS = {}   # weapon key -> stashed grey-silhouette URL (reused)


async def _weapon_thumb_url(guild, weapon):
    """Hosted URL for a weapon's grey silhouette: rendered once, uploaded to the
    lethality stash channel, and reused. A URL (not an attachment) survives embed
    edits, so board thumbnails persist through in-place refreshes. None if no
    vendored outline or the stash is unavailable."""
    key = _re.sub(r'[^a-z0-9]', '', str(weapon or '').lower())
    if not key:
        return None
    if key in _WEAPON_THUMB_URLS:
        return _WEAPON_THUMB_URLS[key]
    try:
        import utils.charts as _charts, io as _io
        png = await _charts.render_async(_charts.render_lethality_charge, weapon, intensity=0.0)
        if not png:
            _WEAPON_THUMB_URLS[key] = None
            return None
        _sid = getattr(config, 'LETHALITY_STASH_CHANNEL_ID', 0)
        ch = guild.get_channel(_sid) or await guild.fetch_channel(_sid)
        msg = await ch.send(file=discord.File(_io.BytesIO(png), filename=f"{key}.png"))
        url = msg.attachments[0].url if msg.attachments else None
        _WEAPON_THUMB_URLS[key] = url
        return url
    except Exception as e:
        print(f"[THUMB] stash upload failed for {weapon}: {e}")
        return None


async def _build_board_embeds(guild, ordered_boards):
    """Framed board embeds for a thread (entries + weapon thumbnail + related on
    the LAST board), without posting. Returns [(lb_name, [embeds])] in order.
    Shared by _reframe_thread (posts them) and the /refresh_all skip-check."""
    # NOTE: the Related-boards field (Related Maps / Related Weapons) is added inside
    # _rated_embeds now, per frame-closing board. This path must NOT add it again or it
    # doubles up on every board (the "related maps twice" bug).
    out = []
    for lb_name in ordered_boards:
        entries = await get_leaderboard_entries(lb_name)
        entries = await _sort_board_entries(lb_name, entries)
        show_weapon = lb_name in ("100 Kills", "200 Takedowns")
        score_prefix = "+" if lb_name == "TUFF" else ""
        is_map = (' - ' in lb_name and lb_name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE)
        embeds = await _rated_embeds(lb_name, entries, is_map, None, 0, show_weapon, score_prefix, True)
        if embeds:
            try:
                embeds[-1].set_image(url=None)
            except Exception:
                pass
        if not is_map and lb_name not in _FEAT_BOARD_NAMES and embeds:
            _weap = lb_name[:-6].strip() if _is_kills_board(lb_name) else lb_name
            _turl = await _weapon_thumb_url(guild, _weap)
            if _turl:
                embeds[0].set_thumbnail(url=_turl)
        out.append((lb_name, embeds))
    return out


def _embed_sig(e):
    """Comparable signature of an embed's visible content (thumbnail by presence,
    since Discord re-proxies image URLs)."""
    fields = tuple((f.name or '', f.value or '') for f in (e.fields or []))
    return ((e.title or ''), (e.description or ''), fields, bool(e.thumbnail))


async def _thread_needs_reframe(guild, thread, recs, ordered_boards):
    """True if the live messages differ from the target build (entries, layout,
    thumbnail, related) or any tracked message is missing. False = already correct."""
    if any(b in _SPECIAL_BOARD_NAMES for b in ordered_boards):
        return True   # delegate to the special renderer via _reframe_thread
    try:
        targets = dict(await _build_board_embeds(guild, ordered_boards))
    except Exception:
        return True
    for r in recs:
        lb = r['Leaderboard Name']
        tembeds = targets.get(lb)
        if tembeds is None:
            return True
        mids = [int(m) for m in _re.findall(r'\d{17,20}', str(r.get('Message ID') or ''))]
        if len(mids) != len(tembeds):
            return True
        for mid, temb in zip(mids, tembeds):
            try:
                cur = await thread.fetch_message(mid)
            except Exception:
                return True
            if not cur.embeds or _embed_sig(cur.embeds[0]) != _embed_sig(temb):
                return True
    return False


def _board_lock():
    """The submissions board lock (lazy import avoids a circular import at load).
    Serialises every board read-modify-write so mod refresh/reframe commands can't
    race a live submission finalising into the same thread."""
    from cogs.submissions import _BOARD_LOCK
    return _BOARD_LOCK


async def _reframe_thread(guild, thread, ordered_boards):
    """Reframe a thread. Holds that thread's draw lock so a background draw can't touch it
    at the same time; board data and submissions carry on meanwhile."""
    async with _draw_lock(thread.id):
        await _reframe_thread_inner(guild, thread, ordered_boards)


async def _reframe_thread_inner(guild, thread, ordered_boards):
    """Deterministic clean rebuild of a thread's boards from the template. Wipes
    EVERY bot message in the thread first (no stray or duplicated decorations),
    then reposts each board as its own frame: [TOP png][embed(s), title inside]
    [BOTTOM png]. Nav buttons ride only the FINAL bottom. ordered_boards is the
    list of lb_names in display order. Paced to stay under rate limits."""
    # Special boards own their thread and are drawn by their own renderer. Delegate
    # them and DO NOT wipe the thread on their behalf (that would delete the real
    # board). If the thread is only special boards, we are done after delegating.
    _special = [b for b in ordered_boards if b in _SPECIAL_BOARD_NAMES]
    for b in _special:
        try:
            await _render_special_board(guild, b)
        except Exception as _spe:
            print(f"[REFRAME] special board {b} error: {_spe}")
    ordered_boards = [b for b in ordered_boards if b not in _SPECIAL_BOARD_NAMES]
    if not ordered_boards:
        return
    me = guild.me.id if guild.me else None
    try:
        async for m in thread.history(limit=400, oldest_first=True):
            if me is None or m.author.id == me:
                try:
                    await m.delete()
                except Exception:
                    pass
                await asyncio.sleep(0.3)
    except Exception as e:
        print(f"[REFRAME] wipe error in #{thread.id}: {e}")
    targets = await _build_board_embeds(guild, ordered_boards)
    n = len(targets)
    for idx, (lb_name, embeds) in enumerate(targets):
        try:
            if idx == 0:
                await thread.send(file=discord.File(DECORATION_TOP)); await asyncio.sleep(0.3)
            ids = []
            # Pack embeds into messages (map board's 2 sections in one; a big feat board
            # across several) and carry the header content on the first, matching _sync.
            _is_map_b = (' - ' in lb_name and lb_name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE)
            _hdr = _map_header(lb_name) if _is_map_b else _board_header(lb_name)
            for _gi, _grp in enumerate(_pack_embeds(embeds)):
                _m = await thread.send(content=(_hdr if _gi == 0 else None), embeds=_grp)
                ids.append(str(_m.id)); await asyncio.sleep(0.3)
            _last = (idx == n - 1)
            await thread.send(file=discord.File(DECORATION_BOTTOM),
                              view=_nav_view(guild.id) if _last else discord.utils.MISSING)
            await asyncio.sleep(0.3)
            await _db.update_leaderboard_messages(lb_name, '|'.join(ids))
        except Exception as e:
            print(f"[REFRAME] board {lb_name} error: {e}")


# Per-player personal-best feat boards that are capped at display time: a run ranking
# BELOW the cap is stored for records but earns no mark/notification (it isn't on the
# visible board). Boards not listed here are uncapped. Single source for the mark gate
# (here) and the render trim (_sort_board_entries).
_BOARD_DISPLAY_CAP = {"Score": 50, "Kill Gap": 20}


async def update_leaderboards(interaction, selected_weapon, selected_map, faction,
                              takedowns, kills, deaths, vip, feats,
                              player_name, message_link, bot_user=None, second_place_td=None, score=None,
                              best_teammate_kill=None):
    guild = interaction.guild
    discord_id = str(interaction.user.id)
    any_updated = False  # True only when player beats their own score on a weapon/feat board (not map boards)
    placements = []

    # Unlisted runs (mod toggle: /unlist_submission) never place on any board.
    # They still count for marks and bounty progress, which don't run through here.
    if any('Unlisted' in str(f) for f in (feats or [])):
        return False, []

    updates = []

    # A pacifist run = no kills and at most a handful of takedowns (objective / support
    # play). These earn NO weapon marks and stay off the weapon/map/takedown boards —
    # they only land on the Pacifist board (below). Defined independent of score so the
    # exclusion is consistent even when vision misses the score number.
    is_pacifist = (kills == 0 and takedowns <= 10)

    # Guard against junk boards: never create a board for a missing/None weapon or
    # map (that's what produced "None - Agatha" and blank weapon boards).
    if (not vip and selected_weapon and str(selected_weapon).strip()
            and str(selected_weapon).strip().lower() != 'none' and takedowns > 0
            and not is_pacifist
            and str(selected_weapon).strip() != "Hybrid"):   # Hybrid has its OWN board, not a weapon board
        updates.append((selected_weapon, takedowns, True, True, False))
        # Companion Highest Kills board, rendered below the TD board in the same
        # thread. Only exists once /setup_kills_boards has created its row.
        if kills and kills > 0:
            updates.append((_kills_board_name(selected_weapon), kills, True, True, False))

    map_lb_name = f"{selected_map} - {faction}"
    if (selected_map and str(selected_map).strip() and str(selected_map).strip().lower() != 'none'
            and faction and str(faction).strip() and takedowns > 0
            and not is_pacifist):
        updates.append((map_lb_name, takedowns, True, True, False))

    if "Flawless" in feats:
        # Unlimited board: every no-death run stacks (ranked by takedowns), like
        # 100 Kills / 200 Takedowns / Triple. (Was personal-best, one row per player.)
        updates.append(("Flawless", takedowns, False, False, True))
    # Board placement uses raw stats — independent of feat mark counting
    # Triples also qualify for 100 Kills / 200 Takedowns boards if stats meet threshold
    if kills >= 100:
        updates.append(("100 Kills", kills, False, False, True))
    if takedowns >= 200:
        updates.append(("200 Takedowns", takedowns, False, False, True))
    if "Triple" in feats:
        updates.append(("Triple", takedowns, False, False, True))
    if selected_weapon == "Mallet" and kills >= 100:
        updates.append(("Mallet", takedowns, True, True, False))
    if selected_weapon == "Knife" and kills >= 100:
        updates.append(("Knife", takedowns, True, True, False))
    if selected_weapon == "Healing Horn" and kills >= 100:
        updates.append(("Healing Horn", kills, False, True, False))
    # TUFF is a kill-margin (your kills minus your best teammate's takedowns); a VIP run's
    # inflated kills would skew it, so it's excluded like the weapon boards. Gated here in
    # the shared update path, so finalise AND the edit path both honour it.
    if not vip and second_place_td is not None and kills is not None:
        tuff_gap = kills - second_place_td
        if tuff_gap > 0:
            updates.append(("TUFF", tuff_gap, False, False, True))

    # Kill Gap: your kills minus your BEST TEAMMATE'S KILLS (the kills cousin of TUFF).
    # One row per player, keep-higher, capped to the top 20 at display (see
    # _BOARD_DISPLAY_CAP + _sort_board_entries). VIP excluded like TUFF — a VIP run's
    # inflated kills would skew the margin. best_teammate_kill is passed in by the
    # finalise path (not stored on the row), so the edit path leaves this board alone;
    # that's intentional for a showcase board, and rebuild skips it as a feat board.
    if not vip and best_teammate_kill is not None and kills is not None:
        _kg = kills - best_teammate_kill
        if _kg > 0:
            updates.append(("Kill Gap", _kg, False, True, False))

    # Pacifist: highest scoreboard SCORE with 0 kills and <=10 takedowns (objective / support play).
    if is_pacifist and score and score > 0:
        updates.append(("Pacifist", score, False, False, True))

    # Score: highest scoreboard POINTS in a single match, one row per player,
    # top 10, ranked by score. Any real combat run with a read score qualifies
    # (pacifist objective runs have their own Pacifist score board). Landing on /
    # advancing it earns +1 (tagged 'Score' in the finalise path, like High Score).
    if not is_pacifist and score and score > 0:
        # personal_best (one row per player), NOT top_10 — the top_10 flag would trim
        # the DB to 10. Score keeps one row per player and is capped to 50 at
        # display time (see _sort_board_entries).
        updates.append(("Score", score, False, True, False))

    # Hybrid: a weapon-swap run (no single weapon). Its own board, ranked by
    # takedowns, one row per player. Excluded from weapon marks/boards elsewhere.
    if str(selected_weapon).strip() == "Hybrid" and takedowns:
        updates.append(("Hybrid", takedowns, False, True, False))

    # A run from before the last /reset_boards (someone editing an old one) or a Resubmit
    # after it must not land on the fresh weapon / map / Score boards.
    if not await _db.run_is_on_current_boards(message_link):
        from utils.board_reset import resets as _resets
        updates = [u for u in updates if not _resets(u[0])]

    # Board setup rows (small) fetched once; each board's ENTRIES are read targeted
    # inside the loop via the indexed get_leaderboard_by_board — no full-table scan.
    all_lb_rows = await _get_lb_records()

    for lb_name, score, top_10, personal_best, unlimited_top50 in updates:
        # Fixed-size top-10 boards (weapon / map / weapon-kills): cap the STORED board to its
        # real top 10 BEFORE the qualification below. The incremental path only evicts one row
        # per add, so a board already bloated with stale/duplicate rows stays bloated, and its
        # fake low "10th place" lets a sub-par score slip onto the board and fire a false High
        # Score (Roguedawg's 112 under a wall of 140s). Trimming here means the check compares
        # against real entries, the bogus entry is rejected, and the board self-heals on the
        # next submission — no manual /rebuild_boards needed. No-op on a board already <=10.
        if top_10:
            try:
                _trimmed = await _db.trim_board_to_top(lb_name, 10)
                if _trimmed:
                    print(f"[BOARD] trimmed {_trimmed} stale row(s) off {lb_name} (was bloated past top-10)")
            except Exception as _te:
                print(f"[BOARD] trim {lb_name} failed (continuing): {_te}")
        board_values = await _db.get_leaderboard_by_board(lb_name)
        # Find this player's existing entry and take their HIGHEST row as the bar to beat.
        # Match on discord_id OR name: matching on id alone missed legacy / name-variant
        # rows (blank or stale ids), so a LOWER run was treated as a fresh entry — it placed
        # at the bottom of the board, fired a FALSE High Score, and could overwrite the
        # player's real higher entry. Comparing against their best across id-or-name rows
        # fixes both the false High Score and the overwrite (and the inverse: a legit PB on
        # a legacy row no longer gets missed).
        _pn = (player_name or '').strip().lower()
        _mine = []
        for row in board_values:
            _rid = str(row[2] or '').strip()
            _rnm = (str(row[1]).strip().lower() if len(row) > 1 and row[1] else '')
            if (_rid and _rid == str(discord_id)) or (_pn and _rnm == _pn):
                _mine.append(int(row[3]) if len(row) > 3 and row[3] else 0)
        existing_score = max(_mine) if _mine else None
        existing_entry = existing_score is not None

        if lb_name == "Pacifist":
            # Per-player, one row each — ranked highest-score first, ties broken by
            # fewest takedowns (see _sort_board_entries / _prune_pacifist_board). Skip if
            # this exact run is already on the board; add it, then prune each player to
            # their single best run.
            if any(r[2] == discord_id and (r[4] if len(r) > 4 else '') == (message_link or '')
                   for r in board_values):
                continue
            await _db.add_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, selected_weapon)
            await _prune_pacifist_board()
            any_updated = True
            # Render in place: the generic render at the bottom of this loop is
            # skipped by the continue below, and it couldn't rank Pacifist anyway
            # (one row per player, td tiebreak). _render_board knows the rules.
            _pac_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == lb_name), None)
            if _pac_row:
                await _render_board(guild, _pac_row, lb_name)
            continue

        if unlimited_top50:
            # No cap — but skip if this exact submission link already on the board
            already_exists = any(
                r[2] == discord_id
                and (r[4] if len(r) > 4 else '') == (message_link or '')
                for r in board_values
            )
            if already_exists:
                continue
            await _db.add_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, selected_weapon)
            any_updated = True
            all_board = [int(r[3]) for r in board_values if len(r) > 3 and r[3]]
            all_board.append(score)
            all_board.sort(reverse=True)
            pos = all_board.index(score) + 1
            placements.append((lb_name, pos))
        elif personal_best:
            if existing_entry:
                if score > existing_score:
                    await _db.upsert_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, selected_weapon)
                    # Rank the new score against everyone ELSE. Exclude only the player's OWN
                    # old row (by discord_id) — the previous code dropped EVERY row equal to
                    # their old score, so a rival tied at that value was wrongly removed and
                    # the reported placement came out one (or more) too good.
                    board_scores = [int(r[3]) for r in board_values
                                    if len(r) > 3 and r[3] and str(r[2] or '') != str(discord_id)]
                    board_scores.append(score)
                    board_scores.sort(reverse=True)
                    pos = board_scores.index(score) + 1
                    # High Score = the run MOVES the board. A score above the player's
                    # existing entry moves it (climbs past another player, or advances the
                    # player's own row) — either way it counts. (A fresh entry onto the
                    # board is the new-entry branch below.)
                    # Capped boards (Score top-50, Kill Gap top-20): a personal best
                    # that still ranks beyond the cap isn't on the visible board, so it
                    # earns no mark/notification (the row is kept for records).
                    _cap = _BOARD_DISPLAY_CAP.get(lb_name)
                    if _cap is None or pos <= _cap:
                        any_updated = True
                        placements.append((lb_name, pos))
                else:
                    continue
            else:
                if top_10:
                    board_entries = list(board_values)
                    board_entries_sorted = sorted(
                        board_entries, key=lambda x: int(x[3]) if len(x) > 3 and x[3] else 0, reverse=True
                    )
                    if len(board_entries_sorted) >= 10:
                        lowest_score = int(board_entries_sorted[9][3]) if board_entries_sorted[9][3] else 0
                        if score <= lowest_score:
                            continue
                        # Evict the actual lowest-scoring row by identity — NOT by
                        # discord_id. Legacy entries have blank discord_ids, and
                        # deleting by ''+oldest nuked arbitrary high legacy rows.
                        await _db.delete_lowest_leaderboard_entry(lb_name)
                        board_values = await _db.get_leaderboard_by_board(lb_name)
                await _db.upsert_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, selected_weapon)
                board_scores = sorted([int(r[3]) for r in board_values if len(r) > 3 and r[3]], reverse=True)
                board_scores.append(score)
                board_scores.sort(reverse=True)
                pos = board_scores.index(score) + 1
                # Capped boards (Score top-50, Kill Gap top-20): a first entry ranking
                # below the cap is stored but earns no mark/notification (not visible).
                _cap = _BOARD_DISPLAY_CAP.get(lb_name)
                if _cap is None or pos <= _cap:
                    any_updated = True  # New entry on a board counts as a PB
                    placements.append((lb_name, pos))
        else:
            await _db.add_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, selected_weapon)
            any_updated = True
            board_scores = sorted([int(r[3]) for r in board_values if len(r) > 3 and r[3]], reverse=True)
            board_scores.append(score)
            board_scores.sort(reverse=True)
            pos = board_scores.index(score) + 1
            placements.append((lb_name, pos))

        lb_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == lb_name), None)
        if not lb_row:
            print(f"No leaderboards DB entry found for: {lb_name}")
            continue
        await _render_board(guild, lb_row, lb_name)

    # The map board's Kills / Kill Share / Warlord sections are computed LIVE from all
    # submissions when it is drawn, so it needs redrawing even when this run's TAKEDOWNS didn't
    # move the ranking (the recurring "map kill record didn't update" report). Queued twice is
    # drawn once.
    if (selected_map and str(selected_map).strip() and str(selected_map).strip().lower() != 'none'
            and faction and str(faction).strip() and takedowns > 0 and not is_pacifist):
        _mrow = next((r for r in all_lb_rows if r['Leaderboard Name'] == map_lb_name), None)
        if _mrow:
            await _render_board(guild, _mrow, map_lb_name)

    return any_updated, placements


# Boards that have their own qualifying rules / are unlimited — handled by
# /backfill_feat_boards, NOT by the weapon/map rebuild below.
# Single source of truth lives in utils.boards (pure + unit-tested). Imported under
# the existing private name so every `from cogs.leaderboards import _FEAT_BOARD_NAMES`
# keeps working.
from utils.boards import FEAT_BOARD_NAMES as _FEAT_BOARD_NAMES


def _board_header(lb_name):
    """Content for a board's starter message. A feat board with an emoji shows it
    as the forum thread PREVIEW — otherwise Discord renders an embed-only message
    as 'Click to see attachment'. Empty for weapon/map boards (they carry a
    decorative top spacer instead)."""
    if lb_name in _FEAT_BOARD_NAMES:
        return getattr(config, 'FEAT_EMOJIS', {}).get(lb_name, "") or ""
    return ""


# Boards with a dedicated renderer that OWNS its whole forum post. Generic reframe/
# refresh must DELEGATE to these, never draw a generic (empty) board over them — that
# was painting "Titles board - Takedowns / No entries yet" over the real All-Time
# Titles board (and would clobber the Hundred Handed board the same way). Each lives
# alone in its own thread.
_SPECIAL_BOARD_NAMES = {"The Hundred Handed", "Titles board"}


async def _render_special_board(guild, lb_name):
    """Draw a special board via its own renderer (never the generic path)."""
    if lb_name == "The Hundred Handed":
        await refresh_hundred_handed_board(guild)
    elif lb_name == "Titles board":
        from cogs.favourites import refresh_all_time_titles_board
        await refresh_all_time_titles_board(guild)


def _board_jump_path(rec):
    """'thread_id/first_message_id' path for deep links that land ON the board
    embed instead of wherever the thread happens to open. Falls back to the
    bare thread id when no message id is recorded yet."""
    tid = str(rec.get('Thread ID') or '').strip()
    mm = _re.search(r'\d{17,20}', str(rec.get('Message ID') or ''))
    return f"{tid}/{mm.group(0)}" if (tid and mm) else tid


def _nav_view(guild_id, context='board'):
    """Stateless link-button nav row for the bottom of a thread — the way back
    out after a deep link drops someone in. Context-aware: the first button
    relates to where you ARE (Ledger for boards, Archive Index for player
    cards), then Main and the 💯 submissions channel everywhere. Link buttons
    never expire."""
    def _btn(label, emoji, channel_id):
        return discord.ui.Button(style=discord.ButtonStyle.link, label=label, emoji=emoji,
                                 url=f'https://discord.com/channels/{guild_id}/{channel_id}')
    v = discord.ui.View(timeout=None)
    if context == 'card':
        v.add_item(_btn('Archive Index', '📇', config.REGISTRY_INDEX_THREAD_ID))
    else:
        v.add_item(_btn('Ledger', '🗂️', config.LEDGER_ENTRANCE_CHANNEL_ID))
    v.add_item(_btn('Main', '🏠', config.MAIN_CHANNEL_ID))
    v.add_item(_btn('100', '💯', config.SUBMISSIONS_CHANNEL_ID))
    return v


def _kills_board_name(weapon):
    """Per-weapon Highest Kills board, shares the weapon's thread."""
    return f"{weapon} Kills"


def _is_kills_board(name):
    # "Messer Kills" yes; "100 Kills" is a feat board, not a weapon kills board
    return name.endswith(' Kills') and name not in _FEAT_BOARD_NAMES


def _classify_board(name, board_type):
    """Return 'map', 'map_kills', 'feat', 'weapon', or 'weapon_kills' for a board."""
    t = (board_type or '').strip().lower()
    if t == 'map_kills':
        return 'map_kills'
    if _is_kills_board(name):
        # A kills companion: map-kills ("{Map} - {Faction} Kills") vs weapon-kills.
        _base = name[:-6]  # strip trailing " Kills"
        if ' - ' in _base and _base.split(' - ')[0] in config.MAP_ATTACK_DEFENSE:
            return 'map_kills'
        return 'weapon_kills'
    if t == 'map' or (' - ' in name and name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE):
        return 'map'
    if name in _FEAT_BOARD_NAMES:
        return 'feat'
    return 'weapon'


def _related_boards_field(lb_name, board_names, thread_by_name):
    """(field_name, value) linking the other weapon boards that share a subclass
    with this weapon, or None. Weapon boards only: map boards stack every faction
    in one thread, so a cross-link there points nowhere useful. Uses config.GUILD_ID."""
    gid = getattr(config, "GUILD_ID", 0)
    # Map board -> link the OTHER maps (one entry per map thread).
    if " - " in lb_name and lb_name.split(" - ")[0] in getattr(config, "MAP_ATTACK_DEFENSE", {}):
        my_map = lb_name.split(" - ")[0]
        seen = {}
        for nm in board_names:
            if " - " in nm and nm.split(" - ")[0] in config.MAP_ATTACK_DEFENSE:
                mp = nm.split(" - ")[0]
                _tid = (thread_by_name.get(nm) or "").strip()
                if mp != my_map and mp not in seen and _tid:
                    seen[mp] = _tid
        _mlinks = [f"[{mp}](https://discord.com/channels/{gid}/{_t})" for mp, _t in sorted(seen.items())]
        return ("Related Maps", " · ".join(_mlinks[:12])) if _mlinks else None
    if " - " in lb_name:   # any other " - " board -> no siblings
        return None
    sp = getattr(config, "_SUBCLASS_PRIMARIES", {})
    sibs = set()
    for _sc, ws in sp.items():
        if lb_name in ws:
            sibs.update(ws)
    sibs.discard(lb_name)
    sibs = [w for w in sibs if w in board_names]
    if not sibs:
        return None
    links = []
    for w in sorted(sibs):
        tid = (thread_by_name.get(w) or "").strip()
        if tid:
            links.append(f"[{w}](https://discord.com/channels/{gid}/{tid})")
    return ("Related Weapons", " · ".join(links[:10])) if links else None


def _safe_int(v, default=0):
    try:
        return int(str(v).strip())
    except (ValueError, TypeError):
        return default


async def _sort_board_entries(lb_name, entries):
    """Sort a board's entry dicts for display. Pacifist shows ONE row per player
    (their best run), ranked by score descending — ties broken by fewest takedowns;
    takedowns are pulled from each entry's linked submission and stashed on 'td' for
    the '{td} TD · {score}' display. Every other board ranks by score descending.
    Shared by _render_board and the /refresh commands so ordering can't drift."""
    # Tie-break equal scores by the OLDEST submission — whoever REACHED the score
    # first holds the rank, so a later identical score can't leapfrog them.
    # leaderboard_data stores no timestamp, so map each row to its submission's
    # time via message_link (submissions col12 -> col0). Unknown time sorts last.
    _subs_all = await _db.get_all_submissions()
    _link2ts, _link2k = {}, {}
    for _s in _subs_all:
        if len(_s) > 12 and _s[12] and _s[12].strip():
            _lk = _s[12].strip()
            _link2ts.setdefault(_lk, (_s[0] or '').strip() or '9999')
            try:
                _link2k.setdefault(_lk, int(_s[8]))
            except (ValueError, TypeError, IndexError):
                pass
    def _tie(en):
        # Equal score -> more KILLS ranks higher; if kills also tie, the OLDEST
        # submission holds the rank. Missing kills sorts after real ones.
        _lk = (en.get('link') or '').strip()
        return (-_link2k.get(_lk, -1), _link2ts.get(_lk) or '9999')
    if lb_name == "Hybrid":
        # One row per player, best takedowns; ties by score.
        best = {}
        for e in entries:
            did = (e.get('did') or '').strip() or ('name:' + (e.get('player') or '').strip().lower())
            try:
                _sc = int(e.get('score') or 0)
            except (ValueError, TypeError):
                _sc = 0
            if did not in best or _sc > int(best[did].get('score') or 0):
                best[did] = e
        return sorted(best.values(), key=lambda e: (-int(e.get('score') or 0),) + _tie(e))
    if lb_name == "Score":
        # One row per player (their best-scoring match), capped to the top 50 by
        # score. The board stores one row per player, but a big community makes the
        # list very long — 50 keeps it readable without trimming it to a top-10.
        best = {}
        for e in entries:
            did = (e.get('did') or '').strip() or ('name:' + (e.get('player') or '').strip().lower())
            try:
                _sc = int(e.get('score') or 0)
            except (ValueError, TypeError):
                _sc = 0
            if did not in best or _sc > int(best[did].get('score') or 0):
                best[did] = e
        return sorted(best.values(), key=lambda e: (-int(e.get('score') or 0),) + _tie(e))[:50]
    if lb_name == "Kill Gap":
        # One row per player (their biggest kills-over-best-teammate gap), capped to
        # the top 20 by gap. Same shape as the Score board, smaller cap.
        best = {}
        for e in entries:
            did = (e.get('did') or '').strip() or ('name:' + (e.get('player') or '').strip().lower())
            try:
                _sc = int(e.get('score') or 0)
            except (ValueError, TypeError):
                _sc = 0
            if did not in best or _sc > int(best[did].get('score') or 0):
                best[did] = e
        return sorted(best.values(), key=lambda e: (-int(e.get('score') or 0),) + _tie(e))[:20]
    if lb_name != "Pacifist":
        _sorted = sorted(entries, key=lambda x: (-int(x.get('score') or 0),) + _tie(x))
        # Weapon / map / kills boards are top-10. Guard the DISPLAY so a bloated
        # board (legacy or backfill rows that skipped the insert-time eviction)
        # can never render more than 10. Feat boards are unlimited and pass through.
        if _classify_board(lb_name, '') in ('weapon', 'map', 'weapon_kills'):
            return _sorted[:10]
        # Feat boards (TUFF, 100 Kills, Flawless…) stack unbounded rows and "go off" like a
        # full ladder. The render packs the long list across as many messages as it needs
        # (see _pack_embeds), so it no longer overflows Discord's 6000-char/message cap.
        # Currently UNCAPPED — every qualifying run is shown so no one ranked outside a
        # top-N is invisible. Trade-off is a forever-growing per-run board = more messages
        # re-edited on each refresh; revisit a cap (e.g. top-100) if it gets unwieldy.
        # (Score stays capped at 50 above; this branch is the feat boards only.)
        return _sorted
    subs = _subs_all
    tdl = {}
    for s in subs:
        if len(s) > 12 and s[12].strip():
            try:
                tdl[s[12].strip()] = int(s[7])
            except (ValueError, TypeError):
                pass
    for en in entries:
        en['td'] = tdl.get((en.get('link') or '').strip())
    def _rank(en):
        return (-en['score'], en['td'] if en['td'] is not None else 999)
    best = {}
    for en in entries:
        pid = (en.get('did') or '').strip() or ('name:' + (en.get('player') or '').strip().lower())
        if pid not in best or _rank(en) < _rank(best[pid]):
            best[pid] = en
    return sorted(best.values(), key=_rank)


async def _prune_pacifist_board():
    """Pacifist board keeps ONE row per player — their highest-scoring run (ties
    broken by fewest takedowns) — so a specialist can't crowd it with duplicates.
    Takedowns are read from each entry's linked submission (board rows store only
    score, so ranking is derived on the fly — no schema change / migration needed)."""
    rows = await _db.get_leaderboard_by_board("Pacifist")
    subs = await _db.get_all_submissions()
    td_by_link = {}
    for s in subs:
        if len(s) > 12 and s[12].strip():
            try:
                td_by_link[s[12].strip()] = int(s[7])
            except (ValueError, TypeError):
                pass
    def _key(r):
        lnk = (r[4] if len(r) > 4 else '').strip()
        td = td_by_link.get(lnk, 999)
        sc = int(r[3]) if len(r) > 3 and r[3] else 0
        return (-sc, td)                        # best score first, then fewest takedowns
    by_player = {}
    for r in rows:
        pid = (r[2] or '').strip() or ('name:' + (r[1] or '').strip().lower())
        by_player.setdefault(pid, []).append(r)
    deleted = 0
    for _pid, plist in by_player.items():
        plist.sort(key=_key)
        for extra in plist[1:]:
            lnk = (extra[4] if len(extra) > 4 else '').strip()
            if lnk:
                await _db.delete_leaderboard_entry_by_link("Pacifist", lnk)
                deleted += 1
    return deleted


async def _peasant_embed():
    """Build the Peasant board embed: one section per map, one row per player per
    map (best score), showing score / TD / K. Reads the isolated peasant_runs
    table, so it never touches marks, weapon boards, or mastery."""
    runs = await _db.get_peasant_runs()
    # Map discord_id -> registry card thread so names can link to profiles.
    try:
        _players = await _db.get_all_players()
        _thread_by_id = {(pr[0] or '').strip(): (str(pr[2]).strip() if len(pr) > 2 and pr[2] else '')
                         for pr in _players}
    except Exception:
        _thread_by_id = {}
    _gid = getattr(config, 'GUILD_ID', 0)

    def _namelink(did, name):
        tid = _thread_by_id.get((did or '').strip(), '')
        if tid and _gid:
            return f"[{md_safe(name)}](https://discord.com/channels/{_gid}/{tid})"
        return f"`{name}`"

    emoji = getattr(config, 'PEASANT_EMOJI', '👨')

    def _row_line(idx, r, show_map=False):
        _sc = r.get('score') or 0
        _link = (r.get('message_link') or '').strip()
        _scstr = f"[{_sc:,}]({_link})" if _link else f"{_sc:,}"
        _nm = _namelink(r.get('discord_id'), r.get('player_name'))
        _mp = f"  ·  _{(r.get('map') or '').strip()}_" if show_map else ""
        return (f"`{idx}.` {_nm} — **{_scstr}**  ·  "
                f"{r.get('takedowns') or 0} TD  ·  {r.get('kills') or 0} K  ·  "
                f"{r.get('deaths') or 0} D{_mp}")

    def _is_extraction(r):
        return (r.get('kind') or 'performance') == 'extraction'

    # Board 1 — Successful Peasant Extractions: every surviving run STACKS, ranked by
    # score (like TUFF). Map shown per row; deaths are 0 by definition of survival.
    ext = discord.Embed(title=f"{emoji}  Successful Peasant Extractions", colour=0xC9A24B)
    _ext_runs = sorted([r for r in runs if _is_extraction(r)], key=lambda r: -(r.get('score') or 0))[:15]
    if _ext_runs:
        ext.description = "\n".join(_row_line(i, r, show_map=True) for i, r in enumerate(_ext_runs, 1))[:4096]
    else:
        ext.description = "*Survive to the end of a peasant match to land here.  Score · TD · K · Map*"
    ext.set_footer(text="Made it to the end as a peasant — win or loss. Every run stacks.")

    # Board 2 — Peasant Performances: best single peasant life per player, per map.
    perf = discord.Embed(title=f"{emoji}  Peasant Performances", colour=0xC9A24B)
    for mp in getattr(config, 'PEASANT_MAPS', ['Coxwell', 'Bridgetown']):
        best = {}
        for r in runs:
            if _is_extraction(r) or (r.get('map') or '').strip() != mp:
                continue
            pid = (r.get('discord_id') or '').strip() or ('name:' + (r.get('player_name') or '').strip().lower())
            if pid not in best or (r.get('score') or 0) > (best[pid].get('score') or 0):
                best[pid] = r
        rows = sorted(best.values(), key=lambda r: -(r.get('score') or 0))[:15]
        val = "\n".join(_row_line(i, r) for i, r in enumerate(rows, 1)) if rows else "*Score · TD · K · D*"
        perf.add_field(name=f"{mp} · Agatha", value=val[:1024], inline=False)
    perf.set_footer(text="Best single peasant life per player, per map.")
    return [ext, perf]


async def render_peasant_board(guild):
    """Re-render the Peasant board at its stored message (any channel/thread)."""
    ptr = await _db.get_peasant_board()
    if not ptr or not ptr[0] or not ptr[1]:
        return
    try:
        embs = await _peasant_embed()
        cid = int(ptr[0])
        # Resolve a channel OR a thread. guild.get_channel() returns None for threads,
        # so fall through to the thread getter and finally an API fetch.
        ch = (guild.get_channel_or_thread(cid) if hasattr(guild, "get_channel_or_thread")
              else (guild.get_channel(cid) or guild.get_thread(cid)))
        if ch is None:
            ch = await guild.fetch_channel(cid)
        # A forum/thread board auto-archives after inactivity; editing a message in an
        # archived thread silently fails and freezes the board. Unarchive it first.
        if isinstance(ch, discord.Thread) and ch.archived:
            try:
                await ch.edit(archived=False)
            except Exception:
                pass
        msg = await ch.fetch_message(int(ptr[1]))
        await msg.edit(embeds=embs)
    except Exception as e:
        import traceback
        print(f"[PEASANT] board render failed: {e!r}\n{traceback.format_exc()}")


def _thread_board_order(records, thread_id_str):
    """Board names that share a thread, ordered for a reframe: a base board before its
    Kills companion, otherwise stable by name. Single-board (feat) threads return one."""
    tid = str(thread_id_str or '').strip()
    names = [r['Leaderboard Name'] for r in records
             if str(r.get('Thread ID') or '').strip() == tid and r.get('Leaderboard Name')]
    return sorted(names, key=lambda nm: (1 if _is_kills_board(nm) else 0, nm))


# ── Drawing queue ─────────────────────────────────────────────────────────────
# _BOARD_LOCK protects the board DATA. Drawing used to happen inside it, and one slow draw
# (a thread being wiped and reposted, or Discord limiting edits) kept every other run waiting
# until it timed out. So _render_board only queues: workers draw from the saved rows, one draw
# per thread at a time, and several requests for one board become a single draw.
_DRAW_WORKERS = 3
_draw_queue = collections.OrderedDict()     # board name -> guild
_drawing = set()                            # names being drawn right now
_draw_tasks = set()
_draw_locks = {}                            # thread id -> Lock. Never take _BOARD_LOCK inside one.


def _draw_lock(thread_id):
    return _draw_locks.setdefault(str(thread_id), asyncio.Lock())


async def _render_board(guild, lb_row, lb_name):
    """Have a board redrawn from its saved rows, in the background. Returns at once."""
    _draw_queue.setdefault(lb_name, guild)
    if len(_draw_tasks) < _DRAW_WORKERS:
        task = asyncio.create_task(_draw_worker())
        _draw_tasks.add(task)
        task.add_done_callback(_draw_tasks.discard)


def pending_draws():
    """Boards still to be drawn, for a restart to pick up."""
    return list(dict.fromkeys([*_drawing, *_draw_queue]))


async def _draw_worker():
    from utils.helpers import run_capped, nerve_alert, get_bot_ref
    while True:
        # A board being drawn right now stays queued: whoever is drawing it comes back for it.
        lb_name = next((n for n in _draw_queue if n not in _drawing), None)
        if lb_name is None:
            break
        guild = _draw_queue.pop(lb_name)
        thread_id = None
        _drawing.add(lb_name)
        try:
            rec = next((r for r in await _get_lb_records() if r['Leaderboard Name'] == lb_name), None)
            if rec:
                thread_id = str(rec.get('Thread ID') or lb_name)
                async with _draw_lock(thread_id):
                    await run_capped(_draw_board(guild, rec, lb_name), 600)
        except Exception as e:
            print(f"[DRAW] {lb_name}: {e!r}")
            if isinstance(e, asyncio.TimeoutError):
                if thread_id and thread_id.isdigit():
                    _repaint_due[int(thread_id)] = time.time() + 300
                await nerve_alert(get_bot_ref(), "slow board drawing (runs are not affected)", f"{lb_name}: {e}")
        finally:
            _drawing.discard(lb_name)
    # Here, not in the done callback: that runs a moment later, and a board queued in between
    # would see a full set of workers and be left waiting.
    _draw_tasks.discard(asyncio.current_task())


async def _draw_board(guild, lb_row, lb_name):
    """Draw a single board's Discord messages from its current DB rows."""
    # Peasant has its own table + two-section renderer; route generic refreshes
    # to it so a rebuild can't clobber the custom post with an empty normal render.
    if lb_name == getattr(config, 'PEASANT_BOARD', 'Peasant'):
        await render_peasant_board(guild)
        return
    # Special boards (All-Time Titles, Hundred Handed) own their whole post via a
    # dedicated renderer — a rebuild must DELEGATE, never paint an empty generic board
    # over them. This is the path /rebuild_boards uses; it was missing the check that
    # the reframe/refresh paths already have, so a full rebuild drew the stray
    # "Titles board - Takedowns / No entries yet" over the real board.
    if lb_name in _SPECIAL_BOARD_NAMES:
        await _render_special_board(guild, lb_name)
        return
    # A board with no thread/message ids was never set up in Discord — skip it
    # rather than crashing the whole rebuild on int('').
    thread_raw = str(lb_row.get('Thread ID') or '').strip()
    msg_raw = str(lb_row.get('Message ID') or '').strip()
    if not thread_raw or not msg_raw:
        print(f"[REBUILD] Skipping render for '{lb_name}' — no thread/message id.")
        return
    board_rows = await _db.get_leaderboard_by_board(lb_name)
    entries = []
    for row in board_rows:
        entries.append({
            'player': row[1] if len(row) > 1 else '',
            'did': row[2] if len(row) > 2 else '',
            'score': _safe_int(row[3]) if len(row) > 3 else 0,
            'link': row[4] if len(row) > 4 else '',
            'weapon': row[5] if len(row) > 5 else '',
        })
    entries = await _sort_board_entries(lb_name, entries)
    show_weapon = lb_name in ("100 Kills", "200 Takedowns")
    score_prefix = "+" if lb_name == "TUFF" else ""
    is_map = (lb_row.get('Type', '').strip().lower() == 'map') or (' - ' in lb_name and lb_name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE)
    embeds = await _rated_embeds(lb_name, entries, is_map, None, 0, show_weapon, score_prefix, True)
    header_content = _map_header(lb_name) if is_map else _board_header(lb_name)
    thread_id = int(thread_raw)
    message_ids = [int(m) for m in _re.findall(r'\d{17,20}', msg_raw)]
    if not message_ids:
        print(f"[REBUILD] Skipping render for '{lb_name}' — no valid message ids.")
        return
    try:
        thread = guild.get_channel(thread_id) or await guild.fetch_channel(thread_id)
        # If the tracked message is gone, a plain re-send lands the board at the thread
        # END, after the top/bottom decorations — orphaning the frame. Reframe the whole
        # thread (top deco, board(s), bottom deco + nav, in order) instead. Called under
        # _BOARD_LOCK already, so use the no-lock inner reframe.
        _alive = True
        try:
            await thread.fetch_message(message_ids[0])
        except discord.NotFound:
            _alive = False
        except Exception:
            _alive = True   # transient fetch error -> assume alive, let the edit retry
        # If the tracked message is gone, OR the board now needs a different NUMBER of
        # messages than it has (it grew/shrank past a 6000-char boundary), a plain edit
        # can't place the extra/removed messages correctly. Reframe the whole thread so
        # every message sits in order between the decorations.
        if (not _alive) or (len(_pack_embeds(embeds)) != len(message_ids)):
            _order = _thread_board_order(await _get_lb_records(), thread_raw)
            await _reframe_thread_inner(guild, thread, _order or [lb_name])
            return
        new_ids = await _sync_board_messages(thread, embeds, message_ids, msg_content=header_content, close_frame=_is_kills_board(lb_name))
        if new_ids != message_ids:
            await _db.update_leaderboard_messages(lb_name, '|'.join(str(m) for m in new_ids))
    except Exception as e:
        print(f"Discord update error for {lb_name}: {e}")


async def rebuild_score_boards(guild, board_names=None, only_player=None, render=True, force_render=False):
    """Rebuild weapon + map boards from the full submission history.

    Additive by design: recovers each player's best qualifying score per board
    (weapon boards exclude VIP runs, map boards include them), merges it with
    whatever is already on the board (keeping the higher score so true legacy
    entries with no matching submission are preserved), then re-caps to top-10.

    board_names — restrict to these boards (None = every weapon + map board).
    only_player — restrict the submission scan to one discord_id (used by edits).
    """
    all_lb_records = await _get_lb_records()
    all_subs = await _db.get_board_submissions()   # only runs since the last /reset_boards
    summary = {'boards': 0, 'added': 0, 'updated': 0, 'evicted': 0, 'skipped': 0,
               'changed_boards': []}   # names whose rows changed (or all, with force_render)
    _to_render = []   # (rec, board_name) collected here, rendered in bounded parallel below

    for rec in all_lb_records:
        nm = rec['Leaderboard Name']
        kind = _classify_board(nm, rec.get('Type', ''))
        if kind not in ('weapon', 'map', 'weapon_kills'):
            continue
        if board_names is not None and nm not in board_names:
            continue
        # Snapshot the change counters so we can SKIP re-rendering (the slow, rate-
        # limited Discord edit) any board whose rows did not actually change. A render-
        # logic change (e.g. new hyperlinks) needs force_render=True to repaint anyway.
        _snap = (summary['added'], summary['updated'], summary['evicted'])

        # 1. Best qualifying submission per player for this board.
        best = {}  # discord_id -> (score, player_name, link, weapon)
        for s in all_subs:
            if len(s) < 13:
                continue
            if len(s) > 11 and s[11] and 'Unlisted' in str(s[11]):
                continue  # unlisted runs stay off boards on rebuilds too
            did = s[2] or ''
            if only_player is not None and did != str(only_player):
                continue
            pname_s = (s[1] or '').strip()
            # Legacy submissions have blank discord_ids. Key them by name (synthetic
            # "legacy:<name>" id) so they still land on boards AND re-runs stay
            # idempotent (upsert on the synthetic id updates in place).
            key = did if did else (f"legacy:{pname_s.lower()}" if pname_s else '')
            try:
                td = int(s[7]) if s[7] else 0
            except (ValueError, TypeError):
                td = 0
            try:
                _k = int(s[8]) if s[8] else 0
            except (ValueError, TypeError):
                _k = 0
            # Pacifist run (0 kills, <=10 TD) — the live path keeps these OFF weapon/map
            # boards (they own the Pacifist board). rebuild_score_boards lacked this guard,
            # so a rebuild/reconcile could add one to a sparse board. (weapon_kills is 0
            # kills -> score 0, already dropped by the score<=0 check below.)
            _is_pac = (_k == 0 and td <= 10)
            if kind == 'weapon':
                if s[3] != nm:
                    continue
                if is_vip(s[10]):  # VIP excluded from weapon boards
                    continue
                if _is_pac:
                    continue
                score = td
            elif kind == 'weapon_kills':
                if s[3] != nm[:-6]:  # strip " Kills" to get the weapon name
                    continue
                if is_vip(s[10]):  # VIP excluded, same as TD boards
                    continue
                try:
                    score = int(s[8]) if s[8] else 0
                except (ValueError, TypeError):
                    score = 0
            else:  # map board: "{map} - {faction}"
                # Normalize the raw vision map string ("Escape from Falmire",
                # "The Battle of Falmire"…) to the canonical key before matching, or a run
                # stored under a variant name never lands on the canonical "{Map} - {Faction}"
                # board — leaving it under-populated so low runs wrongly fill its top-10.
                _sm = config.MAP_ALIASES.get((s[5] or '').strip().lower(), (s[5] or '').strip())
                if f"{_sm} - {s[6]}" != nm:
                    continue
                if _is_pac:  # pacifist runs stay off map boards too
                    continue
                score = td
            if score <= 0 or not key:
                continue
            cur = best.get(key)
            if cur is None or score > cur[0]:
                best[key] = (score, s[1] or '', s[12] or '', s[3] or '')

        # 2. Merge additively with existing entries (keep the higher score).
        existing_rows = await _db.get_leaderboard_by_board(nm)
        existing_by_id = {}
        for r in existing_rows:
            eid = (r[2] if len(r) > 2 else '') or ''
            ename = (r[1] if len(r) > 1 else '').strip()
            ekey = eid if eid else (f"legacy:{ename.lower()}" if ename else '')
            esc = _safe_int(r[3]) if len(r) > 3 else 0
            if ekey and (ekey not in existing_by_id or esc > existing_by_id[ekey]):
                existing_by_id[ekey] = esc
        for key, (score, pname, link, wpn) in best.items():
            ex = existing_by_id.get(key)
            # On an EDIT rebuild (only_player set) the player's submission is authoritative —
            # replace their board entry even if lower, so an edited-DOWN score corrects the
            # board. Otherwise keep-higher would strand the old, higher, pre-edit value
            # (e.g. a 130 corrected from a mis-read 180 kept showing 180).
            if ex is not None and score <= ex and only_player is None:
                continue
            # For name-keyed legacy entries, clear any stale blank-id row for that
            # name first so the synthetic-id upsert doesn't leave a duplicate.
            if key.startswith('legacy:'):
                await _db.delete_blank_id_entries_by_name(nm, pname)
            await _db.upsert_leaderboard_entry(nm, pname, key, score, link, wpn)
            if ex is None:
                summary['added'] += 1
            else:
                summary['updated'] += 1

        # 3. Cap to top-10 (weapon + map boards are top-10 boards). Trim by
        # deleting the true lowest row each time — origin-agnostic, so a low
        # submission-backed entry goes before an equal/higher legacy one.
        rows = await _db.get_leaderboard_by_board(nm)
        for _ in range(max(0, len(rows) - 10)):
            await _db.delete_lowest_leaderboard_entry(nm)
            summary['evicted'] += 1

        summary['boards'] += 1
        _changed = (summary['added'], summary['updated'], summary['evicted']) != _snap
        if force_render or _changed:
            summary['changed_boards'].append(nm)
            if render:
                _to_render.append((rec, nm))
        else:
            summary['skipped'] += 1

    # Render the changed boards. The DB compute above is sequential; the slow part is the
    # Discord message edits, so fan those out. Boards that SHARE a thread (a weapon's
    # TD + Kills, a map's two factions) must render sequentially so they can't race the
    # thread's bottom-frame / message edits; DIFFERENT threads render in parallel. discord.py
    # paces each channel's own rate-limit bucket for us, so we just cap the fan-out to stay
    # well clear of the per-IP Cloudflare invalid-request (429) ceiling. This turns a serial
    # ~15-min full rebuild into a few minutes without a second bot.
    if render and _to_render:
        _by_thread = {}
        for _rec, _nm in _to_render:
            _tid = str(_rec.get('Thread ID') or '').strip()
            _by_thread.setdefault(_tid, []).append((_rec, _nm))
        _sem = asyncio.Semaphore(max(1, int(getattr(config, 'REBUILD_RENDER_CONCURRENCY', 8))))

        async def _render_group(_group):
            async with _sem:
                for _rec, _nm in _group:
                    try:
                        await _render_board(guild, _rec, _nm)
                    except Exception as _rre:
                        print(f"[REBUILD] render error for {_nm}: {_rre}")

        await asyncio.gather(*(_render_group(_g) for _g in _by_thread.values()))

    return summary


async def rebuild_boards_locked(guild, board_names=None, force_render=False):
    """rebuild_score_boards for WHOLE-SERVER rebuilds (daily reconcile, /rebuild_boards).

    The row maths runs under the board lock, so a live submission, edit or removal can't race
    it. The redraws are queued. Do NOT call while already holding the lock."""
    async with _board_lock():
        summary = await rebuild_score_boards(
            guild, board_names=board_names, render=False, force_render=force_render)
    recs = {r['Leaderboard Name']: r for r in await _get_lb_records()}
    for nm in summary['changed_boards']:
        rec = recs.get(nm)
        if not rec:
            continue
        await _render_board(guild, rec, nm)
    return summary


async def reseed_feat_boards_for_run(guild, player_name, discord_id, link,
                                     kills, takedowns, weapon, feats, render=True,
                                     second_place_td=None, vip=False, best_teammate_kill=None):
    """Ensure ONE run's unlimited feat-board rows (100 Kills / 200 Takedowns / Triple /
    Flawless) exist, adding any that qualify by the run's stats/feats but are missing.

    best_teammate_kill is accepted so edit/reparse callers can pass it uniformly, but Kill
    Gap is a PERSONAL-BEST board (one row/player, top-20), NOT an unlimited feat board — it's
    re-placed by update_leaderboards on edits, exactly like the Score board, so it is
    deliberately NOT in the reseed targets below (adding it here would duplicate per-run rows).

    These boards are NOT covered by rebuild_score_boards, so an edit that cleared a
    run's rows by link (or a failed re-add) could strand them and undercount the card.
    Idempotent: keyed by the run's message link, so it never duplicates a row that is
    already there. Returns the list of board names it re-seeded."""
    if not link:
        return []
    feats_s = feats if isinstance(feats, str) else ", ".join(feats or [])
    is_pacifist = (kills == 0 and takedowns <= 10)
    if 'Unlisted' in feats_s or is_pacifist:
        return []
    targets = []
    if kills >= 100:
        targets.append(("100 Kills", kills))
    if takedowns >= 200:
        targets.append(("200 Takedowns", takedowns))
    if 'Triple' in feats_s:
        targets.append(("Triple", takedowns))
    if 'Flawless' in feats_s and takedowns > 0:
        targets.append(("Flawless", takedowns))
    # TUFF (kills minus best teammate's takedowns) is an unlimited feat board too, so it
    # belongs in the reseed set alongside 100 Kills / 200 TD. Without it, a reparse or a
    # startup reconcile restores second_place_td but never lays down the TUFF row, so a
    # thin carry silently vanishes even after a mod re-reads the card. VIP excluded, same
    # as the live update path. Idempotent by link like the rest.
    if (not vip and second_place_td is not None and kills is not None
            and (kills - second_place_td) > 0):
        targets.append(("TUFF", kills - second_place_td))
    added = []
    for board, score in targets:
        rows = await _db.get_leaderboard_by_board(board)
        if any((r[4].strip() if len(r) > 4 and r[4] else '') == link for r in rows):
            continue  # this run already has a row on this board
        await _db.add_leaderboard_entry(board, player_name, discord_id, score, link, weapon)
        added.append(board)
    if render and added:
        _recs = await _get_lb_records()
        for board in added:
            _rec = next((r for r in _recs if r['Leaderboard Name'] == board), None)
            if _rec:
                await _render_board(guild, _rec, board)
    return added


async def post_scorecard_to_threads(guild, lb_names, original_message):
    """Re-upload scorecard image to each leaderboard thread."""
    if not original_message.attachments:
        return
    attachment = original_message.attachments[0]
    if not (attachment.content_type or "").startswith("image/"):
        return
    try:
        import aiohttp, io as _io
        async with aiohttp.ClientSession() as session:
            async with session.get(attachment.url) as resp:
                if resp.status != 200:
                    return
                image_bytes = await resp.read()
    except Exception as e:
        print(f"[SCORECARD_UPLOAD] Fetch failed: {e}")
        return

    all_lb_rows = await _get_lb_records()
    posted = set()
    for lb_name in lb_names:
        lb_row = next((r for r in all_lb_rows if r["Leaderboard Name"] == lb_name), None)
        if not lb_row:
            continue
        thread_id = int(lb_row["Thread ID"])
        if thread_id in posted:
            continue
        try:
            thread = guild.get_channel(thread_id) or await guild.fetch_channel(thread_id)
            import io as _io2
            await thread.send(file=discord.File(_io2.BytesIO(image_bytes), filename=attachment.filename))
            posted.add(thread_id)
            print(f"[SCORECARD_UPLOAD] Posted to {lb_name} thread {thread_id}")
        except Exception as e:
            print(f"[SCORECARD_UPLOAD] Failed for {lb_name}: {e}")


async def get_leaderboard_entries(name):
    rows = await _db.get_all_leaderboard_data()
    entries = []
    for row in rows:
        if row[0] == name:
            entries.append({
                'player': row[1] if len(row) > 1 else '',
                'did': row[2] if len(row) > 2 else '',
                'score': int(row[3]) if len(row) > 3 and row[3] else 0,
                'link': row[4] if len(row) > 4 else '',
                'weapon': row[5] if len(row) > 5 else ''
            })
    return sorted(entries, key=lambda x: x['score'], reverse=True)


def pack_chunks_into_slots(chunks, num_slots):
    if num_slots == 0:
        return []

    if len(chunks) <= num_slots:
        packed = list(chunks)
        while len(packed) < num_slots:
            packed.append("​")
        return packed

    packed = list(chunks[:num_slots - 1])
    last = chunks[num_slots - 1]
    for extra in chunks[num_slots:]:
        candidate = last + "\n" + extra
        if len(candidate) <= 1900:
            last = candidate
        else:
            last = last + "\n*...continued*"
            break
    packed.append(last)
    return packed


def format_leaderboard_text(entries, overflow=0, show_weapon=False, score_prefix=""):
    if not entries:
        return ["No entries yet."]

    lines = []
    for idx, e in enumerate(entries, 1):
        weapon_str = f" — *{e['weapon']}*" if show_weapon and e.get('weapon') else ""
        score_str = f"{score_prefix}{e['score']}"
        if e['link']:
            lines.append(f"{idx}. **{e['player']}** — [{score_str}]({e['link']}){weapon_str}")
        else:
            lines.append(f"{idx}. **{e['player']}** — {score_str}{weapon_str}")

    if overflow > 0:
        lines.append(f"*...and {overflow} more entries*")

    chunks = []
    current = ""
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = line
        else:
            current = current + "\n" + line if current else line
    if current:
        chunks.append(current)

    return chunks


EMBED_GOLD = 0xC8952C
_FACTION_COLOUR = {
    "Mason":   0xC0392B,   # red
    "Agatha":  0x2471A3,   # blue
    "Tenosia": 0xD4AC0D,   # gold/yellow
}

def _embed_colour(lb_name):
    """Return faction colour for map boards, gold otherwise."""
    if ' - ' in lb_name:
        faction = lb_name.split(' - ', 1)[1]
        return _FACTION_COLOUR.get(faction, EMBED_GOLD)
    return EMBED_GOLD
EMBED_DESC_LIMIT = 3800  # leave headroom below Discord's 4096 limit

from utils.ranks import HH_ARCHER as _HH_ARCHER, HH_PRIMARIES as _HH_PRIMARIES, HH_TOTAL
_HH_LEGACY_COMPLETERS = [
    "Godfather", "UFO", "Ascension", "UrAMoran", "Kwazievil",
    "Flymolo", "SteezyPilgor", "Bald Female", "Teapho", "Roam",
    "C10H15N", "BallsMajoney"
]


async def submit_manual_pb_score(guild, lb_name, player_name, discord_id, score, message_link):
    """Manual personal-best submission (screenshot of the in-game HEALING popup,
    score typed by the player) for boards like Healing Horn and Healing Banner.
    PB upsert on the named board plus an in-place re-render of that one board.

    Returns (position, prev_best) on success, ('not_improved', prev_best) when
    the score does not beat the player's standing best, or (None, None) when the
    board row is missing. Caller must hold the submissions _BOARD_LOCK."""
    all_lb_rows = await _get_lb_records()
    lb_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == lb_name), None)
    if not lb_row:
        return (None, None)

    board_values = await _db.get_leaderboard_by_board(lb_name)
    existing_score = None
    for row in board_values:
        if len(row) > 2 and row[2] == discord_id:
            existing_score = int(row[3]) if len(row) > 3 and row[3] else 0
            break
    if existing_score is not None and score <= existing_score:
        return ('not_improved', existing_score)

    await _db.upsert_leaderboard_entry(lb_name, player_name, discord_id, score, message_link, lb_name)

    board_rows = await _db.get_leaderboard_by_board(lb_name)
    entries = sorted(
        [{'player': r[1] if len(r) > 1 else '',
          'did': r[2] if len(r) > 2 else '',
          'score': int(r[3]) if len(r) > 3 and r[3] else 0,
          'link': r[4] if len(r) > 4 else '',
          'weapon': r[5] if len(r) > 5 else ''} for r in board_rows],
        key=lambda x: x['score'], reverse=True)
    pos = next((i + 1 for i, e in enumerate(entries) if e['did'] == discord_id), None)

    await _render_board(guild, lb_row, lb_name)
    return (pos, existing_score)


def _map_header(lb_name: str) -> str:
    """Return the text CONTENT header for a map board message, e.g.
    '[icon] Falmire Agatha [icon]' — sent as the message's content alongside
    the embed, not as the embed's own title (the title renders inside the
    bordered/colored box; this is meant to sit visibly outside it, matching
    how these boards originally looked). MAP_ATTACK_DEFENSE[map] is
    (attack_faction, defense_faction) — used here to pick the closing icon.
    """
    if ' - ' not in lb_name:
        return lb_name
    map_name, faction = lb_name.split(' - ', 1)
    emoji = FACTION_EMOJIS.get(faction, '⚔️')
    map_info = config.MAP_ATTACK_DEFENSE.get(map_name)
    is_attack = bool(map_info) and map_info[0] == faction
    suffix = "⚔️" if is_attack else "🛡️"
    return f"{emoji} **{map_name} {faction}** {suffix}"

_LB_EMOJI = {
    "TUFF":             "<a:TUFF2:1520779243879927898>",
    "Pacifist":         "<a:passive:1365531248268673086>",
    "200 Takedowns":    "<a:200tkd:1363648828414230538>",
    "100 Kills":        "<a:100kill:1361412390339608686>",
    "Triple":           "<a:triple:1365532698260668466>",
    "Flawless":         "<a:flawless:1360358300834599062>",
    "The Hundred Handed": "<:hhanded:1430199468246044772>",
    "Knife":            "\U0001f5e1\ufe0f",
    "Mallet":           "\U0001f528",
    "Score":            "\U0001f3c6",   # \ud83c\udfc6 \u2014 highest match points board
    # TUFF emoji + the label, so this reads distinctly from the TUFF board (which is
    # emoji-only). Kills cousin of TUFF: kills minus best teammate's kills.
    "Kill Gap":         "<a:TUFF2:1520779243879927898> Kill Gap",
}

def _lb_title(lb_name, show_title, cont=False):
    """Embed title for a board (weapon/feat emoji lookup). Map boards never use
    this for their header — that's _map_header(), sent as separate message
    content above the bordered embed, not as the embed's own title field (user
    preference, 2026-06-30: header should sit outside the embed border)."""
    if not show_title:
        return None
    emoji = _LB_EMOJI.get(lb_name)
    if emoji:
        base = emoji
    elif _is_kills_board(lb_name):
        base = f"{lb_name[:-6]} - Kills"      # "Messer Kills" renders as "Messer - Kills"
    elif lb_name not in _FEAT_BOARD_NAMES and ' - ' not in lb_name:
        base = f"{lb_name} - Takedowns"       # weapon TD board, paired with the Kills board below it
    elif ' - ' in lb_name and lb_name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE:
        _mp, _fac = lb_name.split(' - ', 1)
        _mi = config.MAP_ATTACK_DEFENSE.get(_mp)
        _suf = "\u2694\ufe0f" if (_mi and _mi[0] == _fac) else "\U0001f6e1\ufe0f"
        base = f"{_mp} - {_fac} {_suf}"
    else:
        base = lb_name
    return f"{base} (cont.)" if cont else base

async def compute_board_ratings(lb_name, is_map=False, all_subs=None, map_totals=None, window_start=None, return_kill_share=False):
    """Peak best-5-consecutive-game Lethality (kills/TD) and Warlord (takedowns as a share of your team's
    total kills) for a weapon or map board. Rating never drops \u2014 it is the best 5-game
    window a player has ever posted with that weapon/map. Minimum 5 games for
    weapons; for maps the minimum scales with the map's popularity vs the busiest
    map (rare maps need fewer). VIP runs are excluded from ALL ratings (weapon AND map) —
    their inflated kills would skew every conversion metric — even though VIP still counts
    on the map takedown board itself.
    Returns (lethality_rows, warlord_rows, min_games) with rows = sorted [(player, score)]."""
    subs = all_subs if all_subs is not None else await _db.get_all_submissions()

    # Monthly ratings only: drop resubmissions (feats contains "Resubmit") and,
    # when window_start (a UTC timestamp) is given, anything before that instant.
    def _rk(r):
        if len(r) > 11 and r[11] and ('Resubmit' in str(r[11]) or 'Unlisted' in str(r[11])):
            return False
        # Pacifist runs (0 kills, <=10 TD) are support play — one of them in a
        # 5-game window would tank the player's Lethality/Warlord streak
        try:
            if int(r[8] or 0) == 0 and int(r[7] or 0) <= 10:
                return False
        except (ValueError, TypeError):
            pass
        if window_start is not None:
            try:
                _t = datetime.strptime(str(r[0]).strip()[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
                if _t < window_start:
                    return False
            except Exception:
                return False
        return True
    subs = [r for r in subs if _rk(r)]

    if is_map:
        if map_totals is None:
            map_totals = {}
            for r in subs:
                if len(r) > 6 and r[5].strip() and r[6].strip():
                    k = f"{r[5].strip()} - {r[6].strip()}"
                    map_totals[k] = map_totals.get(k, 0) + 1
        busiest = max(map_totals.values()) if map_totals else 1
        this_total = map_totals.get(lb_name, 0)
        # Cap the requirement at 3 (was 5): the busiest map needs 3 games, quieter
        # maps proportionally fewer (floor 1) so lightly-played maps still get rated.
        min_games = max(1, min(3, round(3 * this_total / busiest))) if busiest else 3
    else:
        # Scale the game minimum by weapon popularity (same idea as maps): the busiest
        # weapon needs a full 5-game sample; off-hand 1H weapons need as few as 2, so their
        # Lethality/Warlord ratings actually show instead of being blank.
        weapon_totals = {}
        for _r in subs:
            _w = _r[3].strip() if len(_r) > 3 and _r[3] else ''
            if _w:
                weapon_totals[_w] = weapon_totals.get(_w, 0) + 1
        _busiest_w = max(weapon_totals.values()) if weapon_totals else 1
        _this_w = weapon_totals.get(lb_name, 0)
        min_games = max(2, min(5, round(5 * _this_w / _busiest_w))) if _busiest_w else 5

    # Resolve discord_id -> current display name (Players sheet is source of truth).
    # One person can submit under several display names; bucket by stable id so they
    # collapse into a single rating row instead of appearing as duplicates. Legacy
    # rows have blank discord_ids -> key them by name (matching rebuild_score_boards).
    id_to_name = {}
    try:
        for prow in await _db.get_all_players():
            if prow and len(prow) > 1 and (prow[0] or '').strip():
                id_to_name[str(prow[0]).strip()] = (prow[1] or '').strip()
    except Exception:
        pass

    leth, warl = {}, {}
    ks = {}   # kill-share rating (Hybrid board wants all three)
    names = {}  # key -> display name to show
    for row in subs:
        if len(row) < 9:
            continue
        # Ratings measure CONVERSION (lethality = kills/TD, kill share = kills/team kills,
        # warlord = TD/team kills). A VIP run's inflated kills skew every one of them, so
        # VIP is excluded from ALL ratings — weapon AND map — even though VIP still counts
        # on the map TAKEDOWN board itself. (Weapon-only exclusion left the map Kill Share
        # and Warlord ratings skewed.)
        _vip = is_vip(row[10]) if len(row) > 10 else False
        if _vip:
            continue
        if is_map:
            m = row[5].strip() if len(row) > 5 else ''
            fac = row[6].strip() if len(row) > 6 else ''
            if not m or not fac or f"{m} - {fac}" != lb_name:
                continue
        else:
            if (row[3].strip() if len(row) > 3 else '') != lb_name:
                continue
        player = row[1].strip()
        did = row[2].strip() if len(row) > 2 and row[2] else ''
        key = did if did else (f"legacy:{player.lower()}" if player else '')
        if not key:
            continue
        # Prefer the current Players-sheet name for real ids; else the submission name.
        names[key] = _lb_display_name(id_to_name.get(did) or names.get(key) or player, did)
        ts = row[0].strip()
        try:
            td = int(row[7]); kills = int(row[8])
        except (ValueError, IndexError):
            td = kills = 0
        if is_map:
            # Map boards: Kill Share (kills / team total kills) + Warlord (takedowns / team total kills).
            # team_total_kills = kills / kill-share, so TD/team_kills reduces to td * tks / kills.
            try:
                _tks = float(row[20]) if len(row) > 20 and row[20] else None
            except (ValueError, TypeError):
                _tks = None
            if _tks and 0 < _tks <= 100:
                leth.setdefault(key, []).append((ts, _tks))                     # Kill Share %
                if kills > 0 and td > 0:
                    warl.setdefault(key, []).append((ts, td * _tks / kills))    # Warlord % (TD/team kills)
        else:
            # Weapon boards: Lethality (kills/TD) + Warlord (takedowns / team total kills),
            # unified with map boards + the season title. team_total_kills = kills / kill-share,
            # so TD/team_kills reduces to td * tks / kills.
            if td > 0 and kills > 0:
                leth.setdefault(key, []).append((ts, kills / td))
            try:
                _tks = float(row[20]) if len(row) > 20 and row[20] else None
            except (ValueError, TypeError):
                _tks = None
            if _tks and 0 < _tks <= 100 and kills > 0 and td > 0:
                warl.setdefault(key, []).append((ts, td * _tks / kills))
                if return_kill_share:
                    ks.setdefault(key, []).append((ts, _tks))

    def _peak(dct):
        out = []
        for k, arr in dct.items():
            if len(arr) < min_games:
                continue
            vals = [v for _, v in sorted(arr)]
            w = min(5, len(vals))
            best = max(sum(vals[i:i + w]) / w for i in range(len(vals) - w + 1))
            out.append((names.get(k, k), best))
        out.sort(key=lambda t: -t[1])
        return out

    if return_kill_share:
        return _peak(leth), _peak(warl), _peak(ks), min_games
    return _peak(leth), _peak(warl), min_games


def _map_kills_ranking(lb_name, all_subs, top=10):
    """Top-N players by their best KILLS on a map board ("{Map} - {Faction}"),
    computed live from submissions (VIP included, matching the map TD board).
    Rendered as a section INSIDE the map embed, not a separate board."""
    best = {}
    for s in (all_subs or []):
        if len(s) < 9:
            continue
        if len(s) > 11 and s[11] and 'Unlisted' in str(s[11]):
            continue
        _sm = config.MAP_ALIASES.get((s[5] or '').strip().lower(), (s[5] or '').strip())
        if f"{_sm} - {(s[6] or '').strip()}" != lb_name:
            continue
        try:
            k = int(s[8]) if s[8] else 0
        except (ValueError, TypeError):
            k = 0
        if k <= 0:
            continue
        did = (s[2] or '').strip()
        name = (s[1] or '').strip()
        key = did if did else (f"legacy:{name.lower()}" if name else '')
        if not key:
            continue
        link = (s[12] or '').strip() if len(s) > 12 else ''
        cur = best.get(key)
        if cur is None or k > cur[0]:
            best[key] = (k, name, link, did)
    rows = sorted(best.values(), key=lambda t: -t[0])[:top]
    return [(name, k, link, did) for k, name, link, did in rows]


def _best_runs(subs, names):
    """{board: {is_vip: {'td' | 'kills': {player key: entry}}}} from runs: each player's best
    takedown and kill game per weapon and per "{Map} - {Faction}", VIP and non-VIP apart. The
    website's VIP switch needs both; the stored boards only hold one of them."""
    out = {}
    for s in subs or []:
        if len(s) < 13 or 'Unlisted' in str(s[11] or ''):
            continue
        did, name, vip = (s[2] or '').strip(), (s[1] or '').strip(), is_vip(s[10])
        mp = config.MAP_ALIASES.get((s[5] or '').strip().lower(), (s[5] or '').strip())
        boards = [(s[3] or '').strip(), f"{mp} - {(s[6] or '').strip()}" if mp and s[6] else '']
        for metric, col in (('td', 7), ('kills', 8)):
            try:
                score = int(s[col])
            except (ValueError, TypeError):
                continue
            if score <= 0 or not (did or name):
                continue
            e = {'name': names.get(did) or name, 'did': did, 'score': score,
                 'link': (s[12] or '').strip(), 'vip': vip}
            for b in boards:
                if b:
                    top = out.setdefault(b, {}).setdefault(vip, {}).setdefault(metric, {})
                    k = did or name.lower()
                    if k not in top or score > top[k]['score']:
                        top[k] = e
    return out


def _top_entries(*lists, top=10):
    """One top list from several, each player's best only."""
    best = {}
    for e in (e for lst in lists for e in lst):
        k = e['did'] or e['name'].lower()
        if k not in best or e['score'] > best[k]['score']:
            best[k] = e
    return sorted(best.values(), key=lambda e: -e['score'])[:top]


async def build_alltime_boards_payload():
    """Every reset's boards and the current ones merged into one all-time set."""
    from utils.board_reset import alltime_rows
    subs = await _db.get_all_submissions()
    rows = alltime_rows(await _db.get_all_leaderboard_data(), await _db.get_archived_board_rows(), subs)
    return await build_boards_payload(rows, subs)


async def build_boards_payload(ld=None, subs=None):
    """The CURRENT boards, or any set of rows + the runs behind them.
    1:1 web mirror of the weapon / map / feat leaderboards. Stored Takedowns entries
    PLUS the same live Kills / Lethality (Kill Share) / Warlord sections Discord renders,
    computed by the very functions the board embeds use (compute_board_ratings,
    _map_kills_ranking) with the same rating-placement rules — so the web page and the
    Discord boards can never drift. Read-only; served on the public /lab/data payload."""
    if ld is None:
        ld = await _db.get_all_leaderboard_data()
    if subs is None:
        subs = await _db.get_board_submissions()
    ov = getattr(config, 'LEADERBOARD_NAME_OVERRIDES', {}) or {}
    # message_link -> was that run VIP? Lets the web boards flag/filter VIP entries
    # (feat + map boards include VIP; weapon boards never do, so they stay all-false).
    _link_vip = {}
    for _s in await _db.get_all_submissions():   # feat boards still hold older runs
        if len(_s) > 12 and _s[12]:
            _link_vip[(_s[12] or '').strip()] = (len(_s) > 10 and is_vip(_s[10]))
    grouped = {}
    for r in ld:
        if len(r) < 4:
            continue
        bn = (r[0] or '').strip().strip('"').strip()   # tolerate stray quoted board names
        if not bn:
            continue
        try:
            sc = int(r[3])
        except (ValueError, TypeError):
            continue
        did = (r[2] or '').strip() if len(r) > 2 else ''
        _lnk = (r[4] or '').strip() if len(r) > 4 else ''
        grouped.setdefault(bn, []).append({
            'name': ov.get(did) or ((r[1] or '').strip()), 'did': did, 'score': sc,
            'link': _lnk, 'vip': _link_vip.get(_lnk, False)})
    for bn in grouped:
        grouped[bn].sort(key=lambda x: -x['score'])
    runs = _best_runs(subs, ov)
    names = set(grouped.keys())
    try:
        names |= {r['Leaderboard Name'] for r in await _get_lb_records()}
    except Exception:
        pass

    def _rate(rows):
        return [{'name': p, 'pct': round(float(s), 1)} for p, s in (rows or [])[:5]]

    def _kills(rows):
        out = []
        for kr in (rows or [])[:10]:
            out.append({'name': kr[0], 'kills': kr[1], 'vip': _link_vip.get(kr[2] if len(kr) > 2 else '', False),
                        'link': (kr[2] if len(kr) > 2 else ''), 'did': (kr[3] if len(kr) > 3 else '')})
        return out

    def _runs(bn, vip, metric):
        return runs.get(bn, {}).get(vip, {}).get(metric, {}).values()

    # by_vip: the lists for the website's VIP switch, other than the board as it stands
    # (weapon boards leave VIP out, map boards include it).
    out = {}
    maps = {}
    for bn, entries in grouped.items():
        # Discord splits a weapon across two threads (Takedowns + "{Weapon} Kills"); the web
        # unifies them, so skip the standalone Kills companion (folded into the weapon below).
        if _is_kills_board(bn):
            continue
        kind = 'feat' if bn in _FEAT_BOARD_NAMES else ('map' if ' - ' in bn else 'weapon')
        try:
            if kind == 'map':
                # Fold "{Map} - {Faction}" into ONE map entry with a section per faction.
                _parts = bn.rsplit(' - ', 1)
                _mp = _parts[0].strip()
                _fac = _parts[1].strip() if len(_parts) > 1 else ''
                lr, wr, _rmin = await compute_board_ratings(bn, True, subs)
                maps.setdefault(_mp, {'kind': 'map', 'map': _mp, 'factions': []})['factions'].append({
                    'faction': _fac, 'entries': entries[:10],
                    'by_vip': {
                        'novip': {'td': _top_entries((e for e in entries if not e['vip']), _runs(bn, False, 'td')),
                                  'kills': _top_entries(_runs(bn, False, 'kills'))},
                        'vip': {m: _top_entries(_runs(bn, True, m)) for m in ('td', 'kills')}},
                    'kills': _kills(_map_kills_ranking(bn, subs)),
                    'kill_share': _rate(lr), 'warlord': _rate(wr)})
            elif kind == 'weapon':
                lr, wr, _rmin = await compute_board_ratings(bn, False, subs)
                _kb = grouped.get(_kills_board_name(bn))
                out[bn] = {
                    'kind': 'weapon', 'entries': entries[:10],
                    'by_vip': {
                        'all': {'td': _top_entries(entries, _runs(bn, True, 'td')),
                                'kills': _top_entries(_kb or [], _runs(bn, True, 'kills'))},
                        'vip': {m: _top_entries(_runs(bn, True, m)) for m in ('td', 'kills')}},
                    'lethality': _rate(lr), 'warlord': _rate(wr), 'kill_share': None,
                    'kills': ([{'name': e['name'], 'kills': e['score'], 'link': e['link'],
                                'did': e['did']} for e in _kb[:10]] if _kb else None)}
            else:
                # Feat boards are UNCAPPED on Discord (every qualifying run stacks) — send all.
                out[bn] = {'kind': 'feat', 'entries': entries,
                           'lethality': None, 'kill_share': None, 'warlord': None, 'kills': None}
        except Exception as _e:
            print(f"[BOARDS] section compute for {bn}: {_e}")
    for _mp, _rec in maps.items():
        _rec['factions'].sort(key=lambda x: x['faction'])
        out[_mp] = _rec
    return out


async def _add_year_and_record(embs, lb_name, is_map, links, has_related=False):
    """Once the boards have been reset: the year at the top, and the all-time record at the
    bottom with a link to the full all-time board on the website."""
    from cogs.bounty import _community_now
    from cogs.personality import build_lab_url
    from utils.board_reset import board_year, record, resets
    year = board_year(await _db.boards_started_at(), _community_now().tzinfo) if resets(lb_name) else None
    if not year or not embs:
        return
    subs = await _db.get_all_submissions()
    best = []       # (what, score, player, discord id, link to the run)
    row = record(lb_name, await _db.get_all_leaderboard_data(), await _db.get_archived_board_rows(), subs)
    if row:
        best.append(('Takedowns: ' if is_map else '', int(row[3]), row[1], row[2], row[4]))
    if is_map:
        shown = embs[0].description.replace(
            '**Takedowns**', f'**Takedowns \u00b7 {year}**', 1).replace('**Kills**', f'**Kills \u00b7 {year}**', 1)
        # Ten long names on both lists reach Discord's 4096: drop the last row, not half a link.
        embs[0].description = shown if len(shown) <= 4096 else shown[:4096].rsplit('\n', 1)[0]
        best += [('Kills: ', k, name, did, link) for name, k, link, did in _map_kills_ranking(lb_name, subs, 1)]
    elif embs[0].title:
        embs[0].title += f' \u00b7 {year}'
    if not best:
        return
    view, page = (('maps', lb_name.split(' - ')[0]) if is_map else ('feats', lb_name) if lb_name == 'Score'
                  else ('weaponboards', lb_name[:-6] if _is_kills_board(lb_name) else lb_name))
    url = build_lab_url(view, {'board': page, 'set': 'All-time'})

    def text(full):
        out = []
        for what, score, player, did, link in best:
            name = _lb_display_name(player, did)
            card = _name_link(links, did, player) if full else None
            out.append(f"{what}**{score:,}** by " + (f'[{name}]({card})' if card else name)
                       + (f' [\u2197]({link})' if full and link else ''))
        return '\n'.join(out + ([f'[Full all-time board]({url})'] if url else []))
    e, name = embs[-1], 'All-time record' + ('s' if len(best) > 1 else '')
    # Discord refuses an embed over 6000 characters, and a full map board comes close.
    value = next((t for t in (text(True), text(False)) if len(t) <= 1024 and len(e) + len(name) + len(t) <= 5900), None)
    if value:
        e.insert_field_at(len(e.fields) - (1 if has_related else 0), name=name, value=value, inline=False)


async def _rated_embeds(lb_name, entries, is_map, all_subs=None, overflow=0, show_weapon=False, score_prefix="", show_title=True):
    """Takedown board embeds WITH live rating fields appended: weapon boards show
    Lethality (kills/TD) + Warlord (takedowns/team kills); map boards show
    Kill Share (kills/team kills) + Warlord (takedowns/team kills). All-time best
    5-game streak, so a rating never drops for a bad game."""
    if all_subs is None:
        # Live sections must cover the same runs as the board they sit on. Hybrid is a feat
        # board, which never resets.
        all_subs = (await _db.get_all_submissions() if lb_name == "Hybrid"
                    else await _db.get_board_submissions())
    lr = wr = None
    rmin = 5
    # Ratings placement, themed to the board: WARLORD (takedown share) sits under
    # the Takedowns board, LETHALITY (kill conversion) under the Kills board.
    # Weapons without a kills board (pre-/setup_kills_boards) and map boards keep
    # both ratings on their own embed, as before.
    _want_leth = _want_war = True
    _ratings_source = lb_name
    if not is_map:
        try:
            _names = {r['Leaderboard Name'] for r in await _get_lb_records()}
            if _is_kills_board(lb_name):
                _ratings_source = lb_name[:-6]   # ratings computed for the weapon itself
                _want_war = False                # Warlord lives on the TD board above
            elif _kills_board_name(lb_name) in _names:
                _want_leth = False               # Lethality lives on the Kills board below
        except Exception as e:
            print(f"[BOARD] ratings-placement check error for {lb_name}: {e}")
    _ksr = None
    _is_hybrid = (lb_name == "Hybrid")
    try:
        if _is_hybrid:
            lr, wr, _ksr, rmin = await compute_board_ratings(
                _ratings_source, is_map, all_subs, return_kill_share=True)
        else:
            lr, wr, rmin = await compute_board_ratings(_ratings_source, is_map, all_subs)
    except Exception as e:
        print(f"[BOARD] rating compute error for {lb_name}: {e}")
    if not _want_leth:
        lr = None
    if not _want_war:
        wr = None
    _kills_rows = None
    if is_map:
        try:
            _kmk_subs = all_subs if all_subs is not None else await _db.get_all_submissions()
            _kills_rows = _map_kills_ranking(lb_name, _kmk_subs)
        except Exception as e:
            print(f"[BOARD] map kills compute error for {lb_name}: {e}")
    _name_links = await _card_link_map()
    # Related-boards field on the thread's LAST board (the frame closer), matching the
    # reframe path so /rebuild_boards doesn't drop it: Related Maps on a map board;
    # Related Weapons on a weapon's Kills companion (or the weapon board itself when it
    # has no Kills board). Computed from the WEAPON name, not the "{weapon} Kills" name.
    _related = None
    try:
        _recs = await _get_lb_records()
        _rel_names = {r['Leaderboard Name'] for r in _recs}
        _rel_tby = {r['Leaderboard Name']: str(r.get('Thread ID') or '') for r in _recs}
        if is_map:
            _related = _related_boards_field(lb_name, _rel_names, _rel_tby)
        elif lb_name not in _FEAT_BOARD_NAMES:
            _wsrc = lb_name[:-6] if _is_kills_board(lb_name) else lb_name
            _is_last = _is_kills_board(lb_name) or _kills_board_name(lb_name) not in _rel_names
            if _is_last:
                _related = _related_boards_field(_wsrc, _rel_names, _rel_tby)
    except Exception as e:
        print(f"[BOARD] related-links compute error for {lb_name}: {e}")
    _embs = format_leaderboard_embeds(lb_name, entries, overflow, show_weapon, score_prefix, show_title,
                                      lethality_rows=lr, warlord_rows=wr, rating_min=rmin, is_map=is_map,
                                      kill_share_rows=_ksr, kills_rows=_kills_rows, name_links=_name_links,
                                      related_field=_related)
    # Map boards embed the related field inside their Kills section (in
    # format_leaderboard_embeds); weapon boards get it appended to the last embed here,
    # after the rating fields, mirroring the reframe layout.
    if _related and not is_map and _embs:
        try:
            _embs[-1].add_field(name=_related[0], value=_related[1][:1024], inline=False)
        except Exception:
            pass
    try:
        await _add_year_and_record(_embs, lb_name, is_map, _name_links, bool(_related))
    except Exception as e:
        print(f"[BOARD] all-time record error for {lb_name}: {e}")
    # The bottom decoration is a separate message under the board (handled by
    # _sync_board_messages / _ensure_bottom_frame), never baked into the embed.
    return _embs


def _append_rating_fields(embeds, lethality_rows, warlord_rows, rating_min, is_map=False, kill_share_rows=None, name_links=None):
    if not embeds or (not lethality_rows and not warlord_rows and not kill_share_rows):
        return
    te = getattr(config, 'TITLE_EMOJIS', {})
    def _fld(rows, fmt):
        out = []
        for i, (p, sc) in enumerate((rows or [])[:5], 1):
            _u = _name_link(name_links, '', p)
            _nm = f"[{p}]({_u})" if _u else f"`{p}`"
            out.append(f"`{i}.` {_nm} \u2014 {fmt(sc)}")
        return "\n".join(out) if out else "*Not enough games yet.*"
    tail = embeds[-1]
    _le = te.get('Lethality', '🧪')
    _we = te.get('Warlord', '🛡️')
    if lethality_rows is not None:
        if is_map:
            # Map boards: Kill Share (kills / team kills), value already a %.
            tail.add_field(name=f"{_le} Kill Share",
                           value=_fld(lethality_rows, lambda s: f"{s:.0f}%"), inline=False)
        else:
            # Weapon boards: Lethality (kills / TD), value is a 0-1 ratio.
            tail.add_field(name=f"{_le} Lethality",
                           value=_fld(lethality_rows, lambda s: f"{s * 100:.0f}%"), inline=False)
    if warlord_rows is not None:
        tail.add_field(name=f"{_we} Warlord",
                       value=_fld(warlord_rows, lambda s: f"{s:.0f}%"), inline=False)
    # Kill Share as a THIRD rating — currently only the Hybrid board passes it, so
    # a weapon-swap run shows Lethality + Warlord + Kill Share together.
    if kill_share_rows is not None:
        _kse = te.get('Lethality', '🧪')
        tail.add_field(name=f"{_kse} Kill Share",
                       value=_fld(kill_share_rows, lambda s: f"{s:.0f}%"), inline=False)
    tail.add_field(
        name="\u200b",
        value="*Best 5-game average \u2014 a separate ranking from the board above, and it never drops.*",
        inline=False,
    )


async def _card_link_map():
    """Lookup for hyperlinking board names to their registry card. Keyed by BOTH the
    discord_id and the lowercased name (prefixed 'name:'), so a row that only has a
    name (rating rows) still resolves. ALSO keyed by every known IGN/alias of a carded
    player, so a board row posted under an in-game name (not the primary name) still
    links to that player's card. Uncarded players are omitted."""
    gid = getattr(config, 'GUILD_ID', 0)
    out = {}
    by_did = {}   # carded discord_id -> url, for alias resolution
    try:
        for prow in await _db.get_all_players():
            did = (prow[0] or '').strip() if prow else ''
            name = (prow[1] or '').strip() if len(prow) > 1 else ''
            tid = (prow[2] or '').strip() if len(prow) > 2 else ''
            if not tid:
                continue
            url = f"https://discord.com/channels/{gid}/{tid}"
            if did:
                out[did] = url
                by_did[did] = url
            if name:
                out['name:' + name.lower()] = url
        # Alias pass: name/IGN -> discord_id, then id -> card url. setdefault so a real
        # primary-name key is never overwritten by an alias that resolves elsewhere.
        try:
            for _nm, _did in (await _db.get_name_to_id_map()).items():
                _u = by_did.get(str(_did).strip())
                if _u and _nm:
                    out.setdefault('name:' + str(_nm).strip().lower(), _u)
        except Exception as _ae:
            print(f"[BOARD] alias link map error: {_ae}")
    except Exception as e:
        print(f"[BOARD] card-link map error: {e}")
    return out


def _name_link(nl, did='', name=''):
    """Registry-card URL for a board row (discord_id first, then name), or None."""
    if not nl:
        return None
    d = str(did or '').strip()
    if d and d in nl:
        return nl[d]
    n = str(name or '').strip().lower()
    return nl.get('name:' + n) if n else None


def format_leaderboard_embeds(lb_name, entries, overflow=0, show_weapon=False, score_prefix="", show_title=True, lethality_rows=None, warlord_rows=None, rating_min=5, is_map=False, kill_share_rows=None, kills_rows=None, name_links=None, related_field=None):
    """Return a list of discord.Embeds for a leaderboard board, splitting if description is too long."""
    colour = _embed_colour(lb_name)
    _nlx = name_links or {}
    if is_map:
        # Map board = ONE embed so Kills sits DIRECTLY under Takedowns, not a
        # separate section embed that drifts to the bottom (the layout DC flagged).
        # Order: Takedowns list, Kills list, then the two never-drop 5-game ratings
        # (Kill Share, Warlord). Matches CLAUDE.md > map kills.
        _te = getattr(config, 'TITLE_EMOJIS', {})
        _wl_e = _te.get('Warlord', '\U0001f6e1\ufe0f')
        _ks_e = _te.get('Lethality', '\U0001f9ea')
        def _mrow(idx, player, did, score, link):
            _dn = _lb_display_name(player, did)
            _url = _name_link(_nlx, did, player)
            _nm = f"[{_dn}]({_url})" if _url else f"`{_dn}`"
            _run = f" [\u2197]({link})" if link else ""
            return f"\u2502 {idx}. {_nm} \u2014 **{score}**{_run}"
        def _mrating(rows):
            _out = []
            for _i, (_p, _sc) in enumerate((rows or [])[:5], 1):
                _u = _name_link(_nlx, '', _p)
                _pn = f"[{_p}]({_u})" if _u else f"`{_p}`"
                _out.append(f"`{_i}.` {_pn} \u2014 {_sc:.0f}%")
            return "\n".join(_out) if _out else "*Not enough games yet.*"
        _td_lines = [_mrow(_i, _e['player'], _e.get('did', ''), f"{score_prefix}{_e['score']}", _e.get('link'))
                     for _i, _e in enumerate(entries, 1)]
        _k_lines = [_mrow(_i, _kr[0], (_kr[3] if len(_kr) > 3 else ''), _kr[1], (_kr[2] if len(_kr) > 2 else ''))
                    for _i, _kr in enumerate((kills_rows or [])[:10], 1)]
        _desc = "**Takedowns**\n" + ("\n".join(_td_lines) or "*No entries yet.*")
        _desc += "\n\n**Kills**\n" + ("\n".join(_k_lines) or "*No kills yet.*")
        e_map = discord.Embed(description=_desc[:4096], colour=colour)
        if lethality_rows:   # map boards: lethality_rows carries Kill Share
            e_map.add_field(name=f"{_ks_e} Kill Share", value=_mrating(lethality_rows), inline=False)
        if warlord_rows:
            e_map.add_field(name=f"{_wl_e} Warlord", value=_mrating(warlord_rows), inline=False)
        if related_field:
            e_map.add_field(name=related_field[0], value=related_field[1][:1024], inline=False)
        e_map.set_footer(text="Kill Share & Warlord: best 5-game average, never drops \u00b7 Last updated")
        e_map.timestamp = datetime.now(timezone.utc)
        return [e_map]
    if not entries:
        e = discord.Embed(title=_lb_title(lb_name, show_title), description="*No entries yet.*", colour=colour)
        e.set_footer(text="Last updated")
        e.timestamp = datetime.now(timezone.utc)
        _append_rating_fields([e], lethality_rows, warlord_rows, rating_min, is_map=is_map, kill_share_rows=kill_share_rows, name_links=name_links)
        return [e]

    _nl = name_links or {}
    lines = []
    for idx, e in enumerate(entries, 1):
        weapon_str = f" *{e['weapon']}*" if show_weapon and e.get('weapon') else ""
        _dn = _lb_display_name(e['player'], e.get('did', ''))
        # Name links to the card; the SCORE renders bold-white (not a blue link) and the
        # jump-to-run link moves to a small ↗ — keeps both jumps but halves the blue.
        # Top 3 get medals for hierarchy.
        _url = _name_link(_nl, e.get('did', ''), e['player'])
        _name_md = f"[{_dn}]({_url})" if _url else f"`{_dn}`"
        _rank = f"{idx}."
        if lb_name == "Pacifist" and e.get('td') is not None:
            score_str = f"{e['td']} TD · {e['score']}"
        else:
            score_str = f"{score_prefix}{e['score']}"
        _run = f" [↗]({e['link']})" if e['link'] else ""
        lines.append(f"│ {_rank} {_name_md} — **{score_str}**{weapon_str}{_run}")
    if overflow > 0:
        lines.append(f"*...and {overflow} more*")

    if is_map and lines:
        lines.insert(0, "**Takedowns**")
    # Kills list lives in the DESCRIPTION (3800 headroom), NOT an embed field (1024):
    # 10 hyperlinked rows with full message URLs overflow a field and 400 the embed.
    if is_map and kills_rows:
        lines.append("")
        lines.append("**Kills**")
        for _i, _kr in enumerate(kills_rows[:10], 1):
            _kp, _ksc = _kr[0], _kr[1]
            _klnk = _kr[2] if len(_kr) > 2 else ''
            _kdid = _kr[3] if len(_kr) > 3 else ''
            _kurl = _name_link(_nl, _kdid, _kp)
            _knm = f"[{_kp}]({_kurl})" if _kurl else f"`{_kp}`"
            _krank = f"{_i}."
            _krun = f" [↗]({_klnk})" if _klnk else ""
            lines.append(f"│ {_krank} {_knm} \u2014 **{_ksc}**{_krun}")

    embeds = []
    current_lines = []
    current_len = 0
    for line in lines:
        cost = len(line) + 1
        if current_lines and current_len + cost > EMBED_DESC_LIMIT:
            _e = discord.Embed(title=_lb_title(lb_name, show_title, cont=bool(embeds)), description="\n".join(current_lines), colour=colour)
            _e.set_footer(text="Last updated")
            _e.timestamp = datetime.now(timezone.utc)
            embeds.append(_e)
            current_lines = []
            current_len = 0
        current_lines.append(line)
        current_len += cost
    if current_lines:
        _e = discord.Embed(title=_lb_title(lb_name, show_title, cont=bool(embeds)), description="\n".join(current_lines), colour=colour)
        _e.set_footer(text="Last updated")
        _e.timestamp = datetime.now(timezone.utc)
        embeds.append(_e)
    _append_rating_fields(embeds, lethality_rows, warlord_rows, rating_min, is_map=is_map, kill_share_rows=kill_share_rows, name_links=name_links)
    return embeds


async def archive_and_reset_boards(guild):
    """Snapshot top 3 of every weapon and map board into a compact Hall of Fame
    thread, then clear those boards. Feat boards, marks, ranks and mastery are
    untouched. Boards are only cleared AFTER a successful archive.
    Returns (weapon_boards, map_boards, rows_cleared, thread_url|None)."""
    # Use the canonical feat-board set, not a hand-maintained copy — a stale copy
    # here omitted Score/Hybrid/Mallet/Knife, which would have archived+CLEARED
    # those (all-time) boards on a season reset.
    _FEAT = set(_FEAT_BOARD_NAMES)
    ld = await _db.get_all_leaderboard_data()
    boards = {}
    for row in ld:
        if len(row) < 4:
            continue
        b = (row[0] or '').strip()
        if not b or b in _FEAT:
            continue
        try:
            sc = int(row[3])
        except (ValueError, TypeError):
            continue
        boards.setdefault(b, []).append((sc, (row[1] or '').strip(), (row[2] or '').strip()))
    if not boards:
        return 0, 0, 0, None
    weapon_boards = sorted(b for b in boards if ' - ' not in b)
    map_boards = sorted(b for b in boards if ' - ' in b)

    def _top3(b):
        top = sorted(boards[b], key=lambda t: -t[0])[:3]
        return " \u00b7 ".join(f"{i}. {p} {s}" for i, (s, p, *_r) in enumerate(top, 1))

    first = not any((pp[0] if isinstance(pp, (list, tuple)) else pp) == 'board_records_done'
                    for pp in await _db.get_all_index_posts())
    if first:
        title = "Pre-Season Legacy \u2014 Board Records"
    else:
        season = await _db.get_current_season()
        title = f"{(season.get('label') if season else None) or 'Season'} \u2014 Board Records"

    forum = guild.get_channel(config.HALL_OF_FAME_FORUM_ID) or await guild.fetch_channel(config.HALL_OF_FAME_FORUM_ID)
    if not forum:
        print("[SEASON RESET] Hall of Fame forum not found \u2014 aborting (no clear).")
        return len(weapon_boards), len(map_boards), 0, None
    try:
        res = await forum.create_thread(
            name=f"\U0001f5c3\ufe0f {title}"[:100],
            content=f"**{title}**\nTop 3 on every weapon and map board, preserved before the reset.")
        tobj = res.thread
        thread_url = f"https://discord.com/channels/{guild.id}/{tobj.id}"

        async def _post(header, blist):
            if not blist:
                return
            buf = f"__{header}__\n"
            for b in blist:
                ln = f"**{b}** \u2014 {_top3(b)}\n"
                if len(buf) + len(ln) > 1900:
                    await tobj.send(buf)
                    buf = ""
                buf += ln
            if buf.strip():
                await tobj.send(buf)
        await _post("Weapon Boards", weapon_boards)
        await _post("Map Boards", map_boards)
        if first:
            await _db.upsert_index_post('board_records_done', str(tobj.id), '1')
    except Exception as e:
        print(f"[SEASON RESET] HoF archive failed, boards NOT cleared: {e}")
        return len(weapon_boards), len(map_boards), 0, None

    # Merge every board's scores into the permanent all-time top-10 (never resets).
    for _b, _entries in boards.items():
        try:
            await _db.merge_alltime_records(_b, [(p, did, s) for (s, p, did) in _entries])
        except Exception as _ae:
            print(f"[ALLTIME] merge error ({_b}): {_ae}")

    # Takedown boards are permanent (all-time) and are never cleared. The
    # month-end reset only archives a snapshot; the boards stay up across seasons.
    return len(weapon_boards), len(map_boards), 0, thread_url


def _alltime_lines(records):
    lines = []
    for i, rec in enumerate(records, 1):
        pn = rec[0] if len(rec) > 0 else ""
        sc = rec[2] if len(rec) > 2 else 0
        lines.append(f"`{i:>2}.` **{pn}** - {sc}")
    return "\n".join(lines) if lines else "*No records yet.*"


def _alltime_weapon_embed(weapon, records):
    e = discord.Embed(
        title=f"{weapon} - All-Time",
        description=_alltime_lines(records),
        colour=discord.Colour.from_str("#C9A24B"),
    )
    e.set_footer(text="All-Time Top 10 \u00b7 best scores ever set, across every season")
    return e


def _alltime_map_embed(map_name, faction_records):
    """faction_records: list of (faction_label, records). Both factions share one thread."""
    e = discord.Embed(
        title=f"{map_name} - All-Time",
        colour=discord.Colour.from_str("#C9A24B"),
    )
    any_field = False
    for fac, recs in faction_records:
        if not recs:
            continue
        e.add_field(name=fac, value=_alltime_lines(recs)[:1024], inline=False)
        any_field = True
    if not any_field:
        e.description = "*No records yet.*"
    e.set_footer(text="All-Time Top 10 \u00b7 both factions \u00b7 across every season")
    return e


def _alltime_category(board_name):
    if board_name in config.WEAPONS_2H:
        return "2H"
    if board_name in config.WEAPONS_1H:
        return "1H"
    return "Archer"


async def _alltime_index(guild, forum, index_name, units):
    """Rebuild the pinned index: grouped Maps / 2H / 1H / Archer, formatted like
    the other forum indexes. units = list of (category, label, thread)."""
    groups = [
        ("\U0001f5fa\ufe0f Maps",        "Map"),
        ("\u2694\ufe0f 2H Weapons",       "2H"),
        ("\U0001f5e1\ufe0f 1H Weapons",   "1H"),
        ("\U0001f3f9 Archer",             "Archer"),
    ]
    embed = discord.Embed(
        title="\U0001f4cb All-Time Records Index",
        description="The permanent record - the ten best scores ever set on each board, "
                    "carried across every season. Jump to a board below.",
        colour=discord.Colour.from_str("#2b2d31"),
    )
    for glabel, gkey in groups:
        items = sorted([(lbl, th) for cat, lbl, th in units if cat == gkey and th],
                       key=lambda x: x[0].lower())
        if not items:
            continue
        links = [f"[{lbl}](https://discord.com/channels/{guild.id}/{th.id})" for lbl, th in items]
        chunk = ""
        first = True
        for ln in links:
            add = ln if not chunk else "\n" + ln
            if len(chunk) + len(add) > 1024:
                embed.add_field(name=(glabel if first else "\u200b"), value=chunk, inline=False)
                first = False
                chunk = ln
            else:
                chunk += add
        if chunk:
            embed.add_field(name=(glabel if first else "\u200b"), value=chunk, inline=False)
    if not embed.fields:
        embed.add_field(name="No boards yet", value="*Nothing here yet.*", inline=False)

    index_thread = None
    for t in forum.threads:
        if t.name == index_name:
            index_thread = t
            break
    if not index_thread:
        try:
            async for t in forum.archived_threads(limit=None):
                if t.name == index_name:
                    index_thread = t
                    break
        except Exception:
            pass
    if index_thread:
        msgs = []
        async for msg in index_thread.history(limit=50, oldest_first=True):
            msgs.append(msg)
        if msgs:
            await msgs[0].edit(embed=embed)
            for msg in msgs[1:]:
                try:
                    await msg.delete()
                    await asyncio.sleep(0.2)
                except Exception:
                    pass
        else:
            await index_thread.send(embed=embed)
    else:
        await forum.create_thread(name=index_name, embed=embed)


async def render_alltime_boards(guild):
    """Post/refresh the permanent all-time top-10 boards into the consolidated
    All-Time Records forum: one thread per weapon, one thread per map (both
    factions together), plus a grouped pinned index (Maps / 2H / 1H / Archer)."""
    fid = getattr(config, 'ALLTIME_RECORDS_FORUM_ID', 0) or 0
    if not fid:
        print("[ALLTIME] ALLTIME_RECORDS_FORUM_ID not set \u2014 skipping render.")
        return 0
    forum = guild.get_channel(fid) or await guild.fetch_channel(fid)
    if not forum:
        print(f"[ALLTIME] forum {fid} not found.")
        return 0
    board_names = await _db.get_all_alltime_boards()
    if not board_names:
        print("[ALLTIME] no all-time records yet.")
        return 0

    index_name = "\U0001f4cb All-Time Records Index"
    existing = {}
    try:
        active = await guild._state.http.get_active_threads(guild.id)
        for t in active.get('threads', []):
            if int(t['parent_id']) == fid and t['name'] != index_name:
                obj = forum.get_thread(int(t['id'])) or await guild.fetch_channel(int(t['id']))
                existing[t['name']] = obj
    except Exception as e:
        print(f"[ALLTIME] active thread fetch: {e}")
        for t in forum.threads:
            if t.name != index_name:
                existing[t.name] = t
    try:
        async for t in forum.archived_threads(limit=None):
            if t.name != index_name and t.name not in existing:
                existing[t.name] = t
    except Exception as e:
        print(f"[ALLTIME] archived thread fetch: {e}")

    # Split boards: weapons (no ' - ') vs maps ('Map - Faction'), grouping map factions.
    weapons = sorted(b for b in board_names if ' - ' not in b)
    maps = {}
    for b in board_names:
        if ' - ' in b:
            base, fac = b.split(' - ', 1)
            maps.setdefault(base.strip(), []).append((fac.strip(), b))

    async def _post(tname, embed):
        thread = existing.get(tname)
        if thread:
            starter = None
            try:
                starter = thread.starter_message or await thread.fetch_message(thread.id)
            except Exception:
                starter = None
            if starter:
                await starter.edit(embed=embed)
            else:
                await thread.send(embed=embed)
            return thread
        res = await forum.create_thread(name=tname, embed=embed)
        return res.thread

    units = []
    keep_names = {index_name}
    for w in weapons:
        try:
            recs = await _db.get_alltime_records(w)
            tname = f"\U0001f3c5 {w}"[:100]
            th = await _post(tname, _alltime_weapon_embed(w, recs))
            keep_names.add(tname)
            units.append((_alltime_category(w), w, th))
            await asyncio.sleep(0.4)
        except Exception as e:
            print(f"[ALLTIME] render weapon {w}: {e}")
    for m in sorted(maps):
        try:
            fr = [(fac, await _db.get_alltime_records(bname)) for fac, bname in sorted(maps[m])]
            tname = f"\U0001f3c5 {m}"[:100]
            th = await _post(tname, _alltime_map_embed(m, fr))
            keep_names.add(tname)
            units.append(("Map", m, th))
            await asyncio.sleep(0.4)
        except Exception as e:
            print(f"[ALLTIME] render map {m}: {e}")

    # Remove stale bot threads (e.g. old per-faction map threads) no longer used.
    for tname, thread in existing.items():
        if tname not in keep_names and tname.startswith("\U0001f3c5"):
            try:
                await thread.delete()
                await asyncio.sleep(0.3)
            except Exception as e:
                print(f"[ALLTIME] stale delete {tname}: {e}")

    try:
        await _alltime_index(guild, forum, index_name, units)
    except Exception as e:
        print(f"[ALLTIME] index: {e}")
    return len(units)


_LOOKALIKE = str.maketrans({
    'Υ':'Y','Λ':'A','Β':'B','Ε':'E','Ζ':'Z','Η':'H','Ι':'I','Κ':'K','Μ':'M','Ν':'N',
    'Ο':'O','Ρ':'P','Τ':'T','Χ':'X','Α':'A','Σ':'E','Δ':'D','Θ':'O','Ø':'O','ø':'o',
    'Я':'R','А':'A','В':'B','Е':'E','К':'K','М':'M','Н':'H','О':'O','Р':'P','С':'C',
    'Т':'T','У':'Y','Х':'X','Ѕ':'S','і':'i','ѕ':'s',
})


def _fold_name(name):
    """Fold unicode lookalikes + accents to plain lowercase ASCII-ish for matching."""
    s = unicodedata.normalize('NFKD', name or '').translate(_LOOKALIKE)
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def _lb_display_name(name, did=''):
    """Apply leaderboard display-name overrides (discord_id, exact name, or folded
    substring rules) so messy names render cleanly on the boards."""
    ov = getattr(config, 'LEADERBOARD_NAME_OVERRIDES', {}) or {}
    if did and str(did) in ov:
        return ov[str(did)]
    if name in ov:
        return ov[name]
    folded = _fold_name(name)
    for subs, repl in getattr(config, 'LEADERBOARD_NAME_CONTAINS', []) or []:
        if all(str(sub).lower() in folded for sub in subs):
            return repl
    return name


def _monthly_rating_lines(rows, fmt):
    if not rows:
        return "*Not enough games yet.*"
    return "\n".join(f"│ {i}. `{p}` — {fmt(s)}" for i, (p, s) in enumerate(rows[:5], 1))


def _monthly_weapon_embed(weapon, lr, wr):
    te = getattr(config, 'TITLE_EMOJIS', {})
    le = te.get('Lethality', '🧪')
    we = te.get('Warlord', '🛡️')
    e = discord.Embed(title=f"{weapon} — This Month", colour=_embed_colour(weapon))
    e.add_field(name=f"{le} Lethality", value=_monthly_rating_lines(lr, lambda s: f"{s * 100:.0f}%"), inline=False)
    e.add_field(name=f"{we} Warlord", value=_monthly_rating_lines(wr, lambda s: f"{s:.0f}%"), inline=False)
    e.set_footer(text="Monthly · Lethality (kills/TD) + Warlord (takedowns/team kills) · top 5 · resets each month")
    return e


def _monthly_faction_embed(map_name, faction, lr, wr):
    """One vertical faction board, coloured like the original map scoreboards."""
    te = getattr(config, 'TITLE_EMOJIS', {})
    le = te.get('Lethality', '🧪')
    we = te.get('Warlord', '🛡️')
    e = discord.Embed(title=f"{map_name} · {faction} — This Month", colour=_embed_colour(f"{map_name} - {faction}"))
    e.add_field(name=f"{le} Kill Share", value=_monthly_rating_lines(lr, lambda s: f"{s:.0f}%"), inline=False)
    e.add_field(name=f"{we} Warlord", value=_monthly_rating_lines(wr, lambda s: f"{s:.0f}%"), inline=False)
    e.set_footer(text="Monthly · Kill Share (kills/team kills) + Warlord (takedowns/team kills) · top 5 · resets each month")
    return e


def _monthly_window_start():
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


async def _current_window_start():
    season = None
    try:
        season = await _db.get_current_season()
    except Exception:
        season = None
    if season and season.get('started_at'):
        return season['started_at'].timestamp(), (season.get('label') or None)
    return _monthly_window_start(), None


def _boards_in_window(all_subs, window_start):
    weapons, maps = set(), {}
    for r in all_subs:
        if len(r) > 11 and r[11] and ('Resubmit' in str(r[11]) or 'Unlisted' in str(r[11])):
            continue
        try:
            _t = datetime.strptime(str(r[0]).strip()[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
        if _t < window_start:
            continue
        w = (r[3].strip() if len(r) > 3 and r[3] else '')
        if w:
            weapons.add(w)
        m = (r[5].strip() if len(r) > 5 and r[5] else '')
        fac = (r[6].strip() if len(r) > 6 and r[6] else '')
        if m and fac:
            maps.setdefault(m, set()).add(fac)
    return weapons, maps


async def _monthly_index(guild, forum, index_name, units):
    """Rebuild + pin the Monthly Report index. One embed per category (Maps / 2H /
    1H / Archer) with the board links in the description, so long lists don't get
    the field-split blank-line gaps."""
    groups = [
        ("🗺️ Maps",        "Map"),
        ("⚔️ 2H Weapons",   "2H"),
        ("🗡️ 1H Weapons",   "1H"),
        ("🏹 Archer",        "Archer"),
    ]
    colour = discord.Colour.from_str("#C9A24B")
    embeds = [discord.Embed(
        title="📋 Monthly Report — Index",
        description="Weapon boards rank Lethality (kills/TD) and Warlord (takedowns as a share of your team's total kills). "
                    "Map boards rank Kill Share (share of your team's kills) and Warlord (takedowns vs your "
                    "team's kills). Top 5 per board, current season — resubmissions don't count. Jump to a board below.",
        colour=colour,
    )]
    for glabel, gkey in groups:
        items = sorted([(lbl, th) for cat, lbl, th in units if cat == gkey and th],
                       key=lambda x: x[0].lower())
        if not items:
            continue
        links = [f"[{lbl}](https://discord.com/channels/{guild.id}/{th.id})" for lbl, th in items]
        # Split into <=4000-char descriptions (a second embed only if a category is huge).
        chunks, cur = [], ""
        for ln in links:
            add = ln if not cur else "\n" + ln
            if len(cur) + len(add) > 4000:
                chunks.append(cur)
                cur = ln
            else:
                cur += add
        if cur:
            chunks.append(cur)
        for i, ch in enumerate(chunks):
            embeds.append(discord.Embed(
                title=glabel if i == 0 else f"{glabel} (cont.)",
                description=ch, colour=colour))
    if len(embeds) == 1:
        embeds[0].description += "\n\n*No boards yet — post a run to populate them.*"
    embeds = embeds[:10]  # Discord hard cap: 10 embeds per message

    index_thread = None
    for t in forum.threads:
        if t.name == index_name:
            index_thread = t
            break
    if not index_thread:
        try:
            async for t in forum.archived_threads(limit=None):
                if t.name == index_name:
                    index_thread = t
                    break
        except Exception:
            pass
    if index_thread:
        msgs = []
        async for msg in index_thread.history(limit=50, oldest_first=True):
            msgs.append(msg)
        if msgs:
            await msgs[0].edit(embeds=embeds)
            for msg in msgs[1:]:
                try:
                    await msg.delete()
                    await asyncio.sleep(0.2)
                except Exception:
                    pass
        else:
            await index_thread.send(embeds=embeds)
    else:
        res = await forum.create_thread(name=index_name, embeds=embeds)
        index_thread = res.thread
    try:
        await index_thread.edit(pinned=True)
    except Exception as e:
        print(f"[MONTHLY] index pin: {e}")


async def render_monthly_boards(guild, only_boards=None):
    """Live monthly Lethality/Warlord top-5 boards rendered into the repurposed
    Monthly Report forum (ALLTIME_RECORDS_FORUM_ID). Scoped to the current season
    window; resubmissions excluded. only_boards limits the refresh to given boards."""
    # Monthly Report RETIRED: the season Lethality / Warlord / Kill Share ratings now live
    # on the butler-season-board (season-scoped). This per-board forum report is no longer
    # rendered; kept as a no-op so season_reset + the all-time seed still do their other work.
    return 0
    fid = getattr(config, 'ALLTIME_RECORDS_FORUM_ID', 0) or 0
    if not fid:
        print("[MONTHLY] ALLTIME_RECORDS_FORUM_ID not set - skipping render.")
        return 0
    forum = guild.get_channel(fid) or await guild.fetch_channel(fid)
    if not forum:
        print(f"[MONTHLY] forum {fid} not found.")
        return 0

    window_start, _ = await _current_window_start()
    all_subs = await _db.get_all_submissions()
    weapons, maps = _boards_in_window(all_subs, window_start)

    if only_boards is not None:
        ob = set(only_boards)
        weapons = {w for w in weapons if w in ob}
        maps = {m: fs for m, fs in maps.items() if any(f"{m} - {f}" in ob for f in fs)}

    index_name = "📋 Monthly Report Index"
    existing = {}
    try:
        active = await guild._state.http.get_active_threads(guild.id)
        for t in active.get('threads', []):
            if int(t['parent_id']) == fid and t['name'] != index_name:
                obj = forum.get_thread(int(t['id'])) or await guild.fetch_channel(int(t['id']))
                existing[t['name']] = obj
    except Exception as e:
        print(f"[MONTHLY] active thread fetch: {e}")
        for t in forum.threads:
            if t.name != index_name:
                existing[t.name] = t
    try:
        async for t in forum.archived_threads(limit=None):
            if t.name != index_name and t.name not in existing:
                existing[t.name] = t
    except Exception as e:
        print(f"[MONTHLY] archived thread fetch: {e}")

    async def _post(tname, embeds):
        thread = existing.get(tname)
        if thread:
            starter = None
            try:
                starter = thread.starter_message or await thread.fetch_message(thread.id)
            except Exception:
                starter = None
            if starter:
                await starter.edit(embeds=embeds)
            else:
                await thread.send(embeds=embeds)
            return thread
        res = await forum.create_thread(name=tname, embeds=embeds)
        return res.thread

    units = []
    for w in sorted(weapons):
        try:
            lr, wr, _ = await compute_board_ratings(w, is_map=False, all_subs=all_subs, window_start=window_start)
            tname = f"🗓️ {w}"[:100]
            th = await _post(tname, [_monthly_weapon_embed(w, lr, wr)])
            units.append((_alltime_category(w), w, th))
            await asyncio.sleep(0.4)
        except Exception as e:
            print(f"[MONTHLY] render weapon {w}: {e}")
    for m in sorted(maps):
        try:
            m_embeds = []
            for fac in sorted(maps[m]):
                lr, wr, _ = await compute_board_ratings(f"{m} - {fac}", is_map=True, all_subs=all_subs, window_start=window_start)
                m_embeds.append(_monthly_faction_embed(m, fac, lr, wr))
            if not m_embeds:
                m_embeds = [discord.Embed(title=f"{m} — This Month", description="*No games yet this month.*", colour=_embed_colour(m))]
            tname = f"🗓️ {m}"[:100]
            th = await _post(tname, m_embeds)
            units.append(("Map", m, th))
            await asyncio.sleep(0.4)
        except Exception as e:
            print(f"[MONTHLY] render map {m}: {e}")

    # Full render (not a per-submission touch): rebuild + pin the index.
    if only_boards is None:
        try:
            await _monthly_index(guild, forum, index_name, units)
        except Exception as e:
            print(f"[MONTHLY] index: {e}")
    return len(units)


async def snapshot_monthly_to_hof(guild):
    """Month-end: snapshot monthly Lethality/Warlord top-5 for every weapon and map
    board into a Butler Hall of Fame thread. Non-destructive. Returns (n, url)."""
    if getattr(config, 'HALL_OF_FAME_WEB', False):
        return 0, None   # Hall of Fame is the public /hof page now — monthly forum snapshot retired
    fid = config.HALL_OF_FAME_FORUM_ID
    try:
        forum = guild.get_channel(fid) or await guild.fetch_channel(fid)
    except Exception:
        forum = None   # forum deleted -> tolerate
    if not forum:
        print("[MONTHLY HOF] Hall of Fame forum not found.")
        return 0, None
    window_start, label = await _current_window_start()
    label = label or datetime.now(timezone.utc).strftime('%B %Y')
    all_subs = await _db.get_all_submissions()
    weapons, maps = _boards_in_window(all_subs, window_start)

    def _top(rows, fmt):
        return " · ".join(f"{i}. {p} {fmt(s)}" for i, (p, s) in enumerate((rows or [])[:5], 1)) or "—"

    lines = []
    for w in sorted(weapons):
        lr, wr, _ = await compute_board_ratings(w, is_map=False, all_subs=all_subs, window_start=window_start)
        if lr or wr:
            lines.append(f"**{w}**\n· Lethality: {_top(lr, lambda s: f'{s*100:.0f}%')}\n· Warlord: {_top(wr, lambda s: f'{s:.0f}%')}")
    for m in sorted(maps):
        for fac in sorted(maps[m]):
            lr, wr, _ = await compute_board_ratings(f"{m} - {fac}", is_map=True, all_subs=all_subs, window_start=window_start)
            if lr or wr:
                lines.append(f"**{m} — {fac}**\n· Kill Share: {_top(lr, lambda s: f'{s:.0f}%')}\n· Warlord: {_top(wr, lambda s: f'{s:.0f}%')}")
    if not lines:
        return 0, None

    title = f"🗄️ {label} — Monthly Report"[:100]
    res = await forum.create_thread(name=title, content=f"**{label} — Monthly Report**\nLethality + Warlord top 5 per board, preserved at month-end.")
    tobj = res.thread
    url = f"https://discord.com/channels/{guild.id}/{tobj.id}"
    buf = ""
    for ln in lines:
        add = ln + "\n\n"
        if len(buf) + len(add) > 1900:
            await tobj.send(buf)
            buf = ""
        buf += add
    if buf.strip():
        await tobj.send(buf)
    return len(lines), url


async def check_and_merge_alltime(board_name, player, discord_id, score):
    """Merge one fresh score into the permanent all-time top-10 (live) and report
    whether it newly placed. Returns {'rank': int|None, 'record': bool}: rank is
    the 1-based all-time position if this score newly reached the top 10 AND
    improved this player's own all-time best; record=True when it's the new #1."""
    try:
        score = int(score)
    except (ValueError, TypeError):
        return {'rank': None, 'record': False}
    board_name = (board_name or '').strip()
    player = (player or '').strip()
    if not board_name or not player or score <= 0:
        return {'rank': None, 'record': False}
    before = await _db.get_alltime_records(board_name)
    prev_best = max((r[2] for r in before if r[0] == player), default=0)
    prev_top = before[0][2] if before else 0
    await _db.merge_alltime_records(board_name, [(player, discord_id, score)])
    after = await _db.get_alltime_records(board_name)
    rank = None
    for i, r in enumerate(after, 1):
        if r[0] == player and r[2] == score:
            rank = i
            break
    if rank is None or score <= prev_best:
        return {'rank': None, 'record': False}
    return {'rank': rank, 'record': (rank == 1 and score > prev_top)}


async def seed_alltime_from_current(guild):
    """Merge the CURRENT seasonal board scores into the all-time top-10 WITHOUT
    clearing anything, then render. Safe to run repeatedly \u2014 keeps each
    player's best score. Used to populate/preview all-time before any reset."""
    # Canonical feat-board set (a stale copy here omitted Score/Hybrid/Mallet/Knife,
    # which would wrongly merge into the all-time weapon/map records).
    _FEAT = set(_FEAT_BOARD_NAMES)
    ld = await _db.get_all_leaderboard_data()
    boards = {}
    for row in ld:
        if len(row) < 4:
            continue
        b = (row[0] or '').strip()
        if not b or b in _FEAT:
            continue
        try:
            sc = int(row[3])
        except (ValueError, TypeError):
            continue
        pn = (row[1] or '').strip()
        did = (row[2] or '').strip()
        if pn:
            boards.setdefault(b, []).append((pn, did, sc))
    for b, entries in boards.items():
        try:
            await _db.merge_alltime_records(b, entries)
        except Exception as e:
            print(f"[ALLTIME] seed merge error ({b}): {e}")
    await render_monthly_boards(guild)
    return len(boards)


BOARD_INDEX_TARGETS = [
    (WEAPON_FORUM_1H,      "1H Weapons"),
    (WEAPON_FORUM_2H,      "2H Weapons"),
    (MAP_RECORDS_FORUM_ID, "Map Records"),
    (FEATS_FORUM_ID,       "Feats of War"),
]

_SUBMIT_LINE = (f"To land on a board, post your scorecard in <#{config.SUBMISSIONS_CHANNEL_ID}> "
                "and press Submit; the Butler logs the run and updates the board automatically.")

# Short how-to-read / how-to-submit blurb folded into each pinned index post.
INDEX_BLURBS = {
    "1H Weapons":   "Every one-handed weapon's board, grouped by class. Each shows the top 10 takedown runs. " + _SUBMIT_LINE,
    "2H Weapons":   "Every two-handed weapon's board, grouped by class. Each shows the top 10 takedown runs. " + _SUBMIT_LINE,
    "Map Records":  "Best runs on every map, split by faction. Each board shows the top 10. " + _SUBMIT_LINE,
    "Feats of War": "The feat boards: 100 Kills, 200 Takedowns, Triple, Flawless, TUFF, Score and more. " + _SUBMIT_LINE,
}


async def rebuild_all_forum_indexes(guild, *, sleep=0.5):
    """Rebuild the pinned index post for every board forum, folding the how-to
    blurb into each. Shared by /ledger_refresh, the daily auto-refresh loop, and
    the on_thread_create hook, so the directory can never silently drift from the
    live boards. Returns how many indexes were rebuilt."""
    done = 0
    for forum_id, label in BOARD_INDEX_TARGETS:
        try:
            await update_leaderboard_index(guild, forum_id, label, blurb=INDEX_BLURBS.get(label))
            done += 1
            if sleep:
                await asyncio.sleep(sleep)
        except Exception as e:
            print(f"[INDEX] rebuild error for {label}: {e}")
    return done


class LeaderboardsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._index_dirty = set()      # forum ids touched since the last debounce flush
        self._index_debounce = None    # in-flight debounce task
        self.auto_index_refresh.start()

    def cog_unload(self):
        try:
            self.auto_index_refresh.cancel()
        except Exception:
            pass

    @tasks.loop(hours=24)
    async def auto_index_refresh(self):
        # Keep every forum directory current without waiting on a manual
        # /ledger_refresh — the index otherwise drifts the moment a board is added.
        from utils.helpers import daily_job_due
        try:
            if not await daily_job_due('forum_indexes'):
                return
        except Exception as e:
            print(f"[INDEX] could not check the last refresh: {e!r}")
        for guild in list(self.bot.guilds):
            try:
                await rebuild_all_forum_indexes(guild)
            except Exception as e:
                print(f"[INDEX] auto refresh error: {e}")

    @auto_index_refresh.before_loop
    async def _before_auto_index(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_thread_create(self, thread):
        # A new board thread means the directory is now stale. Debounce a per-forum
        # rebuild so a burst of new boards collapses into a single refresh.
        try:
            parent_id = getattr(thread, "parent_id", None)
            if parent_id not in {fid for fid, _ in BOARD_INDEX_TARGETS}:
                return
            if (thread.name or "").startswith("\U0001F4CB"):   # our own index thread
                return
            self._index_dirty.add(parent_id)
            if self._index_debounce and not self._index_debounce.done():
                return
            self._index_debounce = asyncio.create_task(self._flush_index_debounce(thread.guild))
        except Exception as e:
            print(f"[INDEX] on_thread_create error: {e}")

    async def _flush_index_debounce(self, guild):
        await asyncio.sleep(30)   # let a burst of new threads settle
        dirty = list(self._index_dirty)
        self._index_dirty.clear()
        label_by_id = {fid: label for fid, label in BOARD_INDEX_TARGETS}
        for fid in dirty:
            try:
                await update_leaderboard_index(guild, fid, label_by_id[fid], blurb=INDEX_BLURBS.get(label_by_id[fid]))
                await asyncio.sleep(0.5)
            except Exception as e:
                print(f"[INDEX] debounce flush error for {fid}: {e}")

    @app_commands.command(name="clear_forum_tags", description="Remove the class/feat filter tags from the board forums (admin only).")
    @app_commands.checks.has_permissions(administrator=True)
    async def clear_forum_tags(self, interaction: discord.Interaction):
        # The board indexes list weapons alphabetically (weapons are shared across
        # classes, so class tags were inaccurate). This strips the now-orphaned tags.
        await interaction.response.defer(ephemeral=True)
        remove_names = {
            "Knight", "Vanguard", "Footman", "Archer",
            "Agatha", "Mason",
            "100 Kills", "200 TD", "Triple", "Flawless", "TUFF", "Score", "Peasant",
        }
        lines = []
        for fid in {WEAPON_FORUM_1H, WEAPON_FORUM_2H, MAP_RECORDS_FORUM_ID, FEATS_FORUM_ID}:
            try:
                forum = interaction.guild.get_channel(fid) or await interaction.guild.fetch_channel(fid)
            except Exception:
                forum = None
            if not isinstance(forum, discord.ForumChannel):
                continue
            keep = [t for t in forum.available_tags if t.name not in remove_names]
            if len(keep) == len(forum.available_tags):
                lines.append(f"- {forum.name}: nothing to remove")
                continue
            removed = [t.name for t in forum.available_tags if t.name in remove_names]
            try:
                await forum.edit(available_tags=keep)
                lines.append(f"- {forum.name}: removed {', '.join(removed)}")
            except discord.Forbidden:
                lines.append(f"- {forum.name}: missing Manage Channels")
            except Exception as e:
                lines.append(f"- {forum.name}: {e}")
        await interaction.followup.send(("Forum tags:\n" + "\n".join(lines)) if lines else "Nothing to do.", ephemeral=True)


    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="season_reset", description="Snapshot this month's Lethality/Warlord boards to the Hall of Fame (admin only). Non-destructive.")
    # @app_commands.checks.has_permissions(administrator=True)
    async def season_reset(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if getattr(config, 'HALL_OF_FAME_WEB', False):
            await interaction.followup.send(
                "The Monthly Report snapshot is retired — the Hall of Fame lives on the public "
                "web page now (see `/setup_lounge`). Nothing to snapshot.", ephemeral=True)
            return
        try:
            n, url = await snapshot_monthly_to_hof(interaction.guild)
        except Exception as e:
            await interaction.followup.send(f"❌ Snapshot failed: {e}", ephemeral=True)
            return
        loc = f" ({url})" if url else ""
        try:
            await render_monthly_boards(interaction.guild)
        except Exception as _re2:
            print(f"[MONTHLY] post-snapshot render error: {_re2}")
        if n == 0:
            await interaction.followup.send("Nothing to snapshot — no rated games in this month's window yet.", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Snapshotted **{n}** boards' monthly Lethality/Warlord top 5 to the Hall of Fame{loc}.\n"
            f"Nothing was cleared — takedown boards stay permanent; the Monthly Report resets with the new season window.",
            ephemeral=True)

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="refresh_monthly", description="Rebuild all Monthly Report boards + pinned index now (admin only).")
    # @app_commands.checks.has_permissions(administrator=True)
    async def refresh_monthly(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not (getattr(config, 'ALLTIME_RECORDS_FORUM_ID', 0) or 0):
            await interaction.followup.send(
                "❌ The Monthly Report forum (`ALLTIME_RECORDS_FORUM_ID`) isn't set in config.", ephemeral=True)
            return
        try:
            n = await render_monthly_boards(interaction.guild)
        except Exception as e:
            await interaction.followup.send(f"❌ Monthly refresh failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Rebuilt **{n}** Monthly Report boards (Lethality + Warlord, top 5) and pinned the index.",
            ephemeral=True)

    @app_commands.command(name="alltime_refresh", description="Merge current board scores into the permanent all-time top-10 and refresh the archive (admin only).")
    @app_commands.checks.has_permissions(administrator=True)
    async def alltime_refresh(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not (getattr(config, 'ALLTIME_RECORDS_FORUM_ID', 0) or 0):
            await interaction.followup.send(
                "\u274c `ALLTIME_RECORDS_FORUM_ID` isn't set in config \u2014 create the All-Time Records forum "
                "and paste its channel ID there first.", ephemeral=True)
            return
        try:
            n = await seed_alltime_from_current(interaction.guild)
        except Exception as e:
            await interaction.followup.send(f"\u274c All-time refresh failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"\u2705 Merged **{n}** boards into the all-time top-10 and refreshed the archive. "
            f"Nothing was cleared \u2014 this only ever keeps each player's best score.\n"
            f"Pin the **\U0001f4cb All-Time Records Index** thread to the top of the forum.",
            ephemeral=True)

    @app_commands.command(name="setup", description="Set up a bot-owned leaderboard in this thread (mod only)")
    @app_commands.describe(
        name="Name of the leaderboard e.g. War Axe",
        type="Type: weapon, feat, or map"
    )
    async def setup_leaderboard(self, interaction: discord.Interaction, name: str, type: str):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return

        await interaction.response.send_message("Setting up leaderboard...", ephemeral=True)
        thread = interaction.channel

        if type == "map":
            map_info = MAP_ATTACK_DEFENSE.get(name)
            if not map_info:
                await interaction.edit_original_response(content=f"No attack/defense info found for map: {name}")
                return

            # map_info is (attack_faction, defense_faction) — this used to do
            # map_info["attack"]/["defense"] dict-style access, which would raise
            # TypeError against the actual tuple shape in config.py. Never caught
            # because every map board already existed by the time this drifted out
            # of sync; only would have surfaced on a genuinely new /setup_leaderboard
            # map call. Fixed 2026-06-30 alongside the header-placement fix below.
            attack_faction, defense_faction = map_info[0], map_info[1]
            attack_name = f"{name} - {attack_faction}"
            defense_name = f"{name} - {defense_faction}"

            attack_entries = await get_leaderboard_entries(attack_name)
            defense_entries = await get_leaderboard_entries(defense_name)

            # Headers are message CONTENT, sent alongside the embed — not the
            # embed's own title field, which renders inside the bordered/colored
            # box. _map_header() builds the same "[icon] Map Faction [icon]" text
            # used by every other board-sync path now (update_leaderboards,
            # /refresh, /refresh_all, /migrate_boards).
            attack_header = _map_header(attack_name)
            defense_header = _map_header(defense_name)

            # Go through _rated_embeds (not format_leaderboard_embeds directly) so a
            # freshly set-up map carries the same Kills / Kill Share / Warlord sections
            # as every other render path — otherwise a new map looked bare until a
            # later /refresh_maps repainted it.
            attack_embeds = await _rated_embeds(attack_name, attack_entries, True, None, 0, False, "", False)
            defense_embeds = await _rated_embeds(defense_name, defense_entries, True, None, 0, False, "", False)

            await thread.send(file=discord.File(DECORATION_TOP))
            attack_ids = []
            for emb in attack_embeds:
                m = await thread.send(content=attack_header, embed=emb)
                attack_ids.append(str(m.id))
            defense_ids = []
            for emb in defense_embeds:
                m = await thread.send(content=defense_header, embed=emb)
                defense_ids.append(str(m.id))
            await thread.send(file=discord.File(DECORATION_BOTTOM), view=_nav_view(thread.guild.id))

            await _db.upsert_leaderboard(attack_name, str(thread.id), '|'.join(attack_ids), "map")
            await _db.upsert_leaderboard(defense_name, str(thread.id), '|'.join(defense_ids), "map")

            await interaction.edit_original_response(content=f"✅ Map leaderboard for **{name}** set up with both factions.")

        else:
            # Same prep as the live/refresh paths so /setup obeys the per-board caps
            # (e.g. weapon/map top-10, Score top-50) instead of rendering every row.
            entries = await _sort_board_entries(name, await get_leaderboard_entries(name))
            show_weapon = name in ("100 Kills", "200 Takedowns")
            score_prefix = "+" if name == "TUFF" else ""
            embeds = format_leaderboard_embeds(name, entries, 0, show_weapon, score_prefix)
            await thread.send(file=discord.File(DECORATION_TOP))
            msg_ids = []
            for emb in embeds:
                m = await thread.send(embed=emb)
                msg_ids.append(str(m.id))
            await thread.send(file=discord.File(DECORATION_BOTTOM), view=_nav_view(thread.guild.id))

            await _db.upsert_leaderboard(name, str(thread.id), '|'.join(msg_ids), type)

            await interaction.edit_original_response(content=f"✅ Leaderboard for **{name}** set up successfully.")

    @app_commands.command(name="refresh", description="Refresh the leaderboard in this thread, or specify a name (mod only)")
    @app_commands.describe(name="Optional: exact leaderboard name. Leave blank to auto-detect from this channel.")
    @app_commands.autocomplete(name=_rank_name_ac)
    async def refresh_leaderboard(self, interaction: discord.Interaction, name: str = None):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return

        all_lb_rows = await _get_lb_records()

        if name is None:
            channel_id = str(interaction.channel.id)
            matching = [r for r in all_lb_rows if str(r['Thread ID']) == channel_id]
            if not matching:
                await interaction.response.send_message("❌ No leaderboard found for this channel. Try specifying the name manually.", ephemeral=True)
                return
            names_to_refresh = [r['Leaderboard Name'] for r in matching]
        else:
            lb_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == name), None)
            if not lb_row:
                await interaction.response.send_message(f"❌ No leaderboard found with name: `{name}`", ephemeral=True)
                return
            names_to_refresh = [name]

        await interaction.response.send_message(f"Refreshing **{', '.join(names_to_refresh)}**...", ephemeral=True)

        # /refresh REFRAMES the whole thread (wipe + re-post top deco, board(s), bottom
        # deco + nav, in order) rather than editing the board in place. An in-place edit
        # can't fix a board that ended up out of position (e.g. re-posted after the
        # decorations when its message was deleted) — a reframe always yields a correct
        # frame. Grouped by thread so a multi-board thread is reframed once.
        _done_threads = set()
        for lb_name in names_to_refresh:
            if lb_name in _SPECIAL_BOARD_NAMES:
                # Own renderer (HH completers / All-Time Titles) — not the generic board
                await _render_special_board(interaction.guild, lb_name)
                continue
            lb_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == lb_name), None)
            if not lb_row:
                continue
            _tid = str(lb_row.get('Thread ID') or '').strip()
            if not _tid or _tid in _done_threads:
                continue
            _done_threads.add(_tid)
            try:
                guild = interaction.guild
                thread = guild.get_channel(int(_tid)) or await guild.fetch_channel(int(_tid))
                _order = _thread_board_order(all_lb_rows, _tid)
                await _reframe_thread(guild, thread, _order or [lb_name])
            except Exception as e:
                await interaction.edit_original_response(content=f"❌ Error refreshing {lb_name}: {e}")
                return

        await interaction.edit_original_response(content=f"✅ **{', '.join(names_to_refresh)}** reframed successfully.")

    @app_commands.command(name="refresh_all", description="Reframe drifted leaderboard threads; force:True reframes ALL (mod only).")
    @app_commands.describe(force="Reframe EVERY thread, not just drifted ones — fixes floating decorations / nav.")
    async def refresh_all_leaderboards(self, interaction: discord.Interaction, force: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return

        await interaction.response.send_message("Refreshing all leaderboards...", ephemeral=True)

        all_lb_rows = await _get_lb_records()
        guild = interaction.guild
        done, failed = [], []
        skipped = 0

        # Reframe threads that differ from the template; pass over ones already correct.
        # Per-thread isolation + a recovery pause between threads so a rate-limit
        # blip on one thread can't stall or half-build the rest.
        by_thread = {}
        for lb_row in all_lb_rows:
            lb_name = lb_row.get('Leaderboard Name')
            tid = str(lb_row.get('Thread ID') or '').strip()
            mid = str(lb_row.get('Message ID') or '').strip()
            if not lb_name or not tid or not mid:
                continue
            by_thread.setdefault(tid, []).append(lb_row)

        for tid, recs in by_thread.items():
            try:
                thread = guild.get_channel(int(tid)) or await guild.fetch_channel(int(tid))
                id_to_board = {}
                for r in recs:
                    for _m in _re.findall(r'\d{17,20}', str(r.get('Message ID') or '')):
                        id_to_board[int(_m)] = r['Leaderboard Name']
                order = []
                try:
                    async for _msg in thread.history(limit=400, oldest_first=True):
                        _b = id_to_board.get(_msg.id)
                        if _b and _b not in order:
                            order.append(_b)
                except Exception:
                    pass
                for r in recs:
                    if r['Leaderboard Name'] not in order:
                        order.append(r['Leaderboard Name'])
                if force or await _thread_needs_reframe(guild, thread, recs, order):
                    await _reframe_thread(guild, thread, order)
                    done.extend(order)
                    await asyncio.sleep(1.5)   # heavy op -> let buckets recover
                else:
                    # Reframe thinks the thread is structurally fine, but it can still
                    # carry a DUPLICATE nav-button row — a leftover standalone bottom
                    # decoration from when a kills board's baked frame was added. Enforce
                    # exactly one nav row here (the case reframe silently skips).
                    try:
                        _meid = guild.me.id if guild.me else None
                        _tracked_ids = set(id_to_board.keys())
                        _navs = []
                        async for _nm in thread.history(limit=50):
                            if (_meid is None or _nm.author.id == _meid) and _nm.components:
                                _navs.append(_nm)
                        if len(_navs) > 1:
                            _tnav = [m for m in _navs if m.id in _tracked_ids]
                            _to_del = ([m for m in _navs if m.id not in _tracked_ids] if _tnav
                                       else sorted(_navs, key=lambda m: m.created_at, reverse=True)[1:])
                            for _dm in _to_del:
                                try:
                                    await _dm.delete()
                                    await asyncio.sleep(0.3)
                                except Exception:
                                    pass
                            if _to_del:
                                done.append(f"#{tid} nav-dedup ({len(_to_del)})")
                    except Exception as _nd_err:
                        print(f"[REFRESH_ALL] nav dedup #{tid}: {_nd_err}")
                    skipped += 1
                    await asyncio.sleep(0.3)   # already correct, just move on
                continue
            except Exception as e:
                nerve_log_error(f"Reframe thread {tid}", e)
                failed.append(str(tid))
            await asyncio.sleep(0.5)

        summary = f"\u2705 Reframed {len(done)} boards; skipped {skipped} unchanged thread(s)."
        if failed:
            summary += "\n\u274c " + str(len(failed)) + " thread(s) failed \u2014 re-run /reframe_thread in: " + " ".join("<#"+x+">" for x in failed)
        try:
            await interaction.edit_original_response(content=summary[:1900])
        except Exception:
            pass

    @app_commands.command(name="top", description="Show the top 10 for a weapon or class leaderboard.")
    @app_commands.describe(name="Weapon or leaderboard name e.g. Messer, Halberd")
    @app_commands.autocomplete(name=_rank_name_ac)
    async def rank_command(self, interaction: discord.Interaction, name: str):
        await interaction.response.defer()

        # Source of truth = SET-UP boards (leaderboards table), not just boards that
        # have entries — so empty boards (e.g. a fresh archer board) still resolve,
        # and junk entry-only names don't get suggested.
        try:
            board_names = {r['Leaderboard Name'].strip()
                           for r in await _get_lb_records() if r.get('Leaderboard Name')}
        except Exception:
            board_names = set()

        _norm = lambda s: _re.sub(r'[^a-z0-9]', '', s.lower())
        _nname = _norm(name)

        match = next((b for b in board_names if b.lower() == name.lower()), None)
        if not match:
            try:
                from utils.parsing import parse_submission_text
                _aw, _ = parse_submission_text(name)
                if _aw:
                    match = next((b for b in board_names if b.lower() == _aw.lower()), None)
            except Exception:
                pass
        if not match and _nname:
            match = next((b for b in board_names if _norm(b) == _nname), None)

        if not match:
            suggestions = [b for b in sorted(board_names)
                           if _nname and (_nname in _norm(b) or _norm(b) in _nname)][:5]
            if not suggestions:
                suggestions = [b for b in sorted(board_names) if name.lower() in b.lower()][:5]
            msg = f"No leaderboard found for **{name}**."
            if suggestions:
                msg += f" Did you mean: {', '.join(f'`{s}`' for s in suggestions)}?"
            await interaction.followup.send(msg, ephemeral=True)
            return

        name = match
        entries = await get_leaderboard_entries(name)
        if not entries:
            await interaction.followup.send(f"**{name}** — no entries on the board yet.")
            return

        top = entries[:10]
        total = len(entries)
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"**{name}** — Top {len(top)} of {total}", ""]
        for i, e in enumerate(top, 1):
            medal = medals.get(i, f"`{i}.`")
            prefix = f"{medal} " if i <= 3 else f"{medal}  "
            lines.append(f"{prefix}**{e['player']}** — {e['score']}")

        await interaction.followup.send("\n".join(lines))

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="create_missing_boards", description="Create leaderboard threads for all primary weapons without a board (admin only).")
    async def create_missing_boards(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        all_primaries = set()
        for weapons in _SUBCLASS_PRIMARIES.values():
            all_primaries.update(weapons)

        existing = set()
        try:
            for row in await _db.get_all_leaderboards():
                if row:
                    existing.add(row[0].strip())
        except Exception as e:
            await interaction.followup.send(f"Failed to read leaderboards: {e}", ephemeral=True)
            return

        missing = sorted(all_primaries - existing)
        if not missing:
            await interaction.followup.send("All primary weapon boards already exist.", ephemeral=True)
            return

        guild = interaction.guild
        created = []
        failed = []

        for weapon in missing:
            try:
                forum_id = _weapon_forum_id(weapon)
                forum = guild.get_channel(forum_id) or await guild.fetch_channel(forum_id)

                thread_with_msg = await forum.create_thread(
                    name=weapon,
                    content="<:cigar:1444893851427803298>"
                )
                thread = thread_with_msg.thread

                entries = await get_leaderboard_entries(weapon)
                chunks = format_leaderboard_text(entries)

                await thread.send(file=discord.File(DECORATION_TOP))
                msg_ids = []
                for chunk in chunks:
                    lb_msg = await thread.send(chunk)
                    msg_ids.append(str(lb_msg.id))
                await thread.send(file=discord.File(DECORATION_BOTTOM), view=_nav_view(thread.guild.id))

                await _db.upsert_leaderboard(weapon, str(thread.id), "|".join(msg_ids), "weapon")
                created.append(weapon)
                await asyncio.sleep(1.5)

            except Exception as e:
                print(f"create_missing_boards error for {weapon}: {e}")
                failed.append(weapon)
                await asyncio.sleep(1)

        msg = f"Created {len(created)} boards: {chr(10).join(created)}"
        if failed:
            msg += f"\nFailed: {chr(10).join(failed)}"
        await interaction.followup.send(msg[:1900], ephemeral=True)

    @app_commands.command(name="refresh_entrance", description="Refresh just the ledger entrance channel links (mod only).")
    async def refresh_entrance(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        _entrance_message_ids.clear()
        try:
            await build_ledger_entrance(interaction.guild, force=True)
            await interaction.followup.send("✅ Ledger entrance refreshed.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)

    @app_commands.command(name="ledger_refresh", description="Rebuild the ledger entrance channel and all forum indexes (mod only).")
    async def ledger_refresh(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild

        _entrance_message_ids.clear()

        try:
            await build_ledger_entrance(guild, force=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Entrance build failed: {e}", ephemeral=True)
            return

        await rebuild_all_forum_indexes(guild)

        await interaction.followup.send("✅ Ledger entrance and all indexes rebuilt.", ephemeral=True)

    @app_commands.command(name="repair_marks", description="Backfill missing High Score marks from leaderboard entries (mod only)")
    async def repair_marks(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        from cogs.registry import create_or_update_registry_card

        FEAT_BOARDS = {"100 Kills", "200 Takedowns", "Flawless"}

        try:
            lb_rows  = await _db.get_all_leaderboard_data()
            sub_rows = await _db.get_all_submissions()
        except Exception as e:
            await interaction.edit_original_response(content=f"DB read failed: {e}")
            return

        # Build index: message_link -> (feats_string) from submissions
        link_to_sub = {}
        for row in sub_rows:
            if len(row) < 13:
                continue
            link = row[12].strip()
            if link:
                link_to_sub[link] = row[11].strip()  # feats at index 11

        patched_rows = []
        affected_players = set()

        for lb_row in lb_rows:
            if len(lb_row) < 5:
                continue
            lb_name    = lb_row[0].strip()
            player     = lb_row[1].strip()
            discord_id = lb_row[2].strip()
            link       = lb_row[4].strip()

            if lb_name in FEAT_BOARDS:
                continue
            if not link or link not in link_to_sub:
                continue

            feats_str = link_to_sub[link]
            feats = [f.strip() for f in feats_str.split(',') if f.strip() and f.strip() != 'None']

            if 'High Score' not in feats:
                patched_rows.append((link, feats_str, player, discord_id, lb_name))

        if not patched_rows:
            await interaction.edit_original_response(content="✅ No missing High Score marks found — all entries look correct.")
            return

        errors = []
        for link, old_feats, player, discord_id, lb_name in patched_rows:
            try:
                if old_feats in ('', 'None', 'none'):
                    new_feats = 'High Score'
                else:
                    new_feats = old_feats.rstrip(', ') + ', High Score'
                await _db.update_submission_feats_by_link(link, new_feats)
                affected_players.add((player, int(discord_id) if discord_id.isdigit() else None))
                await asyncio.sleep(0.1)
            except Exception as e:
                errors.append(f"Link {link[:30]} ({player}): {e}")

        rebuilt = []
        for player_name, player_id in affected_players:
            if not player_id:
                continue
            try:
                await create_or_update_registry_card(interaction.guild, player_id, player_name)
                rebuilt.append(player_name)
                await asyncio.sleep(1.0)
            except Exception as e:
                errors.append(f"Registry rebuild for {player_name}: {e}")
                await asyncio.sleep(1.0)

        summary = (
            f"✅ Backfilled High Score on **{len(patched_rows)}** submission(s) "
            f"across **{len(affected_players)}** player(s).\n"
            f"Registry cards rebuilt: {', '.join(rebuilt) or 'none'}"
        )
        if errors:
            summary += f"\n⚠️ Errors ({len(errors)}):\n" + "\n".join(errors[:5])
        await interaction.edit_original_response(content=summary)

    # (slash command 'scan_leaderboard_duplicates' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.describe(confirm="Set True to DELETE the stray messages. Leave blank for a read-only audit.")
    async def scan_leaderboard_duplicates(self, interaction: discord.Interaction, confirm: bool = False):
        """Read-only audit: each leaderboard board tracks its current Discord message
        ID(s) in the DB. If a message edit ever fails (rate limit, transient API
        error, etc.), the old code path silently posted a brand-new message and
        moved the DB pointer to it, leaving the original stuck in the thread forever
        as a stale duplicate (found on the Glaive board, 2026-06-30). The edit path
        itself now cleans up after a failed edit going forward, but this command
        finds any duplicates that were already left behind before that fix. Nothing
        is deleted automatically — verify each flagged message before removing it.

        Multiple boards can share one thread (e.g. a map's Attack + Defense entries
        live in the same thread as two separately-tracked messages) — so tracked IDs
        are pooled globally before scanning, and threads are only scanned once each.
        Scanning thread-by-thread per board originally caused board A's tracked
        message to look "untracked" while scanning board B's thread, false-flagging
        legitimate Attack/Defense pairs as duplicates. Fixed 2026-06-30.
        """
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        bot_id = guild.me.id
        lb_rows = await _get_lb_records()

        # Pool ALL tracked message IDs globally, and group board names by thread —
        # several boards can legitimately live in the same thread.
        all_tracked_ids = set()
        threads_by_id = {}  # thread_id -> list of board names in that thread
        for lb_row in lb_rows:
            lb_name = (lb_row.get('Leaderboard Name') or '').strip()
            thread_id_raw = lb_row.get('Thread ID') or ''
            message_id_raw = lb_row.get('Message ID') or ''
            if not lb_name or not thread_id_raw:
                continue
            try:
                thread_id = int(thread_id_raw)
            except ValueError:
                continue
            tracked_ids = set(int(m) for m in _re.findall(r'\d{17,20}', str(message_id_raw)))
            if not tracked_ids:
                continue
            all_tracked_ids.update(tracked_ids)
            threads_by_id.setdefault(thread_id, []).append(lb_name)

        findings = []
        errors = []
        checked = 0

        for thread_id, board_names in threads_by_id.items():
            try:
                thread = guild.get_channel(thread_id) or await guild.fetch_channel(thread_id)
            except Exception as e:
                errors.append(f"{', '.join(board_names)}: thread fetch failed ({e})")
                continue

            try:
                checked += 1
                extra = []
                async for msg in thread.history(limit=50, oldest_first=True):
                    if msg.author.id != bot_id or not msg.embeds:
                        continue
                    if msg.id in all_tracked_ids:
                        continue
                    extra.append(msg)
                if extra:
                    label = " / ".join(board_names)
                    if confirm:
                        _del = 0
                        for _m in extra:
                            try:
                                await _m.delete()
                                _del += 1
                                await asyncio.sleep(0.35)
                            except Exception as _de:
                                errors.append(f"{label}: delete failed ({_de})")
                        findings.append(f"\u2022 **{label}** \u2014 deleted {_del} stray message(s)")
                    else:
                        links = ", ".join(f"[msg]({m.jump_url})" for m in extra)
                        findings.append(f"\u2022 **{label}** \u2014 {len(extra)} untracked embed message(s): {links}")
            except Exception as e:
                errors.append(f"{', '.join(board_names)}: history scan failed ({e})")
            await asyncio.sleep(0.2)

        if not findings:
            summary = f"\u2705 Scanned **{checked}** thread(s) \u2014 no stray/duplicate leaderboard messages found."
        else:
            _verb = "Cleaned up" if confirm else "Found possible"
            summary = f"\u26a0\ufe0f {_verb} duplicates in **{len(findings)}** of {checked} thread(s):\n" + "\n".join(findings[:15])
            if len(findings) > 15:
                summary += f"\n*...and {len(findings) - 15} more*"
            if not confirm:
                summary += "\n\nRead-only \u2014 nothing deleted. Re-run with `confirm: True` to remove them (verify a couple of links first)."

        if errors:
            summary += f"\n\n\u26a0\ufe0f Errors ({len(errors)}):\n" + "\n".join(errors[:5])

        await interaction.edit_original_response(content=summary[:1900])

    @app_commands.command(name="fix_board_decoration", description="Re-frame a single (non-map) board with fresh top/bottom decoration (mod only).")
    @app_commands.describe(name="Exact leaderboard name, e.g. 'Messer' or 'Glaive'")
    @app_commands.autocomplete(name=_rank_name_ac)
    async def fix_board_decoration(self, interaction: discord.Interaction, name: str):
        """Decoration spacer images are only ever posted once, by /setup_leaderboard,
        and Discord has no way to insert a message "before" an existing one — so a
        board whose message was ever silently recreated by the old edit-fallback bug
        ended up sitting outside its original top/bottom frame permanently (Glaive,
        Messer, found 2026-06-30). _sync_board_messages now reposts a bottom
        decoration when IT recreates a message, but that doesn't retroactively fix
        boards already in this state from before that fix existed. This command
        deletes the board's current tracked message(s) and reposts everything fresh
        — DECORATION_TOP, the embed(s), DECORATION_BOTTOM — restoring the frame.
        Single-board (non-map) threads only; map boards share a thread with their
        Attack/Defense counterpart and aren't supported here.
        """
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        all_lb_rows = await _get_lb_records()
        lb_row = next((r for r in all_lb_rows if r['Leaderboard Name'] == name), None)
        if not lb_row:
            await interaction.edit_original_response(content=f"❌ No leaderboard found with name: `{name}`")
            return

        is_map = (lb_row.get('Type', '').strip().lower() == 'map') or (' - ' in name and name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE)
        if is_map:
            await interaction.edit_original_response(content=f"❌ `{name}` is a map board (shares a thread with its Attack/Defense counterpart) — not supported by this command yet.")
            return

        try:
            thread_id = int(lb_row['Thread ID'])
            thread = interaction.guild.get_channel(thread_id) or await interaction.guild.fetch_channel(thread_id)
        except Exception as e:
            await interaction.edit_original_response(content=f"❌ Couldn't fetch thread: {e}")
            return

        old_ids = [int(m) for m in _re.findall(r'\d{17,20}', str(lb_row['Message ID']))]
        for old_id in old_ids:
            try:
                old_msg = await thread.fetch_message(old_id)
                await old_msg.delete()
            except Exception:
                pass

        entries = await get_leaderboard_entries(name)
        show_weapon = name in ("100 Kills", "200 Takedowns")
        score_prefix = "+" if name == "TUFF" else ""
        embeds = format_leaderboard_embeds(name, entries, 0, show_weapon, score_prefix)

        try:
            await thread.send(file=discord.File(DECORATION_TOP))
            new_ids = []
            for emb in embeds:
                m = await thread.send(embed=emb)
                new_ids.append(str(m.id))
            await thread.send(file=discord.File(DECORATION_BOTTOM), view=_nav_view(thread.guild.id))
            await _db.update_leaderboard_messages(name, '|'.join(new_ids))
        except Exception as e:
            await interaction.edit_original_response(content=f"❌ Re-post failed: {e}")
            return

        await interaction.edit_original_response(content=f"✅ **{name}** re-framed with fresh decoration.")

    # (slash command 'fix_map_duplicates' unregistered to stay under Discord's 100-command guild cap; code kept below)
    async def fix_map_duplicates(self, interaction: discord.Interaction):
        """One-off cleanup for orphaned header-only messages left behind by an
        older posting scheme that tracked more message IDs per map board than
        format_leaderboard_embeds actually produces. _sync_board_messages only
        ever looped over len(embeds), so any extra tracked ID was never edited,
        never deleted, and — once a /refresh overwrote the DB row with the
        shorter new_ids list — no longer tracked anywhere at all, leaving a
        plain-text "[icon] Map Faction [icon]" message sitting above the real
        embed forever (found 2026-06-30, every map board affected). Going
        forward _sync_board_messages cleans these up itself; this command
        sweeps up the ones that already exist and are no longer in the DB to
        be found by that fix or by /scan_leaderboard_duplicates (which only
        flags untracked messages that have an embed — these don't).

        Scoped tight to avoid touching anything unrelated: only deletes bot
        messages in map-board threads that have NO embed, NO attachment, and
        whose content contains the bold "**Map Faction**" core for some board
        in that same thread (i.e. a duplicate of a real header, not just any
        message with text in it).
        """
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        bot_id = guild.me.id
        all_lb_rows = await _get_lb_records()

        # Group map boards by thread, tracking which message IDs are
        # legitimately current and the "core" header text (map + faction,
        # without the leading/trailing icon) that belongs there. The icon
        # suffix logic has changed across deploys, so a stray message left
        # behind by an older version of this code may not be byte-identical
        # to what _map_header() returns today -- only the bold "**Map
        # Faction**" core is stable across versions, so that's what gets
        # matched, not the full header string.
        threads = {}  # thread_id -> {'tracked': set(ids), 'cores': set(core text)}
        for lb_row in all_lb_rows:
            lb_name = (lb_row.get('Leaderboard Name') or '').strip()
            thread_id_raw = lb_row.get('Thread ID') or ''
            if not lb_name or not thread_id_raw:
                continue
            is_map = (lb_row.get('Type', '').strip().lower() == 'map') or (' - ' in lb_name and lb_name.split(' - ')[0] in config.MAP_ATTACK_DEFENSE)
            if not is_map or ' - ' not in lb_name:
                continue
            try:
                thread_id = int(thread_id_raw)
            except ValueError:
                continue
            map_name, faction = lb_name.split(' - ', 1)
            core = f"**{map_name} {faction}**"
            tracked_ids = set(int(m) for m in _re.findall(r'\d{17,20}', str(lb_row.get('Message ID') or '')))
            entry = threads.setdefault(thread_id, {'tracked': set(), 'cores': set()})
            entry['tracked'].update(tracked_ids)
            entry['cores'].add(core)

        deleted = []
        errors = []
        checked = 0

        for thread_id, info in threads.items():
            try:
                thread = guild.get_channel(thread_id) or await guild.fetch_channel(thread_id)
            except Exception as e:
                errors.append(f"Thread {thread_id}: fetch failed ({e})")
                continue
            try:
                checked += 1
                async for msg in thread.history(limit=50, oldest_first=True):
                    if msg.author.id != bot_id:
                        continue
                    if msg.id in info['tracked']:
                        continue
                    if msg.embeds or msg.attachments:
                        continue
                    content = msg.content.strip()
                    if content and any(core in content for core in info['cores']):
                        try:
                            await msg.delete()
                            deleted.append(f"{msg.content.strip()} ({msg.jump_url})")
                            await asyncio.sleep(0.3)
                        except Exception as de:
                            errors.append(f"Delete failed for {msg.id}: {de}")
            except Exception as e:
                errors.append(f"Thread {thread_id}: scan failed ({e})")

        summary = f"✅ Scanned {checked} map thread(s), deleted {len(deleted)} stray duplicate header(s)."
        if deleted:
            summary += "\n" + "\n".join(deleted[:15])
            if len(deleted) > 15:
                summary += f"\n*...and {len(deleted) - 15} more*"
        if errors:
            summary += "\n⚠️ Errors:\n" + "\n".join(errors[:5])
        await interaction.edit_original_response(content=summary[:1900])

    @app_commands.command(name="cleanup_boards", description="Remove junk board entries with missing map/weapon names (mod only).")
    async def cleanup_boards_cmd(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        n = await _db.delete_junk_leaderboard_rows()
        await interaction.edit_original_response(
            content=f"\u2705 Removed {n} junk board entr{'y' if n == 1 else 'ies'} (missing map/weapon names).")

    @app_commands.command(name="rebuild_boards", description="THE rebuild: recompute a board (or all) from submissions and repaint it correctly (mod only).")
    @app_commands.describe(name="Optional: only this board (exact name). Blank = every weapon + map board.",
                           full="Repaint EVERY board even if unchanged (slower). Use after a render-logic change.")
    @app_commands.autocomplete(name=_rank_name_ac)
    async def rebuild_boards_cmd(self, interaction: discord.Interaction, name: str = None, full: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        board_names = [name] if name else None
        try:
            summary = await rebuild_boards_locked(interaction.guild, board_names=board_names, force_render=full)
        except Exception as e:
            # Log the REAL error first — if this ran into a redeploy the interaction/
            # aiohttp session may already be closed, and the edit below would raise a
            # second exception ("Session is closed") that buries the original.
            import traceback
            traceback.print_exc()
            nerve_log_error("rebuild_boards", e)
            try:
                await interaction.edit_original_response(content=f"❌ Rebuild failed: {e}")
            except Exception as _e2:
                print(f"[REBUILD] failure report couldn't be delivered (interaction dead): {_e2}")
            return
        _sk = summary.get('skipped', 0)
        _sk_txt = f" Skipped {_sk} unchanged (use `full:True` to repaint those)." if _sk else ""
        _done_txt = (
            f"✅ Rebuilt **{summary['boards']}** board(s) from submissions. "
            f"Added {summary['added']}, updated {summary['updated']}, "
            f"evicted {summary['evicted']} beyond top-10.{_sk_txt} Redrawing in the background."
        )
        # A full rebuild can run past the 15-min interaction-token lifetime; the boards
        # still rebuilt fine, only the status reply can't be delivered. Deliver it
        # best-effort (edit -> channel message) and never let an expired token bubble up
        # as a "Critical Error" (was firing a false 50027 Invalid Webhook Token alert).
        try:
            await interaction.edit_original_response(content=_done_txt)
        except Exception as _re:
            print(f"[REBUILD] status reply undeliverable (interaction likely expired): {_re}")
            try:
                await interaction.channel.send(_done_txt)
            except Exception as _re2:
                print(f"[REBUILD] channel fallback also failed: {_re2}")

    @app_commands.command(name="reset_boards", description="Archive the weapon, map and Score boards to the website, then start them fresh (mod only).")
    @app_commands.describe(
        archive_as="What to call the saved boards on the website, e.g. 2026",
        confirm="Leave off to preview. Set True to do it.",
        undo="Set True to put this archive's entries back (latest reset only)")
    async def reset_boards(self, interaction: discord.Interaction, archive_as: str,
                           confirm: bool = False, undo: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        from utils.board_reset import resets
        name = archive_as.strip()
        archives = [n for n, _ in await _db.list_board_archives()]

        async def say(text):
            # Repainting can outlast the 15-minute reply window, so fall back to the channel.
            try:
                await interaction.edit_original_response(content=text)
            except Exception:
                try:
                    await interaction.channel.send(text)
                except Exception as e:
                    print(f"[RESET] couldn't report back: {e}")

        if undo:
            if not archives or archives[0] != name:
                await say(f"Only the latest reset can be undone, and that's **{archives[0]}**."
                          if archives else "There's no reset to undo.")
                return
            if not confirm:
                await say(f"**Preview:** this puts the **{name}** entries back on the boards, keeps any better "
                          f"scores set since, and removes **{name}** from the website.\n"
                          f"To do it: `/reset_boards archive_as:{name} undo:True confirm:True`")
                return
        else:
            if not _re.fullmatch(r"[\w][\w .'-]{0,29}", name) or name.lower() in ("all-time", "current"):
                await say("Use a short name of letters and numbers, like `2026`.")
                return
            if name in archives:
                await say(f"There's already an archive called **{name}**. Nothing was changed.")
                return
            rows = [r for r in await _db.get_all_leaderboard_data() if resets(r[0])]
            if not rows:
                await say("The weapon, map and Score boards are already empty. Nothing was changed.")
                return
            if not confirm:
                await say(
                    f"**Preview, nothing has changed yet.**\n"
                    f"\u2022 Saves all current boards on the website as **{name}**\n"
                    f"\u2022 Empties **{len({r[0] for r in rows})}** weapon, map and Score boards ({len(rows)} entries)\n"
                    f"\u2022 Grand Marshal, Weapons Master and Campaign Master restart with them. The current "
                    f"holders keep their roles until someone qualifies on the new boards\n"
                    f"\u2022 Feat boards, marks, personal bests, player cards and bounties are not touched\n"
                    f"\u2022 Posts a database backup first, and it can be undone\n\n"
                    f"To do it: `/reset_boards archive_as:{name} confirm:True`")
                return

        try:
            admin = self.bot.get_cog("AdminCog")
            if not admin or not await admin._run_backup(reason=f"before board reset: {name}", force=True):
                raise RuntimeError("the safety backup didn't post")
            async with _board_lock():      # no submission can land between the save and the wipe
                if undo:
                    moved = await _db.undo_last_archive(name)
                else:
                    payload = await build_boards_payload()
                    boards = sorted({r[0] for r in await _db.get_all_leaderboard_data() if resets(r[0])})
                    if not payload or not boards:
                        raise RuntimeError("the boards came back empty")
                    moved = await _db.archive_boards(
                        name, boards, json.dumps(payload, default=str, ensure_ascii=False))
        except Exception as e:
            nerve_log_error("reset_boards", e)
            await say(f"\u274c Stopped, and the boards were not changed: {e}")
            return

        await say(f"\u2705 {'Restored' if undo else 'Archived'} **{moved}** entries. Repainting the "
                  f"boards now, which takes a few minutes. You can keep using the server.")
        try:
            summary = await rebuild_boards_locked(interaction.guild, force_render=True)
            recs = {r['Leaderboard Name']: r for r in await _get_lb_records()}
            if "Score" in recs:
                await _render_board(interaction.guild, recs["Score"], "Score")
            from cogs.favourites import refresh_all_time_titles_board
            await refresh_all_time_titles_board(interaction.guild)
        except Exception as e:
            nerve_log_error("reset_boards repaint", e)
            await say(f"\u26a0\ufe0f The reset itself worked, but repainting stopped early: {e}\n"
                      f"Run `/rebuild_boards full:True` to finish it.")
            return
        await say(f"\u2705 Done. {summary['boards']} boards are being redrawn over the next few minutes."
                  + ("" if undo else f" **{name}** is saved in the Stats Lab on the website.\n"
                     f"To undo: `/reset_boards archive_as:{name} undo:True`"))

    @app_commands.command(name="board_audit", description="Read-only: list submission scores missing from weapon/map boards (mod only).")
    @app_commands.describe(name="Optional: only this board (exact name). Blank = every weapon + map board.")
    @app_commands.autocomplete(name=_rank_name_ac)
    async def board_audit_cmd(self, interaction: discord.Interaction, name: str = None):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        all_lb = await _get_lb_records()
        all_subs = await _db.get_board_submissions()
        lines = []
        total = 0

        for rec in all_lb:
            nm = rec["Leaderboard Name"]
            kind = _classify_board(nm, rec.get("Type", ""))
            if kind not in ("weapon", "map", "weapon_kills"):
                continue
            if name and nm != name:
                continue

            best = {}
            for s in all_subs:
                if len(s) < 13:
                    continue
                pname_s = (s[1] or "").strip()
                did = s[2] or ""
                key = did if did else (("legacy:" + pname_s.lower()) if pname_s else "")
                td = _safe_int(s[7])
                if kind == "weapon":
                    if s[3] != nm:
                        continue
                    if is_vip(s[10]):
                        continue
                    score = td
                elif kind == "weapon_kills":
                    if s[3] != nm[:-6]:
                        continue
                    if is_vip(s[10]):
                        continue
                    score = _safe_int(s[8])
                else:
                    if (str(s[5]) + " - " + str(s[6])) != nm:
                        continue
                    score = td
                if score <= 0 or not key:
                    continue
                if key not in best or score > best[key][0]:
                    best[key] = (score, pname_s)

            existing = await _db.get_leaderboard_by_board(nm)
            existing_names = {(r[1] or "").strip().lower() for r in existing}
            existing_scores = sorted((_safe_int(r[3]) for r in existing), reverse=True)
            cap10 = existing_scores[9] if len(existing_scores) >= 10 else 0

            missing = [(sc, pn) for sc, pn in best.values()
                       if pn.lower() not in existing_names and sc > cap10]
            if missing:
                missing.sort(reverse=True)
                total += len(missing)
                lines.append("**" + nm + "** - " + str(len(missing)) + " missing:")
                for sc, pn in missing[:6]:
                    lines.append("  - " + pn + " - " + str(sc))

        if not lines:
            await interaction.edit_original_response(
                content="No submission-backed scores are missing from any board top-10.")
            return

        board_count = sum(1 for l in lines if l.startswith("**"))
        noun = "entry" if total == 1 else "entries"
        header = "**Board audit** - " + str(total) + " " + noun + " missing from top-10 across " + str(board_count) + " board(s):\n\n"
        msg = header + "\n".join(lines)
        if len(msg) > 1950:
            msg = msg[:1900] + "\n... (truncated - run with a board name for detail)"
        await interaction.edit_original_response(content=msg)

    @app_commands.command(name="board_card_audit", description="List board players with no registry card, split into fixable vs legacy (mod only).")
    async def board_card_audit_cmd(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        ld = await _db.get_all_leaderboard_data()
        # Reuse the REAL board-link map so the audit matches what actually links on a
        # board (includes IGN/alias keys). name/IGN -> id tells us who has a Discord
        # account on file (so a card CAN be built) even when none exists yet.
        _nl = await _card_link_map()
        _name2id = await _db.get_name_to_id_map()

        # Aggregate distinct board players. linked = resolves to a card (primary name,
        # id, OR a known alias); account = we know a Discord id for them; neither =
        # pure legacy name-only row, un-linkable.
        info = {}
        for r in ld:
            if len(r) < 4:
                continue
            board = (r[0] or '').strip()
            name = (r[1] or '').strip()
            did = (r[2] or '').strip() if len(r) > 2 else ''
            if not board or not name:
                continue
            _lo = board.lower()
            if _lo == 'none' or _lo.startswith('none -') or board.startswith(' - ') or board.endswith(' - '):
                continue   # junk board row
            nl = name.lower()
            rec = info.setdefault(nl, {'name': name, 'linked': False, 'account': False})
            if _name_link(_nl, did, name):
                rec['linked'] = True
            if did or _name2id.get(nl):
                rec['account'] = True

        # Alias detection: flag any unlinked name whose NORMALIZED form (lowercased,
        # clan tags / "(spicy)" style suffixes and punctuation stripped) matches a player
        # who ALREADY holds a card. Those don't need a NEW card — the board name just
        # needs attaching as an alias to the existing one. High-threshold fuzzy fallback
        # catches near-misses without merging genuinely distinct people.
        from difflib import SequenceMatcher as _SM
        def _norm(x):
            x = _re.sub(r'\(.*?\)', '', x or '')
            return _re.sub(r'[^a-z0-9]', '', x.lower())
        _carded_dids = {str(k) for k in _nl if str(k).isdigit()}
        _carded_by_norm = {}
        for _p in await _db.get_all_players():
            _pn = (_p[1] or '').strip() if len(_p) > 1 else ''
            _pt = (_p[2] or '').strip() if len(_p) > 2 else ''
            if _pt and _pn:
                _carded_by_norm.setdefault(_norm(_pn), _pn)
        for _anm, _adid in _name2id.items():
            if str(_adid).strip() in _carded_dids and _anm:
                _carded_by_norm.setdefault(_norm(_anm), _anm)

        def _alias_of(name):
            n = _norm(name)
            if not n:
                return None
            hit = _carded_by_norm.get(n)
            if hit and hit.lower() != name.lower():
                return hit
            _best, _br = None, 0.0
            for _cn, _disp in _carded_by_norm.items():
                if not _cn:
                    continue
                _r = _SM(None, n, _cn).ratio()
                if _r > _br:
                    _br, _best = _r, _disp
            return _best if _br >= 0.88 else None

        def _fmt(name):
            _h = _alias_of(name)
            return f"{name} → likely **{_h}**" if _h else name

        needs = [_fmt(v['name']) for v in sorted((v for v in info.values() if not v['linked'] and v['account']),
                                                 key=lambda v: v['name'].lower())]
        legacy = [_fmt(v['name']) for v in sorted((v for v in info.values() if not v['linked'] and not v['account']),
                                                  key=lambda v: v['name'].lower())]
        linked_n = sum(1 for v in info.values() if v['linked'])
        _alias_hits = sum(1 for x in needs + legacy if '→ likely' in x)

        def _block(title, names, tip):
            if not names:
                return f"{title}: none. ✅"
            shown = names[:50]
            more = f" (+{len(names) - 50} more)" if len(names) > 50 else ""
            return f"{title} ({len(names)}) — {tip}\n" + ", ".join(shown) + more

        _alias_note = (f"\n\n\U0001f50e {_alias_hits} of these look like aliases of a player who "
                       f"ALREADY has a card (marked `→ likely NAME`) — attach the board name to that "
                       f"card instead of building a new one." if _alias_hits else "")
        parts = [
            f"**Board card audit** — {len(info)} distinct board players, {linked_n} already linked.\n",
            _block("\U0001f527 Needs a card built", needs,
                   "have a Discord account on file. Run `/bulk_refresh_cards` (or `/create_card` each) and they'll link."),
            "",
            _block("\U0001f9ff Pure legacy, un-linkable", legacy,
                   "name-only rows with no Discord account on record — nothing to link to unless you attach an account via `/create_card`."),
            _alias_note,
        ]
        msg = "\n".join(parts)
        if len(msg) > 1950:
            msg = msg[:1900] + "\n... (truncated)"
        await interaction.edit_original_response(content=msg)

    @app_commands.command(name="add_board_score", description="Manually add/restore a single board entry (mod only).")
    @app_commands.describe(board="Exact board name (e.g. War Axe, Heavy Mace, Rudhelm - Mason)",
                           player="Player name as shown on the board",
                           score="Score (takedowns for weapon/map boards)",
                           link="Optional message link")
    @app_commands.autocomplete(board=_rank_name_ac)
    async def add_board_score_cmd(self, interaction: discord.Interaction, board: str,
                                  player: str, score: int, link: str = None):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        board = board.strip()
        player = player.strip()

        try:
            players = await _db.get_all_players()
        except Exception:
            players = []

        # If the mod @mentioned the player, Discord passes it as "<@id>"/"<@!id>".
        # Resolve it to the real discord_id + canonical board name, and remember the
        # junk "legacy:<@id>" key so we can purge a row a mistaken mention-add left.
        discord_id = ''
        stale_keys = []
        _m = _re.match(r'^<@!?(\d+)>$', player)
        if _m:
            mid = _m.group(1)
            discord_id = mid
            stale_keys += [f"legacy:<@{mid}>", f"legacy:<@!{mid}>"]
            canon = next(((p[1] or '').strip() for p in players
                          if p and (p[0] or '').strip() == mid and (p[1] or '').strip()), '')
            if not canon:
                _mem = interaction.guild.get_member(int(mid))
                canon = _mem.display_name if _mem else player
            player = canon
        else:
            for p in players:
                if p and len(p) > 1 and p[1] and p[1].strip().lower() == player.lower():
                    discord_id = (p[0] or '').strip()
                    break
            if discord_id:
                stale_keys += [f"legacy:<@{discord_id}>", f"legacy:<@!{discord_id}>"]

        key = discord_id if discord_id else f"legacy:{player.lower()}"

        kind = _classify_board(board, '')
        weapon = board if kind == 'weapon' else (board[:-6] if kind == 'weapon_kills' else '')
        # Purge stale rows for this person: blank-id legacy rows by name, plus any
        # junk mention-keyed rows from a bad add.
        _UNLIMITED_FEAT = {"100 Kills", "200 Takedowns", "Triple", "TUFF", "Flawless"}
        async with _board_lock():
            if board in _UNLIMITED_FEAT:
                # Unlimited per-run boards hold MANY rows per player; INSERT one row
                # instead of upsert (which UPDATEs every existing row of theirs to the
                # same value, corrupting the board). Skip the blank-id purge too so we
                # do not nuke their legitimate rows.
                await _db.add_leaderboard_entry(board, player, key, score, link or '', weapon)
            else:
                try:
                    await _db.delete_blank_id_entries_by_name(board, player)
                except Exception:
                    pass
                for _sk in stale_keys:
                    try:
                        await _db.delete_leaderboard_entry_by_board_and_player(board, _sk)
                    except Exception:
                        pass
                await _db.upsert_leaderboard_entry(board, player, key, score, link or '', weapon)

            # Re-cap top-10 for weapon/map boards, then re-render.
            if kind in ('weapon', 'map'):
                rows = await _db.get_leaderboard_by_board(board)
                for _ in range(max(0, len(rows) - 10)):
                    await _db.delete_lowest_leaderboard_entry(board)

            rec = next((r for r in await _get_lb_records() if r['Leaderboard Name'] == board), None)
            if rec:
                await _render_board(interaction.guild, rec, board)

        # Report whether it survived the top-10 cap.
        final = sorted(await _db.get_leaderboard_by_board(board),
                       key=lambda r: _safe_int(r[3]) if len(r) > 3 else 0, reverse=True)
        survived = True if board in _UNLIMITED_FEAT else any(
            (r[1] or '').strip().lower() == player.lower()
            and _safe_int(r[3]) == score for r in final[:10])
        note = "" if survived else " ⚠️ (ranked below top-10, stored but not shown)"
        await interaction.edit_original_response(
            content=f"✅ Set **{player}** = {score} on **{board}**.{note}")

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="setup_healing_banner_board", description="Create the Healing Banner board thread in the feats forum (mod only).")
    async def setup_healing_banner_board(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        lb_name = "Healing Banner"
        recs = await _get_lb_records()
        if any(r['Leaderboard Name'] == lb_name and str(r.get('Thread ID') or '').strip() for r in recs):
            await interaction.followup.send(f"**{lb_name}** board already exists.", ephemeral=True)
            return
        # Mirror the Healing Horn row's type so classification treats them alike
        horn = next((r for r in recs if r['Leaderboard Name'] == "Healing Horn"), None)
        board_type = (horn.get('Type', '') if horn else '') or 'feat'
        try:
            forum = (interaction.guild.get_channel(FEATS_FORUM_ID)
                     or await interaction.guild.fetch_channel(FEATS_FORUM_ID))
            embeds = await _rated_embeds(lb_name, [], False, None, 0, False, "", True)
            result = await forum.create_thread(name=lb_name, embeds=embeds)
            thread, first_msg = result.thread, result.message
            await _db.upsert_leaderboard(lb_name, str(thread.id), str(first_msg.id), board_type)
        except Exception as e:
            await interaction.followup.send(f"❌ Board creation failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Created **{lb_name}** board: {thread.mention}. "
            f"Players submit with a HEALING popup screenshot captioned `banner`.", ephemeral=True)

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="setup_hybrid_board", description="Create the Hybrid (weapon-swap) board thread in the feats forum (mod only).")
    async def setup_hybrid_board(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        lb_name = "Hybrid"
        recs = await _get_lb_records()
        if any(r['Leaderboard Name'] == lb_name and str(r.get('Thread ID') or '').strip() for r in recs):
            await interaction.followup.send(f"**{lb_name}** board already exists.", ephemeral=True)
            return
        # Classify like the Pacifist board (a feat-style personal-best board).
        pac = next((r for r in recs if r['Leaderboard Name'] == "Pacifist"), None)
        board_type = (pac.get('Type', '') if pac else '') or 'feat'
        try:
            forum = (interaction.guild.get_channel(FEATS_FORUM_ID)
                     or await interaction.guild.fetch_channel(FEATS_FORUM_ID))
            embeds = await _rated_embeds(lb_name, [], False, None, 0, False, "", True)
            result = await forum.create_thread(name=lb_name, embeds=embeds)
            thread, first_msg = result.thread, result.message
            await _db.upsert_leaderboard(lb_name, str(thread.id), str(first_msg.id), board_type)
        except Exception as e:
            await interaction.followup.send(f"❌ Board creation failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Created **{lb_name}** board: {thread.mention}. "
            f"Players log it by picking **Hybrid** as their class on submission. "
            f"Ranked by takedowns, one row per player, no weapon marks.", ephemeral=True)

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="setup_score_board", description="Create the Score (highest match points) board thread in the feats forum (mod only).")
    async def setup_score_board(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        lb_name = "Score"
        recs = await _get_lb_records()
        if any(r['Leaderboard Name'] == lb_name and str(r.get('Thread ID') or '').strip() for r in recs):
            await interaction.followup.send(f"**{lb_name}** board already exists.", ephemeral=True)
            return
        # Classify like the Pacifist board (a feat-style personal-best board).
        pac = next((r for r in recs if r['Leaderboard Name'] == "Pacifist"), None)
        board_type = (pac.get('Type', '') if pac else '') or 'feat'
        try:
            forum = (interaction.guild.get_channel(FEATS_FORUM_ID)
                     or await interaction.guild.fetch_channel(FEATS_FORUM_ID))
            embeds = await _rated_embeds(lb_name, [], False, None, 0, False, "", True)
            result = await forum.create_thread(name=lb_name, content=_board_header(lb_name) or None, embeds=embeds)
            thread, first_msg = result.thread, result.message
            await _db.upsert_leaderboard(lb_name, str(thread.id), str(first_msg.id), board_type)
        except Exception as e:
            await interaction.followup.send(f"❌ Board creation failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Created **{lb_name}** board: {thread.mention}. Ranks the highest scoreboard "
            f"points in a single match, one row per player, top 10. Landing on it earns +1 mark. "
            f"Run `/backfill_feat_boards` to seed it from history.", ephemeral=True)

    @app_commands.command(name="setup_kill_gap_board", description="Create the Kill Gap board (kills vs best teammate's kills) in the feats forum (mod only).")
    async def setup_kill_gap_board(self, interaction: discord.Interaction):
        # One-time setup, like setup_score_board. Safe to comment out the @app_commands
        # decorator afterwards to reclaim the slash-command slot (Discord 100-cmd cap).
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        lb_name = "Kill Gap"
        recs = await _get_lb_records()
        if any(r['Leaderboard Name'] == lb_name and str(r.get('Thread ID') or '').strip() for r in recs):
            await interaction.followup.send(f"**{lb_name}** board already exists.", ephemeral=True)
            return
        # Classify like the other feat personal-best boards (Score / Pacifist).
        pac = next((r for r in recs if r['Leaderboard Name'] == "Pacifist"), None)
        board_type = (pac.get('Type', '') if pac else '') or 'feat'
        try:
            forum = (interaction.guild.get_channel(FEATS_FORUM_ID)
                     or await interaction.guild.fetch_channel(FEATS_FORUM_ID))
            embeds = await _rated_embeds(lb_name, [], False, None, 0, False, "", True)
            result = await forum.create_thread(name=lb_name, content=_board_header(lb_name) or None, embeds=embeds)
            thread, first_msg = result.thread, result.message
            await _db.upsert_leaderboard(lb_name, str(thread.id), str(first_msg.id), board_type)
        except Exception as e:
            await interaction.followup.send(f"❌ Board creation failed: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Created **{lb_name}** board: {thread.mention}. Ranks your kills minus your best "
            f"teammate's kills, one row per player, top 20. Board-only (no mark). It fills from new "
            f"submissions; VIP runs are excluded, same as TUFF.", ephemeral=True)

    @app_commands.command(name="setup_peasant_board", description="Post the Peasant highscore board in THIS channel or thread (mod only).")
    async def setup_peasant_board(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        # Clear any stray "Peasant" leaderboard record left by an earlier attempt so
        # the generic board renderer stops treating it as a weapon board.
        try:
            await _db.delete_leaderboard(getattr(config, 'PEASANT_BOARD', 'Peasant'))
        except Exception:
            pass
        try:
            embs = await _peasant_embed()   # now TWO embeds: Extractions + Performances
            # Frame the board with the same decorative spacers as the other boards:
            # top image above, the (editable) board embeds, bottom image below. The
            # spacers are posted once here; only the embed message is re-rendered.
            try:
                await interaction.channel.send(file=discord.File(DECORATION_TOP))
            except Exception:
                pass
            msg = await interaction.channel.send(embeds=embs)
            await _db.set_peasant_board(interaction.channel_id, msg.id)
            try:
                await interaction.channel.send(file=discord.File(DECORATION_BOTTOM))
            except Exception:
                pass
        except Exception as e:
            await interaction.followup.send(f"❌ Couldn't post the board here: {e}", ephemeral=True)
            return
        await interaction.followup.send(
            "✅ Peasant board posted in this thread. Players log it by picking **Peasant Run** "
            "as their class (Coxwell or Bridgetown). Re-run this command in another channel or "
            "thread to move it.", ephemeral=True)

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="setup_kills_boards", description="Create a Highest Kills board under every weapon TD board and backfill from history (mod only).")
    async def setup_kills_boards(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        recs = await _get_lb_records()
        # Belt and braces: only REAL config weapons get a kills twin — a stray
        # special board classified as 'weapon' must not (The Hundred Handed did)
        _real_weapons = set(config.WEAPONS_1H) | set(config.WEAPONS_2H) | set(config.FEAT_WEAPONS)
        # Weapon-specific FEAT boards (Knife, Mallet) classify as 'feat', not 'weapon',
        # but they're single-weapon boards ranked like weapon boards, so they get a Kills
        # companion too (a "Knife Kills" under the Knife board).
        from utils.boards import WEAPON_FEAT_BOARDS as _WFB
        weapon_recs = [r for r in recs
                       if (_classify_board(r['Leaderboard Name'], r.get('Type', '')) == 'weapon'
                           or r['Leaderboard Name'] in _WFB)
                       and r['Leaderboard Name'] in _real_weapons
                       and str(r.get('Thread ID') or '').strip()]
        existing = {r['Leaderboard Name'] for r in recs}
        created, rendered = [], 0
        # 1. Ensure a board row per weapon, sharing the weapon's thread
        for rec in weapon_recs:
            kname = _kills_board_name(rec['Leaderboard Name'])
            if kname not in existing:
                await _db.upsert_leaderboard(kname, rec['Thread ID'], '', 'weapon_kills')
                created.append(kname)
        # 2. Backfill entries from full submission history (no render yet)
        knames = [_kills_board_name(r['Leaderboard Name']) for r in weapon_recs]
        await rebuild_score_boards(interaction.guild, board_names=knames, render=False)
        # 3. Render: edit in place where messages exist, else post fresh below the TD board
        recs = await _get_lb_records()
        for rec in recs:
            nm = rec['Leaderboard Name']
            if nm not in knames:
                continue
            msg_raw = str(rec.get('Message ID') or '').strip()
            try:
                thread = (interaction.guild.get_channel(int(rec['Thread ID']))
                          or await interaction.guild.fetch_channel(int(rec['Thread ID'])))
            except Exception as e:
                print(f"[KILLS SETUP] thread fetch error ({nm}): {e}")
                continue
            def _is_spacer(m):
                return (m.author.id == interaction.client.user.id and m.attachments
                        and not m.embeds and not (m.content or '').strip())
            if msg_raw:
                # Re-render first: bakes the bottom spacer INTO the kills embed
                # (set_image + attachment upload via _sync_board_messages), so the
                # border is the last thing in the thread with no standalone post.
                await _render_board(interaction.guild, rec, nm)
                rendered += 1
                # Then converge the thread: delete every standalone spacer between
                # the TD board and the end of the thread (the old separator and
                # any previously posted closing spacers). Idempotent.
                try:
                    _ids = [int(m) for m in _re.findall(r'\d{17,20}', msg_raw)]
                    _first_msg = await thread.fetch_message(_ids[0])
                    async for _m in thread.history(limit=4, before=_first_msg):
                        if _is_spacer(_m):
                            await _m.delete()
                            await asyncio.sleep(0.3)
                        break  # only the message directly above the kills board
                    _after = _first_msg
                    async for _m in thread.history(limit=6, after=_after):
                        if _is_spacer(_m):
                            await _m.delete()
                            await asyncio.sleep(0.3)
                except Exception as e:
                    print(f"[KILLS SETUP] frame fix error ({nm}): {e}")
                continue
            try:
                # Fresh setup: remove the thread's trailing spacer (it would sit
                # between the boards), then post the kills board — its last embed
                # carries the baked-in bottom border, nothing else follows it.
                try:
                    _tail = [m async for m in thread.history(limit=2)]
                    for _m in _tail:
                        if _is_spacer(_m):
                            await _m.delete()
                            await asyncio.sleep(0.3)
                        break
                except Exception:
                    pass
                board_rows = await _db.get_leaderboard_by_board(nm)
                entries = [{'player': r[1], 'did': r[2], 'score': _safe_int(r[3]),
                            'link': r[4] if len(r) > 4 else '', 'weapon': r[5] if len(r) > 5 else ''}
                           for r in board_rows]
                entries.sort(key=lambda x: -x['score'])
                embeds = await _rated_embeds(nm, entries, False)
                _deco_name = os.path.basename(DECORATION_BOTTOM)
                ids = []
                for emb in embeds:
                    _has_deco = bool(emb.image and str(emb.image.url or '').startswith('attachment://'))
                    msg = await thread.send(
                        embed=emb,
                        file=discord.File(DECORATION_BOTTOM) if _has_deco else discord.utils.MISSING,
                        view=_nav_view(interaction.guild.id) if _has_deco else discord.utils.MISSING)
                    ids.append(str(msg.id))
                    await asyncio.sleep(0.4)
                await _db.update_leaderboard_messages(nm, '|'.join(ids))
                rendered += 1
            except Exception as e:
                print(f"[KILLS SETUP] render error ({nm}): {e}")
        await interaction.followup.send(
            f"✅ Kills boards: {len(created)} created, {rendered} rendered "
            f"({len(knames)} weapon threads). New submissions update them automatically.",
            ephemeral=True)

    # [UNREGISTERED — under Discord's 100-command cap; uncomment to re-enable]
    # @app_commands.command(name="remove_map_kills_boards", description="Remove the old SEPARATE map Kills boards (kills now render inside the map embed) (mod only).")
    async def remove_map_kills_boards(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        recs = await _get_lb_records()
        targets = [r for r in recs
                   if _classify_board(r['Leaderboard Name'], r.get('Type', '')) == 'map_kills']
        removed = 0
        for rec in targets:
            nm = rec['Leaderboard Name']
            # Delete the stray rendered embed(s) from the SHARED map thread — never
            # the thread itself (that would take the map's Takedowns board with it).
            try:
                tid = int(rec['Thread ID'])
                thread = interaction.guild.get_channel(tid) or await interaction.guild.fetch_channel(tid)
                for mid in _re.findall(r'\d{17,20}', str(rec.get('Message ID') or '')):
                    try:
                        m = await thread.fetch_message(int(mid))
                        await m.delete()
                        await asyncio.sleep(0.3)
                    except Exception:
                        pass
            except Exception as e:
                print(f"[MAP KILLS REMOVE] thread/msg error ({nm}): {e}")
            try:
                await _db.clear_leaderboard_boards([nm])
            except Exception as e:
                print(f"[MAP KILLS REMOVE] clear entries error ({nm}): {e}")
            try:
                await _db.delete_leaderboard(nm)
                removed += 1
            except Exception as e:
                print(f"[MAP KILLS REMOVE] delete record error ({nm}): {e}")
        await interaction.followup.send(
            f"\u2705 Removed {removed} separate map Kills board(s). Kills now render INSIDE each "
            f"map embed \u2014 run /refresh_all to repaint the map boards.",
            ephemeral=True)

    @app_commands.command(name="delete_board", description="Delete a stray leaderboard board + its thread (mod only). Preview first.")
    @app_commands.describe(board="Exact board name to delete (e.g. 'Titles board')",
                           confirm="Leave false to PREVIEW. Set true to actually delete the board + thread.")
    @app_commands.autocomplete(board=_rank_name_ac)
    async def delete_board_cmd(self, interaction: discord.Interaction, board: str, confirm: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        board = board.strip()
        rec = next((r for r in await _get_lb_records()
                    if (r.get('Leaderboard Name') or '').strip().lower() == board.lower()), None)
        if not rec:
            await interaction.followup.send(f"No board named **{board}** found.", ephemeral=True)
            return
        _tid = str(rec.get('Thread ID') or '').strip()
        if not confirm:
            await interaction.followup.send(
                f"**Preview** — would delete the board record **{board}**"
                + (f" and its thread <#{_tid}>" if _tid else "")
                + ".\nRun again with `confirm: True` to apply.", ephemeral=True)
            return
        try:
            await _db.delete_leaderboard(board)
        except Exception as e:
            await interaction.followup.send(f"\u274c Record delete failed: {e}", ephemeral=True)
            return
        _note = ""
        if _tid:
            try:
                _th = interaction.guild.get_channel(int(_tid)) or await interaction.guild.fetch_channel(int(_tid))
                if _th:
                    await _th.delete()
                    _note = " and deleted its thread"
            except Exception as e:
                _note = f" (thread not deleted: {e})"
        await interaction.followup.send(f"\u2705 Removed the **{board}** board{_note}.", ephemeral=True)

    @app_commands.command(name="remove_board_score", description="Remove a player's entry from a board (mod only).")
    @app_commands.describe(board="Exact board name (e.g. Battle Axe)",
                           player="Player name exactly as shown on the board (or an @mention)",
                           message_link="Optional: link to a specific run to remove only that one entry (for stacked boards like TUFF)")
    @app_commands.autocomplete(board=_rank_name_ac)
    async def remove_board_score_cmd(self, interaction: discord.Interaction, board: str, player: str, message_link: str = None):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        board = board.strip()
        player = player.strip()

        removed = 0
        async with _board_lock():
            if message_link and message_link.strip():
                # Remove only this run's entry. Unlimited boards (TUFF, 100 Kills...)
                # hold one row per qualifying run, and the player may have several.
                link = message_link.strip()
                try:
                    rows = await _db.get_leaderboard_by_board(board)
                    if any(len(r) > 4 and (r[4] or '').strip() == link for r in rows):
                        await _db.delete_leaderboard_entry_by_link(board, link)
                        removed = 1
                except Exception as e:
                    print(f"[REMOVE_BOARD] link delete error: {e}")
            else:
                # Match by the visible name; if they passed an @mention, also resolve it to
                # the player's canonical name so either form works, and keep the raw "<@id>"
                # string too (in case a bad add stored the mention as the name).
                names = {player}
                _m = _re.match(r'^<@!?(\d+)>$', player)
                if _m:
                    mid = _m.group(1)
                    try:
                        for p in await _db.get_all_players():
                            if p and (p[0] or '').strip() == mid and (p[1] or '').strip():
                                names.add((p[1] or '').strip())
                                break
                    except Exception:
                        pass

                for nm in names:
                    try:
                        removed += await _db.delete_leaderboard_entries_by_board_and_name(board, nm)
                    except Exception as e:
                        print(f"[REMOVE_BOARD] delete error for {nm}: {e}")

            if removed:
                rec = next((r for r in await _get_lb_records() if r['Leaderboard Name'] == board), None)
                if rec:
                    await _render_board(interaction.guild, rec, board)
                await interaction.edit_original_response(
                    content=f"\u2705 Removed {removed} entr{'y' if removed == 1 else 'ies'} for **{player}** from **{board}**.")
            else:
                await interaction.edit_original_response(
                    content=f"\u26a0\ufe0f No entry found for **{player}** on **{board}** \u2014 check the exact name shown on the board.")

    @app_commands.command(name="purge_vip_scores", description="Remove VIP-backed entries from a board, e.g. TUFF (mod only). Preview first.")
    @app_commands.describe(board="Board to clean (default TUFF).",
                           confirm="Leave false to PREVIEW; set true to actually remove them.")
    @app_commands.autocomplete(board=_rank_name_ac)
    async def purge_vip_scores(self, interaction: discord.Interaction, board: str = "TUFF", confirm: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        board = board.strip()
        try:
            rows = await _db.get_leaderboard_by_board(board)
            subs = await _db.get_all_submissions()
        except Exception as e:
            await interaction.followup.send(f"❌ Read failed: {e}", ephemeral=True)
            return
        # message_link -> is this run VIP? Only runs we can positively confirm as VIP are
        # removed; legacy/unmatched entries (no backing submission) are left untouched.
        _link_vip = {}
        for s in subs:
            if len(s) > 12 and s[12]:
                _link_vip[(s[12] or '').strip()] = is_vip(s[10])
        _vip_rows = []
        for r in rows:
            _link = (r[4] if len(r) > 4 else '').strip()
            if _link and _link_vip.get(_link):
                _vip_rows.append(((r[1] if len(r) > 1 else '').strip(),
                                  (r[3] if len(r) > 3 else ''), _link))
        if not _vip_rows:
            await interaction.followup.send(
                f"✅ No VIP-backed entries found on **{board}**. Nothing to purge.", ephemeral=True)
            return
        if not confirm:
            _lines = [f"• `{_nm}` — {_sc}" for _nm, _sc, _ in _vip_rows[:25]]
            _more = f"\n…and {len(_vip_rows) - 25} more." if len(_vip_rows) > 25 else ""
            await interaction.followup.send(
                f"**VIP entries on {board} — PREVIEW** ({len(_vip_rows)} to remove):\n"
                + "\n".join(_lines) + _more
                + f"\n\nRun `/purge_vip_scores board:{board} confirm:true` to remove them.", ephemeral=True)
            return
        removed = 0
        async with _board_lock():
            for _nm, _sc, _link in _vip_rows:
                try:
                    await _db.delete_leaderboard_entry_by_link(board, _link)
                    removed += 1
                except Exception as e:
                    print(f"[PURGE_VIP] {board} link delete error: {e}")
            rec = next((r for r in await _get_lb_records() if r['Leaderboard Name'] == board), None)
            if rec:
                await _render_board(interaction.guild, rec, board)
        await interaction.edit_original_response(
            content=f"✅ Removed **{removed}** VIP-backed entr{'y' if removed == 1 else 'ies'} "
                    f"from **{board}** and repainted the board.")

    @app_commands.command(name="backfill_feat_boards", description="Backfill feat boards from submissions: 100K, 200TD, Triple, Flawless, TUFF, Pacifist (mod only).")
    async def backfill_feat_boards(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        FEAT_MAP = {"100 Kills": "kills", "200 Takedowns": "takedowns", "Triple": "takedowns"}
        sub_rows = await _db.get_all_submissions()
        lb_rows  = await _db.get_all_leaderboard_data()

        existing = {(r[0], r[4]) for r in lb_rows if len(r) > 4}

        async with _board_lock():
            added = 0
            for row in sub_rows:
                if len(row) < 13:
                    continue
                feats_str  = row[11] or ""
                if 'Unlisted' in feats_str:
                    continue  # unlisted runs stay off feat boards too
                link       = (row[12] or "").strip()
                player     = row[1] or ""
                discord_id = row[2] or ""
                kills      = int(row[8]) if row[8] else 0
                takedowns  = int(row[7]) if row[7] else 0
                weapon     = row[3] or ""
                if not link:
                    continue
                # Pacifist: 0-kill run with <=10 takedowns, ranked by raw score. Needs a
                # stored score (older subs from before the score column are NULL -> skip).
                if kills == 0 and takedowns <= 10:
                    p_score = 0
                    if len(row) > 24 and row[24]:
                        try:
                            p_score = int(str(row[24]).replace(',', '').strip())
                        except (ValueError, TypeError):
                            p_score = 0
                    if p_score > 0 and ("Pacifist", link) not in existing:
                        await _db.add_leaderboard_entry("Pacifist", player, discord_id, p_score, link, weapon)
                        existing.add(("Pacifist", link))
                        added += 1
                    continue  # a pacifist run qualifies for no other feat board

                is_triple_row = 'Triple' in (feats_str or '')
                for board, stat in FEAT_MAP.items():
                    # Qualify by raw stats — catches Triples that didn't get the feat tag
                    score = kills if stat == "kills" else takedowns
                    if board == "Triple":
                        if not is_triple_row:
                            continue
                    else:
                        threshold = 100 if stat == "kills" else 200
                        if score < threshold:
                            continue
                    if (board, link) in existing:
                        continue
                    await _db.add_leaderboard_entry(board, player, discord_id, score, link, weapon)
                    existing.add((board, link))
                    added += 1

                # Flawless: any no-death run (tagged Flawless), unlimited, ranked by
                # takedowns. Stacks per run like 100 Kills, so seed every one.
                if ('Flawless' in (feats_str or '') and takedowns > 0
                        and ("Flawless", link) not in existing):
                    await _db.add_leaderboard_entry("Flawless", player, discord_id, takedowns, link, weapon)
                    existing.add(("Flawless", link))
                    added += 1

                # TUFF: kill-margin (kills minus best teammate's takedowns), unlimited,
                # ranked by margin. Same rules as the live add: VIP excluded (inflated kills
                # skew it), resubmits skipped (they'd double-count the same run). The best
                # teammate TD is stored on the submission as second_place_td (col 22).
                if (not is_vip(row[10]) and 'Resubmit' not in feats_str
                        and kills > 0 and ("TUFF", link) not in existing):
                    try:
                        _sptd = int(row[22]) if len(row) > 22 and row[22] else None
                    except (ValueError, TypeError):
                        _sptd = None
                    if _sptd is not None and kills - _sptd > 0:
                        await _db.add_leaderboard_entry("TUFF", player, discord_id, kills - _sptd, link, weapon)
                        existing.add(("TUFF", link))
                        added += 1

            # Score: one row per player \u2014 their single highest-scoring match.
            # (Additive: keep the higher of stored vs computed, so legacy rows with
            # no matching submission survive.) Pacifist runs are excluded; they own
            # the Pacifist score board.
            _best_score = {}  # key -> (score, player, link, weapon)
            for row in await _db.get_board_submissions():
                if len(row) < 13 or 'Unlisted' in (row[11] or ''):
                    continue
                _k = int(row[8]) if row[8] else 0
                _td = int(row[7]) if row[7] else 0
                if _k == 0 and _td <= 10:
                    continue  # pacifist
                _sc = 0
                if len(row) > 24 and row[24]:
                    try:
                        _sc = int(str(row[24]).replace(',', '').strip())
                    except (ValueError, TypeError):
                        _sc = 0
                if _sc <= 0:
                    continue
                _pl = row[1] or ''
                _did = row[2] or ''
                _key = _did if _did else (f"legacy:{_pl.lower()}" if _pl else '')
                if not _key:
                    continue
                cur = _best_score.get(_key)
                if cur is None or _sc > cur[0]:
                    _best_score[_key] = (_sc, _pl, (row[12] or '').strip(), row[3] or '')
            _ts_existing = {}
            for r in await _db.get_leaderboard_by_board("Score"):
                eid = (r[2] if len(r) > 2 else '') or ''
                enm = (r[1] if len(r) > 1 else '').strip()
                ek = eid if eid else (f"legacy:{enm.lower()}" if enm else '')
                esc = int(r[3]) if len(r) > 3 and r[3] else 0
                if ek:
                    _ts_existing[ek] = max(_ts_existing.get(ek, 0), esc)
            for _key, (_sc, _pl, _lnk, _wp) in _best_score.items():
                if _ts_existing.get(_key, -1) >= _sc:
                    continue
                await _db.upsert_leaderboard_entry("Score", _pl, _key, _sc, _lnk, _wp)
                added += 1

            await _prune_pacifist_board()
        await interaction.edit_original_response(content=f"\u2705 Added **{added}** missing feat board entries. Run `/refresh` on each board to update Discord.")

    # (slash command 'backfill_legacy_ids' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.describe(confirm="Leave false to PREVIEW. Set true to actually stamp the ids.")
    async def backfill_legacy_ids(self, interaction: discord.Interaction, confirm: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            name_to_id = await _db.get_name_to_id_map()
            ld = await _db.get_all_leaderboard_data()
        except Exception as e:
            await interaction.followup.send(f"\u274c Read failed: {e}", ephemeral=True)
            return
        matched = {}    # name -> [discord_id, row_count]
        unmatched = {}  # name -> row_count
        for row in ld:
            did = (row[2] or '').strip() if len(row) > 2 else ''
            name = (row[1] or '').strip() if len(row) > 1 else ''
            if did or not name:
                continue
            k = name.lower()
            if k in name_to_id:
                matched.setdefault(name, [name_to_id[k], 0])
                matched[name][1] += 1
            else:
                unmatched[name] = unmatched.get(name, 0) + 1
        if not matched and not unmatched:
            await interaction.followup.send("\u2705 No blank-id legacy rows found \u2014 nothing to backfill.", ephemeral=True)
            return
        if not confirm:
            lines = ["**Legacy id backfill \u2014 PREVIEW** (nothing written yet)\n"]
            if matched:
                _rows = sum(c for _, c in matched.values())
                lines.append(f"__Will match {len(matched)} names ({_rows} rows):__")
                for nm in sorted(matched)[:40]:
                    did, cnt = matched[nm]
                    lines.append(f"\u2022 `{nm}` \u2192 <@{did}> ({cnt} row{'s' if cnt != 1 else ''})")
                if len(matched) > 40:
                    lines.append(f"\u2026and {len(matched) - 40} more.")
            if unmatched:
                _urows = sum(unmatched.values())
                lines.append(f"\n__No registered player for {len(unmatched)} names ({_urows} rows) \u2014 left as-is:__")
                for nm in sorted(unmatched)[:25]:
                    lines.append(f"\u2022 `{nm}` ({unmatched[nm]})")
                if len(unmatched) > 25:
                    lines.append(f"\u2026and {len(unmatched) - 25} more.")
            lines.append("\nRun `/backfill_legacy_ids confirm:true` to apply the matches above.")
            await interaction.followup.send("\n".join(lines)[:1990], ephemeral=True)
            return
        updated_rows = 0
        for nm, (did, _cnt) in matched.items():
            try:
                updated_rows += await _db.set_legacy_discord_id(nm, did)
            except Exception as e:
                print(f"[LEGACY_ID] {nm}: {e}")
        await interaction.followup.send(
            f"\u2705 Stamped ids on **{updated_rows}** legacy rows across **{len(matched)}** names. "
            f"{len(unmatched)} names had no registered player and were left untouched. "
            f"Run `/refresh_all` + `/bulk_refresh_cards` to re-render.", ephemeral=True)

    @app_commands.command(name="link_legacy_name", description="Link a legacy board name to a registered player + save it as an alias (mod only).")
    @app_commands.describe(legacy_name="The exact legacy name as it shows on the board, e.g. Steezy",
                           player="The registered player it belongs to")
    async def link_legacy_name(self, interaction: discord.Interaction, legacy_name: str, player: discord.Member):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        legacy_name = legacy_name.strip()
        if not legacy_name:
            await interaction.followup.send("Give me a name to link.", ephemeral=True)
            return
        try:
            n = await _db.set_legacy_discord_id(legacy_name, str(player.id))
        except Exception as e:
            await interaction.followup.send(f"\u274c Failed to stamp rows: {e}", ephemeral=True)
            return
        try:
            await _db.save_player_ign(str(player.id), legacy_name)
        except Exception as _ie:
            print(f"[LINK_LEGACY] ign save for {legacy_name}: {_ie}")
        await interaction.followup.send(
            f"\u2705 Linked `{legacy_name}` \u2192 {player.mention} \u2014 stamped **{n}** board row"
            f"{'s' if n != 1 else ''} and saved it as an alias. Run `/refresh_all` + refresh their card once you've batched them.",
            ephemeral=True)

    @app_commands.command(name="map_stats", description="All-time submission counts per map + faction, as a bar breakdown (mod only).")
    async def map_stats(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer()
        subs = await _db.get_all_submissions()
        counts = {}       # (map, faction) -> count
        map_totals = {}   # map -> total
        for row in subs:
            m = (row[5] or '').strip() if len(row) > 5 else ''
            fac = (row[6] or '').strip() if len(row) > 6 else ''
            if not m or not fac:
                continue
            counts[(m, fac)] = counts.get((m, fac), 0) + 1
            map_totals[m] = map_totals.get(m, 0) + 1
        if not counts:
            await interaction.followup.send("No map submissions found.")
            return
        _max = max(counts.values())
        _grand = sum(counts.values())
        def _bar(n):
            return "\u2588" * max(1, round(n / _max * 12))
        embed = discord.Embed(
            title="\U0001f4ca Submissions by Map & Faction",
            description=f"**{_grand}** map submissions across **{len(map_totals)}** maps \u00b7 all-time",
            colour=0x8b6914,
        )
        for m in sorted(map_totals, key=lambda x: -map_totals[x]):
            facs = sorted([(f, c) for (mm, f), c in counts.items() if mm == m], key=lambda x: -x[1])
            lines = [f"`{_bar(c):<12}` {f} \u2014 **{c}**" for f, c in facs]
            embed.add_field(name=f"{m}  \u00b7  {map_totals[m]}", value="\n".join(lines), inline=False)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="weapon_stats", description="Per-weapon breakdown: count, lethality, kill share or warlord (mod only).")
    @app_commands.describe(metric="What to rank weapons by (default: submission count).")
    @app_commands.choices(metric=[
        app_commands.Choice(name="Submission count", value="count"),
        app_commands.Choice(name="Lethality (kills/TD)", value="lethality"),
        app_commands.Choice(name="Kill Share", value="kill_share"),
        app_commands.Choice(name="Warlord", value="warlord"),
    ])
    async def weapon_stats(self, interaction: discord.Interaction, metric: app_commands.Choice[str] = None):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer()
        _metric_sel = metric.value if metric else "count"
        subs = await _db.get_all_submissions()
        if _metric_sel in ("lethality", "kill_share", "warlord"):
            def _pnum(x):
                try:
                    return float(str(x).replace(",", "").strip())
                except (ValueError, TypeError, AttributeError):
                    return None
            _agg = {}
            for _row in subs:
                _w = (_row[3] or "").strip() if len(_row) > 3 else ""
                if not _w or _w in ("None", "Other", "Multiple Weapons", "Hybrid"):
                    continue
                _ff = (_row[11] if len(_row) > 11 else "") or ""
                if "resubmit" in _ff.lower():
                    continue
                _tdv = _pnum(_row[7]) if len(_row) > 7 else None
                _kv = _pnum(_row[8]) if len(_row) > 8 else None
                _ksv = _pnum(_row[20]) if len(_row) > 20 else None
                if _tdv is None or _kv is None:
                    continue
                if _metric_sel == "lethality":
                    if _tdv <= 0:
                        continue
                    _val = _kv / _tdv * 100
                elif _metric_sel == "kill_share":
                    if _ksv is None:
                        continue
                    _val = _ksv
                else:
                    if _ksv is None or _kv <= 0:
                        continue
                    _val = _tdv * _ksv / _kv
                _e = _agg.setdefault(_w, [0.0, 0]); _e[0] += _val; _e[1] += 1
            _rows2 = [(_w, _e[0] / _e[1], _e[1]) for _w, _e in _agg.items() if _e[1] >= 5]
            if not _rows2:
                await interaction.followup.send("Not enough weapon data for that metric (need 5+ submissions).")
                return
            def _barr(x):
                # bar is the value out of 100% (12 blocks = 100%), not scaled to the top weapon
                return "█" * min(12, max(0, round(x / 100 * 12)))
            _ord = sorted(_rows2, key=lambda tpl: -tpl[1])
            _labels = {
                "lethality": ("🩸 Lethality by Weapon", "avg lethality (kills ÷ takedowns)"),
                "kill_share": ("💀 Kill Share by Weapon", "avg kill share (kills ÷ team kills)"),
                "warlord": ("🗡️ Warlord by Weapon", "avg warlord (takedowns ÷ team kills)"),
            }
            _title, _desc = _labels[_metric_sel]
            _hdr = f"{_desc} · weapons with 5+ submissions · all-time"
            _lns = [f"`{_barr(v):<12}` {w} — **{v:.0f}%** ({n})" for w, v, n in _ord]
            _bdy = _hdr + "\n\n" + "\n".join(_lns)
            if len(_bdy) > 4000:
                _keep, _tot = [], len(_hdr) + 2
                for _ln in _lns:
                    if _tot + len(_ln) + 1 > 3900:
                        break
                    _keep.append(_ln); _tot += len(_ln) + 1
                _bdy = _hdr + "\n\n" + "\n".join(_keep) + f"\n…and {len(_lns) - len(_keep)} more."
            await interaction.followup.send(embed=discord.Embed(title=_title, description=_bdy, colour=0x8b6914))
            return
        subs = subs
        counts = {}
        for row in subs:
            w = (row[3] or "").strip() if len(row) > 3 else ""
            if not w or w in ("None", "Other", "Multiple Weapons", "Hybrid"):
                continue
            counts[w] = counts.get(w, 0) + 1
        if not counts:
            await interaction.followup.send("No weapon submissions found.")
            return
        _max = max(counts.values())
        _grand = sum(counts.values())
        def _bar(n):
            return "\u2588" * max(1, round(n / _max * 12))
        ordered = sorted(counts.items(), key=lambda x: -x[1])
        header = f"**{_grand}** submissions across **{len(counts)}** weapons \u00b7 all-time"
        body_lines = [f"`{_bar(c):<12}` {w} \u2014 **{c}**" for w, c in ordered]
        body = header + "\n\n" + "\n".join(body_lines)
        if len(body) > 4000:
            keep, total = [], len(header) + 2
            for ln in body_lines:
                if total + len(ln) + 1 > 3900:
                    break
                keep.append(ln); total += len(ln) + 1
            body = header + "\n\n" + "\n".join(keep) + f"\n\u2026and {len(body_lines) - len(keep)} more."
        embed = discord.Embed(title="\U0001f4ca Submissions by Weapon", description=body, colour=0x8b6914)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="dedupe_board", description="Remove exact duplicate entries from an unlimited board (mod only).")
    @app_commands.describe(name="Leaderboard name e.g. '100 Kills'")
    async def dedupe_board(self, interaction: discord.Interaction, name: str):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        seen = set()
        removed = 0
        async with _board_lock():
            for r in await _db.get_leaderboard_by_board(name):
                # Use (discord_id, message_link) as unique key — same link = same game.
                # Legacy rows have no link, so they can't be told apart from each other:
                # skip them, or the delete-by-link below would remove another player's row.
                link = (r[4] or '').strip() if len(r) > 4 else ''
                if not link:
                    continue
                key = (r[2], link)
                if key in seen:
                    await _db.delete_leaderboard_entry_by_link(name, r[4])
                    removed += 1
                else:
                    seen.add(key)
        await interaction.edit_original_response(content=f"\u2705 Removed **{removed}** duplicate entries from **{name}**. Run `/refresh` to update the board.")


    @app_commands.command(name="refresh_hundred_handed", description="Redraw the Hundred Handed board only — no data or role changes (mod only).")
    async def refresh_hundred_handed(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("Not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            async with _board_lock():
                await refresh_hundred_handed_board(interaction.guild)
            await interaction.followup.send("\u2705 Hundred Handed board redrawn (nothing else touched \u2014 no seeding, no roles).", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"\u274c Refresh failed: {e}", ephemeral=True)

    # (slash command 'backfill_hundred_handed' unregistered to stay under Discord's 100-command guild cap; code kept below)
    async def backfill_hundred_handed(self, interaction: discord.Interaction):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        added = 0

        # 1. Seed legacy completers using their real discord_id from players table
        all_players = await _db.get_all_players()
        name_to_id = {}
        for p in all_players:
            if p and len(p) > 1 and p[1]:
                name_to_id[p[1].strip().lower()] = (p[0].strip(), p[1].strip())
        for name in _HH_LEGACY_COMPLETERS:
            match = name_to_id.get(name.lower())
            if match:
                real_id, real_name = match
            else:
                # Never registered / name not in the players table — seed under a
                # stable name-based id so they still show as completers. If they
                # later register, the board (collapse-by-name) and
                # /consolidate_hundred_handed will merge them onto their real id.
                real_id, real_name = f"legacy:{name.strip().lower()}", name
                print(f"[HH] Legacy completer '{name}' not in players table — seeding under {real_id}")
            for subclass, weapons in _HH_PRIMARIES.items():
                for weapon in weapons:
                    is_new = await _db.add_hundred_handed(real_id, real_name, subclass, weapon)
                    if is_new:
                        added += 1

        # 2. Scan submissions — primary non-archer weapons only
        # Row indices: [0]=timestamp [1]=player_name [2]=discord_id [3]=weapon [4]=subclass [7]=takedowns
        all_subs = await _db.get_all_submissions()
        for row in all_subs:
            try:
                discord_id = str(row[2]) if len(row) > 2 and row[2] else None
                player_name = str(row[1]) if len(row) > 1 and row[1] else None
                weapon = str(row[3]).strip() if len(row) > 3 and row[3] else None
                subclass = str(row[4]).strip() if len(row) > 4 and row[4] else None
                takedowns = int(row[7]) if len(row) > 7 and row[7] else 0
                if not discord_id or not weapon or not subclass or takedowns < 100:
                    continue
                if subclass not in _HH_PRIMARIES:
                    continue
                if weapon not in _HH_PRIMARIES[subclass]:
                    continue
                is_new = await _db.add_hundred_handed(discord_id, player_name or '', subclass, weapon)
                if is_new:
                    added += 1
            except Exception:
                continue

        await refresh_hundred_handed_board(interaction.guild)

        # Assign Hundred-Handed role to anyone who qualifies
        hh_role_assigned = []
        hh_role_revoked = []
        try:
            hh_role = interaction.guild.get_role(config.HUNDRED_HANDED_ROLE_ID)
            if hh_role:
                # STRICT: role requires all 46 required (subclass, weapon) primary combos.
                _mc = _hh_matched_counts(await _db.get_all_hundred_handed())
                _qualified = {did for did, (nm, m, _p) in _mc.items() if m >= HH_TOTAL}
                for did in _qualified:
                    try:
                        member = interaction.guild.get_member(int(did)) or await interaction.guild.fetch_member(int(did))
                        if member and hh_role not in member.roles:
                            await member.add_roles(hh_role, reason="Hundred-Handed: all 46 combos complete")
                            hh_role_assigned.append(member.display_name)
                    except Exception:
                        continue
                # NOTE: no auto-revoke — the role is a curated source of truth (some
                # legacy completers were granted it without every combo being logged).
        except Exception as role_e:
            print(f"[HH] Role sync error: {role_e}")

        role_msg = ""
        if hh_role_assigned:
            role_msg += f"\n\U0001f396\ufe0f Role granted: {', '.join(hh_role_assigned)}"
        await interaction.edit_original_response(content=f"\u2705 Seeded **{added}** Hundred Handed entries (12 legacy + submissions scan). Board updated.{role_msg}")

    # (slash command 'consolidate_hundred_handed' unregistered to stay under Discord's 100-command guild cap; code kept below)
    @app_commands.describe(confirm="Apply the merge. Leave off for a dry-run preview.")
    async def consolidate_hundred_handed(self, interaction: discord.Interaction, confirm: bool = False):
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            res = await _db.consolidate_hundred_handed(dry_run=not confirm)
        except Exception as e:
            await interaction.followup.send(f"\u274c Error: {e}", ephemeral=True)
            return
        if res["players"] == 0:
            await interaction.followup.send("No duplicate Hundred Handed identities found \u2014 nothing to merge.", ephemeral=True)
            return
        detail = "\n".join(res["details"][:15])
        more = f"\n\u2026and {len(res['details']) - 15} more" if len(res["details"]) > 15 else ""
        if confirm:
            await refresh_hundred_handed_board(interaction.guild)
            await interaction.followup.send(
                f"\u2705 Merged **{res['players']}** duplicate identities, removed **{res['removed']}** redundant rows. Board refreshed.\n{detail}{more}",
                ephemeral=True)
        else:
            await interaction.followup.send(
                f"**Dry run** \u2014 would merge **{res['players']}** identities and remove **{res['removed']}** rows:\n{detail}{more}\n\nRun again with `confirm: True` to apply.",
                ephemeral=True)


def _hh_matched_counts(all_pairs):
    """discord_id -> (player_name, matched_count, done_pairs). matched_count counts
    ONLY the 46 required (subclass, weapon) primary combos — secondary/extra combos in
    the table are ignored, so board, role and card all agree on true completion."""
    _req = {(sc, w) for sc, ws in _HH_PRIMARIES.items() for w in ws}
    _by = {}
    for did, name, sc, w in all_pairs:
        did = (did or '').strip(); name = (name or '').strip()
        key = did or ('name:' + name.lower())   # legacy rows have blank id -> group by name
        if not key:
            continue
        ent = _by.setdefault(key, ['', set()])
        ent[1].add((sc, w))
        if name:
            ent[0] = name
    return {key: (nm, len(pairs & _req), pairs) for key, (nm, pairs) in _by.items()}


async def refresh_hundred_handed_board(guild):
    """Rebuild The Hundred Handed embed in its thread."""
    all_lb_rows = await _get_lb_records()
    lb_row = next((r for r in all_lb_rows if r.get('Leaderboard Name') == 'The Hundred Handed'), None)
    if not lb_row:
        print("[HUNDRED_HANDED] No leaderboard row found for 'The Hundred Handed'")
        return

    thread_id = int(lb_row['Thread ID'])
    message_ids = [int(m) for m in _re.findall(r'\d{17,20}', str(lb_row['Message ID']))]

    _hh_emoji = "<:hhanded:1430199468246044772>"
    # Board is sourced from the SAME authoritative data as the registry cards
    # (submissions 100+ TD + legacy marks, via get_all_hh_progress), NOT the role or
    # the standalone hundred_handed table — both drifted and left the board empty while
    # cards showed real progress. Completers list first, then in-progress.
    try:
        progress = await _db.get_all_hh_progress()
    except Exception as _hpe:
        print(f"[HUNDRED_HANDED] progress query failed: {_hpe}")
        progress = []
    # Only true completers (46/46). In-progress is deliberately omitted: some legacy
    # completers are not fully reflected in marks yet, so a partial count would wrongly
    # show a finished player as unfinished.
    completers = [nm for did, nm, c in progress if c >= HH_TOTAL and nm]
    if completers:
        desc = "\n".join(f"│ {i}. `{nm}` — {_hh_emoji} {HH_TOTAL}/{HH_TOTAL} \u2713"
                         for i, nm in enumerate(completers, 1))
    else:
        desc = "*No completions yet.*"

    embed = discord.Embed(title=_hh_emoji, description=desc, colour=EMBED_GOLD)
    embed.set_footer(text="Last updated")
    embed.timestamp = datetime.now(timezone.utc)

    try:
        thread = guild.get_channel(thread_id) or await guild.fetch_channel(thread_id)
        if message_ids:
            try:
                msg = await thread.fetch_message(message_ids[0])
                await msg.edit(content="", embed=embed)
            except Exception:
                msg = await thread.send(embed=embed)
                await _db.update_leaderboard_messages('The Hundred Handed', str(msg.id))
        else:
            msg = await thread.send(embed=embed)
            await _db.update_leaderboard_messages('The Hundred Handed', str(msg.id))
    except Exception as e:
        print(f"[HUNDRED_HANDED] Board refresh error: {e}")


async def setup(bot):
    await bot.add_cog(LeaderboardsCog(bot))