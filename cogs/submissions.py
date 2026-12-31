"""
cogs/submissions.py — UI views, submission flow, and submission worker.
"""
import os
import re
import json
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime, timezone, timedelta

import config
import utils.db as _db
from utils.feats import is_triple_run, derive_stat_feats, tilt_mark
from utils.validation import impossible_submission_reason
import io
import utils.tilt as _tilt_mod
from utils import sides as _sides

# ── Submission queue / lock (was in utils.sheets, now local) ──────────────────
_submission_queues: dict  = {}
_submission_workers: dict = {}
# registry-card lock lives in cogs/registry.py

def get_submission_queue(guild_id):
    if guild_id not in _submission_queues:
        _submission_queues[guild_id] = asyncio.Queue()
    return _submission_queues[guild_id]
from utils.helpers import (
    parse_submission_text, format_weapon_marks,
    detect_weapon_milestones, build_milestone_message,
    nerve_log_submission, nerve_log_error, nerve_log_milestone,
    submission_state, butler_quip, vision_parse_scorecard, vision_parse_scorecard_smart,
    submission_start, submission_end, swallow, is_shutting_down,
)
from utils.parsing import md_safe

# Bounty reactions and blurb links follow the ACTIVE bounty's theme emoji.
# These were hardcoded to the Meowy Massacre cat and kept showing it after the
# bounty rolled over.
_BOUNTY_EMOJI_FALLBACK = "\U0001f3af"  # dart, if a bounty has no emoji set


async def _bounty_emoji():
    """Theme emoji of the active bounty, falling back if there isn't one."""
    try:
        from cogs.bounty import get_active_bounty
        _b = await get_active_bounty()
        return (_b or {}).get('theme_emoji') or _BOUNTY_EMOJI_FALLBACK
    except Exception:
        return _BOUNTY_EMOJI_FALLBACK


def _ordinal(n):
    return {1:'st',2:'nd',3:'rd'}.get(n if n < 20 else n % 10, 'th')

# ── Submission blurb embed ────────────────────────────────────────────────────
# The blurb is a gold embed (same gold as the boards/cards), embed-only — no
# plain-content line (an emoji-only content renders as a giant jumbo emoji).
# All post-hoc edits go through _blurb_desc/_blurb_edit so the string surgery
# keeps working on the embed description.
_BLURB_GOLD = 0xC9A24B

def _blurb_embed(desc, edited=False, thumb=None):
    e = discord.Embed(title="Run Submitted" + (" (edited)" if edited else ""),
                      description=desc, colour=_BLURB_GOLD)
    if thumb:
        e.set_thumbnail(url=thumb)
    return e

# Message ids of blurbs the user has corrected via the Edit flow. A submission's
# background tasks keep rewriting its blurb for ~120s from a cached pre-edit copy;
# once the user edits, that cache is stale, so a late background commit would revert
# the correction. blurb_commit checks this set and defers to the user's edit. Ids are
# cleared when the background run finishes (no more commits after that).
_USER_EDITED_BLURBS = set()


def _blurb_desc(msg):
    """Blurb text of a summary message: embed description, or plain content for
    pre-embed-era blurbs (an edit upgrades those to the embed format)."""
    if msg.embeds and msg.embeds[0].description:
        return msg.embeds[0].description
    return msg.content or ''

async def _blurb_edit(msg, desc, edited=False, view=None):
    # Re-fetch the blurb fresh first. The EditView holds the Message object captured
    # when the blurb was first posted; editing that stale reference is what made the
    # post intermittently keep its pre-edit text while the DB/card/boards were already
    # correct. A fresh fetch also gives us the current thumbnail to preserve.
    try:
        msg = await msg.channel.fetch_message(msg.id)
    except Exception:
        pass  # fall back to the reference we were handed
    # content='' clears the plain text (also wipes the old-format blurb text
    # when an edit upgrades a pre-embed message)
    # Keep the lethality-charge weapon as the embed THUMBNAIL across edits. Two
    # things are required, and missing either detaches it into a big standalone
    # image above the blurb: (1) the embed must re-reference attachment://lethality.png,
    # and (2) the edit must re-pass the existing Attachment object in `attachments`.
    # Just re-referencing the URL without re-passing the attachment is what let it
    # drift outside the embed after the background edits landed.
    emb = _blurb_embed(desc, edited=edited)
    kwargs = {'content': '', 'embed': emb}
    # The lethality thumbnail is now a plain CDN url (hosted in the stash channel),
    # so preserving it across edits is just re-setting that url. No attachment on
    # the blurb, so nothing detaches.
    try:
        _th = msg.embeds[0].thumbnail.url if (msg.embeds and msg.embeds[0].thumbnail) else None
    except Exception:
        _th = None
    if _th:
        emb.set_thumbnail(url=_th)
    if view is not None:
        kwargs['view'] = view
    # Retry a couple of times so a transient rate-limit/network blip can't silently
    # drop the visual refresh (the caller used to swallow this and still report success).
    _last = None
    for _attempt in range(3):
        try:
            await msg.edit(**kwargs)
            return
        except discord.HTTPException as _he:
            _last = _he
            await asyncio.sleep(1.0 * (_attempt + 1))
    if _last:
        raise _last


def _link_weapon(weapon, guild_id, lb_thread_map):
    """Hyperlink a weapon name to its leaderboard thread, if one exists."""
    tid = lb_thread_map.get(weapon)
    return f"[{weapon}](https://discord.com/channels/{guild_id}/{tid})" if tid and weapon else (weapon or "")

def _faction_crest(emoji_source, faction):
    """The faction crest emoji, resolved LIVE from the bot's/guild's emojis BY NAME
    (case-insensitive) so a re-uploaded emoji (new id) can't blank it — the hardcoded
    config id is only a fallback. Emojis are named agatha / mason / tenosia. This is why
    the crest was inconsistent: a stale config id renders as nothing for that faction."""
    if not faction:
        return ''
    low = str(faction).strip().lower()
    try:
        for e in (getattr(emoji_source, 'emojis', []) or []):
            if getattr(e, 'name', '').lower() == low:
                return str(e)
    except Exception:
        pass
    fmap = getattr(config, 'FACTION_EMOJIS', {}) or {}
    return fmap.get(str(faction).strip().title(), '') or fmap.get(str(faction), '')


def _link_map_faction(map_name, faction, guild_id, lb_thread_map):
    """Hyperlink the 'Map / Faction' text to its shared map-board thread, if one exists.
    The faction crest is now added by the CALLER on the base line, so it shows even when
    the run didn't place on the map board (the emoji used to live here, so it only
    appeared on placing runs)."""
    tid = lb_thread_map.get(f"{map_name} - {faction}")
    plain = f"{map_name} / {faction}"
    return f"[{plain}](https://discord.com/channels/{guild_id}/{tid})" if tid else plain

MOD_ROLE_ID            = config.MOD_ROLE_ID
_ASSETS_DIR            = os.path.join(os.path.dirname(__file__), '..', 'assets')
DECORATION_TOP         = os.path.join(_ASSETS_DIR, 'WMMR_Spacer_Top.png')
DECORATION_BOTTOM      = os.path.join(_ASSETS_DIR, 'WMMR_Spacer_Bottom.png')
SUBMISSIONS_CHANNEL_ID = config.SUBMISSIONS_CHANNEL_ID
BUTLERS_NOTES_CHANNEL_ID = config.BUTLERS_NOTES_CHANNEL_ID
BUTLERS_FAVOURITES_CHANNEL_ID = config.BUTLERS_FAVOURITES_CHANNEL_ID
BOUNTY_CARDS_FORUM_ID  = config.BOUNTY_CARDS_FORUM_ID
MAIN_CHANNEL_ID        = config.MAIN_CHANNEL_ID
MAPS                   = config.MAPS
VIP_MAPS               = config.VIP_MAPS
MAP_FACTIONS           = config.MAP_FACTIONS
FEAT_WEAPONS           = config.FEAT_WEAPONS
MARKSMAN_SUBCLASSES    = config.MARKSMAN_SUBCLASSES
SUBCLASS_PARENT        = config.SUBCLASS_PARENT
WEAPONS_2H             = config.WEAPONS_2H
WEAPONS_1H             = config.WEAPONS_1H
CLASS_WEAPON_MAP       = config.CLASS_WEAPON_MAP
WEAPON_RANK_THRESHOLDS = config.WEAPON_RANK_THRESHOLDS
PRESTIGE_THRESHOLDS    = config.PRESTIGE_THRESHOLDS
GUILD_ID               = config.GUILD_ID


def _chivgami_blurb_line(td, k, d, prior_count, last_name, last_ts):
    """Build the one-line CHIVGAMI blurb for a run's TD/K/D, or None for an unremarkable
    middle. `prior_count` = how many OTHER listed runs already share the exact line.
      - 0 prior             -> brand-new line (a chivgami)
      - 1..TWIN_MAX         -> a rare 'statline twin'
      - total >= CLASSIC_MIN -> a well-worn 'classic' line (impressive in its own right)
      - anything between     -> None (stays quiet so middling lines don't spam)
    Shared by the submission and edit paths so the two can't drift. Butler voice: no em dashes."""
    _sl = f"{td}/{k}/{d}"
    _twin_max = max(0, int(getattr(config, 'CHIVGAMI_TWIN_MAX', 2)))
    _classic_min = max(_twin_max + 2, int(getattr(config, 'CHIVGAMI_CLASSIC_MIN', 10)))
    _total = prior_count + 1  # include THIS run in the tally phrasing
    if prior_count == 0:
        return f"📜 CHIVGAMI. {_sl} has never been posted here before."
    if last_name and prior_count <= _twin_max:
        _when = last_ts.strftime('%b %d, %Y') if last_ts else 'before'
        _tw = 'time' if prior_count == 1 else 'times'
        return f"📜 No chivgami: {_sl} has happened {prior_count} {_tw} before, last by {last_name} on {_when}."
    if _total >= _classic_min:
        return f"📜 A classic line. {_sl} has now been posted {_total} times. A hall of fame statline."
    return None


# ── Player helpers ─────────────────────────────────────────────────────────────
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
    class_weapons = CLASS_WEAPON_MAP.get(selected_class, [])
    return sorted(class_weapons)


_ARCHER_SUBCLASSES = ("Longbowman", "Crossbowman", "Skirmisher")

def _sole_subclass_for_weapon(weapon):
    """The ONE subclass that can wield this weapon, or None if it's shared / unknown.
    A single-owner weapon (e.g. Rapier is Man-at-Arms only) needs no 'which class?'
    prompt — we can fill it and move on. Archer pseudo-subclasses are excluded so a real
    melee weapon isn't auto-assigned into the collapsed Archer bucket."""
    if not weapon:
        return None
    owners = [c for c, weps in CLASS_WEAPON_MAP.items()
              if weapon in (weps or []) and c not in _ARCHER_SUBCLASSES]
    return owners[0] if len(owners) == 1 else None

async def upsert_player(discord_id, discord_name):
    """Returns True if this is a new player."""
    try:
        existing = await _db.get_player(str(discord_id))
        if existing:
            if existing[1] != discord_name:
                await _db.upsert_player(discord_id, discord_name,
                    forum_thread_id=existing[2] or None,
                    total_marks=int(existing[3] or 0),
                    submission_count=int(existing[4] or 0),
                    last_submission=existing[5] or None,
                    weapon_marks=existing[6] or None,
                    class_marks=existing[7] or None,
                )
            return False
        await _db.upsert_player(discord_id, discord_name)
        return True
    except Exception as e:
        print(f"Player upsert error: {e}")
        return False

async def log_submission(discord_name, discord_id, weapon, cls, map_name, faction,
                         takedowns, kills, deaths, vip, feats, message_link,
                         lobby_rank=None, lobby_size=None, kills_rank=None,
                         team_rank=None, team_size=None, total_lobby_kills=None, team_score_ratio=None,
                         team_kill_share=None, team_td_share=None, second_place_td=None, score=None,
                         team_total_kills=None, enemy_total_kills=None, best_teammate_kill=None):
    from datetime import datetime as _dt, timezone as _tz
    # Naive UTC: submitted_at is TIMESTAMP (no tz), asyncpg rejects aware values
    now = _dt.now(_tz.utc).replace(tzinfo=None)

    # Deduplicate: skip if identical run logged in the last 5 minutes
    try:
        dup_weapon = await _db.check_duplicate_submission(
            str(discord_id), takedowns, kills, deaths, map_name, faction
        )
        if dup_weapon is not None:
            print(f"[DEDUP] Skipping duplicate submission for {discord_name} ({takedowns} TD, {kills}K, {deaths}D)")
            return None, dup_weapon
    except Exception as dedup_err:
        print(f"[DEDUP] Check failed (non-fatal): {dedup_err}")

    feats_str = ", ".join(feats) if feats else "None"
    nerve_log_submission(discord_name, weapon)

    row_id = await _db.add_submission(
        now, discord_name, discord_id, weapon, cls, map_name, faction,
        takedowns, kills, deaths, vip, feats_str, message_link,
        lobby_rank=lobby_rank,
        lobby_size=lobby_size,
        kills_rank=kills_rank,
        team_rank=team_rank,
        team_size=team_size,
        total_lobby_kills=total_lobby_kills,
        team_td_ratio=round(team_score_ratio, 3) if team_score_ratio is not None else None,
        team_kill_share=round(team_kill_share, 1) if team_kill_share is not None else None,
        team_td_share=round(team_td_share, 1) if team_td_share is not None else None,
        second_place_td=second_place_td,
        score=score,
        team_total_kills=team_total_kills,
        enemy_total_kills=enemy_total_kills,
        best_teammate_kill=best_teammate_kill,
    )
    return row_id, None


async def _log_submission_retry(*args, **kwargs):
    """One retry, so a database blip doesn't cost the player their run. Safe to repeat:
    log_submission skips an identical run it already saved."""
    try:
        return await log_submission(*args, **kwargs)
    except Exception as e:
        print(f"[FINALISE] save failed, retrying once: {e!r}")
        await asyncio.sleep(1.5)
        return await log_submission(*args, **kwargs)


def _roster_from_vision(vd):
    """Roster entries [{'name','side','td','k'}] from a parsed vision dict. The
    names align with the per-side stat arrays the parser already returns; side is
    'team' (ally of the submitter) or 'enemy' (opponent)."""
    out = []
    if not isinstance(vd, dict):
        return out
    for _side, _nk, _tk, _kk in (('team', 'team_names', 'team_scores', 'team_kills'),
                                 ('enemy', 'enemy_names', 'enemy_scores', 'enemy_kills')):
        _names = vd.get(_nk) or []
        _tds = vd.get(_tk) or []
        _ks = vd.get(_kk) or []
        for _i, _nm in enumerate(_names):
            _nm = str(_nm).strip() if _nm is not None else ''
            if not _nm:
                continue
            _td = _tds[_i] if _i < len(_tds) and isinstance(_tds[_i], int) else None
            _k = _ks[_i] if _i < len(_ks) and isinstance(_ks[_i], int) else None
            out.append({'name': _nm, 'side': _side, 'td': _td, 'k': _k})
    return out


class HealingScoreModal(discord.ui.Modal, title="Healing Submission"):
    """Manual score entry for a Healing Horn / Healing Banner run — the in-game
    popup screenshot can't go through scorecard vision, so the player types
    the total."""
    def __init__(self, original_message, board_name, prompt_msg=None, default_score=""):
        super().__init__(title=f"{board_name} Submission")
        self.original_message = original_message
        self.board_name = board_name
        self.prompt_msg = prompt_msg
        self.score_input = discord.ui.TextInput(
            label="Total healing (from the HEALING popup)",
            placeholder="e.g. 903",
            default=default_score,
            required=True,
            max_length=7,
        )
        self.add_item(self.score_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.score_input.value).replace(',', '').replace('+', '').strip()
        try:
            score = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "That doesn't look like a number, sir. Try again.", ephemeral=True)
            return
        if not (1 <= score <= 999999):
            await interaction.response.send_message(
                "A healing total between 1 and 999,999, if you please.", ephemeral=True)
            return
        await interaction.response.defer()

        author = self.original_message.author
        discord_id = str(author.id)
        try:
            player_row = await _db.get_player(discord_id)
        except Exception:
            player_row = None
        player_name = (player_row[1].strip() if player_row and len(player_row) > 1 and player_row[1]
                       else author.display_name)

        from cogs.leaderboards import submit_manual_pb_score
        async with _BOARD_LOCK:
            pos, prev = await submit_manual_pb_score(
                interaction.guild, self.board_name, player_name, discord_id, score,
                self.original_message.jump_url)

        emoji = config.SPECIAL_OPS_EMOJIS.get(self.board_name, "")
        if pos is None:
            emb = discord.Embed(
                colour=0x36393f,
                description=f"The {self.board_name} board isn't set up yet. A mod will need to create it first.")
        elif pos == 'not_improved':
            emb = discord.Embed(
                colour=_BLURB_GOLD,
                description=(f"{emoji} **`{player_name}`** — {score} healing noted, but your "
                             f"standing best is **{prev}**. The board stands."))
        else:
            prev_str = f" *(previous best {prev})*" if prev else ""
            emb = discord.Embed(
                colour=_BLURB_GOLD,
                description=(f"{emoji} **`{player_name}`** — **{score}** healing, "
                             f"**#{pos}** on the {self.board_name} board{prev_str}."))
            try:
                await self.original_message.add_reaction(emoji or "\U0001F3BA")
            except Exception:
                pass

        try:
            if self.prompt_msg:
                await self.prompt_msg.delete()
        except Exception:
            pass
        await interaction.followup.send(embed=emb)


class HealingScoreView(discord.ui.View):
    def __init__(self, original_message, board_name, prompt_msg=None):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.board_name = board_name
        self.prompt_msg = prompt_msg

    async def on_timeout(self):
        try:
            expired_embed = discord.Embed(
                title="Window Expired",
                description=f"Post your screenshot again to open a new {self.board_name} submission.",
                color=0x36393f,
            )
            expired_embed.set_footer(text="Cigar Lounge Butler")
            await self.prompt_msg.edit(content=None, embed=expired_embed, view=None)
        except Exception:
            pass
        self.stop()

    @discord.ui.button(label='Submit Healing Score', style=discord.ButtonStyle.green, emoji='\U0001F3BA')
    async def healing_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message(
                "I'm afraid I can only take instruction from the one who posted this engagement, sir.",
                ephemeral=True)
            return
        # Prefill from the caption if a number rode along, e.g. "banner 1894"
        _txt = re.sub(r'healing|horn|banner', '', self.original_message.content or '', flags=re.I)
        _m = re.search(r'\d[\d,]{0,6}', _txt)
        default_score = _m.group(0).replace(',', '') if _m else ""
        await interaction.response.send_modal(
            HealingScoreModal(self.original_message, self.board_name, self.prompt_msg, default_score))


class SubmitView(discord.ui.View):
    def __init__(self, original_message, prompt_msg=None):
        super().__init__(timeout=180)   # 3 min, then the ignored prompt self-deletes
        self.original_message = original_message
        self.prompt_msg = prompt_msg

    async def on_timeout(self):
        # Ephemeral isn't possible for a message-triggered prompt, so the next
        # best thing: an ABANDONED prompt cleans itself up instead of lingering.
        # (A clicked prompt is already deleted in the finalise path.)
        try:
            await self.prompt_msg.delete()
        except Exception:
            pass
        self.stop()


    # The fixed custom_ids let cogs/recovery.py answer these buttons after a restart.
    @discord.ui.button(label='Submit Run', style=discord.ButtonStyle.green, emoji='⚔️', custom_id='run:submit')
    async def submit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        if is_shutting_down():
            # The new copy of the bot also gets this click and takes it if it is up. Only
            # speak up if nobody has answered; a read started here could be cut off.
            await asyncio.sleep(1.5)
            try:
                await interaction.response.send_message(
                    "I'm restarting. Press **Submit Run** again in about 20 seconds.", ephemeral=True)
            except discord.HTTPException:
                pass
            return
        # Prevent double-processing if user clicks twice or Discord replays the interaction
        msg_id = self.original_message.id
        if msg_id in _active_vision:
            await interaction.response.send_message("Already processing your submission — please wait.", ephemeral=True)
            return
        _active_vision.add(msg_id)
        # In-flight counter for the SIGTERM drain. Every exit path below must
        # hit submission_end() (no-image early return + the vision finally).
        submission_start()

        # Check for image before deferring — no image = instant response, no loading state
        def _has_image(msg):
            for att in msg.attachments:
                if att.content_type and att.content_type.startswith('image/'):
                    return True
                if not att.content_type and any(att.filename.lower().endswith(ext) for ext in ('.png', '.jpg', '.jpeg', '.webp', '.gif')):
                    return True
            return False

        has_image = _has_image(self.original_message)

        if not has_image:
            # No image — skip vision entirely, go straight to class select instantly
            _active_vision.discard(msg_id)
            submission_end()
            caption = self.original_message.content.strip()
            detected_weapon, detected_subclass = parse_submission_text(caption) if caption else (None, None)
            if detected_weapon or detected_subclass:
                view = ParseConfirmView(self.original_message, self.prompt_msg, detected_weapon, detected_subclass)
                hints = []
                if detected_weapon:   hints.append(f"Weapon: `{detected_weapon}`")
                if detected_subclass: hints.append(f"Class: `{detected_subclass}`")
                await interaction.response.send_message(
                    content="\U0001f4cb I noticed the following in your caption \u2014 does this look right?\n" + "  |  ".join(hints),
                    view=view, ephemeral=True)
            else:
                all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
                view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes)
                await interaction.response.send_message(content="Which class were you playing?", view=view, ephemeral=True)
            return

        # Has image — defer so vision API has time to run
        try:
            await interaction.response.defer(ephemeral=True)
            _reading_msg = await interaction.followup.send("📋 Reading your scorecard...", ephemeral=True, wait=True)
        except BaseException:
            # Without this the click stays "already processing" and holds up a restart.
            _active_vision.discard(msg_id)
            submission_end()
            raise

        parsed = None
        try:
            print(f"[VISION] Attachments: {[(a.filename, a.content_type) for a in self.original_message.attachments]}")
            player_display_name = self.original_message.author.display_name
            stored_igns = []
            # Use stored IGNs as hint if available (more reliable than Discord name)
            try:
                stored_igns = await _db.get_player_igns(self.original_message.author.id) or []
                if stored_igns:
                    # Pass all known aliases; Discord name appended as last resort
                    vision_name_hint = ', '.join(stored_igns + [player_display_name])
                else:
                    vision_name_hint = player_display_name
            except Exception:
                vision_name_hint = player_display_name
            # Roster of OTHER players' names — lets the vision safety net fire its corrective
            # re-read ONLY on a genuine wrong-row (read name belongs to someone else), not on
            # an unregistered in-game name.
            try:
                _n2id = await _db.get_name_to_id_map()
                _uid = str(self.original_message.author.id)
                vision_other_names = [nm for nm, _i in _n2id.items() if str(_i) != _uid]
            except Exception:
                vision_other_names = []
            for att in self.original_message.attachments:
                if att.content_type and att.content_type.startswith('image/'):
                    try:
                        parsed = await asyncio.wait_for(
                            asyncio.to_thread(vision_parse_scorecard_smart, att.url, vision_name_hint, vision_other_names),
                            timeout=getattr(config, 'VISION_READ_TIMEOUT', 75))
                    except asyncio.TimeoutError:
                        print("[VISION] read timed out (dense board / hung API) — falling back to manual entry")
                        parsed = None
                    print(f"[VISION] Raw parsed result: {parsed}")
                    break
                elif not att.content_type:
                    # content_type can be None — fall back to filename extension check
                    if any(att.filename.lower().endswith(ext) for ext in ('.png', '.jpg', '.jpeg', '.webp', '.gif')):
                        try:
                            parsed = await asyncio.wait_for(
                                asyncio.to_thread(vision_parse_scorecard_smart, att.url, vision_name_hint, vision_other_names),
                                timeout=getattr(config, 'VISION_READ_TIMEOUT', 75))
                        except asyncio.TimeoutError:
                            print("[VISION] read timed out (dense board / hung API) — falling back to manual entry")
                            parsed = None
                        print(f"[VISION] Raw parsed result (ext check): {parsed}")
                        break
    
            # Validate parsed fields against known lists and sanity bounds
            if parsed:
                if parsed.get('weapon') not in (list(config.WEAPONS_1H) + list(config.WEAPONS_2H) + list(config.FEAT_WEAPONS)):
                    parsed['weapon'] = None
                if parsed.get('subclass') not in config.CLASS_WEAPON_MAP:
                    parsed['subclass'] = None
                # Normalize vision map names (full display names → our short keys)
                raw_map = parsed.get('map')
                if raw_map and raw_map not in config.MAP_FACTIONS:
                    parsed['map'] = config.MAP_ALIASES.get(raw_map.lower())
                if parsed.get('map') not in config.MAP_FACTIONS:
                    parsed['map'] = None
                if parsed.get('faction') not in ('Agatha', 'Mason', 'Tenosia'):
                    parsed['faction'] = None
                # Sanity bounds on stats — if they look wrong, null them so the modal is blank
                td = parsed.get('takedowns')
                k  = parsed.get('kills')
                d  = parsed.get('deaths')
                if td is not None and (td < 5 or td > 600):
                    parsed['takedowns'] = parsed['kills'] = parsed['deaths'] = None
                elif k is not None and td is not None and k > td:
                    parsed['kills'] = None  # kills can't exceed takedowns
                if d is not None and (d < 0 or d > 100):
                    parsed['deaths'] = None

                # Self-check: compare the read takedowns against the rest of the
                # lobby (arrays we already parsed). A value far above everyone else
                # is usually an OCR digit error — flag it (never auto-change).
                parsed['_stat_warn'] = None
                try:
                    _others = [s for s in (list(parsed.get('team_scores') or [])
                                           + list(parsed.get('enemy_scores') or []))
                               if isinstance(s, int) and s > 0]
                    _td = parsed.get('takedowns')
                    if _others and _td is not None:
                        _hi = max(_others)
                        if _td > 250 and _td > _hi * 2.5:
                            parsed['_stat_warn'] = (
                                f"Takedowns `{_td}` is far above the rest of the lobby "
                                f"(next highest ~{_hi}) — double-check it's not a misread.")
                except Exception as _e:
                    swallow(_e, "stat-warn anomaly check")

                # Name-match guard: if the identified row's name doesn't match the
                # submitter (Discord name or a known IGN), warn — this is how a
                # shared clan tag lets vision grab a teammate's row.
                parsed['_name_warn'] = None
                try:
                    from difflib import SequenceMatcher as _SM
                    _read = re.sub(r'[^a-z0-9]', '', (parsed.get('name') or '').lower())
                    _known = [re.sub(r'[^a-z0-9]', '', (n or '').lower())
                              for n in ([player_display_name] + list(stored_igns or []))]
                    _known = [k for k in _known if len(k) >= 2]
                    # Substring OR fuzzy match. A new IGN is only learned AFTER this run
                    # finalises, so a first-time IGN can never be in _known — pure substring
                    # matching scolded people for spelling their own name slightly differently
                    # ("Hikuta" vs "xHikura", "Massive Σggplant" vs "Massive Eggplant").
                    # 0.6 separates real variants (>=0.67 observed) from teammate rows (<=0.46).
                    _matched = any(
                        k in _read or _read in k or _SM(None, _read, k).ratio() >= 0.6
                        for k in _known)
                    if _read and _known and not _matched:
                        # Not an accusation: an unrecognised IGN is the NORMAL first
                        # submission for anyone whose in-game name differs from Discord.
                        parsed['_name_warn'] = (
                            f"I don't recognise **{parsed.get('name')}** as one of your names. "
                            f"If that's you, hit Confirm and I'll remember it for next time. "
                            f"If it's a teammate's row, fix it before confirming.")
                except Exception as _ne:
                    print(f"[VISION] name-match guard error: {_ne}")
    
            # Caption keyword prefill: vision usually can't read weapon/subclass, so
            # if the player typed them in the caption (e.g. "Poleman Halberd") use
            # those to fill the gaps. Vision-read values always win; the caption
            # only fills fields vision left blank.
            _caption_text = self.original_message.content.strip()
            if _caption_text and parsed:
                _cap_weapon, _cap_subclass = parse_submission_text(_caption_text)
                if parsed.get('weapon') is None and _cap_weapon:
                    parsed['weapon'] = _cap_weapon
                    print(f"[CAPTION] weapon prefilled from caption: {_cap_weapon}")
                if parsed.get('subclass') is None and _cap_subclass:
                    parsed['subclass'] = _cap_subclass
                    print(f"[CAPTION] subclass prefilled from caption: {_cap_subclass}")

            # If the weapon has exactly ONE owning subclass (e.g. Rapier -> Man-at-Arms),
            # there's nothing to ask — fill it so the flow never prompts for a class that
            # couldn't be anything else.
            if parsed and parsed.get('subclass') is None and parsed.get('weapon'):
                _sole = _sole_subclass_for_weapon(parsed['weapon'])
                if _sole:
                    parsed['subclass'] = _sole
                    print(f"[WEAPON] subclass auto-filled from sole owner: {parsed['weapon']} -> {_sole}")

            vision_useful = parsed and any(
                parsed.get(f) is not None
                for f in ('weapon', 'subclass', 'takedowns', 'kills', 'deaths')
            )
    
            if vision_useful:
                view = VisionConfirmView(self.original_message, self.prompt_msg, parsed)
                lines = ["\ud83d\udccb **I read the following from your scorecard:**"]
                if parsed.get('subclass'):              lines.append(f"Class: `{parsed['subclass']}`")
                if parsed.get('weapon'):                lines.append(f"Weapon: `{parsed['weapon']}`")
                if parsed.get('map'):                   lines.append(f"Map: `{parsed['map']}`")
                if parsed.get('faction'):               lines.append(f"Faction: `{parsed['faction']}`")
                if parsed.get('takedowns') is not None: lines.append(f"Takedowns: `{parsed['takedowns']}`")
                if parsed.get('kills') is not None:     lines.append(f"Kills: `{parsed['kills']}`")
                if parsed.get('deaths') is not None:    lines.append(f"Deaths: `{parsed['deaths']}`")
                if parsed.get('_name_warn'):
                    lines.append(f"\nℹ️ {parsed['_name_warn']}")
                if parsed.get('_stat_warn'):
                    lines.append(f"\n⚠️ {parsed['_stat_warn']}")
                _mf_warn = impossible_submission_reason(parsed.get('map'), parsed.get('faction'), config.MAP_FACTIONS)
                if _mf_warn:
                    lines.append(f"\n⚠️ {_mf_warn} Use **Fix Map** or **Fix Team** before confirming.")
                # Weapon/class are never printed on the scoreboard \u2014 asking for
                # them is the NORMAL next step, not a vision miss. "Could not
                # read" is reserved for fields vision genuinely should have got.
                _real_missing = [f for f in ('map', 'faction', 'takedowns', 'kills', 'deaths')
                                 if parsed.get(f) is None]
                _need_pick = [('class' if f == 'subclass' else f)
                              for f in ('subclass', 'weapon') if parsed.get(f) is None]
                if _real_missing:
                    _suffix = f", along with your {' and '.join(_need_pick)}" if _need_pick else ""
                    lines.append(f"\n*Could not read: {', '.join(_real_missing)} \u2014 "
                                 f"you'll be asked for {'those' if len(_real_missing) > 1 else 'that'} next{_suffix}.*")
                    try:
                        from utils.helpers import record_event
                        record_event('vision', f"couldn't read {_real_missing} for {getattr(interaction.user, 'display_name', '?')}", 'warn')
                    except Exception:
                        pass
                elif _need_pick:
                    lines.append(f"\n*Next: pick your {' and '.join(_need_pick)}.*")
                # Cropped / photographed board: the faction KILL TOTALS at the top didn't
                # read, so there's no lobby-difficulty context. Soft nudge, never a block.
                try:
                    from utils.validation import scoreboard_looks_incomplete
                    if scoreboard_looks_incomplete(parsed.get('team_total_kills'), parsed.get('enemy_total_kills')):
                        lines.append(
                            "\n\U0001f4f8 *This screenshot is missing some information: I couldn't read the "
                            "faction KILL TOTALS at the top of the scoreboard (they set the lobby difficulty). "
                            "It's okay to submit as-is, but next time try to grab a full screenshot of the "
                            "whole scoreboard, including the team totals up top.*")
                except Exception as _ice:
                    print(f"[VISION] incomplete-scoreboard note error: {_ice}")
                await interaction.followup.send(content="\n".join(lines), view=view, ephemeral=True)
            else:
                # Vision got nothing useful \u2014 caption parse then full form
                caption = self.original_message.content.strip()
                detected_weapon, detected_subclass = parse_submission_text(caption) if caption else (None, None)
                if detected_weapon or detected_subclass:
                    view = ParseConfirmView(self.original_message, self.prompt_msg, detected_weapon, detected_subclass)
                    hints = []
                    if detected_weapon:   hints.append(f"Weapon: `{detected_weapon}`")
                    if detected_subclass: hints.append(f"Class: `{detected_subclass}`")
                    await interaction.followup.send(
                        content="\ud83d\udccb I noticed the following in your caption \u2014 does this look right?\n" + "  |  ".join(hints),
                        view=view,
                        ephemeral=True
                    )
                else:
                    all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
                    view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes)
                    await interaction.followup.send(content="Which class were you playing?", view=view, ephemeral=True)
        finally:
            # Remove the "Reading your scorecard..." ephemeral now that the result
            # card / picker has been sent — it otherwise lingers on screen.
            try:
                await _reading_msg.delete()
            except Exception:
                pass
            _active_vision.discard(msg_id)
            submission_end()

    @discord.ui.button(label='Dismiss', style=discord.ButtonStyle.grey, emoji='✖️', custom_id='run:dismiss')
    async def dismiss_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        try:
            await self.prompt_msg.delete()
        except Exception:
            pass
        try:
            await interaction.response.defer()
            await interaction.delete_original_response()
        except Exception:
            try:
                await interaction.response.edit_message(content="​", embed=None, view=None)
            except Exception:
                pass


class VisionConfirmView(discord.ui.View):
    """
    Shown after a successful vision parse. Confirm sends straight to finalise
    (or the remaining missing-field selects). Each Fix button drops into the
    relevant select for just that field, carrying all other confirmed values.
    """
    def __init__(self, original_message, prompt_msg, parsed: dict):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.parsed = parsed  # keys: weapon, subclass, map, faction, takedowns, kills, deaths, other_scores

    async def on_timeout(self):
        try:
            await self.prompt_msg.edit(
                content="*Submission window expired. Post again to start a new one.*",
                view=None
            )
        except Exception:
            pass
        self.stop()

    def _owner_check(self, interaction):
        return interaction.user.id == self.original_message.author.id

    async def _proceed(self, interaction):
        """Route to whatever is still missing, or straight to finalise."""
        p = self.parsed
        # A Hybrid run has no single weapon: fill it so the weapon step is skipped.
        if str(p.get('subclass') or '').strip() == 'Hybrid' and not p.get('weapon'):
            p['weapon'] = 'Hybrid'
        # A single-owner weapon (Rapier -> Man-at-Arms) needs no prompt — resolve it here
        # too, so every route into _proceed skips the pointless class question.
        if not p.get('subclass') and p.get('weapon'):
            _sole = _sole_subclass_for_weapon(p['weapon'])
            if _sole:
                p['subclass'] = _sole
        # Work through missing fields in order: subclass → weapon → map → faction → stats
        if not p.get('subclass'):
            all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys()])
            view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes,
                                   pre_detected_weapon=p.get('weapon'), vision_data=p)
            await interaction.response.edit_message(content="Which class were you playing?", view=view)
        elif not p.get('weapon'):
            weapons = get_all_weapons_for_class(p['subclass'])
            view = WeaponSelectView(self.original_message, self.prompt_msg, p['subclass'], weapons, vision_data=p)
            await interaction.response.edit_message(content=f"Class: `{p['subclass']}`\nWhich weapon did you use?", view=view)
        elif not p.get('map'):
            view = MapSelectView(self.original_message, self.prompt_msg, p['subclass'], p['weapon'], vision_data=p)
            await interaction.response.edit_message(
                content=f"Class: `{p['subclass']}` | Weapon: `{p['weapon']}`\nWhich map were you on?", view=view)
        elif not p.get('faction'):
            view = FactionSelectView(self.original_message, self.prompt_msg, p['subclass'], p['weapon'], p['map'], vision_data=p)
            await interaction.response.edit_message(
                content=f"Class: `{p['subclass']}` | Weapon: `{p['weapon']}` | Map: `{p['map']}`\nWhich faction?", view=view)
        else:
            td = p.get('takedowns')
            kills = p.get('kills')
            deaths = p.get('deaths')
            if td is not None and kills is not None and deaths is not None:
                # Vision already read the stats and user clicked Confirm — route through
                # VIP/triple checks then finalise, same as StatsModal does
                needs_vip = (p['map'], p['faction']) in VIP_MAPS
                if td >= 150 and kills >= 100:
                    view = TripleCheckView(
                        self.original_message, self.prompt_msg, p['subclass'], p['weapon'],
                        p['map'], p['faction'], td, kills, deaths, needs_vip=needs_vip,
                        vision_data=p,
                    )
                    await interaction.response.edit_message(content="Score over 20,000 points?", view=view)
                elif needs_vip:
                    view = VIPView(
                        self.original_message, self.prompt_msg, p['subclass'], p['weapon'],
                        p['map'], p['faction'], td, kills, deaths, vision_data=p,
                    )
                    await interaction.response.edit_message(content="Were you VIP this round?", view=view)
                else:
                    await finalise_submission(
                        interaction, self.original_message, self.prompt_msg,
                        p['subclass'], p['weapon'], p['map'], p['faction'],
                        td, kills, deaths, vip=False, score_over_20k=False, vision_data=p
                    )
            else:
                # Stats missing — show modal so user can enter them
                await interaction.response.send_modal(
                    StatsModal(self.original_message, self.prompt_msg, p['subclass'], p['weapon'], p['map'], p['faction'],
                               prefill_td=td, prefill_k=kills, prefill_d=deaths,
                               vision_data=p)
                )

    @discord.ui.button(label='Confirm', style=discord.ButtonStyle.green, emoji='✅')
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        # Catch an impossible map/team pair (e.g. Agatha on Askandir) right here, so
        # it's corrected in this same view via Fix Map / Fix Team instead of being
        # rejected after submit. A blank faction is incomplete, not impossible, and
        # passes through untouched.
        _bad = impossible_submission_reason(self.parsed.get('map'), self.parsed.get('faction'), config.MAP_FACTIONS)
        if _bad:
            await interaction.response.send_message(
                f"⚠️ {_bad}\nUse **Fix Map** or **Fix Team** below to correct it, then Confirm.",
                ephemeral=True)
            return
        await self._proceed(interaction)

    @discord.ui.button(label='Fix Class', style=discord.ButtonStyle.grey)
    async def fix_class(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        self.parsed['subclass'] = None
        self.parsed['weapon'] = None  # class change invalidates weapon
        all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys()])
        view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes, vision_data=self.parsed)
        await interaction.response.edit_message(content="Which class were you playing?", view=view)

    @discord.ui.button(label='Fix Weapon', style=discord.ButtonStyle.grey)
    async def fix_weapon(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        self.parsed['weapon'] = None
        subclass = self.parsed.get('subclass')
        if subclass:
            weapons = get_all_weapons_for_class(subclass)
            view = WeaponSelectView(self.original_message, self.prompt_msg, subclass, weapons, vision_data=self.parsed)
            await interaction.response.edit_message(
                content=f"Class: `{subclass}`\nWhich weapon did you use?", view=view)
        else:
            all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys()])
            view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes, vision_data=self.parsed)
            await interaction.response.edit_message(content="Which class were you playing?", view=view)

    @discord.ui.button(label='Fix Numbers', style=discord.ButtonStyle.grey)
    async def fix_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        p = self.parsed
        await interaction.response.send_modal(
            StatsModal(self.original_message, self.prompt_msg,
                       p.get('subclass'), p.get('weapon'), p.get('map'), p.get('faction'),
                       prefill_td=p.get('takedowns'), prefill_k=p.get('kills'), prefill_d=p.get('deaths'),
                       vision_data=p)
        )


    @discord.ui.button(label='Fix Map', style=discord.ButtonStyle.grey, row=1)
    async def fix_map(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        self.parsed['map'] = None
        self.parsed['faction'] = None  # a map change invalidates the faction
        p = self.parsed
        view = MapSelectView(self.original_message, self.prompt_msg, p.get('subclass'), p.get('weapon'), vision_data=p)
        await interaction.response.edit_message(
            content=f"Class: `{p.get('subclass')}` | Weapon: `{p.get('weapon')}`\nWhich map were you on?", view=view)

    @discord.ui.button(label='Fix Team', style=discord.ButtonStyle.grey, row=1)
    async def fix_faction(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._owner_check(interaction):
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        self.parsed['faction'] = None
        p = self.parsed
        if not p.get('map'):
            view = MapSelectView(self.original_message, self.prompt_msg, p.get('subclass'), p.get('weapon'), vision_data=p)
            await interaction.response.edit_message(content="Which map were you on?", view=view)
            return
        view = FactionSelectView(self.original_message, self.prompt_msg, p.get('subclass'), p.get('weapon'), p['map'], vision_data=p)
        await interaction.response.edit_message(
            content=f"Class: `{p.get('subclass')}` | Weapon: `{p.get('weapon')}` | Map: `{p['map']}`\nWhich team?", view=view)



class ParseConfirmView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, detected_weapon, detected_subclass):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.detected_weapon = detected_weapon
        self.detected_subclass = detected_subclass

    async def on_timeout(self):
        try:
            await self.prompt_msg.delete()
        except Exception:
            pass
        self.stop()

    @discord.ui.button(label='Confirm', style=discord.ButtonStyle.green, emoji='✅')
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        weapon = self.detected_weapon
        subclass = self.detected_subclass

        # If we have both weapon and subclass, skip straight to map
        if weapon and subclass:
            view = MapSelectView(self.original_message, self.prompt_msg, subclass, weapon)
            await interaction.response.edit_message(
                content=f"Class: `{subclass}` / Weapon: `{weapon}`. Which map?",
                view=view
            )
        elif weapon:
            # Have weapon, still need class
            category = "2h" if weapon in WEAPONS_2H else "1h"
            classes = get_classes_for_category(category)
            view = ClassSelectView(self.original_message, self.prompt_msg, category, classes, pre_detected_weapon=weapon)
            await interaction.response.edit_message(
                content=f"Weapon: `{weapon}`. Which class were you playing?",
                view=view
            )
        elif subclass:
            # Have class, skip straight to weapon select
            weapons = get_all_weapons_for_class(subclass)
            view = WeaponSelectView(self.original_message, self.prompt_msg, subclass, weapons)
            await interaction.response.edit_message(
                content=f"Class: `{subclass}`. Which weapon?",
                view=view
            )

    @discord.ui.button(label='Change', style=discord.ButtonStyle.grey, emoji='🔄')
    async def change(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
        view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes)
        await interaction.response.edit_message(
            content="Which class were you playing?",
            view=view
        )

class WeaponTypeView(discord.ui.View):
    def __init__(self, original_message, prompt_msg):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg

    @discord.ui.button(label='Melee', style=discord.ButtonStyle.blurple, emoji='⚔️')
    async def melee(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
        view = ClassSelectView(self.original_message, self.prompt_msg, "all", all_classes)
        await interaction.response.edit_message(
            content="Which class were you playing?",
            view=view
        )

    @discord.ui.button(label='Ranged', style=discord.ButtonStyle.blurple)
    async def ranged(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        view = MarksmanSubclassView(self.original_message, self.prompt_msg)
        await interaction.response.edit_message(
            content="Class: `Marksman`. Which subclass?",
            view=view
        )

class MarksmanSubclassView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, vision_data=None):
        super().__init__(timeout=300)
        self.add_item(MarksmanSubclassSelect(original_message, prompt_msg, vision_data=vision_data))

class MarksmanSubclassSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, vision_data=None):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.vision_data = vision_data or {}
        options = [discord.SelectOption(label=s, description=SUBCLASS_PARENT.get(s)) for s in MARKSMAN_SUBCLASSES.keys()]
        super().__init__(placeholder="Choose your subclass...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        subclass = self.values[0]
        vd = {**self.vision_data, "subclass": subclass}
        weapons = get_all_weapons_for_class(subclass)
        all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
        view = WeaponSelectView(self.original_message, self.prompt_msg, subclass, weapons, vision_data=vd, all_classes=all_classes)
        await interaction.response.edit_message(
            content=f"Class: `Archer ({subclass})`. Which weapon?",
            view=view
        )

class RangedWeaponSelectView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, subclass, weapons):
        super().__init__(timeout=300)
        self.add_item(RangedWeaponSelect(original_message, prompt_msg, subclass, weapons))

class RangedWeaponSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, subclass, weapons):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.subclass = subclass
        options = [discord.SelectOption(label=w) for w in weapons]
        options.append(discord.SelectOption(label="Multiple Weapons"))
        super().__init__(placeholder="Choose your weapon...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        selected_weapon = self.values[0]
        view = MapSelectView(self.original_message, self.prompt_msg, f"Marksman ({self.subclass})", selected_weapon)
        await interaction.response.edit_message(
            content=f"Class: `Marksman ({self.subclass})` / Weapon: `{selected_weapon}`. Which map?",
            view=view
        )


def _fuzzy_match(query, options):
    """Return options whose name contains the query (case-insensitive)."""
    q = query.strip().lower()
    return [o for o in options if q in o.lower()]


async def _proceed_weapon(interaction, original_message, prompt_msg, selected_class, selected_weapon, vision_data):
    """Shared logic after a weapon is confirmed."""
    vd = {**vision_data, 'subclass': selected_class, 'weapon': selected_weapon}
    if vd.get('map') and vd.get('faction'):
        # All fields confirmed — return to VisionConfirmView so user can review before final submit
        view = VisionConfirmView(original_message, prompt_msg, vd)
        td, k, d = vd.get('takedowns','?'), vd.get('kills','?'), vd.get('deaths','?')
        _mf_warn = impossible_submission_reason(vd.get('map'), vd.get('faction'), config.MAP_FACTIONS)
        _warn_line = f"\n⚠️ {_mf_warn} Use **Fix Map** or **Fix Team** first." if _mf_warn else ""
        await interaction.response.edit_message(
            content=f"✅ `{selected_class}` · `{selected_weapon}` · `{vd['map']}` · `{vd['faction']}` · TD:`{td}` K:`{k}` D:`{d}`\nLooks right? Hit **Confirm** to submit.{_warn_line}",
            view=view
        )
    elif vd.get('map'):
        view = FactionSelectView(original_message, prompt_msg, selected_class, selected_weapon, vd['map'], vision_data=vd)
        await interaction.response.edit_message(
            content=f"Class: `{selected_class}` | Weapon: `{selected_weapon}` | Map: `{vd['map']}`. Which faction?",
            view=view
        )
    else:
        view = MapSelectView(original_message, prompt_msg, selected_class, selected_weapon, vision_data=vd)
        await interaction.response.edit_message(
            content=f"Class: `{selected_class}` | Weapon: `{selected_weapon}`. Which map?",
            view=view
        )


class ClassSearchModal(discord.ui.Modal, title="Class Search"):
    query = discord.ui.TextInput(
        label="Type class name",
        placeholder="e.g. Devastator, Long...",
        required=True, max_length=30
    )

    def __init__(self, original_message, prompt_msg, category, classes, pre_detected_weapon=None, vision_data=None):
        super().__init__()
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.category = category
        self.classes = classes
        self.pre_detected_weapon = pre_detected_weapon
        self.vision_data = vision_data or {}

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        _pool = list(self.classes)
        if self.category == "all" and not self.pre_detected_weapon and "Hybrid" not in _pool:
            _pool.append("Hybrid")
        matches = _fuzzy_match(self.query.value, _pool)
        if not matches:
            await interaction.response.send_message(
                f"No class matching **{self.query.value}**. Try again.", ephemeral=True)
            return
        if len(matches) == 1:
            selected_class = matches[0]
            vd = {**self.vision_data, 'subclass': selected_class}
            if selected_class == "Hybrid":
                vd['subclass'] = "Hybrid"
                await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                                      "Hybrid", "Hybrid", vd)
                return
            if self.pre_detected_weapon:
                await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                                      selected_class, self.pre_detected_weapon, vd)
            else:
                weapons = get_all_weapons_for_class(selected_class)
                view = WeaponSelectView(self.original_message, self.prompt_msg, selected_class, weapons,
                                        vision_data=vd, all_classes=self.classes, category=self.category)
                await interaction.response.edit_message(
                    content=f"Class: `{selected_class}`. Which weapon?", view=view)
        else:
            view = ClassSelectView(self.original_message, self.prompt_msg, self.category,
                                   matches, self.pre_detected_weapon, self.vision_data)
            await interaction.response.edit_message(
                content=f"Found {len(matches)} matches — pick one:", view=view)


class ClassSelectView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, category, classes, pre_detected_weapon=None, vision_data=None):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.category = category
        self.classes = classes
        self.pre_detected_weapon = pre_detected_weapon
        self.vision_data = vision_data or {}
        if classes:
            CLASS_ORDER = ["Knight", "Vanguard", "Footman", "Archer"]
            sorted_classes = sorted(classes, key=lambda c: (CLASS_ORDER.index(SUBCLASS_PARENT.get(c, "")) if SUBCLASS_PARENT.get(c) in CLASS_ORDER else 99, c))
            options = [discord.SelectOption(label=c, description=SUBCLASS_PARENT.get(c)) for c in sorted_classes[:24]]
            # Hybrid: weapon-swap games. Only on the top-level picker ("all"), and
            # only when a weapon isn't already locked in.
            if category == "all" and not pre_detected_weapon:
                options.append(discord.SelectOption(
                    label="Hybrid", description="Swapped weapons — no single one", emoji="🔀"))
                options.append(discord.SelectOption(
                    label="Peasant Run",
                    description="Coxwell/Bridgetown peasant highscore — own board",
                    emoji="🏃"))
            self.add_item(ClassSelect(original_message, prompt_msg, category, classes, pre_detected_weapon, vision_data, options))

    @discord.ui.button(label="Search Class", style=discord.ButtonStyle.blurple, emoji="🔍", row=1)
    async def search(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        await interaction.response.send_modal(
            ClassSearchModal(self.original_message, self.prompt_msg, self.category,
                             self.classes, self.pre_detected_weapon, self.vision_data))


class ClassSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, category, classes, pre_detected_weapon=None, vision_data=None, options=None):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.category = category
        self.classes = classes
        self.pre_detected_weapon = pre_detected_weapon
        self.vision_data = vision_data or {}
        if options is None:
            CLASS_ORDER = ["Knight", "Vanguard", "Footman", "Archer"]
            sorted_classes = sorted(classes, key=lambda c: (CLASS_ORDER.index(SUBCLASS_PARENT.get(c, "")) if SUBCLASS_PARENT.get(c) in CLASS_ORDER else 99, c))
            options = [discord.SelectOption(label=c, description=SUBCLASS_PARENT.get(c)) for c in sorted_classes[:25]]
        super().__init__(placeholder="Choose your class...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        selected_class = self.values[0]
        vd = {**self.vision_data, 'subclass': selected_class}
        if selected_class == "Hybrid":
            # No weapon to pick — a Hybrid run isn't tied to one. Store weapon and
            # subclass both as "Hybrid", then let _proceed_weapon skip any map/
            # faction vision already read instead of re-prompting for it.
            vd['subclass'] = "Hybrid"
            await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                                  "Hybrid", "Hybrid", vd)
            return
        if selected_class == "Peasant Run":
            # Own isolated path: pick the KIND first (survived-to-end Extraction vs
            # died-in-one-life Performance), then map, then stats. See _finalise_peasant.
            view = PeasantKindSelectView(self.original_message, self.prompt_msg, vd)
            await interaction.response.edit_message(
                content="Peasant Run. Did you survive to the end (Extraction), or are you logging your best single life (Performance)?",
                view=view)
            return
        if self.pre_detected_weapon:
            # Vision already had the weapon (it just missed the class), so route
            # through the shared step: a map/faction vision already read is used,
            # not re-prompted. Only genuinely missing fields get asked for.
            await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                                  selected_class, self.pre_detected_weapon, vd)
        else:
            if selected_class == "Archer":
                view = MarksmanSubclassView(self.original_message, self.prompt_msg, vision_data=vd)
                await interaction.response.edit_message(content="Which Archer subclass?", view=view)
            else:
                weapons = get_all_weapons_for_class(selected_class)
                view = WeaponSelectView(self.original_message, self.prompt_msg, selected_class, weapons,
                                        vision_data=vd, all_classes=self.classes, category=self.category)
                await interaction.response.edit_message(
                    content=f"Class: `{selected_class}`. Which weapon?", view=view)


class PeasantKindSelectView(discord.ui.View):
    """Pick the kind of peasant submission before the map: a Successful Extraction
    (survived to the end of the match, win or loss) or a Peasant Performance (you
    died — logging your best single peasant life)."""
    def __init__(self, original_message, prompt_msg, vision_data=None):
        super().__init__(timeout=300)
        self.add_item(PeasantKindSelect(original_message, prompt_msg, vision_data or {}))


class PeasantKindSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, vision_data):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.vision_data = vision_data
        opts = [
            discord.SelectOption(label="Successful Extraction", value="extraction",
                                 description="Survived to the end as a peasant (win or loss)."),
            discord.SelectOption(label="Peasant Performance", value="performance",
                                 description="You died — best single peasant life."),
        ]
        super().__init__(placeholder="Extraction or Performance?", options=opts)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        _kind = self.values[0]
        _lbl = "Successful Extraction" if _kind == "extraction" else "Peasant Performance"
        view = PeasantMapSelectView(self.original_message, self.prompt_msg, _kind, self.vision_data)
        await interaction.response.edit_message(content=f"{_lbl}. Which map?", view=view)


class PeasantMapSelectView(discord.ui.View):
    """Map picker for a Peasant Run: the two Agatha peasant-stage maps. Faction is
    always Agatha, so there's no faction step. Stats come from the VISION read of
    the scorecard (no manual typing); the player can Fix them on the blurb after."""
    def __init__(self, original_message, prompt_msg, kind="performance", vision_data=None):
        super().__init__(timeout=300)
        self.add_item(PeasantMapSelect(original_message, prompt_msg, kind, vision_data or {}))


class PeasantMapSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, kind, vision_data):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.kind = kind
        self.vision_data = vision_data
        opts = [discord.SelectOption(label=m) for m in getattr(config, 'PEASANT_MAPS', [])]
        super().__init__(placeholder="Which peasant map?", options=opts or [discord.SelectOption(label="Coxwell")])

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        vd = self.vision_data or {}
        _sc, _td, _k, _d = vd.get('score'), vd.get('takedowns'), vd.get('kills'), vd.get('deaths')
        # Use the vision read straight away when it's complete — no typing. Only fall
        # back to a PRE-FILLED form if vision missed a stat on the peasant scorecard.
        if None not in (_sc, _td, _k, _d):
            await _finalise_peasant(interaction, self.original_message, self.prompt_msg,
                                    self.values[0], _sc, _td, _k, _d, self.kind)
        else:
            await interaction.response.send_modal(
                PeasantStatsModal(self.original_message, self.prompt_msg, self.values[0],
                                  self.kind, defaults=vd))


class PeasantStatsModal(discord.ui.Modal, title="Peasant Run — Stats"):
    """Manual stat entry, PRE-FILLED from the vision read. Used only when vision
    missed a stat, or from the 'Fix stats' button to correct a misread. When
    blurb_msg is set (Fix path) the existing blurb is edited in place."""
    def __init__(self, original_message, prompt_msg, selected_map, kind="performance",
                 defaults=None, blurb_msg=None):
        super().__init__()
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_map = selected_map
        self.kind = kind
        self.blurb_msg = blurb_msg
        _df = defaults or {}
        def _sv(v):
            return "" if v is None else str(v)
        self.score = discord.ui.TextInput(label="Score", default=_sv(_df.get('score')), required=True)
        self.takedowns = discord.ui.TextInput(label="Takedowns", default=_sv(_df.get('takedowns')), required=True)
        self.kills = discord.ui.TextInput(label="Kills", default=_sv(_df.get('kills')), required=True)
        self.deaths = discord.ui.TextInput(label="Deaths", default=_sv(_df.get('deaths')), required=True)
        for _it in (self.score, self.takedowns, self.kills, self.deaths):
            self.add_item(_it)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            score = int(str(self.score.value).replace(',', '').strip())
            td = int(self.takedowns.value)
            k = int(self.kills.value)
            d = int(self.deaths.value)
        except ValueError:
            await interaction.response.send_message(
                "Those want to be whole numbers, peasant.", ephemeral=True)
            return
        if min(score, td, k, d) < 0 or k > td:
            await interaction.response.send_message(
                "Those numbers aren't possible (kills can't exceed takedowns). Try again.", ephemeral=True)
            return
        # Upper bound so a manual entry can't plant an absurd fake score on the board.
        if td > 1000 or k > 1000 or d > 1000 or score > 9_999_999:
            await interaction.response.send_message(
                "Those numbers aren't possible. Try again.", ephemeral=True)
            return
        if self.kind == "extraction" and d != 0:
            await interaction.response.send_message(
                "An Extraction means you SURVIVED to the end — deaths must be 0. "
                "If your peasant died, resubmit it as a Peasant Performance.", ephemeral=True)
            return
        if self.blurb_msg is not None:
            # Fix path: replace the run and edit the existing blurb in place.
            try:
                await _log_render_peasant(interaction.guild, interaction.user, self.selected_map,
                                          score, td, k, d, self.kind, self.original_message.jump_url)
                await self.blurb_msg.edit(
                    embed=_peasant_blurb_embed(interaction.user, self.selected_map, score, td, k, d, self.kind),
                    view=PeasantFixView(self.original_message, self.selected_map, self.kind,
                                        (score, td, k, d), self.blurb_msg))
                await interaction.response.send_message("Updated your peasant run. ✅", ephemeral=True)
            except Exception as _e:
                print(f"[PEASANT] fix failed: {_e}")
                try:
                    await interaction.response.send_message("Couldn't update that run.", ephemeral=True)
                except Exception:
                    pass
        else:
            await _finalise_peasant(interaction, self.original_message, self.prompt_msg,
                                    self.selected_map, score, td, k, d, self.kind)


class PeasantFixView(discord.ui.View):
    """A 'Fix stats' button on the peasant blurb — reopens the stat form PRE-FILLED,
    so a vision misread is corrected just like a normal submission's Edit."""
    def __init__(self, original_message, selected_map, kind, stats, blurb_msg=None):
        super().__init__(timeout=900)
        self.original_message = original_message
        self.selected_map = selected_map
        self.kind = kind
        self.stats = stats  # (score, td, k, d)
        self.blurb_msg = blurb_msg

    @discord.ui.button(label="Fix stats", style=discord.ButtonStyle.secondary, emoji="✏️")
    async def fix(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        _sc, _td, _k, _d = self.stats
        await interaction.response.send_modal(
            PeasantStatsModal(self.original_message, None, self.selected_map, self.kind,
                              defaults={'score': _sc, 'takedowns': _td, 'kills': _k, 'deaths': _d},
                              blurb_msg=self.blurb_msg))


def _peasant_blurb_embed(user, selected_map, score, td, k, d, kind):
    _emoji = getattr(config, 'PEASANT_EMOJI', '\U0001F468')
    if kind == "extraction":
        _warn = ("\n⚠️ *The card shows deaths — an extraction should be 0. Hit Fix stats, "
                 "or resubmit as a Performance if you died.*") if d else ""
        return discord.Embed(
            title="Successful Peasant Extraction", colour=_BLURB_GOLD,
            description=(f"{_emoji} **`{user.display_name}`** survived to the end as a peasant on **{selected_map}**.\n"
                         f"Score **{score:,}**  ·  {td} TD  ·  {k} K  ·  {d} D\n"
                         f"*Extraction logged — it stacks on the Extractions board and your Feats of Legend.*{_warn}"))
    return discord.Embed(
        title="Peasant Performance", colour=_BLURB_GOLD,
        description=(f"{_emoji} **`{user.display_name}`** — best peasant life on **{selected_map}**.\n"
                     f"Score **{score:,}**  ·  {td} TD  ·  {k} K  ·  {d} D\n"
                     f"*No marks — for the Peasant board alone.*"))


async def _log_render_peasant(guild, user, selected_map, score, td, k, d, kind, link):
    """Replace any prior peasant run from this scorecard (idempotent for edits),
    log the run, and re-render the Peasant board."""
    try:
        await _db.delete_peasant_run_by_link(link)
    except Exception:
        pass
    await _db.add_peasant_run(str(user.id), user.display_name, selected_map,
                              score, td, k, d, link, kind)
    try:
        from cogs.leaderboards import render_peasant_board
        await render_peasant_board(guild)
    except Exception as _e:
        print(f"[PEASANT] board refresh failed: {_e}")


async def _finalise_peasant(interaction, original_message, prompt_msg, selected_map, score, td, k, d, kind="performance"):
    """Isolated Peasant Run finalise. Uses the vision-read stats, logs to the
    peasant_runs table, posts a blurb with a 'Fix stats' button, and refreshes the
    Peasant board. Touches nothing else — no marks, boards, mastery, bounty, card.
    kind is 'extraction' (survived to the end) or 'performance' (best single life)."""
    try:
        await interaction.response.edit_message(content="Logged. \U0001F468", view=None)
    except Exception:
        try:
            await interaction.response.defer()
        except Exception:
            pass
    _user = interaction.user
    _link = original_message.jump_url
    try:
        await _log_render_peasant(interaction.guild, _user, selected_map, score, td, k, d, kind, _link)
    except Exception as _e:
        print(f"[PEASANT] log failed: {_e}")
        try:
            await original_message.reply("Couldn't log that peasant run.", mention_author=False)
        except Exception:
            pass
        return
    _emoji = getattr(config, 'PEASANT_EMOJI', '\U0001F468')
    _view = PeasantFixView(original_message, selected_map, kind, (score, td, k, d))
    try:
        _sent = await original_message.reply(
            embed=_peasant_blurb_embed(_user, selected_map, score, td, k, d, kind),
            view=_view, mention_author=False)
        _view.blurb_msg = _sent
    except Exception as _e:
        print(f"[PEASANT] blurb failed: {_e}")
    try:
        await original_message.add_reaction(_emoji)
    except Exception:
        pass


class WeaponSearchModal(discord.ui.Modal, title="Weapon Search"):
    query = discord.ui.TextInput(
        label="Type weapon name",
        placeholder="Type any part of the weapon name, e.g. knife, axe...",
        required=True, max_length=30
    )

    def __init__(self, original_message, prompt_msg, selected_class, weapons, vision_data=None, all_classes=None, category="all"):
        super().__init__()
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.weapons = weapons
        self.vision_data = vision_data or {}
        self.all_classes = all_classes or sorted(CLASS_WEAPON_MAP.keys())
        self.category = category

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        matches = _fuzzy_match(self.query.value, self.weapons)
        if not matches:
            await interaction.response.send_message(
                f"No weapon matching **{self.query.value}**. Try again.", ephemeral=True)
            return
        if len(matches) == 1:
            await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                                  self.selected_class, matches[0], self.vision_data)
        else:
            view = WeaponSelectView(self.original_message, self.prompt_msg, self.selected_class,
                                    matches, vision_data=self.vision_data,
                                    all_classes=self.all_classes, category=self.category)
            await interaction.response.edit_message(
                content=f"Class: `{self.selected_class}`. Found {len(matches)} matches — pick one:", view=view)


class WeaponSelectView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, weapons, vision_data=None, all_classes=None, category="all"):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.vision_data = vision_data or {}
        self.all_classes = all_classes or sorted(CLASS_WEAPON_MAP.keys())
        self.category = category
        self.weapons = weapons
        if weapons:
            import config as _cfg
            primaries = _cfg._SUBCLASS_PRIMARIES.get(selected_class, set())
            def _opt(w):
                is_secondary = bool(primaries) and w not in primaries
                return discord.SelectOption(label=w, description="⬦ Secondary" if is_secondary else None)
            options = [_opt(w) for w in weapons[:25]]
            self.add_item(WeaponSelect(original_message, prompt_msg, selected_class, weapons, vision_data, options))

    @discord.ui.button(label="Search Weapon", style=discord.ButtonStyle.blurple, emoji="🔍", row=1)
    async def search(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("Not your submission.", ephemeral=True)
            return
        await interaction.response.send_modal(
            WeaponSearchModal(self.original_message, self.prompt_msg, self.selected_class,
                              self.weapons, self.vision_data, self.all_classes, self.category))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.grey, emoji="◀️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        view = ClassSelectView(self.original_message, self.prompt_msg, self.category, self.all_classes, vision_data=self.vision_data)
        await interaction.response.edit_message(content="Which class were you playing?", view=view)


class WeaponSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, selected_class, weapons, vision_data=None, options=None):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.vision_data = vision_data or {}
        self.weapons_list = weapons
        if options is None:
            import config as _cfg
            primaries = _cfg._SUBCLASS_PRIMARIES.get(selected_class, set())
            def _opt(w):
                is_secondary = primaries and w not in primaries
                return discord.SelectOption(
                    label=w,
                    description="⬦ Secondary" if is_secondary else None,
                )
            options = [_opt(w) for w in weapons[:25]]
        super().__init__(placeholder="Choose your weapon...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        selected_weapon = self.values[0]
        await _proceed_weapon(interaction, self.original_message, self.prompt_msg,
                              self.selected_class, selected_weapon, self.vision_data)

class MapSelectView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, vision_data=None):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.vision_data = vision_data or {}
        self.add_item(MapSelect(original_message, prompt_msg, selected_class, selected_weapon, vision_data))

    @discord.ui.button(label='Back', style=discord.ButtonStyle.grey, emoji='◀️', row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        weapons = get_all_weapons_for_class(self.selected_class)
        view = WeaponSelectView(self.original_message, self.prompt_msg, self.selected_class, weapons, vision_data=self.vision_data)
        await interaction.response.edit_message(
            content=f"Class: `{self.selected_class}`. Which weapon?",
            view=view
        )

class MapSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, vision_data=None):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.vision_data = vision_data or {}
        options = [discord.SelectOption(label=m) for m in MAPS]
        super().__init__(placeholder="Choose your map...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        selected_map = self.values[0]
        vd = {**self.vision_data, 'map': selected_map}
        # If vision already has faction, return to review screen instead of firing StatsModal directly
        if vd.get('faction'):
            view = VisionConfirmView(self.original_message, self.prompt_msg, vd)
            td, k, d = vd.get('takedowns','?'), vd.get('kills','?'), vd.get('deaths','?')
            await interaction.response.edit_message(
                content=f"✅ `{self.selected_class}` · `{self.selected_weapon}` · `{selected_map}` · `{vd['faction']}` · TD:`{td}` K:`{k}` D:`{d}`\nLooks right? Hit **Confirm** to submit.",
                view=view
            )
        else:
            view = FactionSelectView(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, selected_map, vision_data=vd)
            await interaction.response.edit_message(
                content=f"Class: `{self.selected_class}` | Weapon: `{self.selected_weapon}` | Map: `{selected_map}`. Which faction?",
                view=view
            )

class FactionSelectView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, vision_data=None):
        super().__init__(timeout=300)
        self.vision_data = vision_data or {}
        self.add_item(FactionSelect(original_message, prompt_msg, selected_class, selected_weapon, selected_map, vision_data))

class FactionSelect(discord.ui.Select):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, vision_data=None):
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.selected_map = selected_map
        self.vision_data = vision_data or {}
        options = [discord.SelectOption(label=f) for f in MAP_FACTIONS.get(selected_map, ["Agatha", "Mason", "Tenosia"])]
        super().__init__(placeholder="Choose your faction...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        selected_faction = self.values[0]
        vd = {**self.vision_data, 'faction': selected_faction}
        view = VisionConfirmView(self.original_message, self.prompt_msg, vd)
        td, k, d = vd.get('takedowns','?'), vd.get('kills','?'), vd.get('deaths','?')
        await interaction.response.edit_message(
            content=f"✅ `{self.selected_class}` · `{self.selected_weapon}` · `{self.selected_map}` · `{selected_faction}` · TD:`{td}` K:`{k}` D:`{d}`\nLooks right? Hit **Confirm** to submit.",
            view=view
        )

class RetryStatsView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction, error_msg):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.selected_map = selected_map
        self.faction = faction
        self.error_msg = error_msg


    @discord.ui.button(label='Try Again', style=discord.ButtonStyle.blurple, emoji='🔄')
    async def try_again(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        await interaction.response.send_modal(
            StatsModal(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, self.selected_map, self.faction)
        )

class StatsModal(discord.ui.Modal, title="Enter Your Run Statistics"):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction,
                 prefill_td=None, prefill_k=None, prefill_d=None, vision_data=None):
        super().__init__()
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.selected_map = selected_map
        self.faction = faction
        self.vision_data = vision_data or {}
        self.takedowns = discord.ui.TextInput(
            label="Takedowns", placeholder="e.g. 215", required=True,
            default=str(prefill_td) if prefill_td is not None else discord.utils.MISSING
        )
        self.kills = discord.ui.TextInput(
            label="Kills", placeholder="e.g. 104", required=True,
            default=str(prefill_k) if prefill_k is not None else discord.utils.MISSING
        )
        self.deaths = discord.ui.TextInput(
            label="Deaths", placeholder="e.g. 0", required=True,
            default=str(prefill_d) if prefill_d is not None else discord.utils.MISSING
        )
        self.add_item(self.takedowns)
        self.add_item(self.kills)
        self.add_item(self.deaths)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            takedowns = int(self.takedowns.value)
            kills = int(self.kills.value)
            deaths = int(self.deaths.value)
        except ValueError:
            view = RetryStatsView(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, self.selected_map, self.faction, "invalid")
            await interaction.response.send_message(
                "Those aren't numbers. The Butler requires whole numbers.",
                view=view,
                ephemeral=True
            )
            return

        # Sanity checks
        if takedowns < 0 or kills < 0 or deaths < 0:
            view = RetryStatsView(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, self.selected_map, self.faction, "negative")
            await interaction.response.send_message(
                "Those numbers aren't possible. Try again.",
                view=view,
                ephemeral=True
            )
            return

        # Upper bound: no real Chivalry run approaches these. Caps a manual entry from
        # planting an absurd fake score on the boards (the record is ~278 TD).
        if takedowns > 1000 or kills > 1000 or deaths > 1000:
            view = RetryStatsView(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, self.selected_map, self.faction, "too_high")
            await interaction.response.send_message(
                "Those numbers aren't possible. No one takes down a thousand. Try again.",
                view=view,
                ephemeral=True
            )
            return

        if kills > takedowns:
            view = RetryStatsView(self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon, self.selected_map, self.faction, "kills>td")
            await interaction.response.send_message(
                f"Kills ({kills}) can't exceed takedowns ({takedowns}). Takedowns include kills and assists. Check the scoreboard.",
                view=view,
                ephemeral=True
            )
            return

        # Check 20k score first if potential triple, then VIP if applicable
        needs_vip = (self.selected_map, self.faction) in VIP_MAPS
        if takedowns >= 150 and kills >= 100:
            view = TripleCheckView(
                self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon,
                self.selected_map, self.faction, takedowns, kills, deaths, needs_vip=needs_vip,
                vision_data=self.vision_data,
            )
            await interaction.response.edit_message(
                content="Score over 20,000 points?",
                view=view
            )
        elif needs_vip:
            view = VIPView(
                self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon,
                self.selected_map, self.faction, takedowns, kills, deaths,
                vision_data=self.vision_data,
            )
            await interaction.response.edit_message(
                content="Were you VIP this round?",
                view=view
            )
        else:
            await finalise_submission(
                interaction, self.original_message, self.prompt_msg,
                self.selected_class, self.selected_weapon,
                self.selected_map, self.faction, takedowns, kills, deaths, False, False,
                vision_data=self.vision_data,
            )

class VIPView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction, takedowns, kills, deaths, score_over_20k=False, vision_data=None):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.selected_map = selected_map
        self.faction = faction
        self.takedowns = takedowns
        self.kills = kills
        self.deaths = deaths
        self.score_over_20k = score_over_20k
        self.vision_data = vision_data or {}

    @discord.ui.button(label='Yes', style=discord.ButtonStyle.red)
    async def vip_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        await self.handle_vip(interaction, True)

    @discord.ui.button(label='No', style=discord.ButtonStyle.green)
    async def vip_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        await self.handle_vip(interaction, False)

    async def handle_vip(self, interaction, vip):
        await finalise_submission(
            interaction, self.original_message, self.prompt_msg, self.selected_class,
            self.selected_weapon, self.selected_map, self.faction,
            self.takedowns, self.kills, self.deaths, vip, self.score_over_20k,
            vision_data=self.vision_data,
        )

class TripleCheckView(discord.ui.View):
    def __init__(self, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction, takedowns, kills, deaths, vip=False, needs_vip=False, vision_data=None):
        super().__init__(timeout=300)
        self.original_message = original_message
        self.prompt_msg = prompt_msg
        self.selected_class = selected_class
        self.selected_weapon = selected_weapon
        self.selected_map = selected_map
        self.faction = faction
        self.takedowns = takedowns
        self.kills = kills
        self.deaths = deaths
        self.vip = vip
        self.needs_vip = needs_vip
        self.vision_data = vision_data or {}

    async def _after_triple_check(self, interaction, score_over_20k):
        if self.needs_vip:
            view = VIPView(
                self.original_message, self.prompt_msg, self.selected_class, self.selected_weapon,
                self.selected_map, self.faction, self.takedowns, self.kills, self.deaths,
                score_over_20k=score_over_20k, vision_data=self.vision_data,
            )
            await interaction.response.edit_message(
                content="Were you VIP this round?",
                view=view
            )
        else:
            await finalise_submission(
                interaction, self.original_message, self.prompt_msg, self.selected_class,
                self.selected_weapon, self.selected_map, self.faction,
                self.takedowns, self.kills, self.deaths, self.vip, score_over_20k,
                vision_data=self.vision_data,
            )

    @discord.ui.button(label='Yes', style=discord.ButtonStyle.green)
    async def score_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        await self._after_triple_check(interaction, True)

    @discord.ui.button(label='No', style=discord.ButtonStyle.red)
    async def score_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_message.author.id:
            await interaction.response.send_message("I'm afraid I can only take instruction from the one who posted this engagement, sir.", ephemeral=True)
            return
        await self._after_triple_check(interaction, False)


class EditSubmissionView(discord.ui.View):
    def __init__(self, original_message, author, submission_row,
                 weapon, cls, map_name, faction, takedowns, kills, deaths, vip, feats, message_link,
                 second_place_td=None, score=None, best_teammate_kill=None):
        # 24h edit window (was 5 min, which was far too short to catch a mis-picked
        # class/weapon). After a restart cogs/recovery.py rebuilds this view from the DB.
        super().__init__(timeout=86400)
        self.original_message = original_message
        self.author = author
        self.submission_row = submission_row
        self.weapon = weapon
        self.cls = cls
        self.map_name = map_name
        self.faction = faction
        self.takedowns = takedowns
        self.kills = kills
        self.deaths = deaths
        self.vip = vip
        self.feats = feats
        self.message_link = message_link
        self.second_place_td = second_place_td
        self.score = score
        self.best_teammate_kill = best_teammate_kill

    async def on_timeout(self):
        try:
            # Remove the edit button but keep the summary message
            await self._message.edit(view=None)
        except Exception:
            pass
        self.stop()

    @discord.ui.button(label='✏️ Edit', style=discord.ButtonStyle.grey, custom_id='run:edit')
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("Only the person who submitted can edit this.", ephemeral=True)
            return
        view = EditFieldSelectView(self)
        await interaction.response.send_message(
            content="**Which field would you like to correct?**",
            view=view,
            ephemeral=True
        )



class EditFieldSelectView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.edit_view = edit_view
        self.add_item(EditFieldSelect(edit_view))


class EditFieldSelect(discord.ui.Select):
    def __init__(self, edit_view):
        self.edit_view = edit_view
        options = [
            discord.SelectOption(label="Weapon / Class", value="weapon"),
            discord.SelectOption(label="Map", value="map"),
            discord.SelectOption(label="Faction", value="faction"),
            discord.SelectOption(label="Stats (TD/K/D)", value="stats"),
            discord.SelectOption(label="VIP", value="vip"),
            discord.SelectOption(label="Triple (score 20k+)", value="triple"),
        ]
        super().__init__(placeholder="Choose a field to edit...", options=options)

    async def callback(self, interaction: discord.Interaction):
        field = self.values[0]
        ev = self.edit_view

        if field == "weapon":
            # Edit-only picker: sets ev.cls/ev.weapon and routes through _apply_edit
            # (moves the board entry + marks correctly). The old path re-ran the fresh
            # submission flow, which logged a DUPLICATE run instead of editing.
            view = EditClassSelectView(ev)
            await interaction.response.edit_message(
                content="**Edit weapon:** Which class were you playing?",
                view=view
            )
        elif field == "map":
            view = EditMapSelectView(ev)
            await interaction.response.edit_message(
                content="**Edit Map:** Which map were you on?",
                view=view
            )
        elif field == "faction":
            view = EditFactionSelectView(ev)
            await interaction.response.edit_message(
                content="**Edit Faction:** Which faction were you playing?",
                view=view
            )
        elif field == "stats":
            await interaction.response.send_modal(EditStatsModal(ev))
        elif field == "vip":
            view = EditVIPView(ev)
            await interaction.response.edit_message(
                content="**Edit VIP:** Were you a VIP?",
                view=view
            )
        elif field == "triple":
            view = EditTripleView(ev)
            await interaction.response.edit_message(
                content="**Edit Triple:** Was your score over 20,000? (only counts with 150+ TD & 100+ kills)",
                view=view
            )


class EditMapSelectView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.add_item(EditMapSelect(edit_view))

class EditMapSelect(discord.ui.Select):
    def __init__(self, edit_view):
        self.edit_view = edit_view
        options = [discord.SelectOption(label=m) for m in sorted(MAPS)]
        super().__init__(placeholder="Choose map...", options=options[:25])
    async def callback(self, interaction: discord.Interaction):
        ev = self.edit_view
        ev.map_name = self.values[0]
        await _apply_edit(interaction, ev)

class EditFactionSelectView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.add_item(EditFactionSelect(edit_view))

class EditFactionSelect(discord.ui.Select):
    def __init__(self, edit_view):
        self.edit_view = edit_view
        # MAP_FACTIONS values are lists
        factions = MAP_FACTIONS.get(edit_view.map_name) or ["Agatha", "Mason", "Tenosia"]
        options = [discord.SelectOption(label=f) for f in factions]
        super().__init__(placeholder="Choose faction...", options=options)
    async def callback(self, interaction: discord.Interaction):
        ev = self.edit_view
        ev.faction = self.values[0]
        await _apply_edit(interaction, ev)

class EditStatsModal(discord.ui.Modal, title="Edit Stats"):
    def __init__(self, edit_view):
        super().__init__()
        self.edit_view = edit_view
        self.td = discord.ui.TextInput(label="Takedowns", default=str(edit_view.takedowns), required=True)
        self.k = discord.ui.TextInput(label="Kills", default=str(edit_view.kills), required=True)
        self.d = discord.ui.TextInput(label="Deaths", default=str(edit_view.deaths), required=True)
        # Scoreboard POINTS — the Pacifist and Score boards rank on it, and vision
        # sometimes misses it, so let the player set/correct it here. Optional: blank
        # leaves the stored score untouched.
        _sc_default = str(edit_view.score) if isinstance(getattr(edit_view, 'score', None), int) else ""
        self.sc = discord.ui.TextInput(label="Score (points)", default=_sc_default,
                                       required=False, placeholder="scoreboard points, e.g. 13156")
        self.add_item(self.td)
        self.add_item(self.k)
        self.add_item(self.d)
        self.add_item(self.sc)
    async def on_submit(self, interaction: discord.Interaction):
        ev = self.edit_view
        try:
            ev.takedowns = int(self.td.value)
            ev.kills = int(self.k.value)
            ev.deaths = int(self.d.value)
        except ValueError:
            await interaction.response.send_message("Invalid numbers.", ephemeral=True)
            return
        # Score is optional: a blank field leaves the existing value alone; a filled one
        # (digits, commas/plus tolerated) updates it. A non-numeric entry is rejected so a
        # typo can't wipe a real score to nothing.
        _sc_raw = str(self.sc.value or '').replace(',', '').replace('+', '').strip()
        if _sc_raw:
            try:
                ev.score = int(_sc_raw)
            except ValueError:
                await interaction.response.send_message("Invalid score.", ephemeral=True)
                return
        await _apply_edit(interaction, ev)

class EditVIPView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.edit_view = edit_view
    @discord.ui.button(label='Yes', style=discord.ButtonStyle.green)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        ev = self.edit_view
        # Apply the SAME VIP_MAPS gate submit uses: VIP is the Duke/Heir objective role, which
        # only exists on certain (map, faction) combos. Editing e.g. an Askandir run to VIP=Yes
        # was the loophole — submit blocked it, the edit didn't.
        if (ev.map_name, ev.faction) not in getattr(config, 'VIP_MAPS', set()):
            await interaction.response.send_message(
                f"⚠️ {ev.map_name} / {ev.faction} has no VIP objective, so VIP can't apply here — it's the "
                "Duke/Heir role, not MVP/top scorer. Leaving it as No.",
                ephemeral=True)
            return
        ev.vip = True
        await _apply_edit(interaction, ev)
    @discord.ui.button(label='No', style=discord.ButtonStyle.red)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.edit_view.vip = False
        await _apply_edit(interaction, self.edit_view)


def _recompute_triple_feats(ev, score_over_20k):
    """Re-derive Triple / 100 Kills / 200 Takedowns on ev.feats using the SAME rule as a
    fresh submission (Triple = 150+ TD, 100+ kills, and score over 20k). All other feats
    (Predator, Flawless, Pacifist, …) are left untouched."""
    feats = [f for f in (ev.feats or []) if f not in ("Triple", "100 Kills", "200 Takedowns")]
    if ev.takedowns >= 150 and ev.kills >= 100 and score_over_20k:
        feats.append("Triple")
    else:
        if ev.kills >= 100:
            feats.append("100 Kills")
        if ev.takedowns >= 200:
            feats.append("200 Takedowns")
    ev.feats = feats


class EditTripleView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.edit_view = edit_view

    @discord.ui.button(label='Yes', style=discord.ButtonStyle.green)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        _recompute_triple_feats(self.edit_view, True)
        await _apply_edit(interaction, self.edit_view)

    @discord.ui.button(label='No', style=discord.ButtonStyle.red)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        _recompute_triple_feats(self.edit_view, False)
        await _apply_edit(interaction, self.edit_view)




_RANGED_SUBCLASSES = ["Longbowman", "Crossbowman", "Skirmisher"]


def _edit_class_list():
    """Classes shown in the weapon-edit picker: melee classes plus a collapsed
    'Archer' (covers the three ranged subclasses)."""
    return sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in _RANGED_SUBCLASSES] + ["Archer"])


def _weapons_for_edit_class(cls):
    if cls == "Archer":
        ws = set()
        for sc in _RANGED_SUBCLASSES:
            ws.update(CLASS_WEAPON_MAP.get(sc, []))
        return sorted(ws)
    return get_all_weapons_for_class(cls)


def _resolve_edit_subclass(cls, weapon):
    """Store the real ranged subclass (so marks/registry stay correct) when the
    picker collapsed them under 'Archer'."""
    if cls != "Archer":
        return cls
    for sc in _RANGED_SUBCLASSES:
        if weapon in CLASS_WEAPON_MAP.get(sc, []):
            return sc
    return "Longbowman"


class EditClassSelectView(discord.ui.View):
    def __init__(self, edit_view):
        super().__init__(timeout=300)
        self.add_item(EditClassSelect(edit_view))


class EditClassSelect(discord.ui.Select):
    def __init__(self, edit_view):
        self.edit_view = edit_view
        opts = [discord.SelectOption(label=c) for c in _edit_class_list()]
        opts.append(discord.SelectOption(label="Hybrid", description="Weapon-swap — no single weapon"))
        super().__init__(placeholder="Choose class...", options=opts[:25])

    async def callback(self, interaction: discord.Interaction):
        ev = self.edit_view
        cls = self.values[0]
        if cls == "Hybrid":
            ev.cls = "Hybrid"; ev.weapon = "Hybrid"
            await _apply_edit(interaction, ev)
            return
        weapons = _weapons_for_edit_class(cls)
        if not weapons:
            await interaction.response.send_message(f"No weapons found for {cls}.", ephemeral=True)
            return
        await interaction.response.edit_message(
            content=f"**Edit weapon:** class `{cls}` — which weapon?",
            view=EditWeaponSelectView(ev, cls, weapons))


class EditWeaponSelectView(discord.ui.View):
    def __init__(self, edit_view, cls, weapons):
        super().__init__(timeout=300)
        self.add_item(EditWeaponSelect(edit_view, cls, weapons))


class EditWeaponSelect(discord.ui.Select):
    def __init__(self, edit_view, cls, weapons):
        self.edit_view = edit_view
        self._cls = cls
        options = [discord.SelectOption(label=w) for w in weapons][:25]
        super().__init__(placeholder="Choose weapon...", options=options)

    async def callback(self, interaction: discord.Interaction):
        ev = self.edit_view
        weapon = self.values[0]
        ev.weapon = weapon
        ev.cls = _resolve_edit_subclass(self._cls, weapon)
        await _apply_edit(interaction, ev)


async def _apply_edit(interaction, ev):
    """Apply an edit, marking the run unfinished while it runs: an edit clears the run's
    board rows before re-adding them, so a restart halfway through must be picked up."""
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        pass
    row, task = ev.submission_row, asyncio.current_task()
    _bg_task_refs.add(task)          # a restart waits for this
    _inflight_rows.add(row)
    try:
        if row:
            try:
                await _db.set_submission_finished(row, False)
            except Exception as e:
                print(f"[EDIT] could not mark unfinished: {e!r}")
        await _apply_edit_inner(interaction, ev)
        if row:
            await _db.set_submission_finished(row, True)
    finally:
        _bg_task_refs.discard(task)
        _inflight_rows.discard(row)


async def _apply_edit_inner(interaction, ev):
    """Write the updated submission back to the DB and update the summary message.

    Also the repair engine for a run whose processing was cut off (ev.repair, set by
    cogs/recovery.py): same rebuild, but nothing about the run itself has changed."""
    _repair = getattr(ev, 'repair', False)
    # Ack immediately — the board propagation below can take several seconds, which
    # blows past Discord's 3s interaction window and makes the edit show "error".
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        pass

    # Claim the blurb: from now on this run's still-running background tasks must not
    # rewrite it from their stale pre-edit cache (that clobber is what made edits
    # "not stick"). blurb_commit checks this set; the bg run clears the id when done.
    try:
        if getattr(ev, '_message', None) is not None:
            _USER_EDITED_BLURBS.add(ev._message.id)
            if len(_USER_EDITED_BLURBS) > 2000:
                _USER_EDITED_BLURBS.clear()
    except Exception:
        pass

    # Same weapon/subclass sanity as the fresh-submit path: an edit could set an
    # impossible pair (e.g. Warhammer/Officer). Correct ev.cls to the weapon's sole owner
    # so the rebuilt boards, marks, and card use the real class.
    try:
        from utils.validation import reconcile_weapon_subclass as _recon_ws
        _fx, _wc = _recon_ws(getattr(ev, 'weapon', None), getattr(ev, 'cls', None), CLASS_WEAPON_MAP)
        if _wc:
            print(f"[EDIT] Corrected impossible pair {ev.weapon}/{_wc} -> {_fx}")
            ev.cls = _fx
    except Exception as _ece:
        print(f"[EDIT] weapon/subclass reconcile error: {_ece}")

    # Recompute stat-derived feats from the EDITED numbers. Stats edits used to
    # leave ev.feats frozen at submit-time values, so a corrected 200/100 run
    # kept no feat lines, wrong marks, and a stale DB feats column. Non-stat
    # tags survive; a prior confirmed Triple survives while stats still qualify.
    try:
        _old_f = ev.feats if isinstance(ev.feats, list) else \
            [f.strip() for f in str(ev.feats or '').split(',') if f.strip() and f.strip() != 'None']
        # 'Brutal' is a lobby constant (banner totals), not stat-derived — survives edits
        _KEEP = {'Resubmit', 'Unlisted', 'High Score', 'Score', 'Brutal', 'Outmatched', 'Uphill'}
        _nf = [f for f in _old_f if f in _KEEP]
        _was_triple = 'Triple' in _old_f
        _sc = ev.score if isinstance(ev.score, int) else None
        _is_triple = is_triple_run(ev.kills, ev.takedowns, _sc, confirmed=_was_triple)
        _nf.extend(derive_stat_feats(ev.kills, ev.takedowns, ev.deaths, ev.weapon, FEAT_WEAPONS, _is_triple))
        ev.feats = _nf
    except Exception as _e_rf:
        print(f"[EDIT] feat recompute error: {_e_rf}")

    # Capture the PRE-EDIT weapon/map before we overwrite the row, so the edit can
    # clear their now-stale board entries below (an edit that changes weapon must
    # drop the old weapon's board row + mark, not just add the new one).
    _old_weapon = None
    _old_map_board = None
    _edit_placements = []
    _team_total = None   # lobby constant, re-derived from old kills / old kill-share
    try:
        _row = await _db.get_submission_by_link(ev.message_link)
        if _row:
            _old_weapon = (_row[0] or '').strip() or None
            _om = (_row[1] or '').strip(); _of = (_row[2] or '').strip()
            _old_map_board = f"{_om} - {_of}" if _om and _of else None
            try:
                _ok, _oks = _row[3], _row[4]
                if _ok and _oks and _oks > 0:
                    _team_total = round(int(_ok) / (_oks / 100.0))
            except (ValueError, TypeError) as _e:
                swallow(_e, "edit team-total re-derive")
    except Exception as _e_old:
        print(f"[EDIT] pre-edit lookup error: {_e_old}")
    # If the scorecard was first read from someone on the other team, turn the lobby round:
    # totals, difficulty, teammates and the shares all came from the wrong side.
    _new_lobby_line = None
    try:
        _full = await _db.get_full_submission_by_link(ev.message_link) if ev.submission_row else None
        if _full:
            _oldf = (_full[6] or '').strip()
            _nums = [int(x) if str(x or '').strip().isdigit() else None for x in (_full[25], _full[26])]
            _flipped = _oldf != ev.faction and _oldf in (config.MAP_FACTIONS.get(ev.map_name) or ())
            # The post's difficulty line names the side the totals were recorded for, which
            # also catches a faction corrected back when edits left the totals alone. Read it
            # fresh: ev._message is the post as it first went up.
            if ev.map_name == (_full[5] or '').strip():
                try:
                    _post = await ev._message.channel.fetch_message(ev._message.id)
                    _said = _tilt_mod.line_side(_blurb_desc(_post))
                    if _said:
                        _flipped = _tilt_mod.line_is_other_side(_blurb_desc(_post), ev.map_name, ev.faction)
                except Exception as _pfe:
                    print(f"[EDIT] could not re-read the post: {_pfe!r}")
            _fix = {}
            if _flipped or (str(ev.takedowns), str(ev.kills)) != (_full[7], _full[8]):
                _fix = _sides.fix_saved(
                    (await _db.get_all_rosters()).get(str(ev.submission_row)), _nums[0], _nums[1],
                    ev.takedowns, ev.kills, _flipped)
            _new_lobby_line = _tilt_mod.lobby_line(_nums[0], _nums[1], ev.map_name, ev.faction)
            if _fix:
                _roster, _tilt = _fix.pop('roster', None), _fix.pop('tilt', None)
                if _roster is not None:
                    await _db.save_submission_roster(ev.submission_row, _roster)
                await _db.update_submission_lobby(ev.submission_row, **_fix)
                ev.second_place_td = _fix.get('second_place_td', ev.second_place_td)
                ev.best_teammate_kill = _fix.get('best_teammate_kill', ev.best_teammate_kill)
                _team_total = _fix.get('team_total_kills', _team_total)
                if _tilt is not None:
                    _b = _tilt_mod.band(_tilt_mod.adjusted(_tilt, ev.map_name, ev.faction))
                    ev.feats = [f for f in ev.feats if f not in ('Uphill', 'Outmatched', 'Brutal')]
                    if _b['tag'] and _b['marks'] > 0 and not (ev.kills == 0 and ev.takedowns <= 10):
                        ev.feats.append(_b['tag'])
                    _new_lobby_line = _tilt_mod.lobby_line(
                        _fix['team_total_kills'], _fix['enemy_total_kills'], ev.map_name, ev.faction)
                print(f"[EDIT] turned the lobby round for {ev.message_link}: {_fix}")
    except Exception as _e_side:
        print(f"[EDIT] side check failed: {_e_side!r}")
    try:
        if ev.submission_row:
            feats_str = ", ".join(ev.feats) if ev.feats else "None"
            _new_tks = None
            if _team_total and ev.kills:
                _tks_candidate = round(ev.kills / _team_total * 100, 1)
                if 0 < _tks_candidate <= 100:
                    _new_tks = _tks_candidate
            await _db.update_submission_fields(
                ev.submission_row,
                ev.weapon, ev.cls, ev.map_name, ev.faction,
                ev.takedowns, ev.kills, ev.deaths, ev.vip, feats_str,
                team_kill_share=_new_tks,
                score=ev.score if isinstance(ev.score, int) else None,
            )
    except Exception as e:
        print(f"Edit DB update error: {e}")
        # The submission row itself didn't update — the edit effectively didn't persist.
        try:
            from utils.helpers import nerve_alert
            await nerve_alert(interaction.client, "edit: submission row write", e)
        except Exception:
            pass

    # Propagate the edit to the leaderboards. Previously an edit only rewrote the
    # summary + card, so the boards kept the pre-edit score (e.g. a mis-parsed map
    # left the wrong map board updated and the corrected one untouched).
    # Fix: wipe this run's board entries by link (clears stale weapon/map/feat
    # placements), re-run update_leaderboards with the corrected values, then
    # rebuild the affected weapon/map boards for this player so another of their
    # runs reclaims the slot if this run moved off a board.
    try:
        from cogs.leaderboards import update_leaderboards, rebuild_score_boards, reseed_feat_boards_for_run
        _edit_guild = ev.original_message.guild
        async with _BOARD_LOCK:
            _old_boards = await _db.delete_leaderboard_entries_by_link(ev.message_link)
            # rebuild_score_boards is additive (never drops a stale row) and delete-by-link
            # can miss if the row's link differs, so ALSO clear this player's entries on the
            # pre-edit weapon/map boards explicitly, keyed by discord_id.
            _extra_old = set()
            # Clear the OLD weapon/kills board rows regardless of the NEW vip flag: a
            # non-VIP -> VIP edit must still remove the stale non-VIP weapon-board entry
            # (guarding on ev.vip skipped exactly that case). Idempotent — a no-op when
            # there's no entry, so it's safe for a run that was already VIP.
            _old_kills = f"{_old_weapon} Kills" if _old_weapon else None
            # A repair changes no weapon or map, and clearing the player's row there would
            # make any run look like a new High Score.
            for _ob in (() if _repair else (_old_weapon, _old_kills, _old_map_board)):
                if _ob:
                    try:
                        await _db.delete_leaderboard_entries_by_board_and_discord(_ob, str(ev.author.id))
                        _extra_old.add(_ob)
                    except Exception as _e_clr:
                        print(f"[EDIT] old-board clear error ({_ob}): {_e_clr}")
            try:
                _edit_any, _edit_placements = await update_leaderboards(
                    interaction, ev.weapon, ev.map_name, ev.faction,
                    ev.takedowns, ev.kills, ev.deaths, ev.vip, (ev.feats or []),
                    ev.author.display_name, ev.message_link,
                    second_place_td=ev.second_place_td, score=ev.score,
                    best_teammate_kill=ev.best_teammate_kill,
                )
            except Exception as _e_upd:
                print(f"[EDIT] update_leaderboards error: {_e_upd}")
                # Surface it: a failed re-add here silently strands this run's board
                # rows (the DC/Triple class of bug), so make it visible not just logged.
                try:
                    from utils.helpers import nerve_alert
                    await nerve_alert(interaction.client, "edit: update_leaderboards", _e_upd)
                except Exception:
                    pass
            _new_boards = {b for b in (None if ev.vip else ev.weapon,
                                       None if ev.vip else f"{ev.weapon} Kills",
                                       f"{ev.map_name} - {ev.faction}") if b}
            _affected = set(_old_boards) | _new_boards | _extra_old
            if _affected:
                await rebuild_score_boards(
                    _edit_guild, board_names=list(_affected), only_player=str(ev.author.id))
            # Unlimited feat boards (100 Kills / 200 TD / Triple / Flawless) aren't
            # covered by rebuild_score_boards, so re-seed this run's rows explicitly —
            # otherwise the delete-by-link above (or a failed update_leaderboards) could
            # strand them and undercount the player's card. Idempotent by link.
            try:
                await reseed_feat_boards_for_run(
                    _edit_guild, ev.author.display_name, str(ev.author.id),
                    ev.message_link, ev.kills, ev.takedowns, ev.weapon, (ev.feats or []),
                    second_place_td=ev.second_place_td, vip=ev.vip,
                    best_teammate_kill=ev.best_teammate_kill)
            except Exception as _rfe:
                print(f"[EDIT] feat-board reseed error: {_rfe}")
    except Exception as e:
        print(f"[EDIT] board propagation error: {e}")
        try:
            from utils.helpers import nerve_alert
            await nerve_alert(interaction.client, "edit: board propagation", e)
        except Exception:
            pass

    if _repair:
        # The High Score / Score marks are written after the boards, so they were lost too.
        try:
            _mapb = f"{ev.map_name} - {ev.faction}"
            _hs = any(lb in (ev.weapon, f"{ev.weapon} Kills", _mapb) for lb, _ in _edit_placements)
            if not _hs and ev.kills and not str(ev.cls or '').startswith("Marksman"):
                from cogs.leaderboards import _map_kills_ranking
                _hs = any((_r[2] or '').strip() == ev.message_link
                          for _r in _map_kills_ranking(_mapb, await _db.get_board_submissions()))
            _add = [t for t, ok in (("High Score", _hs),
                                    ("Score", any(lb == "Score" for lb, _ in _edit_placements)))
                    if ok and t not in ev.feats]
            if _add:
                ev.feats = ev.feats + _add
                await _db.update_submission_feats(ev.submission_row, ", ".join(ev.feats))
        except Exception as _rhe:
            print(f"[REPAIR] high score check failed: {_rhe!r}")

    # Reconcile the scorecard's reactions with the EDITED stats. They only ever
    # fired at submit time, so a corrected run kept the old stats' reactions and
    # never gained the ones the new stats earn.
    try:
        _msg = ev.original_message
        _pac = (ev.kills == 0 and ev.takedowns <= 10)
        _feats_l = ev.feats if isinstance(ev.feats, list) else []
        _want = {"<:cigar:1444893851427803298>"}
        if ev.deaths == 0 and ev.takedowns > 0 and not _pac:
            _want.add("<a:flawless:1360358300834599062>")
        if "Triple" in _feats_l:
            _want.add("<a:triple:1365532698260668466>")
        if ev.kills >= 100:
            _want.add("<a:100kill:1361412390339608686>")
        if ev.takedowns >= 200:
            _want.add("<a:200tkd:1363648828414230538>")
        if ev.takedowns >= 150 and ev.deaths == 0:
            _want.add("<a:predator:1366794896081555567>")
        if any(lb == "TUFF" for lb, _ in _edit_placements):
            _want.add("<a:TUFF2:1520779243879927898>")
        if any(lb in (ev.weapon, f"{ev.weapon} Kills", f"{ev.map_name} - {ev.faction}")
               for lb, _ in _edit_placements):
            _want.add("<a:highscore:1360312918545269057>")
        if any(lb == "Pacifist" for lb, _ in _edit_placements):
            _want.add("<a:passive:1365531248268673086>")
        # Only stat-driven reacts are ever REMOVED; cigar/bounty/others are safe.
        _removable = {"<a:flawless:1360358300834599062>", "<a:triple:1365532698260668466>",
                      "<a:100kill:1361412390339608686>", "<a:200tkd:1363648828414230538>",
                      "<a:predator:1366794896081555567>"}
        _fresh_msg = await _msg.channel.fetch_message(_msg.id)
        _have = {str(r.emoji) for r in _fresh_msg.reactions if r.me}
        for _e in _want - _have:
            try:
                await _msg.add_reaction(_e)
                await asyncio.sleep(0.25)
            except Exception:
                pass
        for _e in (_have & _removable) - _want:
            try:
                await _msg.remove_reaction(_e, interaction.client.user)
                await asyncio.sleep(0.25)
            except Exception:
                pass
    except Exception as _e_rx:
        print(f"[EDIT] reaction reconcile error: {_e_rx}")

    # Recompute marks + refresh the registry card so the edit actually propagates.
    # Previously the edit only rewrote the summary message, leaving the card and
    # cached mark totals stale (e.g. a class edit didn't move the mark).
    try:
        from cogs.registry import create_or_update_registry_card
        await create_or_update_registry_card(
            ev.original_message.guild, ev.author.id, ev.author.display_name)
    except Exception as e:
        print(f"Edit card refresh error: {e}")

    # Rebuild summary
    _edit_player_row = await _db.get_player(str(ev.author.id))
    _edit_thread_id = _edit_player_row[2] if _edit_player_row and _edit_player_row[2] else None
    _edit_guild_id = ev.original_message.guild.id
    _edit_name = (
        f"[{md_safe(ev.author.display_name)}](https://discord.com/channels/{_edit_guild_id}/{_edit_thread_id})"
        if _edit_thread_id else ev.author.display_name
    )
    _feats = ev.feats if isinstance(ev.feats, list) else ([f.strip() for f in str(ev.feats).split(',')] if ev.feats and str(ev.feats) != 'None' else [])
    # --- Full blurb rebuild: identical to a fresh submission (fields + marks + TUFF + trailer). ---
    _FEAT_EMOJI = {
        "100 Kills": "<a:100kill:1361412390339608686>", "200 Takedowns": "<a:200tkd:1363648828414230538>",
        "Triple": "<a:triple:1365532698260668466>", "TUFF": "<a:TUFF2:1520779243879927898>",
        "Flawless": "<a:flawless:1360358300834599062>", "Mallet": "🔨", "Knife": "🗡️",
        "Hybrid": "🔀",
    }
    _lb_tmap = {}
    try:
        from cogs.leaderboards import _get_lb_records as _lb_gr, _board_jump_path as _bjp2
        _lb_tmap = {r['Leaderboard Name']: _bjp2(r) for r in await _lb_gr() if r.get('Thread ID')}
    except Exception as _e:
        swallow(_e, "edit blurb board-links")
    _gid = ev.original_message.guild.id
    _placed = {lb for lb, _ in _edit_placements}
    def _blink(board, text):
        _tid = _lb_tmap.get(board)
        return f"[{text}](https://discord.com/channels/{_gid}/{_tid})" if _tid else text
    def _rlink(board, pos):
        _tid = _lb_tmap.get(board)
        return f"[#{pos}](https://discord.com/channels/{_gid}/{_tid})" if _tid else f"#{pos}"
    _wpn_disp = _blink(ev.weapon, ev.weapon) if ev.weapon in _placed else ev.weapon
    _mapboard = f"{ev.map_name} - {ev.faction}"
    _mapfac = _blink(_mapboard, f"{ev.map_name} / {ev.faction}") if _mapboard in _placed else f"{ev.map_name} / {ev.faction}"
    _ec = _faction_crest(interaction.client, ev.faction)
    _edit_crest_pre = f"{_ec} " if _ec else ""
    # "(edited)" lives in the embed title, not the description
    # Lifetime totals beside weapon and class (matches the fresh blurb). The edit
    # already persisted via update_submission_fields above, so the counts INCLUDE
    # this run — no +1.
    _wpn_disp2, _cls_disp2 = _wpn_disp, ev.cls
    try:
        _wpn_ct, _cls_ct = await _db.get_player_weapon_class_counts(ev.author.id, ev.weapon, ev.cls)
        if 'Resubmit' not in (_feats or []):
            if _wpn_ct > 0:
                _wpn_disp2 = f"{_wpn_disp} ({_wpn_ct})"
            if _cls_ct > 0:
                _cls_disp2 = f"{ev.cls} ({_cls_ct})"
    except Exception as _ewe:
        print(f"[EDIT] run-total tally failed: {_ewe}")
    new_summary = (
        f"│ {_edit_name}\n"
        f"│ {_wpn_disp2} • {_cls_disp2}\n"
        f"│ {_edit_crest_pre}{_mapfac}\n"
        f"│ {ev.takedowns} TD / {ev.kills} K / {ev.deaths} D\n"
        f"│ VIP: {'Yes' if ev.vip else 'No'}"
    )
    for _hl in getattr(ev, 'keep_header', ()):
        new_summary += f"\n{_hl}"
    # Rebuild the stats block (it used to vanish on every edit): Kill Share and
    # Warlord recomputed from the re-derived team total, Lethality from the new
    # stats, and the lobby tilt line carried over verbatim from the old blurb
    # (the lobby's kill totals are constants no stat edit can change).
    _stat_lines = []
    try:
        if _team_total and ev.kills and ev.takedowns:
            _ks = round(ev.kills / _team_total * 100, 1)
            _wl = round(ev.takedowns / _team_total * 100, 1)
            if _ks <= 100 and _wl <= 100:
                _stat_lines.append(f"<a:mostlethal:1520490418817601658> {_ks}% Kill Share")
                _stat_lines.append(f"<:warlord:1520490364039860347> {_wl}% Warlord")
        if ev.kills is not None and ev.takedowns:
            _el = round(ev.kills / ev.takedowns * 100, 1)
            _el_line = f"🩸 {_el}% Lethality"
            try:
                _efrac, _efn = await _db.get_weapon_lethality_percentile(ev.weapon, _el)
                if _efrac is not None and _efrac >= 0.60:
                    _etop = max(1, round((1 - _efrac) * 100))
                    _el_line += f"  ·  top {_etop}% on {ev.weapon}"
            except Exception as _ele:
                print(f"[LETHALITY] edit percentile lookup failed: {_ele}")
            _stat_lines.append(_el_line)
        # CHIVGAMI on edit: the row now holds the EDITED stats, so exclude it by link and
        # recompute the callout for the new TD/K/D (same tasteful line as the submit path).
        if 'Resubmit' not in (ev.feats or []) and 'Unlisted' not in (ev.feats or []):
            try:
                _ecn, _ecname, _ects = await _db.statline_occurrences(
                    ev.takedowns, ev.kills, ev.deaths, exclude_link=ev.message_link)
                _ecline = _chivgami_blurb_line(ev.takedowns, ev.kills, ev.deaths, _ecn, _ecname, _ects)
                if _ecline:
                    _stat_lines.append(_ecline)
            except Exception as _ece:
                print(f"[CHIVGAMI] edit statline check failed: {_ece}")
        try:
            _cur_msg = await ev._message.channel.fetch_message(ev._message.id)
            _cur_desc = _blurb_desc(_cur_msg)
        except Exception:
            _cur_desc = _blurb_desc(ev._message)
        _tl = re.search(r'\*((?:🍼|🟢|🟡|🟠|🔴)[^*\n]*lobby[^*\n]*)\*', _cur_desc or '')
        if _new_lobby_line:
            _stat_lines.append(_new_lobby_line)
        elif _tl:
            _stat_lines.append(_tl.group(1))
        elif getattr(ev, 'lobby_line', None):
            _stat_lines.append(ev.lobby_line)
    except Exception as _e_sb:
        print(f"[EDIT] stats block rebuild error: {_e_sb}")
    if _stat_lines:
        new_summary += "\n\n" + "\n".join(f"*{s}*" for s in _stat_lines)

    # Bounty progress on edit. The finalise path credits via update_bounty, but edits
    # never reached it — so a run that was misread, under the TD floor, or lagged and
    # never counted could NOT be fixed by re-editing (the block only re-drew the line).
    # Reconcile idempotently: compare the player's TRUE qualifying-run count for this
    # weapon against what's stored, and top up the shortfall through update_bounty
    # (which builds the card, assigns the role, and handles completion exactly as the
    # original submission would have). If already credited, the shortfall is 0 and
    # nothing happens, so a harmless field edit can never double-count.
    #
    # The DOWNWARD case is now handled too (correct_player_bounty_overcount below):
    # editing a run OFF a bounty weapon (e.g. "Spear" -> "Poleaxe") used to leave the
    # old weapon over-counted (Spear stuck at 2/3 when only 1 real Spear run remained),
    # because we only ever topped up. Recounting from submissions gives the EXACT real
    # count, so lowering the old weapon to it removes only the phantom hit the moved run
    # left behind — it never claws back other valid runs.
    try:
        from cogs.bounty import (get_active_bounty, get_player_bounty_progress,
                                 update_bounty, count_player_weapon_runs,
                                 correct_player_bounty_overcount)
        _eb = await get_active_bounty()
        _wl = (ev.weapon or '').strip().lower()
        _mk = next((k for k in (_eb.get('weapons') or {})
                    if str(k).strip().lower() == _wl), None) if _eb else None
        _eb_ok = (
            _eb and _mk
            and 'Resubmit' not in (_feats or [])
            and (ev.takedowns or 0) >= 100
        )
        if _eb_ok:
            _true = (await count_player_weapon_runs(_eb, str(ev.author.id))).get(_mk, 0)
            _pr = await get_player_bounty_progress(_eb['title'], str(ev.author.id))
            _raw = (_pr.get('progress') if _pr else {}).get(_mk, 0)
            _stored = _raw['current'] if isinstance(_raw, dict) else int(_raw or 0)
            _guild = ev.original_message.guild
            _pname = ev.author.display_name
            for _ in range(max(0, _true - _stored)):
                await update_bounty(_guild, ev.weapon, _pname, ev.author.id, ev.takedowns)
            # Re-read for the (possibly newly created) card link.
            _epbr = await get_player_bounty_progress(_eb['title'], str(ev.author.id))
            _efp = _epbr.get('forum_post_id') if _epbr else None
            if _efp:
                _eemoji = _eb.get('theme_emoji') or _BOUNTY_EMOJI_FALLBACK
                # Weapon progress (matches the fresh blurb) — reuse the ground-truth
                # count already computed above.
                _etw = _eb['weapons'][_mk]
                _etot = _etw['total'] if isinstance(_etw, dict) else int(_etw)
                _ecur = min(_true, _etot)
                _eprog = (f" — **{_mk} {_ecur}/{_etot} done** ✅"
                          if _ecur >= _etot else f" — {_mk} {_ecur}/{_etot}")
                new_summary += (
                    f"\n\n{_eemoji} [+1 {_eb['title']}]"
                    f"(https://discord.com/channels/{_edit_guild_id}/{_efp})"
                    f"{_eprog}"
                )
                try:
                    await ev.original_message.add_reaction(_eemoji)
                except Exception:
                    pass
        # Downward correction — runs whenever a bounty is active, even if the NEW weapon
        # doesn't qualify (a run edited from a bounty weapon to a non-bounty one, or below
        # the TD floor, must still drop the OLD weapon's phantom hit). Fetches its own
        # fresh bounty, so it can't clobber the counter the top-up above just saved.
        if _eb:
            await correct_player_bounty_overcount(
                ev.original_message.guild, ev.author.id, ev.author.display_name)
    except Exception as _ebe:
        print(f"[EDIT] bounty recount/rebuild error: {_ebe}")

    _is_pac = (ev.kills == 0 and ev.takedowns <= 10)
    _is_hyb = (str(ev.weapon).strip() == "Hybrid")   # match the finalise path (was missing → edit credited a Hybrid a mark)
    _me = 0 if (_is_pac or _is_hyb) else 1
    _ml = [] if (_is_pac or _is_hyb) else ["<:cigar:1444893851427803298> *+1 Submission*"]
    if '200 Takedowns' in _feats:
        _me += 1
        _tp = next((p for lb, p in _edit_placements if lb == "200 Takedowns"), None)
        _ml.append(f"*<a:200tkd:1363648828414230538> +1{(' — ' + _rlink('200 Takedowns', _tp)) if _tp else ''}*")
    if '100 Kills' in _feats:
        _me += 1
        _kp = next((p for lb, p in _edit_placements if lb == "100 Kills"), None)
        _ml.append(f"*<a:100kill:1361412390339608686> +1{(' — ' + _rlink('100 Kills', _kp)) if _kp else ''}*")
    if 'Triple' in _feats: _me += 1; _ml.append("*<a:triple:1365532698260668466> +1 Triple*")
    _tm, _tem, _tnm = tilt_mark(_feats, config.TILT_BANDS)
    if _tm:
        _me += _tm; _ml.append(f"*{_tem} +{_tm} {_tnm} lobby*")
    if 'High Score' in _feats: _me += 1; _ml.append("<a:highscore:1360312918545269057> +1 High Score")
    if 'Score' in _feats: _me += 1; _ml.append("🏆 +1 Score")
    if _is_hyb:
        new_summary += ("\n\n🔀 **Hybrid run** — a weapon-swap game. No weapon marks, "
                        "but it lands on the **Hybrid** board (ranked by takedowns).")
    elif _is_pac:
        if isinstance(ev.score, int) and ev.score > 0:
            new_summary += (f"\n\n<a:passive:1365531248268673086> **Pacifist run** on {ev.weapon} — "
                            f"lands on the **Pacifist board** with **{ev.score:,}** points.")
        else:
            new_summary += (f"\n\n<a:passive:1365531248268673086> **Pacifist run** on {ev.weapon}. "
                            f"Add a **Score** (hit Edit) to rank it on the Pacifist board.")
    else:
        # Mirror the fresh-submission blurb: show the weapon's combined cross-class mark
        # total (shared weapons are tracked per class, so the per-class card number
        # undersells the weapon). The edit has already rewritten the row and invalidated
        # the read cache, so the recalc includes this run — use its sum directly.
        # Suppressed when it equals this run's marks (first/only run on the weapon).
        _tot_suffix_e = ""
        try:
            from cogs.registry import calculate_weapon_marks_for_player as _cwm_e
            _cw_e = config.canonical_weapon(ev.weapon)
            _all_wm_e = await _cwm_e(ev.author.id)
            _wtot_e = sum(v for k, v in _all_wm_e.items()
                          if k == _cw_e or (isinstance(k, tuple) and k[0] == _cw_e))
            if _wtot_e and _wtot_e != _me:
                _tot_suffix_e = f" ({_wtot_e} total)"
        except Exception as _wtm_ee:
            print(f"[EDIT] weapon-total marks calc failed: {_wtm_ee}")
        new_summary += f"\n\n**{_me} Mark{'s' if _me != 1 else ''}** on {ev.weapon}{_tot_suffix_e}\n" + "\n".join(_ml)
    if ev.kills is not None and ev.second_place_td is not None and ev.kills > ev.second_place_td:
        # Drop the margin number on thin TUFFs (+1/+2): in the awards list next to
        # "+1 Submission" / "+1 High Score" the small "+N" reads like a mark count.
        _tm = ev.kills - ev.second_place_td
        new_summary += "\n<a:TUFF2:1520779243879927898> **TUFF**" + (f" +{_tm}" if _tm > 2 else "")
    if (ev.kills is not None and ev.best_teammate_kill is not None
            and ev.kills > ev.best_teammate_kill):
        new_summary += f"\n<a:TUFF2:1520779243879927898> **Kill Gap** +{ev.kills - ev.best_teammate_kill}"
    if "Flawless" in _feats:
        new_summary += "\n<a:flawless:1360358300834599062> **Flawless**"
    def _pline(lb, pos):
        _nm = _blink(lb, lb)
        if ' - ' in lb:
            return f"🏆 {_nm} — #{pos}"
        if lb == "TUFF":
            return f"{_FEAT_EMOJI['TUFF']} — #{pos}"
        if lb in _FEAT_EMOJI:
            return f"{_FEAT_EMOJI[lb]} {lb} — #{pos}"
        return f"<:weapon_hs:1350656128635375698> {_nm} — #{pos}"
    _shown = [(lb, pos) for lb, pos in _edit_placements if lb not in _FEAT_EMOJI]
    if _shown:
        new_summary += "\n" + "\n".join(_pline(lb, pos) for lb, pos in _shown)
    # Map-kills ranking is a LIVE section (not a stored board), so it never lands in
    # _edit_placements. Mirror the finalise blurb: show this run's map-kills rank when it's
    # the player's best on the map. This is also how an OLD run's blurb picks up the line —
    # editing it rebuilds the blurb through here. Archer/unlisted excluded, VIP included.
    try:
        from utils.boards import is_archer_weapon as _iaw
    except Exception:
        _iaw = lambda w: False
    if not _iaw(ev.weapon) and ev.map_name and ev.faction and ev.kills and ev.kills > 0:
        try:
            from cogs.leaderboards import _map_kills_ranking as _mkr_e
            _mk_name = f"{ev.map_name} - {ev.faction}"
            _mk_rows = _mkr_e(_mk_name, await _db.get_board_submissions())
            _mk_pos = next((i + 1 for i, _r in enumerate(_mk_rows)
                            if (_r[2] or '').strip() == (ev.message_link or '').strip()), None)
            if _mk_pos is not None:
                new_summary += f"\n💀 {_blink(_mk_name, _mk_name)} kills — #{_mk_pos}"
        except Exception as _mke2:
            print(f"[EDIT] map-kills line error: {_mke2}")

    if getattr(ev, 'keep_trailer', None):
        new_summary += "\n\n" + "\n".join(ev.keep_trailer)

    # Keep the SAME edit view attached so the Edit button stays live — users can
    # correct more than one field, one per click (previously view=None killed it
    # after a single edit, so map-then-nothing-else was all you got).
    _blurb_ok = True
    try:
        _was_edited = bool(ev._message.embeds) and '(edited)' in (ev._message.embeds[0].title or '')
        await _blurb_edit(ev._message, new_summary, edited=_was_edited or not _repair, view=ev)
    except Exception as _be:
        _blurb_ok = False
        print(f"[EDIT] blurb refresh failed: {_be}")
        try:
            from utils.helpers import nerve_alert
            await nerve_alert(interaction.client, "edit blurb refresh", _be)
        except Exception:
            pass

    try:
        if _blurb_ok:
            await interaction.followup.send("✅ Updated! You can hit **✏️ Edit** again to fix another field.", ephemeral=True)
        else:
            await interaction.followup.send("✅ Saved (stats, boards and card are updated). The post itself didn't refresh just now — hit **✏️ Edit** again in a moment and it'll catch up.", ephemeral=True)
    except Exception:
        pass


async def _recover_failed_submit(interaction, original_message):
    """Finalising broke or timed out. Tell the player which of two things is true: the run
    is saved and will finish itself, or it isn't and here is a working button."""
    link = (f"https://discord.com/channels/{original_message.guild.id}/"
            f"{original_message.channel.id}/{original_message.id}")
    try:
        saved = await _db.get_submission_by_link(link)
    except Exception:
        saved = None
    try:
        if saved:
            text = ("Your run is saved, but I got held up on the rest. The post, boards and "
                    "bounty will catch up within about 10 minutes. No need to resubmit.")
        else:
            view = SubmitView(original_message)
            view.prompt_msg = await original_message.reply(
                "\U0001f4cb That run didn't save. Click below to submit it again.",
                mention_author=False, view=view)
            text = "Something went wrong and the run didn't save. Press **Submit Run** again."
        await interaction.followup.send(text, ephemeral=True)
    except Exception as e:
        print(f"[FINALISE] recovery notice failed: {e!r}")


async def _submission_worker(guild_id):
    """Drain the submission queue for a guild, one at a time."""
    queue = get_submission_queue(guild_id)
    while True:
        item = await queue.get()
        interaction = item[0]
        try:
            _, original_message, prompt_msg, args = item
            await asyncio.wait_for(
                _do_finalise_submission(interaction, original_message, prompt_msg, *args),
                timeout=60
            )
        except asyncio.TimeoutError:
            print(f"Submission worker timeout for guild {guild_id}")
            await _recover_failed_submit(interaction, item[1])
        except Exception as e:
            print(f"Submission worker error: {e}")
            try:
                from utils.helpers import nerve_alert
                await nerve_alert(interaction.client, "submission worker", e)
            except Exception:
                pass
            await _recover_failed_submit(interaction, item[1])
        finally:
            _queued_msgs.discard(item[1].id)
            queue.task_done()


async def finalise_submission(interaction, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction, takedowns, kills, deaths, vip, score_over_20k, vision_data=None):
    msg_id = original_message.id
    if msg_id in _queued_msgs:
        await interaction.response.send_message("Already submitting this run — please wait.", ephemeral=True)
        return
    _queued_msgs.add(msg_id)
    # Acknowledge the interaction immediately so Discord doesn't show "This interaction failed"
    # while the submission worker processes the run (Google Sheets calls can take 2-5 seconds).
    if not interaction.response.is_done():
        try:
            await interaction.response.defer()
        except Exception as _defer_err:
            print(f"[FINALISE] Defer failed (continuing anyway): {_defer_err}")
    guild_id = interaction.guild.id
    queue = get_submission_queue(guild_id)
    vd = vision_data or {}
    args = (selected_class, selected_weapon, selected_map, faction, takedowns, kills, deaths, vip, score_over_20k, vd)
    await queue.put((interaction, original_message, prompt_msg, args))
    # Ensure worker is running for this guild
    worker = _submission_workers.get(guild_id)
    if worker is None or worker.done():
        _submission_workers[guild_id] = asyncio.create_task(_submission_worker(guild_id))



async def check_submission_anomaly(guild, player_name, message_link, selected_weapon, selected_map, faction, takedowns, kills):
    """Flag suspicious submissions to the nerve centre if stats exceed 2x any server record."""
    try:
        notes_channel = guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) or await guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
        if not notes_channel:
            return

        flags = []

        # Server records via SQL MAX instead of scanning every submission.
        record_kills, record_tds = await _db.get_submission_record_maxes()

        # Server record: kills
        if record_kills > 0 and kills > record_kills * 2:
            pct = int(((kills - record_kills) / record_kills) * 100)
            flags.append(f"**Kills:** {kills} — server record is {record_kills} (+{pct}%)")

        # Server record: takedowns
        if record_tds > 0 and takedowns > record_tds * 2:
            pct = int(((takedowns - record_tds) / record_tds) * 100)
            flags.append(f"**Takedowns:** {takedowns} — server record is {record_tds} (+{pct}%)")

        # Weapon leaderboard: would this be 1st place by 20%+ gap?
        _wboard = await _db.get_leaderboard_by_board(selected_weapon)
        weapon_scores = [int(r[3]) for r in _wboard if r[0] == selected_weapon and len(r) > 3 and r[3].strip().isdigit()]
        if weapon_scores:
            current_best = max(weapon_scores)
            if takedowns > current_best * 1.8:
                pct = int(((takedowns - current_best) / current_best) * 100)
                flags.append(f"**Weapon ({selected_weapon}):** {takedowns} TDs — current #1 is {current_best} (+{pct}%)")

        # Map leaderboard: same check (map boards are named "{map} - {faction}")
        _map_board = f"{selected_map} - {faction}"
        _mboard = await _db.get_leaderboard_by_board(_map_board)
        map_scores = [int(r[3]) for r in _mboard if len(r) > 3 and r[3].strip().isdigit()]
        if map_scores:
            current_best = max(map_scores)
            if takedowns > current_best * 1.8:
                pct = int(((takedowns - current_best) / current_best) * 100)
                flags.append(f"**Map ({_map_board}):** {takedowns} TDs — current #1 is {current_best} (+{pct}%)")

        if flags:
            alert = (
                f"⚠️ **Suspicious submission — {player_name}**\n"
                + "\n".join(flags)
                + f"\n{message_link}"
            )
            await notes_channel.send(alert)

    except Exception as e:
        print(f"Anomaly check error: {e}")


async def _do_finalise_submission(interaction, original_message, prompt_msg, selected_class, selected_weapon, selected_map, faction, takedowns, kills, deaths, vip, score_over_20k, vision_data=None):
    # Guard: weapon or class is None means the form flow was incomplete (vision failed and user
    # bypassed selection somehow). Abort cleanly rather than logging a None entry to the sheet.
    if not selected_weapon or not selected_class:
        print(f"[FINALISE] Missing weapon/class — routing back to picker for {interaction.user.display_name}")
        try:
            vd = vision_data or {}
            all_classes = sorted([c for c in CLASS_WEAPON_MAP.keys() if c not in ["Longbowman", "Crossbowman", "Skirmisher"]] + ["Archer"])
            if selected_class and not selected_weapon:
                # Have class, need weapon
                weapons = get_all_weapons_for_class(selected_class)
                view = WeaponSelectView(original_message, prompt_msg, selected_class, weapons, vision_data=vd)
                await interaction.edit_original_response(
                    content=f"Class: `{selected_class}` — which weapon were you using?",
                    view=view
                )
            else:
                # Need class (and possibly weapon)
                view = ClassSelectView(original_message, prompt_msg, "all", all_classes, vision_data=vd)
                await interaction.edit_original_response(
                    content="Vision couldn't read your class — which were you playing?",
                    view=view
                )
        except Exception as e:
            print(f"[FINALISE] Picker reroute failed: {e}")
        return

    # Weapon/subclass sanity: a free-text caption can pair a weapon with a subclass that
    # can't wield it (e.g. "warhammer officer" — Warhammer is Guardian-only). The
    # constrained pickers can't produce this; the caption parser can. Auto-correct to the
    # weapon's sole owning subclass so class marks and the registry card stay honest.
    try:
        from utils.validation import reconcile_weapon_subclass as _recon_ws
        _fixed_cls, _was_cls = _recon_ws(selected_weapon, selected_class, CLASS_WEAPON_MAP,
                                         subclass_parent=getattr(config, 'SUBCLASS_PARENT', None))
        if _was_cls:
            print(f"[FINALISE] Corrected impossible pair {selected_weapon}/{_was_cls} -> {_fixed_cls}")
            selected_class = _fixed_cls
            if vision_data is not None:
                vision_data['subclass'] = _fixed_cls
            try:
                _ncid = getattr(config, 'NERVE_CENTER_CHANNEL_ID', None)
                if _ncid:
                    _nc = original_message.guild.get_channel(_ncid) \
                        or await original_message.guild.fetch_channel(_ncid)
                    if _nc:
                        await _nc.send(
                            f"🛡️ Corrected an impossible weapon/class pair on "
                            f"{interaction.user.display_name}'s run: {selected_weapon} was tagged "
                            f"`{_was_cls}` (that class can't wield it) → logged as `{_fixed_cls}`.")
            except Exception as _nce:
                print(f"[FINALISE] pair-correction nerve alert failed: {_nce}")
    except Exception as _rce:
        print(f"[FINALISE] weapon/subclass reconcile error: {_rce}")

    # Impossible-data guard: reject a run whose (map, faction) pair can't exist
    # in-game — e.g. Agatha on Askandir, which is a Mason/Tenosia map. This is
    # deliberately narrow: it fires ONLY on a contradiction, never on incomplete
    # data. A blank faction (one side of the scoreboard), missing lobby totals,
    # etc. all pass. On a real contradiction the scorecard was misread or faked,
    # so we don't log it — we ask for a resubmit and offer a one-tap manager flag.
    # Takedown-minimum gate: runs under the bar aren't tracked (spam / low games).
    # True Pacifist runs (0 kills, <=10 TD) are exempt — they have their own board.
    from utils.validation import below_takedown_minimum as _below_min
    _min_td = getattr(config, 'MIN_SUBMISSION_TAKEDOWNS', 100)
    if _below_min(takedowns, kills, _min_td):
        try:
            await interaction.edit_original_response(
                content=(f"⛔ That run is under the **{_min_td}-takedown minimum** "
                         f"({takedowns} TD). The boards only track {_min_td}+ TD games, so "
                         f"nothing was logged. (Pacifist runs are the one exception.)"),
                embed=None, view=None)
        except Exception as _e_mtd:
            print(f"[REJECT] min-TD notice failed: {_e_mtd}")
        try:
            _ncm = original_message.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                   or await original_message.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if _ncm:
                _rl3 = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
                await _ncm.send(f"⛔ **Under-{_min_td}-TD submission blocked — {interaction.user.display_name}**: "
                                f"{takedowns} TD ({selected_weapon}, {selected_map}/{faction})\n{_rl3}")
        except Exception as _e_ncm:
            print(f"[REJECT] min-TD nerve trail failed: {_e_ncm}")
        return

    _reject_reason = impossible_submission_reason(selected_map, faction, config.MAP_FACTIONS)
    if _reject_reason:
        try:
            _rlink = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
            await interaction.edit_original_response(
                content=(f"⛔ Hold on — that scorecard has data that can't be right: "
                         f"**{_reject_reason}**\n"
                         f"Nothing was logged. Please double-check the map/team and resubmit. "
                         f"If you're sure it's correct, use the button to flag a manager."),
                embed=None,
                view=RejectedSubmissionView(interaction.user, _reject_reason, _rlink),
            )
        except Exception as _e_rej:
            print(f"[REJECT] rejection notice failed: {_e_rej}")
        # Nerve-centre trail so mods see rejections even if the submitter walks away.
        try:
            _ncr = original_message.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                   or await original_message.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if _ncr:
                _rl2 = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
                await _ncr.send(f"⛔ **Submission rejected — {interaction.user.display_name}**: "
                                f"{_reject_reason} ({selected_weapon}, {selected_map}/{faction})\n{_rl2}")
        except Exception as _e_ncr:
            print(f"[REJECT] nerve trail failed: {_e_ncr}")
        return

    # Cross-cog lazy imports to avoid circular dependencies at module load
    from cogs.leaderboards import update_leaderboards, update_leaderboard_index, build_ledger_entrance, refresh_hundred_handed_board as _refresh_hundred_handed_board
    from cogs.bounty import update_bounty, get_active_bounty, check_bounty_completion
    from cogs.registry import (
        create_or_update_registry_card,
        calculate_weapon_marks_for_player,
        update_butlers_archive_row,
        get_weapon_rank,
    )
    from cogs.favourites import calculate_butler_stats, update_title_roles, build_favourites_embed
    feats = []
    # If the player corrected the numbers, find the row they meant: it may be on the other
    # team, and the name and score read belong to whoever was picked by mistake.
    _own_name = (vision_data or {}).get('name')
    if vision_data:
        try:
            _own_name = _sides.fix_vision(vision_data, takedowns, kills)
        except Exception as _sfe:
            print(f"[SIDES] could not check the row: {_sfe!r}")
    _score = (vision_data or {}).get('score')
    if not isinstance(_score, int):
        _score = None
    is_triple = is_triple_run(kills, takedowns, _score, confirmed=score_over_20k)
    # Flag to nerve centre when a Triple was self-confirmed (manual "20k+?" -> yes) but the
    # scorecard vision read a score UNDER 20k — a possible inflated claim worth a look.
    if (score_over_20k and _score is not None and _score < 20000
            and takedowns >= 150 and kills >= 100):
        try:
            _nc = original_message.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                  or await original_message.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if _nc:
                _mlink = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
                await _nc.send(
                    f"\u26a0\ufe0f **Triple downgraded \u2014 {interaction.user.display_name}**\n"
                    f"Confirmed 20k+ manually, but the scorecard read **{_score:,}** (under 20k), "
                    f"so it was NOT counted as a Triple ({selected_weapon}, {takedowns} TD / {kills} K). "
                    f"Edit the run if the score was misread.\n{_mlink}"
                )
        except Exception as _e_tm:
            print(f"[TRIPLE] score-mismatch flag error: {_e_tm}")

    # Vision-correction feedback: log to nerve centre every field the submitter changed
    # away from what vision originally read. Shows where vision misfires (recurring field
    # misreads) and possible fakery (suspicious number bumps). Only fields vision actually
    # read are compared, so routine manual-fills of blanks don't spam.
    try:
        _vd = vision_data or {}
        _corr = []
        def _txt(label, vis, final):
            if vis is None:
                return
            vs = str(vis).strip()
            if vs and vs.lower() != str(final).strip().lower():
                _corr.append(f"{label} {vs}\u2192{final}")
        _txt("weapon", _vd.get('weapon'), selected_weapon)
        _txt("class", _vd.get('subclass'), selected_class)
        _txt("faction", _vd.get('faction'), faction)
        _txt("TD", _vd.get('takedowns'), takedowns)
        _txt("K", _vd.get('kills'), kills)
        _txt("D", _vd.get('deaths'), deaths)
        _vmap = (_vd.get('map') or '').strip()
        if _vmap:
            _vmap_norm = config.MAP_ALIASES.get(_vmap.lower(), _vmap)
            if selected_map and selected_map.lower() not in _vmap.lower() and _vmap_norm.lower() != selected_map.lower():
                _corr.append(f"map {_vmap}\u2192{selected_map}")
        if _corr:
            print(f"[VISION] correction: {interaction.user.display_name}: " + ", ".join(_corr))
            _ncc = original_message.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                   or await original_message.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if _ncc:
                _mlc = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
                await _ncc.send(f"\u270f\ufe0f **Vision corrections \u2014 {interaction.user.display_name}**: "
                                + ", ".join(_corr) + f"\n{_mlc}")
    except Exception as _e_corr:
        print(f"[CORRECTIONS] feedback log error: {_e_corr}")
    feats.extend(derive_stat_feats(kills, takedowns, deaths, selected_weapon, FEAT_WEAPONS, is_triple))

    # ── Instant acknowledgment ────────────────────────────────────────────────
    # Fire the stat-based reactions on the scorecard FIRST — before the blurb,
    # any DB write, and all leaderboard/card work — so the player gets immediate
    # feedback. These depend only on the stats already confirmed. safe_react is
    # defined here (outer scope) so the deferred result reactions can reuse it.
    async def safe_react(emoji):
        try:
            await original_message.add_reaction(emoji)
        except Exception as e:
            print(f"Reaction failed ({emoji}): {e}")

    # Every result reaction lands in ONE burst rather than trickling in. Some are
    # known immediately (flawless, triple) and some only after the DB write and
    # board lookups (high score, TUFF, bounty), so the early ones are held until
    # the late ones are decided, then all fire together. The cigar still goes out
    # first and on its own: it is the "received you" signal, not a result.
    _pending_reacts = []
    _react_tasks = []

    def react_later(emoji):
        if emoji and emoji not in _pending_reacts:
            _pending_reacts.append(emoji)

    def flush_reacts():
        if not _pending_reacts:
            return
        _batch = list(_pending_reacts)
        _pending_reacts.clear()
        # gather() schedules immediately and returns a future; do NOT wrap it in
        # create_task (that expects a coroutine and raises TypeError).
        _react_tasks.append(
            asyncio.gather(*(safe_react(e) for e in _batch), return_exceptions=True))

    await safe_react("<:cigar:1444893851427803298>")
    _rest_reacts = []
    if deaths == 0 and takedowns > 0 and not (kills == 0 and takedowns <= 10):
        _rest_reacts.append("<a:flawless:1360358300834599062>")
    if is_triple:
        _rest_reacts.append("<a:triple:1365532698260668466>")
    if kills >= 100:
        _rest_reacts.append("<a:100kill:1361412390339608686>")
    if takedowns >= 200:
        _rest_reacts.append("<a:200tkd:1363648828414230538>")
    if takedowns >= 150 and deaths == 0:
        _rest_reacts.append("<a:predator:1366794896081555567>")
    for _e in _rest_reacts:
        react_later(_e)

    # High-lethality sticker: reply with the configured sticker when kills/TD is exceptional.
    try:
        if kills is not None and takedowns and takedowns > 0 and \
           (kills / takedowns * 100) >= getattr(config, 'LETHALITY_STICKER_THRESHOLD', 60):
            _sname = getattr(config, 'LETHALITY_STICKER_NAME', '') or ''
            if _sname:
                _sg = original_message.guild
                _stk = discord.utils.get(_sg.stickers, name=_sname)
                if _stk is None:
                    try:
                        _stk = discord.utils.get(await _sg.fetch_stickers(), name=_sname)
                    except Exception:
                        _stk = None
                if _stk:
                    await original_message.reply(stickers=[_stk], mention_author=False)
    except Exception as _e_stk:
        print(f"[STICKER] high-lethality sticker error: {_e_stk}")

    # "Died a lot" sticker: reply when a run's deaths reach the configured threshold.
    try:
        if deaths is not None and deaths >= getattr(config, 'DEATHS_STICKER_THRESHOLD', 30):
            _dname = getattr(config, 'DEATHS_STICKER_NAME', '') or ''
            if _dname:
                _dg = original_message.guild
                _dstk = discord.utils.get(_dg.stickers, name=_dname)
                if _dstk is None:
                    try:
                        _dstk = discord.utils.get(await _dg.fetch_stickers(), name=_dname)
                    except Exception:
                        _dstk = None
                if _dstk:
                    await original_message.reply(stickers=[_dstk], mention_author=False)
    except Exception as _e_dstk:
        print(f"[STICKER] high-deaths sticker error: {_e_dstk}")

    # Flawless sticker: reply on a no-death run (same condition as the Flawless feat —
    # zero deaths, a real combat run, not a pacifist objective run).
    try:
        if deaths == 0 and takedowns > 0 and not (kills == 0 and takedowns <= 10):
            _fname = getattr(config, 'FLAWLESS_STICKER_NAME', '') or ''
            if _fname:
                _fg = original_message.guild
                _fstk = discord.utils.get(_fg.stickers, name=_fname)
                if _fstk is None:
                    try:
                        _fstk = discord.utils.get(await _fg.fetch_stickers(), name=_fname)
                    except Exception:
                        _fstk = None
                if _fstk:
                    await original_message.reply(stickers=[_fstk], mention_author=False)
    except Exception as _e_fstk:
        print(f"[STICKER] flawless sticker error: {_e_fstk}")

    # Clear the "Scorecard detected" prompt in the background (never blocks).
    async def _cleanup_prompt():
        try:
            await asyncio.sleep(1)
            await prompt_msg.delete()
        except (discord.NotFound, AttributeError):
            pass
        except Exception as _pe:
            print(f"Prompt delete error: {_pe}")
    if prompt_msg:
        asyncio.create_task(_cleanup_prompt())

    vip_str = "Yes" if vip else "No"
    is_ranged = bool(selected_class and selected_class.startswith("Marksman"))

    caption = original_message.content.strip() if original_message.content else ""

    # Tag resubmissions so they're excluded from weekly stats. Accept common
    # short forms as whole words: resubmit, resub, resubmission, re-sub, re-submit.
    if re.search(r'\bre[-\s]?sub(mit|mission)?\b', caption.lower()):
        feats.append("Resubmit")

    feats_str = ", ".join(feats) if feats else None

    # Compute lobby context from vision team data
    vd = vision_data or {}
    lobby_rank = None
    lobby_size = None
    kills_rank = None
    lobby_line = None

    # Upper bound 600: vision sometimes reads the SCORE column (4-5 digit values)
    # into these arrays; no single-game TD or kill count gets near 600, so bigger
    # values are column bleed and would poison team rank and the TUFF gap.
    _TDMAX = 600
    _team_td = [s for s in vd.get('team_scores', []) if isinstance(s, int) and 0 < s <= _TDMAX]
    # Vision sometimes folds the submitter's OWN row into team_scores. Drop one instance
    # of the submitter's own takedowns so a self-value can't skew team rank, teammate
    # averages, or the TUFF gap (kills - best teammate TD).
    if isinstance(takedowns, int) and takedowns in _team_td:
        _team_td.remove(takedowns)

    def _strip_bleed_spikes(vals, label=""):
        # Column bleed: vision reads a SCORE-column value (e.g. a bottom player's
        # "300") as a takedown. A real bleed is an ISOLATED spike — far above even
        # the next-highest player. Drop the top value only if it exceeds the
        # next-highest by more than 2.5x AND clears 200 (no legit single-game TD
        # sits that high while the runner-up is <2/5 of it). Compare to the NEXT
        # value, NOT the median: scoreboards are right-skewed (a few 80-140 stars,
        # many 0-30 players), so a median comparison flags legit clustered stars as
        # spikes — which invented false TUFFs (C10H15N's 90/88/85 were real).
        vals = sorted(vals, reverse=True)
        while len(vals) >= 2 and vals[0] > 200 and vals[0] > 2.5 * vals[1]:
            _bad = vals.pop(0)
            print(f"[VISION] Dropped {label} bleed spike {_bad} (next-highest {vals[0]})")
        return vals
    _team_td = _strip_bleed_spikes(_team_td, "team_td")
    _team_k  = [k for k in vd.get('team_kills',  []) if isinstance(k, int) and 0 < k <= _TDMAX]
    _enemy_td = [s for s in vd.get('enemy_scores', []) if isinstance(s, int) and 0 < s <= _TDMAX]
    _enemy_k  = [k for k in vd.get('enemy_kills',  []) if isinstance(k, int) and 0 < k <= _TDMAX]
    _all_td = _team_td + _enemy_td
    _all_k  = _team_k  + _enemy_k

    # Assign the team/enemy banner totals from the CONFIRMED faction, not the model's
    # own-vs-other guess: vision confuses left/right with own-team when the submitter
    # is on the right, which swapped the totals and flipped a dominant lobby into
    # 'Outmatched' (and skewed Kill Share). faction_kills maps each banner label to its
    # total; the submitter's faction picks which is theirs. Only when it cleanly holds
    # the two match factions; else keep the model's team_total_kills/enemy_total_kills.
    _fk = vd.get('faction_kills') or {}
    if isinstance(_fk, dict) and faction:
        _fkn = {str(_k).strip().lower(): _v for _k, _v in _fk.items()
                if isinstance(_v, int) and _v > 0}
        _mine = _fkn.get(str(faction).strip().lower())
        _others = [_v for _k, _v in _fkn.items() if _k != str(faction).strip().lower()]
        if _mine is not None and len(_others) == 1:
            vd['team_total_kills'] = _mine
            vd['enemy_total_kills'] = _others[0]
    # Team total kills = denominator for Warlord/Kill Share. Prefer the faction's
    # TOTAL kill count read off the top of the scoreboard (robust, and it includes
    # players who left mid-match); fall back to summing the visible teammate rows.
    _vd_team_total = vd.get('team_total_kills')
    if isinstance(_vd_team_total, int) and _vd_team_total > 0:
        total_team_kills = _vd_team_total
    elif _team_k and kills:
        total_team_kills = kills + sum(_team_k)
    else:
        total_team_kills = None
    # Sanity guard: a player's kills and takedowns are both subsets of their
    # team's total kills, so a total below either means the faction banner was
    # cropped or misread (this produced a 171% Kill Share / 368% Warlord blurb).
    # Try the visible-row sum instead; if that's also below the floor, drop the
    # team-share stats for this run rather than post impossible numbers.
    _stat_floor = max(kills or 0, takedowns or 0)
    if total_team_kills is not None and total_team_kills < _stat_floor:
        _row_sum = (kills + sum(_team_k)) if (_team_k and kills) else None
        total_team_kills = _row_sum if (_row_sum and _row_sum >= _stat_floor) else None
        print(f"[TEAMSTATS] banner total below player stats — "
              f"{'using row sum' if total_team_kills else 'dropping team shares'} "
              f"(kills={kills}, td={takedowns})")

    blurb_parts = []

    # --- Team rank (tracked for storage) ---
    if _team_td:
        team_rank = sum(1 for s in _team_td if s >= takedowns) + 1
        team_size = len(_team_td) + 1

    # --- Warlord (takedowns / team total kills) + Kill Share (kills / team total kills), this game ---
    if total_team_kills and kills and takedowns and takedowns > 0:
        _warlord_g = round(takedowns / total_team_kills * 100, 1)
        _exec_g = round(kills / total_team_kills * 100, 1)
        blurb_parts.append(f"<a:mostlethal:1520490418817601658> {_exec_g}% Kill Share")
        blurb_parts.append(f"<:warlord:1520490364039860347> {_warlord_g}% Warlord")
        # A thin team inflates the two shares above (smaller team-kills denominator), so a
        # game below the season team-size floor is EXCLUDED from the season Kill Share /
        # Warlord / Dominance ratings. Surface that here so the lobby context is visible and
        # the exclusion isn't a mystery. Same team size the season gate reads (len(_team_td)+1,
        # stored as team_size). Volume stats, marks, and boards are unaffected.
        _min_team_b = max(0, int(getattr(config, 'SEASON_RATE_MIN_TEAM_SIZE', 5)))
        _team_sz_b = (len(_team_td) + 1) if _team_td else None
        if _min_team_b > 1 and _team_sz_b is not None and _team_sz_b < _min_team_b:
            blurb_parts.append(
                f"\N{WARNING SIGN} Small lobby ({_team_sz_b}-player team): doesn't count toward "
                f"season Kill Share / Warlord")

    # --- Lethality (kills / takedowns) — kill conversion, this game (own emoji: Kill Share took the red skull) ---
    # Pacifist runs are support play: a 0.0% Lethality line is noise, not a stat
    # Weapon-charge intensity: None = no icon (pacifist / no-lethality run),
    # otherwise a value in [0, 1] that tints the weapon silhouette grey -> red by
    # how far above the weapon average the run's lethality sits (red = lethal,
    # matching the blood motif). At or below par it stays neutral grey, so every
    # real lethality run gets at least the grey icon and the thumbnail is never blank.
    _leth_green_t = None
    if (kills is not None and takedowns and takedowns > 0
            and not (kills == 0 and takedowns <= 10)):
        _leth_g = round(kills / takedowns * 100, 1)
        _leth_line = f"🩸 {_leth_g}% Lethality"
        _leth_green_t = 0.0   # neutral grey baseline; signed below once we have a percentile
        # Weapon-relative context: where this run ranks among all runs with the
        # same weapon. The icon colours grey -> red by percentile (above average);
        # the "top X%" TEXT is reserved for genuinely strong runs (top 40%).
        # Thin-sample weapons and Hybrid return None, so they stay neutral grey.
        try:
            _frac, _fn = await _db.get_weapon_lethality_percentile(selected_weapon, _leth_g)
            if _frac is not None:
                _leth_green_t = max(0.0, min(1.0, (_frac - 0.5) * 2))  # grey at/below median, red above
                if _frac >= 0.60:
                    _top = max(1, round((1 - _frac) * 100))
                    _leth_line += f"  ·  top {_top}% on {selected_weapon}"
        except Exception as _le:
            print(f"[LETHALITY] percentile lookup failed: {_le}")
        blurb_parts.append(_leth_line)

    # --- Lobby tilt: difficulty marker from the two banner totals ---
    # The raw kill gap between the teams, signed from the player's own side.
    # Graded the same for attack and defence (no role correction): Chiv is
    # imbalanced by design, so we show the honest gap. The label + valor come
    # off the band. utils/tilt.py is the single source both this and the mark
    # calc read. (adjusted() is kept as a 0-baseline pass-through for now.)
    _tilt = None            # raw kill-gap %, shown in the blurb
    _tilt_band = None       # adjusted band dict: name / emoji / marks / tag
    _ett = vd.get('enemy_total_kills')
    _raw = _tilt_mod.raw_tilt(_vd_team_total, _ett)
    if _raw is not None:
        _tilt = _raw
        _orient = _tilt_mod.orientation(selected_map, faction)      # as confirmed, not as read
        _adj = _tilt_mod.adjusted(_raw, selected_map, faction)
        _tilt_band = _tilt_mod.band(_adj)
        _osfx = {'Attack': ' · atk', 'Defense': ' · def'}.get(_orient, '')
        blurb_parts.append(f"{_tilt_band['emoji']} {_tilt_band['name']} lobby ({_tilt:+d}%{_osfx})")
        # Difficulty valor: the hard tail earns tiered marks (Slightly Uphill +1,
        # Outmatched +2, Brutal +3), tagged on the feats column so the mark math
        # and edits see it. Pacifist-ish runs (0 K / <=10 TD) earn nothing.
        _dtag = _tilt_band.get('tag')
        if _dtag and _tilt_band['marks'] > 0 and not (kills == 0 and takedowns <= 10):
            feats.append(_dtag)
            feats_str = ", ".join(feats) if feats else None

    # Tilt reaction/sticker: mock the stomp (a receiving-end valor react was
    # considered and parked — see the 2026-07-15 idea thread if it resurfaces)
    try:
        _tilt_sticker = None
        if _tilt_band is not None and _tilt_band['name'] == 'Training Grounds':
            await safe_react('🍼')
            _tilt_sticker = getattr(config, 'STOMP_STICKER_NAME', '') or ''
        if _tilt_sticker:
            _tg = original_message.guild
            _tstk = discord.utils.get(_tg.stickers, name=_tilt_sticker)
            if _tstk is None:
                try:
                    _tstk = discord.utils.get(await _tg.fetch_stickers(), name=_tilt_sticker)
                except Exception:
                    _tstk = None
            if _tstk:
                await original_message.reply(stickers=[_tstk], mention_author=False)
    except Exception as _e_tilt:
        print(f"[TILT] lobby-tilt react/sticker error: {_e_tilt}")


    # --- Lobby TD rank (tracked for stats, not shown in blurb) ---
    if _all_td:
        lobby_size = len(_all_td) + 1
        lobby_rank = sum(1 for s in _all_td if s >= takedowns) + 1

    # --- Kills rank (for storage) ---
    if _all_k and kills:
        kills_rank = sum(1 for k in _all_k if k >= kills) + 1

    # --- Team rank + team score ratio (for Warlord metric) ---
    _team_rank_val = None
    _team_size_val = None
    _total_lobby_kills = None
    _team_score_ratio = None
    _team_kill_share = None
    _team_td_share = None
    if _team_td:
        _team_rank_val = sum(1 for s in _team_td if s >= takedowns) + 1
        _team_size_val = len(_team_td) + 1
        avg_teammate = sum(_team_td) / len(_team_td) if _team_td else None
        if avg_teammate and avg_teammate > 0:
            _team_score_ratio = takedowns / avg_teammate
        total_team_td = takedowns + sum(_team_td)
        if total_team_td > 0:
            _team_td_share = round(takedowns / total_team_td * 100, 1)
    if _all_k:
        _total_lobby_kills = (kills or 0) + sum(_all_k)
    # Your kills are PART of the team total, so team_total >= your kills always holds.
    # A smaller team total means vision misread it (cropped card) -> the share would be
    # >100% and warlord would explode; leave it None rather than store garbage.
    if total_team_kills and kills and total_team_kills >= kills:
        _team_kill_share = round(kills / total_team_kills * 100, 1)

    # TUFF: gap between player kills and best teammate's takedowns (kills - best_teammate_TD).
    # Documented rule (challenge-rules embed): "you score TUFF when your kills beat your
    # best teammate's takedowns" — the board tracks the +N margin.
    # Best teammate takedown = the max of the cleaned teammate-TD array AND the vision's
    # DEDICATED single-value read (`best_teammate_takedown`). A dense 30-row T column
    # loses individual rows to OCR, so the array's max sometimes misses the true highest
    # (the false-TUFF bug); the dedicated field is a focused "find the biggest T on this
    # side" read that catches it. Taking the MAX of both means a miss in either source
    # can't hand out a false TUFF — it errs toward NOT awarding one.
    _bt_candidates = list(_team_td)
    _bt_vision = vd.get('best_teammate_takedown')
    if isinstance(_bt_vision, int) and 0 < _bt_vision <= _TDMAX and _bt_vision != takedowns:
        _bt_candidates.append(_bt_vision)
    _second_place_td = max(_bt_candidates) if _bt_candidates else None
    # Log the computation so TUFF outcomes are visible in the logs — board updates
    # themselves aren't logged, which made "is TUFF working?" impossible to answer.
    if _second_place_td is not None and kills is not None:
        _tuff_gap = kills - _second_place_td
        print(f"[TUFF] {interaction.user.display_name}: kills={kills} "
              f"best_teammate_td={_second_place_td} gap={_tuff_gap:+d} "
              f"-> {'QUALIFIES (+' + str(_tuff_gap) + ')' if _tuff_gap > 0 else 'no TUFF'}")
    else:
        print(f"[TUFF] {interaction.user.display_name}: no teammate TDs read from vision "
              f"(team_td rows={len(_team_td)}) — TUFF cannot be computed")

    # TUFF Kill Gap: your kills minus your BEST TEAMMATE'S KILLS (the kills cousin of
    # TUFF, which uses best-teammate TD). Vision returns per-player teammate kills in
    # `team_kills` -> _team_k. Vision sometimes folds the submitter's OWN row into that
    # array, so drop one instance of our own kills before taking the max, exactly as the
    # TUFF path does for team TDs — otherwise our own value could BE the max and null the
    # gap. Display-only for now (blurb + log); erring toward NOT showing a gap on a thin
    # or unreadable read, same bias as TUFF.
    _tk_for_gap = list(_team_k)
    if isinstance(kills, int) and kills in _tk_for_gap:
        _tk_for_gap.remove(kills)
    _best_teammate_kill = max(_tk_for_gap) if _tk_for_gap else None
    _kill_gap = None
    if _best_teammate_kill is not None and isinstance(kills, int):
        _kill_gap = kills - _best_teammate_kill
        print(f"[KILLGAP] {interaction.user.display_name}: kills={kills} "
              f"best_teammate_kill={_best_teammate_kill} gap={_kill_gap:+d} "
              f"-> {'QUALIFIES (+' + str(_kill_gap) + ')' if _kill_gap > 0 else 'no gap'}")
    else:
        print(f"[KILLGAP] {interaction.user.display_name}: no teammate kills read from vision "
              f"(team_k rows={len(_team_k)}) — kill gap cannot be computed")

    # Visibility: vision read the faction banners but returned no roster rows,
    # so team rank and TUFF can't be computed for this run. Flag it so a mod can
    # check the scoreboard and add a missed TUFF with /add_board_score.
    # (Brittany's +6 TUFF was silently skipped this way, 2026-07-13.)
    if not _team_td and isinstance(vd.get('team_total_kills'), int):
        try:
            _ncr = original_message.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                   or await original_message.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if _ncr:
                _mlr = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"
                await _ncr.send(
                    f"👓 **No teammate takedowns read** on {interaction.user.display_name}'s run "
                    f"({takedowns} TD / {kills} K). Team rank and TUFF not computed — check the "
                    f"scorecard for a missed TUFF (kills vs best teammate TD).\n{_mlr}")
        except Exception as _e_nr:
            print(f"[TEAMSTATS] roster-skip flag error: {_e_nr}")

    # --- CHIVGAMI: is this exact TD/K/D statline brand-new to the server? (QBgami-style) ---
    # One tasteful line, and only on a genuinely new line (or a RARE statline "twin"); never
    # on ordinary repeats, so it can't spam. Resubmits/unlisted don't mint a chivgami.
    if 'Resubmit' not in feats and 'Unlisted' not in feats:
        try:
            _cg_n, _cg_name, _cg_ts = await _db.statline_occurrences(takedowns, kills, deaths)
            _cg_line = _chivgami_blurb_line(takedowns, kills, deaths, _cg_n, _cg_name, _cg_ts)
            if _cg_line:
                blurb_parts.append(_cg_line)
        except Exception as _cge:
            print(f"[CHIVGAMI] statline check failed: {_cge}")

    if blurb_parts:
        # One stat per line (Kill Share / Warlord / Lethality / lobby marker) —
        # the old dot-joined single line crowded once the tilt marker landed
        lobby_line = "\n".join(f"*{p}*" for p in blurb_parts)

    from cogs.registry import get_registry_thread_id as _grt
    _player_row = await _db.get_player(str(interaction.user.id))
    try:
        _thread_id = await _grt(str(interaction.user.id))
    except Exception:
        _thread_id = None
    if not _thread_id and _player_row and len(_player_row) > 2 and _player_row[2]:
        _thread_id = _player_row[2]
    _guild_id = interaction.guild.id
    _name_display = (
        f"[{md_safe(interaction.user.display_name)}](https://discord.com/channels/{_guild_id}/{_thread_id})"
        if _thread_id else f"`{interaction.user.display_name}`"
    )

    _pac_run = (kills == 0 and takedowns <= 10)
    _score_suffix = f"  ·  {_score:,} score" if (_pac_run and isinstance(_score, int) and _score > 0) else ""
    # "Run Submitted" header lives in the embed TITLE now, not the description
    _crest = _faction_crest(interaction.client, faction)
    _crest_pre = f"{_crest} " if _crest else ""
    # Lifetime run totals shown beside BOTH the weapon and the class (consistent
    # format), so a player who likes to count their submissions sees the tally
    # automatically. Counted PRE-insert, so +1 for this run; a Resubmit re-upload
    # adds nothing and shows the plain names.
    _wpn_lbl, _cls_lbl = selected_weapon, selected_class
    _wc = _cc = 0
    try:
        _wc, _cc = await _db.get_player_weapon_class_counts(
            interaction.user.id, selected_weapon, selected_class)
        if 'Resubmit' not in feats:
            _wpn_lbl = f"{selected_weapon} ({_wc + 1})"
            _cls_lbl = f"{selected_class} ({_cc + 1})"
    except Exception as _wne:
        print(f"[BLURB] run-total tally failed: {_wne}")
    # Personal-best flags: does this run beat the player's prior best TD / kills on
    # this weapon? Only when they already have runs on it (a first run isn't a "PB")
    # and it isn't a resubmit. Best-effort.
    _pb_bits = []
    try:
        if 'Resubmit' not in feats and _wc >= 1:
            _best_td, _best_k = await _db.get_player_weapon_bests(interaction.user.id, selected_weapon)
            if isinstance(takedowns, int) and takedowns > _best_td:
                _pb_bits.append(f"{takedowns} TD (Prev. {_best_td})")
            if isinstance(kills, int) and kills > _best_k:
                _pb_bits.append(f"{kills} K (Prev. {_best_k})")
    except Exception as _pbe:
        print(f"[BLURB] PB check failed: {_pbe}")
    summary = (
        f"│ {_name_display}\n"
        f"│ {_wpn_lbl} • {_cls_lbl}\n"
        f"│ {_crest_pre}{selected_map} / {faction}\n"
        f"│ {takedowns} TD / {kills} K / {deaths} D{_score_suffix}\n"
        f"│ VIP: {vip_str}"
    )
    if feats_str:
        summary += f"\n│ {feats_str}"
    if _pb_bits:
        summary += f"\n│ {selected_weapon} PB: " + " · ".join(_pb_bits)
    if caption:
        summary += f"\n│ *{caption}*"
    if lobby_line:
        summary += f"\n\n{lobby_line}"

    # Pacifist board thread (for hyperlinking the "lands on the Pacifist board" line)
    _pac_board_link = None
    try:
        from cogs.leaderboards import _get_lb_records as _lb_gr, _board_jump_path as _bjp3
        for _r in await _lb_gr():
            if _r.get('Leaderboard Name') == 'Pacifist' and _r.get('Thread ID'):
                _pac_board_link = f"https://discord.com/channels/{original_message.guild.id}/{_bjp3(_r)}"
                break
    except Exception as _pbe:
        _pac_board_link = None

    # Build marks breakdown. A pacifist run (0 TD / 0 K) earns no weapon mark.
    _is_pacifist = (kills == 0 and takedowns <= 10)
    _is_hybrid = (str(selected_weapon).strip() == "Hybrid")
    marks_earned = 0 if (_is_pacifist or _is_hybrid) else 1
    marks_lines = [] if (_is_pacifist or _is_hybrid) else ["<:cigar:1444893851427803298> *+1 Submission*"]
    if '200 Takedowns' in feats:
        marks_earned += 1
        marks_lines.append(f"*<a:200tkd:1363648828414230538> +1*")
    if '100 Kills' in feats:
        marks_earned += 1
        marks_lines.append(f"*<a:100kill:1361412390339608686> +1*")
    if 'Triple' in feats:
        marks_earned += 1
        marks_lines.append(f"*<a:triple:1365532698260668466> +1 Triple*")
    _tm, _tem, _tnm = tilt_mark(feats, config.TILT_BANDS)
    _valor_mark = _tm or 0  # snapshot: _tm is REUSED for the TUFF margin later (line ~3356)
    if _tm:
        marks_earned += _tm
        marks_lines.append(f"*{_tem} +{_tm} {_tnm} lobby*")
    if _is_hybrid:
        marks_summary = ("\n\n🔀 **Hybrid run** — a weapon-swap game. No weapon marks, "
                         "but it lands on the **Hybrid** board (ranked by takedowns).")
    elif _is_pacifist and marks_earned == 0:
        _pb = f"[Pacifist board]({_pac_board_link})" if _pac_board_link else "Pacifist board"
        if isinstance(_score, int) and _score > 0:
            # Score present -> it actually ranks. Show the points so the placement is
            # visible (the Pacifist board ranks on score, which is otherwise invisible).
            marks_summary = (f"\n\n<a:passive:1365531248268673086> **Pacifist run** on {selected_weapon} — "
                             f"**+1** feat of legend (no weapon marks), and it lands on the {_pb} "
                             f"with **{_score:,}** points.")
        else:
            # No score read. The Pacifist board ranks ONLY on scoreboard points, so this
            # run can't place until a score is supplied. Tell the truth and point to the
            # fix (the Edit modal now has a Score field) instead of claiming it landed.
            marks_summary = (f"\n\n<a:passive:1365531248268673086> **Pacifist run** on {selected_weapon} — "
                             f"**+1** feat of legend (no weapon marks). The {_pb} ranks by scoreboard "
                             f"points and I couldn't read a score on this one, so it can't rank yet — "
                             f"hit **Edit** and add the score to place it.")
    else:
        # Cross-class weapon mark total. Shared weapons (Greatsword, Messer, ...) are
        # tracked PER CLASS, so the per-class card number undersells the weapon — e.g.
        # 2 marks on Officer + 2 on Devastator reads as two "2/5" entries, not "4".
        # Show the combined lifetime tally here so the real weapon total is visible,
        # while the per-class cards stay as-is. Computed pre-insert (this run isn't in
        # the DB yet), so add this run's marks_earned. Suppressed on a first-ever run.
        _tot_suffix = ""
        try:
            _cw_tot = config.canonical_weapon(selected_weapon)
            _all_wm = await calculate_weapon_marks_for_player(interaction.user.id)
            _wpn_total_marks = marks_earned + sum(
                v for k, v in _all_wm.items()
                if k == _cw_tot or (isinstance(k, tuple) and k[0] == _cw_tot))
            if _wpn_total_marks != marks_earned:
                _tot_suffix = f" ({_wpn_total_marks} total)"
        except Exception as _wtm_e:
            print(f"[BLURB] weapon-total marks calc failed: {_wtm_e}")
        marks_summary = f"\n\n**{marks_earned} Mark{'s' if marks_earned != 1 else ''}** on {selected_weapon}{_tot_suffix}\n" + "\n".join(marks_lines)
    # TUFF (hard carry): kills beat your best teammate's takedowns -> show the margin on the blurb.
    if kills is not None and _second_place_td is not None and kills > _second_place_td:
        # Drop the margin number on thin TUFFs (+1/+2): next to "+1 Submission" /
        # "+1 High Score" in the awards list the small "+N" reads like a mark count.
        _tm = kills - _second_place_td
        marks_summary += "\n<a:TUFF2:1520779243879927898> **TUFF**" + (f" +{_tm}" if _tm > 2 else "")
    # TUFF Kill Gap (display-only probe): kills beat your best teammate's KILLS -> show the
    # margin so we can validate the number against real scoreboards before building its board.
    if _kill_gap is not None and _kill_gap > 0:
        marks_summary += f"\n<a:TUFF2:1520779243879927898> **Kill Gap** +{_kill_gap}"
    if "Flawless" in feats:
        marks_summary += "\n<a:flawless:1360358300834599062> **Flawless**"

    message_link = f"https://discord.com/channels/{original_message.guild.id}/{original_message.channel.id}/{original_message.id}"

    try:
        await interaction.delete_original_response()
    except Exception:
        try:
            await interaction.edit_original_response(content="​", view=None)
        except Exception as _edit_err:
            print(f"[FINALISE] edit_original_response failed: {_edit_err}")

    # Delete the "Scorecard detected!" prompt message
    if prompt_msg:
        try:
            await prompt_msg.delete()
        except Exception:
            pass

    # Ensure a players row exists BEFORE anything writes to it. The archive-stats
    # write and IGN learning are plain UPDATEs (silent no-ops without a row), and
    # the Butler's "registered" check reads this table — players who joined after
    # the last /seed_players run were invisible to all three despite submitting.
    try:
        await upsert_player(interaction.user.id, interaction.user.display_name)
    except Exception as _e_up:
        print(f"[PLAYERS] ensure-row error: {_e_up}")

    # Log to Postgres first so we get the row id
    submission_row = None
    dup_weapon = None
    _save_error = None
    try:
        log_result = await _log_submission_retry(
            interaction.user.display_name,
            interaction.user.id,
            selected_weapon,
            selected_class,
            selected_map,
            faction,
            takedowns,
            kills,
            deaths,
            vip,
            feats,
            message_link,
            lobby_rank=lobby_rank,
            lobby_size=lobby_size,
            kills_rank=kills_rank,
            team_rank=_team_rank_val,
            team_size=_team_size_val,
            total_lobby_kills=_total_lobby_kills,
            team_score_ratio=_team_score_ratio,
            team_kill_share=_team_kill_share,
            team_td_share=_team_td_share,
            second_place_td=_second_place_td,
            score=_score,
            team_total_kills=_vd_team_total if isinstance(_vd_team_total, int) else None,
            enemy_total_kills=_ett if isinstance(_ett, int) else None,
            best_teammate_kill=_best_teammate_kill,
        )
        # log_submission returns (row_id, dup_weapon): row_id is the exact row index
        # it wrote to, or None if this was a dedup-skipped repeat — in which case
        # dup_weapon is the weapon already recorded on the matching original.
        submission_row, dup_weapon = log_result
        # Persist the parsed lobby roster (names read off the scoreboard) for the
        # roster-based nemesis/ally engine. Best-effort — never blocks a submission.
        if submission_row:
            try:
                _rost = _roster_from_vision(vd)
                if _rost:
                    await _db.save_submission_roster(submission_row, _rost)
            except Exception as _rerr:
                print(f"[ROSTER] save skipped: {_rerr}")
        is_new_player = False  # determined later from submission_count == 1

        # Auto-increment manual feat counts if already set for this player
        discord_id_str = str(interaction.user.id)
        if 'Triple' in feats:
            await _db.increment_manual_feat_count(discord_id_str, 'triple')
        else:
            if '100 Kills' in feats:
                await _db.increment_manual_feat_count(discord_id_str, '100 kills')
            if '200 Takedowns' in feats:
                await _db.increment_manual_feat_count(discord_id_str, '200 takedowns')

        # Hundred-Handed role is granted only by the 46-combo check in _bg_tasks
        # (subclass+weapon combos, same rule as the HH board).
    except Exception as e:
        is_new_player = False
        print(f"Submission save error: {e!r}")
        _save_error = e
    if submission_row is None and _save_error is not None:
        # Used to fall through to the duplicate path and vanish without a word.
        raise RuntimeError(f"run was not saved: {_save_error!r}")

    # Dedup: if this was a duplicate run, only re-check bounty if the weapon was
    # actually corrected from the original attempt (e.g. they picked the wrong
    # weapon the first time and resubmitted). An exact repeat — same stats, same
    # weapon, just double-posted by accident — must NOT increment bounty progress
    # again; it was unconditionally re-counting every accidental resubmission
    # before this, inflating the bounty's aggregate weapon totals. (2026-06-30.)
    if submission_row is None:
        weapon_changed = bool(dup_weapon) and dup_weapon.strip().lower() != (selected_weapon or '').strip().lower()
        if not is_ranged and weapon_changed:
            try:
                # RECONCILE to truth instead of a blind +1. The corrected run was NOT
                # inserted (submission_row is None) and the original row still carries the
                # OLD weapon, so an unconditional update_bounty(+1) on the new weapon was a
                # PHANTOM credit with no backing submission — it inflated progress and could
                # even trip a false completion + season GP. Top-up-to-truth credits only what
                # the submissions actually support. (To move credit to the corrected weapon,
                # a mod/player edits the original run, which reconciles both weapons.)
                from cogs.bounty import get_active_bounty, reconcile_bounty_progress
                _b = await get_active_bounty()
                if _b:
                    await reconcile_bounty_progress(
                        interaction.guild, _b, interaction.user.id, interaction.user.display_name)
                print(f"[BOUNTY/DEDUP] reconciled to truth (resubmit corrected {dup_weapon} -> {selected_weapon})")
            except Exception as e:
                nerve_log_error("Bounty dedup reconcile", e)
        print(f"[DEDUP] Duplicate submission fully skipped for {interaction.user.display_name}")
        return

    # Anomaly check — alert butlers-notes if stats look suspicious
    try:
        await check_submission_anomaly(
            interaction.guild,
            interaction.user.display_name,
            message_link,
            selected_weapon,
            selected_map,
            faction,
            takedowns,
            kills
        )
    except Exception as e:
        print(f"Anomaly check call error: {e}")

    # Post summary with Edit button
    edit_view = EditSubmissionView(
        original_message, interaction.user,
        submission_row, selected_weapon, selected_class,
        selected_map, faction, takedowns, kills, deaths, vip, feats, message_link,
        _second_place_td, _score, _best_teammate_kill
    )
    # Lethality weapon-charge: render the grey->green weapon, upload it ONCE to the
    # stash channel, and use that message's CDN url as the blurb thumbnail. No file
    # is attached to the blurb, so nothing can detach into a big standalone image
    # when the blurb is edited (attachment:// thumbnails don't survive edits).
    _leth_thumb = None
    try:
        _stash_id = getattr(config, 'LETHALITY_STASH_CHANNEL_ID', 0)
        if _leth_green_t is not None and _stash_id:
            # The neutral-grey silhouette is identical every time, so stash one per
            # weapon and reuse its URL rather than re-uploading it on every par run.
            # Tinted (red) runs vary by intensity, so they render fresh.
            _wkey = re.sub(r"[^a-z0-9]", "", (selected_weapon or "").lower())
            _leth_thumb = _GREY_CHARGE_URLS.get(_wkey) if _leth_green_t == 0.0 else None
            if not _leth_thumb:
                import utils.charts as _charts
                _lpng = await _charts.render_async(
                    _charts.render_lethality_charge, selected_weapon, intensity=_leth_green_t)
                if _lpng:
                    _stash_ch = (interaction.guild.get_channel(_stash_id)
                                 or await interaction.client.fetch_channel(_stash_id))
                    if _stash_ch:
                        _smsg = await _stash_ch.send(
                            file=discord.File(io.BytesIO(_lpng), filename="lethality.png"))
                        if _smsg.attachments:
                            _leth_thumb = _smsg.attachments[0].url
                            if _leth_green_t == 0.0 and _wkey:
                                _GREY_CHARGE_URLS[_wkey] = _leth_thumb
    except Exception as _lce:
        print(f"[LETHALITY] charge stash failed: {_lce}")
    _blurb = _blurb_embed(summary + marks_summary, thumb=_leth_thumb)
    try:
        summary_reply = await original_message.reply(
            embed=_blurb, mention_author=False, view=edit_view)
    except discord.HTTPException:
        # The original screenshot was deleted before finalise replied, so the reply
        # reference is dead (50035 Unknown message). Post the blurb WITHOUT a reference
        # so the run still lands and the Edit button still works, instead of crashing
        # the submission worker.
        summary_reply = await original_message.channel.send(embed=_blurb, view=edit_view)
    edit_view._message = summary_reply

    # The blurb below was edited up to five times in a row, each with its own
    # fetch+edit round-trip, so it visibly mutated several times and every site
    # had to re-fetch to avoid clobbering the previous one (see the comment on the
    # placement block). Hold one cached copy, mutate locally, commit twice at most.
    _blurb_state = {'desc': None, 'dirty': False}

    async def blurb_read():
        if _blurb_state['desc'] is None:
            try:
                _m = await summary_reply.channel.fetch_message(summary_reply.id)
                _blurb_state['desc'] = _blurb_desc(_m)
            except Exception:
                _blurb_state['desc'] = _blurb_desc(summary_reply)
        return _blurb_state['desc']

    def blurb_write(desc):
        _blurb_state['desc'] = desc
        _blurb_state['dirty'] = True

    async def blurb_commit():
        if not _blurb_state['dirty'] or _blurb_state['desc'] is None:
            return
        _blurb_state['dirty'] = False
        if summary_reply.id in _USER_EDITED_BLURBS:
            # The user has corrected this blurb; our cached copy is pre-edit. Their
            # edit is authoritative — don't overwrite it with stale background content.
            return
        try:
            await _blurb_edit(summary_reply, _blurb_state['desc'])
        except Exception as _bce:
            print(f"[BLURB] commit error: {_bce}")

    # Background tasks — run after confirmation is posted
    _guild = interaction.guild
    _user_id = interaction.user.id
    _user_name = interaction.user.display_name

    async def _bg_tasks():
        # is_new_player is (re)computed later in this task's milestone section, which
        # makes it a local — initialize it up front so the butler hooks below can
        # read it without an UnboundLocalError (regression from backgrounding).
        is_new_player = False
        _incomplete = False   # a core step failed: leave the run for cogs/recovery.py
        # Bounty credit starts now, on its own, instead of after the board work: waiting
        # on a busy board lock used to burn the 120s cap before the credit was given.
        _bounty_task = None
        if not is_ranged and "Resubmit" not in feats:
            _bounty_task = asyncio.create_task(asyncio.wait_for(update_bounty(
                interaction.guild, selected_weapon,
                interaction.user.display_name, interaction.user.id, takedowns), timeout=90))
            _bg_task_refs.add(_bounty_task)
            _bounty_task.add_done_callback(_bg_task_refs.discard)
        # weapon_hs — only if score qualifies for the weapon leaderboard (not VIP, not ranged)
        # and beats the player's own existing score on that board
        if not vip and not is_ranged:
            # Targeted, indexed read of just this weapon's board — not the whole
            # leaderboard table — so the board-dependent weapon_hs reaction lands
            # as quickly as possible.
            weapon_entries = await _db.get_leaderboard_by_board(selected_weapon)
            scores = sorted(
                [int(row[3]) for row in weapon_entries if len(row) > 3 and row[3]],
                reverse=True
            )
            qualifies_board = len(scores) < 10 or takedowns > scores[9]
            # Check if player already has a higher score on this board
            discord_id_str = str(interaction.user.id)
            player_existing = [
                int(row[3]) for row in weapon_entries
                if len(row) > 3 and row[3] and len(row) > 2 and row[2] == discord_id_str
            ]
            beats_personal_best = not player_existing or takedowns > max(player_existing)
            if (qualifies_board and beats_personal_best
                    and await _db.run_is_on_current_boards(message_link)):
                react_later("<:weapon_hs:1350656128635375698>")

        # Update leaderboards (skip for ranged submissions)
        any_updated = False
        placements = []
        newly_completed = False
        _old_ranks = {}
        if not is_ranged:
            try:
                # Capture the player's CURRENT rank on the weapon + map boards, BEFORE
                # this run re-ranks them, so the blurb can show movement (#6 -> #4).
                try:
                    _rank_did = str(interaction.user.id)
                    _rank_nm = (interaction.user.display_name or '').strip().lower()
                    for _bd in (selected_weapon, f"{selected_map} - {faction}"):
                        _rws = await _db.get_leaderboard_by_board(_bd)
                        _pos = None
                        for _i, _rw in enumerate(_rws, 1):
                            if ((len(_rw) > 2 and str(_rw[2]) == _rank_did)
                                    or (len(_rw) > 1 and (_rw[1] or '').strip().lower() == _rank_nm)):
                                _pos = _i
                                break
                        _old_ranks[_bd] = _pos
                except Exception as _ore:
                    print(f"[RANK] pre-rank capture failed: {_ore}")
                async with _BOARD_LOCK:
                    any_updated, placements = await update_leaderboards(
                        interaction, selected_weapon, selected_map, faction,
                        takedowns, kills, deaths, vip, feats,
                        interaction.user.display_name, message_link,
                        bot_user=interaction.client.user,
                        second_place_td=_second_place_td,
                        score=_score,
                        best_teammate_kill=_best_teammate_kill,
                    )
            except Exception as e:
                _incomplete = True
                # This except once hid a NameError that silently broke ALL board
                # updates for every submission (2026-07-22). Board failures must
                # be LOUD — surface to the nerve centre, not just stdout.
                import traceback as _tb
                print(f"Leaderboard update error: {e}\n{_tb.format_exc()}")
                try:
                    from utils.helpers import nerve_alert
                    await nerve_alert(interaction.client, "board update", e)
                except Exception:
                    pass

        # A pacifist run only lands on the Pacifist board (an unlimited feat board),
        # which flips any_updated True. That must NOT fire the weapon/map High Score
        # react or mark — pacifist runs never earn a High Score.
        if _is_pacifist:
            any_updated = False

        # Hundred Handed: track subclass+weapon combos (any submission counts)
        if selected_weapon and selected_class and not selected_class.startswith("Marksman"):
            try:
                is_new = await _db.add_hundred_handed(
                    str(interaction.user.id), interaction.user.display_name,
                    selected_class, selected_weapon
                )
                if is_new:
                    print(f"[HUNDRED_HANDED] New combo: {interaction.user.display_name} — {selected_class} / {selected_weapon}")
                    await _refresh_hundred_handed_board(interaction.guild)
                # Auto-grant the Hundred-Handed role whenever the mark-sourced count
                # reaches 46. Re-checked on EVERY eligible submission (not only a new
                # combo) so already-complete legacy players get the role on their next run.
                try:
                    from cogs.leaderboards import HH_TOTAL as _HHT
                    _done = await _db.get_hh_done_combos(str(interaction.user.id), interaction.user.display_name)
                    if len(_done) >= _HHT:
                        _hhrole = interaction.guild.get_role(config.HUNDRED_HANDED_ROLE_ID)
                        _mem = interaction.guild.get_member(interaction.user.id)
                        if _hhrole and _mem and _hhrole not in _mem.roles:
                            await _mem.add_roles(_hhrole, reason="Hundred-Handed complete (46/46)")
                            print(f"[HUNDRED_HANDED] Granted role to {interaction.user.display_name} (46/46)")
                            await _refresh_hundred_handed_board(interaction.guild)
                except Exception as _hhre:
                    print(f"[HUNDRED_HANDED] auto-role error: {_hhre}")
            except Exception as e:
                nerve_log_error("Hundred-Handed check", e)

        # "High Score" = a personal best on the WEAPON's OWN board — not map or feat
        # boards. any_updated is also flipped by those, which produced phantom High
        # Scores with no weapon placement to show. Gate on the weapon board placing so
        # the High Score react/mark and the weapon hyperlink/placement always agree.
        # High Score = a personal-best placement on the run's WEAPON board or MAP
        # board. The only special rule: VIP runs are barred from weapon boards
        # (inflated kill feed), so a VIP run can only high-score on its map board.
        _weapon_hs = bool(selected_weapon) and any(
            lb in (selected_weapon, f"{selected_weapon} Kills") for lb, _ in placements)
        _map_hs = any(lb == f"{selected_map} - {faction}" for lb, _ in placements)
        # Map-KILLS High Score — parity with the weapon-kills board. Map kills is a LIVE
        # section, not a stored board, so it never lands in `placements`; a personal-best
        # map-kills run therefore earned no High Score mark the way a weapon-kills PB does.
        # Detect it exactly as the blurb surfaces the kills line: this run is the player's
        # best kills on the map-faction (its own link is the one the live top-10 shows),
        # so it's a PB that ranks and earns the same +1. Archer runs are excluded (as from
        # the map-kills #1); pacifists never high-score.
        _map_kills_hs = False
        if (not is_ranged and not _is_pacifist and selected_map and faction
                and kills and kills > 0 and message_link):
            try:
                from cogs.leaderboards import _map_kills_ranking as _mkr_hs
                _mk_rows_hs = _mkr_hs(f"{selected_map} - {faction}", await _db.get_board_submissions())
                _map_kills_hs = any((_r[2] or '').strip() == (message_link or '').strip()
                                    for _r in _mk_rows_hs)
            except Exception as _mkhe:
                print(f"[MAPKILLS HS] detect error: {_mkhe}")
        if _weapon_hs or _map_hs or _map_kills_hs:
            # Immediate visual feedback FIRST — react + bump the blurb before any
            # bookkeeping, so the user sees the High Score right away.
            react_later("<a:highscore:1360312918545269057>")
            try:
                import re as _re
                def increment_marks(content):
                    def replacer(m):
                        n = int(m.group(1)) + 1
                        return f"**{n} Mark{'s' if n != 1 else ''}**"
                    return _re.sub(r'\*\*(\d+) [Mm]arks?\*\*', replacer, content)
                blurb_write(increment_marks(await blurb_read())
                            + "\n<a:highscore:1360312918545269057> +1 High Score")
            except Exception as e:
                print(f"Highscore mark edit error: {e}")
            # Bookkeeping (lower priority): record the High Score feat so mark totals
            # count it. The player card is refreshed ONCE at the end of _bg_tasks, so we
            # deliberately do NOT refresh it here — that heavy work must never delay the
            # visual feedback above.
            if submission_row:
                try:
                    current_feats = await _db.get_submission_feats(submission_row)
                    if 'High Score' not in current_feats:
                        if current_feats in ('', 'None'):
                            updated_feats = 'High Score'
                        else:
                            updated_feats = (current_feats.rstrip(', ') + ', High Score').lstrip(', ')
                        await _db.update_submission_feats(submission_row, updated_feats)
                except Exception as e:
                    print(f"Highscore feat write error: {e}")

        # Score = the run advanced the highest-match-points board (one row per
        # player). Same +1-mark treatment as High Score, tracked on its own feat tag.
        if any(lb == "Score" for lb, _ in placements):
            react_later("🏆")
            try:
                import re as _re_ts
                def _inc_marks_ts(content):
                    def _rep(m):
                        n = int(m.group(1)) + 1
                        return f"**{n} Mark{'s' if n != 1 else ''}**"
                    return _re_ts.sub(r'\*\*(\d+) [Mm]arks?\*\*', _rep, content)
                blurb_write(_inc_marks_ts(await blurb_read()) + "\n🏆 +1 Score")
            except Exception as e:
                print(f"Score mark edit error: {e}")
            if submission_row:
                try:
                    current_feats = await _db.get_submission_feats(submission_row)
                    # Exact-token check (not substring) — 'Score' is a substring of
                    # 'High Score', so a plain `in` on the feats string would wrongly
                    # think it's already tagged on a High Score run.
                    _cf_tokens = [f.strip() for f in (current_feats or '').split(',')]
                    if 'Score' not in _cf_tokens:
                        updated_feats = ('Score' if current_feats in ('', 'None')
                                         else (current_feats.rstrip(', ') + ', Score').lstrip(', '))
                        await _db.update_submission_feats(submission_row, updated_feats)
                except Exception as e:
                    print(f"Score feat write error: {e}")

        if any(lb == "TUFF" for lb, _ in placements):
            react_later("<a:TUFF2:1520779243879927898>")
        if any(lb == "Pacifist" for lb, _ in placements):
            react_later("<a:passive:1365531248268673086>")
        if any(lb == "Hybrid" for lb, _ in placements):
            react_later("🔀")   # 🔀 twisted arrows — the Hybrid feat

        # Bounty check (skip for ranged submissions, and for resubmits — an old
        # re-uploaded run shouldn't advance the current monthly bounty or trigger
        # its completion bonus; resubmits still count for all-time boards + card).
        bounty_line = ""  # convenience hyperlink to the player's bounty post, if hit
        if _bounty_task is not None:
            try:
                bounty_hit = await _bounty_task
                print(f"[BOUNTY] bounty_hit={bounty_hit} weapon={selected_weapon} takedowns={takedowns}")
                if bounty_hit:
                    # Check if this run completed the bounty
                    _bounty = await get_active_bounty()
                    react_later((_bounty or {}).get('theme_emoji') or _BOUNTY_EMOJI_FALLBACK)
                    if _bounty:
                        newly_completed = await check_bounty_completion(
                            interaction.guild, _bounty, interaction.user.display_name, interaction.user.id
                        )
                        # Link the player straight to their own bounty progress post.
                        try:
                            from cogs.bounty import get_player_bounty_progress
                            _pbr = await get_player_bounty_progress(_bounty['title'], str(interaction.user.id))
                            _fp = _pbr.get('forum_post_id') if _pbr else None
                            if _fp:
                                _bemoji = _bounty.get('theme_emoji') or _BOUNTY_EMOJI_FALLBACK
                                # Weapon progress toward the bounty on the blurb, from
                                # ground-truth run counts (cache-safe): "Halberd 2/3", and
                                # "Halberd 3/3 done ✅" on the run that completes the weapon.
                                _prog_txt = ""
                                try:
                                    from cogs.bounty import count_player_weapon_runs
                                    _wpns = _bounty.get('weapons') or {}
                                    _mk = next((k for k in _wpns
                                                if str(k).strip().lower() == (selected_weapon or '').strip().lower()), None)
                                    if _mk:
                                        _tot = _wpns[_mk]['total'] if isinstance(_wpns[_mk], dict) else int(_wpns[_mk])
                                        _counts = await count_player_weapon_runs(_bounty, str(interaction.user.id))
                                        _cur = min(_counts.get(_mk, 0), _tot)
                                        _prog_txt = (f" — **{_mk} {_cur}/{_tot} done** ✅"
                                                     if _cur >= _tot else f" — {_mk} {_cur}/{_tot}")
                                except Exception as _pe:
                                    print(f"[BOUNTY] progress text error: {_pe}")
                                bounty_line = (
                                    f"{_bemoji} [+1 {_bounty['title']}]"
                                    f"(https://discord.com/channels/{interaction.guild.id}/{_fp})"
                                    f"{_prog_txt}"
                                )
                        except Exception as _blerr:
                            print(f"[BOUNTY] link build error: {_blerr}")
            except Exception as e:
                import traceback
                _incomplete = True
                print(f"Bounty update error: {e!r}")
                traceback.print_exc()

        # Last reaction is decided by here: send them all as one burst.
        flush_reacts()

        # ── BUTLER PERSONALITY HOOKS ─────────────────────────────────────────────
        try:
            main_channel = interaction.guild.get_channel(MAIN_CHANNEL_ID)
            now = datetime.now(timezone.utc)
            player = interaction.user.display_name
            discord_id_str = str(interaction.user.id)  # bind early: mastery genexpr (~L2079) referenced it before its later assignment

            if main_channel:
                # Dry spell — first submission after 4+ hours of silence
                if submission_state['last_submission_time'] and (now - submission_state['last_submission_time']).total_seconds() > 14400:
                    line = await butler_quip(
                        "The lounge has been dead for hours and someone just submitted a run. "
                        "React as the Butler — one dry line about finally seeing some activity. Vary it each time.",
                        fallback="The lounge stirs. About time."
                    )
                    await main_channel.send(f"*{line}*")

                # New player first submission
                if is_new_player:
                    line = await butler_quip(
                        f"A new player named {player} has just submitted their first run. "
                        "Acknowledge them briefly as the Butler — dry, not warm, but not unkind. One sentence.",
                        fallback=f"*A new arrival. The Butler acknowledges you, {player}.*"
                    )
                    await main_channel.send(line if line.startswith('*') else f"*{line}*")
                    # First submission only: grant the baseline Lounger role and clear Guest.
                    # Ranks ABOVE Lounger are earned through bounties, so this never touches
                    # established members — it fires solely on a member's very first run.
                    try:
                        member = interaction.guild.get_member(_user_id) or await interaction.guild.fetch_member(_user_id)
                        lounger_role = interaction.guild.get_role(config.LOUNGER_ROLE_ID)
                        _gid = getattr(config, 'GUEST_ROLE_ID', 0)
                        guest_role = interaction.guild.get_role(int(_gid)) if _gid else None
                        if member and lounger_role and lounger_role not in member.roles:
                            await member.add_roles(lounger_role, reason="First submission — promoted to Lounger")
                            print(f"[LOUNGER] Promoted {player} to Lounger on first submission")
                        if member and guest_role and guest_role in member.roles:
                            await member.remove_roles(guest_role, reason="Promoted from Guest to Lounger")
                    except Exception as ub_e:
                        nerve_log_error("Lounger role assign", ub_e)

                # New #1 on any leaderboard — plain factual update (no Butler flavour).
                # "#1" links to the run itself; board and player names get linkified.
                new_firsts = [lb for lb, pos in placements if pos == 1]

                async def _winner():
                    # Linked by id: the Discord name often isn't the name on the card.
                    from utils.parsing import chat_link
                    row = await _db.get_player(discord_id_str)
                    card = str(row[2] or '').strip() if row else ''
                    return chat_link(player, f"https://discord.com/channels/{_guild.id}/{card}") if card else player
                if new_firsts:
                    from cogs.personality import _linkify_reply as _lky
                    boards = ", ".join(f"**{b}**" for b in new_firsts)
                    _first_msg = f"**{await _winner()}** took [#1]({message_link}) on {boards}."
                    await main_channel.send(await _lky(_first_msg, _guild, skip=()))

                # Map KILLS #1 — the map's kills ranking is a LIVE section inside the map
                # embed, NOT a stored board, so it never appears in `placements` and used
                # to go unannounced (a #1 kills record on a map wasn't posted in main).
                # Announce it when THIS run is the map's top-kills entry, unless the same
                # map already got a TD #1 shout above.
                if not is_ranged:
                    try:
                        from cogs.leaderboards import _map_kills_ranking as _mkr
                        _mk_board = f"{selected_map} - {faction}"
                        _mk_rows = _mkr(_mk_board, await _db.get_board_submissions())
                        if (_mk_rows and (_mk_rows[0][2] or '').strip() == (message_link or '').strip()
                                and _mk_board not in new_firsts):
                            from cogs.personality import _linkify_reply as _lky_mk
                            _mk_msg = f"**{await _winner()}** took [#1 kills]({message_link}) on **{_mk_board}**."
                            await main_channel.send(await _lky_mk(_mk_msg, _guild))
                    except Exception as _mke:
                        print(f"[KILLS#1] map-kills announce error: {_mke}")

                # Bounty completion. The season GP is awarded by update_bounty
                # (cogs/bounty.py), which knows the player's FINISH POSITION and pays
                # the race accordingly: 5/4/3, then 2 for everyone after. A second
                # award used to live here paying a flat BOUNTY_COMPLETION_BONUS to
                # everyone; idempotency meant it normally lost the race and did
                # nothing, but if the bounty.py path ever errored it would silently
                # hand 5 GP to a fourth-place finisher. Only the quip belongs here.
                if newly_completed:
                    line = await butler_quip(
                        f"{player} just completed the bounty. React as the Butler — acknowledge it, "
                        "maybe reference the bald woman (Bald Female, a server legend) in comparison. One or two sentences.",
                        fallback=f"The bounty is settled. **{player}** has seen to it."
                    )
                    await main_channel.send(line)

                # Weapon mastery milestone — marks-based, summed across ALL classes
                # (matches the card). Fires once, when this run pushes the weapon's
                # total marks across a threshold.
                _fstr = feats if isinstance(feats, str) else ", ".join(feats or [])
                if not is_ranged and selected_weapon and "Resubmit" not in _fstr:
                    try:
                        _marks = await calculate_weapon_marks_for_player(interaction.user.id)
                        _new = sum(v for k, v in _marks.items()
                                   if (k[0] if isinstance(k, tuple) else k) == selected_weapon)
                        # Badge on the blurb: Virtuoso (250) takes precedence, else Mastery (100).
                        _badge = None
                        if _new >= config.VIRTUOSO_THRESHOLD:
                            _vemoji = config.VIRTUOSO_WEAPON_EMOJIS.get(
                                selected_weapon, getattr(config, 'VIRTUOSO_DEFAULT_EMOJI', '💎'))
                            _badge = (_vemoji, "Virtuoso")
                        elif _new >= config.MASTERY_THRESHOLD:
                            _memoji = getattr(config, 'MASTERY_WEAPON_EMOJIS', {}).get(selected_weapon)
                            if _memoji:
                                _badge = (_memoji, "Master")
                        if _badge:
                            try:
                                # Match the exact badge line, not the bare word:
                                # SUBCLASS_RANKS contains "Master" AND "Grandmaster",
                                # so any caption or rank mentioning either used to
                                # suppress the badge entirely.
                                _vdesc = await blurb_read()
                                _badge_line = f"{_badge[0]} **{_badge[1]}**"
                                if _badge_line not in _vdesc:
                                    blurb_write(_vdesc + f"\n{_badge_line}")
                            except Exception as _vbe:
                                print(f"[BADGE] error: {_vbe}")
                        _rm = 1 + (1 if takedowns >= 200 else 0) + (1 if kills >= 100 else 0)
                        if "Triple" in _fstr: _rm += 1
                        if "High Score" in _fstr: _rm += 1
                        if "Score" in _fstr: _rm += 1          # Score-board mark (was omitted)
                        _rm += _valor_mark                     # valor/tilt marks (snapshot; _tm is clobbered by TUFF)
                        _old = _new - _rm
                        if _old < config.VIRTUOSO_THRESHOLD <= _new:
                            from cogs.personality import _linkify_reply as _lky2
                            await main_channel.send(await _lky2(
                                f"\U0001f48e **{player}** has reached **Virtuoso** on the {selected_weapon} \u2014 {_new} marks across all classes. Exceptional. [The run.]({message_link})", _guild))
                        elif _old < config.MASTERY_THRESHOLD <= _new:
                            from cogs.personality import _linkify_reply as _lky2
                            await main_channel.send(await _lky2(
                                f"\U0001f451 **{player}** has **mastered** the {selected_weapon} \u2014 {_new} marks. The Butler tips his hat. [The run.]({message_link})", _guild))
                    except Exception as _me:
                        print(f"[MASTERY] announce error: {_me}")

            # Flawless — reply in submissions channel
            if deaths == 0:
                line = await butler_quip(
                    f"{player} just submitted a run with 0 deaths on the {selected_weapon}. "
                    "React as the Butler — one dry line about a flawless run. Can reference the bald woman's shiny head as a metaphor for perfection. Vary it each time.",
                    fallback="*Immaculate. Not a scratch.*"
                )
                await original_message.reply(
                    line if line.startswith('*') else f"*{line}*",
                    mention_author=False
                )

            submission_state['last_submission_time'] = now
            submission_state['dry_spell_posted'] = False

        except Exception as e:
            print(f"Butler personality error: {e}")
            try:
                from utils.helpers import nerve_alert
                await nerve_alert(interaction.client, "submission butler hooks", e)
            except Exception:
                pass

        # Edit the summary reply to include placements, and — only for boards this
        # submission actually placed on — swap the plain weapon/map text for a
        # hyperlink to that board. A submission that doesn't place shouldn't link
        # to a board it didn't make.
        if placements or bounty_line:
            # Each feat board shows its own logo; weapon_hs is reserved for the actual
            # weapon board. Map boards use the trophy.
            _FEAT_EMOJI = {
                "100 Kills":     "<a:100kill:1361412390339608686>",
                "200 Takedowns": "<a:200tkd:1363648828414230538>",
                "Triple":        "<a:triple:1365532698260668466>",
                "TUFF":          "<a:TUFF2:1520779243879927898>",
                # Kill Gap is already named on the blurb ("Kill Gap +N"); listing it here
                # excludes it from the placement trailer so it isn't mentioned twice.
                "Kill Gap":      "<a:TUFF2:1520779243879927898>",
                "Flawless":      "<a:flawless:1360358300834599062>",
                "Mallet":        "🔨",
                "Knife":         "🗡️",
                "Hybrid":        "🔀",
            }
            # Board thread map — used to hyperlink the board-record line to its board.
            _lb_thread_map = {}
            try:
                from cogs.leaderboards import _get_lb_records as _lb_get_records, _board_jump_path as _bjp
                _lb_rows_for_links = await _lb_get_records()
                # values are "thread/first_message" paths — links land ON the board
                _lb_thread_map = {r['Leaderboard Name']: _bjp(r) for r in _lb_rows_for_links if r.get('Thread ID')}
            except Exception as _tme:
                print(f"[LINK] thread map error: {_tme}")
            def _rank_move(lb, pos):
                # Suffix showing board movement for weapon/map boards. 'skip' = we
                # didn't capture a pre-rank for this board (feat boards etc.), so add
                # nothing; None = they weren't on the board before (new entry).
                _old = _old_ranks.get(lb, 'skip')
                if _old == 'skip':
                    return ""
                if _old is None:
                    return "  ⤴ new"
                if _old > pos:
                    return f"  ▲ from #{_old}"
                return ""
            def _placement_line(lb, pos):
                _tid = _lb_thread_map.get(lb)
                _name = f"[{lb}](https://discord.com/channels/{_guild_id}/{_tid})" if _tid else lb
                if ' - ' in lb:                       # map board
                    return f"🏆 {_name} — #{pos}{_rank_move(lb, pos)}"
                if lb == "TUFF":                      # TUFF shows emoji only, no name
                    return f"{_FEAT_EMOJI['TUFF']} — #{pos}"
                if lb in _FEAT_EMOJI:                 # feat boards: own logo + rank
                    return f"{_FEAT_EMOJI[lb]} {lb} — #{pos}"
                # actual weapon board — the only place weapon_hs belongs
                return f"<:weapon_hs:1350656128635375698> {_name} — #{pos}{_rank_move(lb, pos)}"
            # Feat boards (100 Kills, 200 Takedowns, Triple, TUFF, Flawless…) are already
            # named in the run's feats line above — don't repeat them in the trailer.
            _shown = [(lb, pos) for lb, pos in placements if lb not in _FEAT_EMOJI]
            placement_lines = "\n".join(_placement_line(lb, pos) for lb, pos in _shown)
            # Map KILLS ranking is a LIVE section inside the map embed, not a stored board,
            # so it never lands in `placements`; a map kills record therefore never showed
            # in the blurb (only a #1 got a separate main-channel shout). Surface THIS run's
            # map-kills rank here too, mirroring the map TD line. Shown only when this run is
            # the player's best on the map (its link is in the live ranking). VIP included /
            # unlisted excluded (same as the board); archer runs excluded like the map #1.
            _mk_line = None
            if not is_ranged and selected_map and faction and kills and kills > 0:
                try:
                    from cogs.leaderboards import _map_kills_ranking as _mkr_blurb
                    _mk_name = f"{selected_map} - {faction}"
                    _mk_rows = _mkr_blurb(_mk_name, await _db.get_board_submissions())
                    _mk_pos = next((i + 1 for i, _r in enumerate(_mk_rows)
                                    if (_r[2] or '').strip() == (message_link or '').strip()), None)
                    if _mk_pos is not None:
                        _mtid = _lb_thread_map.get(_mk_name)
                        _mk_disp = (f"[{_mk_name}](https://discord.com/channels/{_guild_id}/{_mtid})"
                                    if _mtid else _mk_name)
                        _mk_line = f"💀 {_mk_disp} kills — #{_mk_pos}"
                except Exception as _mkbe:
                    print(f"[KILLS#RANK] blurb map-kills line error: {_mkbe}")
            trailer = "\n".join(_l for _l in (placement_lines, _mk_line) if _l)
            try:
                placed_boards = {lb for lb, _ in placements}
                map_lb_name = f"{selected_map} - {faction}"
                # Edit the reply directly via our held reference (robust in a busy channel).
                # Re-fetch first so we build on (not clobber) the High Score edit above —
                # it bumped the mark count and appended the "+1 High Score" line, but the
                # stale in-memory copy didn't reflect it, so placing on a board was
                # silently dropping the High Score line and the extra mark.
                new_content = await blurb_read()
                # 100 Kills board rank onto the "+1" line (hyperlinked to the board).
                _kills_pos = next((p for lb, p in placements if lb == "100 Kills"), None)
                if _kills_pos is not None:
                    _ktid = _lb_thread_map.get("100 Kills")
                    _kr = (f"[#{_kills_pos}](https://discord.com/channels/{_guild_id}/{_ktid})"
                           if _ktid else f"#{_kills_pos}")
                    new_content = new_content.replace(
                        "<a:100kill:1361412390339608686> +1*",
                        f"<a:100kill:1361412390339608686> +1 — {_kr}*", 1)
                _td_pos = next((p for lb, p in placements if lb == "200 Takedowns"), None)
                if _td_pos is not None:
                    _ttid = _lb_thread_map.get("200 Takedowns")
                    _tr = (f"[#{_td_pos}](https://discord.com/channels/{_guild_id}/{_ttid})"
                           if _ttid else f"#{_td_pos}")
                    new_content = new_content.replace(
                        "<a:200tkd:1363648828414230538> +1*",
                        f"<a:200tkd:1363648828414230538> +1 — {_tr}*", 1)
                if selected_weapon in placed_boards:
                    weapon_link = _link_weapon(selected_weapon, _guild_id, _lb_thread_map)
                    # Header now carries lifetime-count labels (_wpn_lbl / _cls_lbl);
                    # linkify the weapon NAME inside the label so the count is kept.
                    _wpn_lbl_linked = _wpn_lbl.replace(selected_weapon, weapon_link, 1)
                    new_content = new_content.replace(
                        f"│ {_wpn_lbl} • {_cls_lbl}",
                        f"│ {_wpn_lbl_linked} • {_cls_lbl}",
                        1,
                    )
                if map_lb_name in placed_boards:
                    map_link = _link_map_faction(selected_map, faction, _guild_id, _lb_thread_map)
                    new_content = new_content.replace(
                        f"{selected_map} / {faction}",
                        map_link,
                        1,
                    )
                if bounty_line:
                    # Own block, below the stat rows and above the marks rundown.
                    # Bounty progress awards no marks, so sitting it inside the
                    # rundown next to "+1 Submission" read as a second mark.
                    import re as _re2
                    _mblock = _re2.search(
                        r'\n\n(?:\*\*\d+ Marks?\*\* on |<a:passive:\d+> \*\*Pacifist run\*\*)',
                        new_content)
                    if _mblock:
                        new_content = (new_content[:_mblock.start()]
                                       + f"\n\n{bounty_line}"
                                       + new_content[_mblock.start():])
                    else:
                        new_content = f"{new_content}\n\n{bounty_line}"
                blurb_write(new_content + (f"\n{trailer}" if trailer else ""))
            except Exception as e:
                print(f"Placement edit error: {e}")
            # Commit here as well as at the end: if _bg_tasks later times out, the
            # placement/marks content is the part players actually care about.
            await blurb_commit()

        # Auto-learn IGN: if vision read a name from the scoreboard that differs from Discord name, save it
        _vision_name = _own_name      # not the name first read, if that was someone else's row
        if _vision_name and _vision_name.strip().lower() != _user_name.strip().lower():
            try:
                # Guard: never learn a name that already belongs to a DIFFERENT player.
                # That is the signature of a wrong-row read (e.g. reading a friend's
                # green-highlighted row) — learning it would poison this player's name
                # hints and make the misread stick.
                _vn = _vision_name.strip()
                _n2id = await _db.get_name_to_id_map()
                _owner = _n2id.get(_vn.lower())
                if _owner and str(_owner) != str(_user_id):
                    print(f"[IGN] Skipped '{_vn}' for {_user_name} — that name belongs to another player ({_owner}); likely a wrong-row read")
                else:
                    # Only LEARN a name that RECURS. A one-off wrong-row read (a friend's
                    # green row) or OCR slip is how a player's IGN list got polluted with
                    # other people's names (the witness-protection board). A real alt name
                    # shows up again; a misread almost never does. Promote on 2nd sighting.
                    _seen = await _db.bump_ign_pending(str(_user_id), _vn)
                    if _seen >= 2:
                        await _db.save_player_ign(_user_id, _vn)
                        print(f"[IGN] Learned alias for {_user_name}: '{_vn}' (seen {_seen}x)")
                    else:
                        print(f"[IGN] Holding '{_vn}' for {_user_name} (seen once; learns if it repeats)")
            except Exception as e:
                print(f"[IGN] Save error: {e}")

        # Pre-fetch once and thread it through the card so its nested helpers (marks /
        # shares / placements) reuse the SAME lists instead of each re-fetching from
        # the cache and re-scanning — the card is the heaviest bg step.
        _card_cache = None
        try:
            _card_cache = {
                'submissions': await _db.get_all_submissions(),
                'players': await _db.get_all_players(),
                'leaderboard_data': await _db.get_all_leaderboard_data(),
            }
        except Exception as _e:
            swallow(_e, "bg pre-fetch")

        # Update registry card
        try:
            await create_or_update_registry_card(_guild, _user_id, _user_name, cached_data=_card_cache)
        except Exception as e:
            print(f"Registry card update error: {e}")
        # First-time submitters: the card thread didn't exist when the blurb posted, so
        # the name was left as plain code text. Now that the card exists, upgrade the
        # blurb name to a hyperlink to it.
        try:
            from cogs.registry import get_registry_thread_id as _grt2
            try:
                _tid = await _grt2(str(_user_id))
            except Exception:
                _tid = None
            if not _tid:
                _pr = await _db.get_player(str(_user_id))
                _tid = _pr[2] if _pr and len(_pr) > 2 and _pr[2] else None
            # Only link a thread that actually exists — a stale id from a
            # skipped/purged card produced "you don't have access" popups
            if _tid:
                try:
                    _th_ok = _guild.get_thread(int(_tid)) or await _guild.fetch_channel(int(_tid))
                except Exception:
                    _th_ok = None
                if not _th_ok:
                    _tid = None
            if _tid:
                _plain = f"`{_user_name}`"
                _link = f"[{md_safe(_user_name)}](https://discord.com/channels/{_guild.id}/{_tid})"
                _fdesc = await blurb_read()
                if _plain in _fdesc:
                    blurb_write(_fdesc.replace(_plain, _link, 1))
        except Exception as _nle:
            print(f"[NAME LINK] blurb update error: {_nle}")
        await asyncio.sleep(1)

        # Lobbymates: anyone else who submitted this exact match. total_lobby_kills
        # is the same for every player in a lobby, so a matching value + map + a
        # tight time window is a reliable fingerprint. Purely additive to the blurb.
        # Asymmetric by nature: the FIRST person to submit a match can't see mates who
        # haven't uploaded yet — only later submitters get the line. That's fine; the
        # Butler's on-demand context (below) fills it in for anyone who asks afterward.
        try:
            from utils import rivalry_service as _rivsvc
            from utils import roster as _R
            _self_id = str(interaction.user.id)
            _nem_key = _ally_key = None
            try:
                _rv = await _rivsvc.rivalries_for(_self_id, await _db.get_all_submissions())
                # Only crown a nemesis / closest ally after a real HISTORY (3+ shared
                # games on that side); otherwise a single lobby tags a stranger. The
                # line still shows plain 'Fought against X' below — this gates the TAG.
                _RIVAL_MIN = 3
                _nemD = _rv.get('nemesis') or {}
                _allyD = _rv.get('ally') or {}
                _nem_key = _nemD.get('key') if _nemD.get('clashes', 0) >= _RIVAL_MIN else None
                _ally_key = _allyD.get('key') if _allyD.get('matches', 0) >= _RIVAL_MIN else None
            except Exception as _rve:
                print(f"[LOBBYMATE] rivalry tag error: {_rve}")
            _lines = []
            _rost = _roster_from_vision(vd)
            if _rost:
                # Ground-truth sides from THIS scoreboard's roster (accurate), not the
                # time-window fingerprint that mislabeled teammates as opponents (the
                # "Fought against ... your closest ally" contradiction). Tags are gated to
                # the side, so the ally tag only rides a teammate and the nemesis a foe.
                try:
                    _nmap = await _db.get_name_to_id_map()
                except Exception:
                    _nmap = {}
                _idx = {}
                for _nm, _d in _nmap.items():
                    _n = _R.normalize_name(_nm)
                    if len(_n) >= 2 and _d:
                        _idx.setdefault(_n, str(_d))
                _seen, _tagged, _plain = set(), [], []
                for _e in _rost:
                    _did = _R.resolve_name(_e.get('name') or '', _idx)
                    if not _did or _did == _self_id or _did in _seen:
                        continue
                    _seen.add(_did)
                    _side = _e.get('side')
                    _rel = "alongside" if _side == 'team' else ("against" if _side == 'enemy' else "in a lobby with")
                    if _did == _nem_key and _side == 'enemy':
                        _tagged.append(f"🎪 Fought {_rel} `{_e.get('name')}` — ⚔️ your nemesis")
                    elif _did == _ally_key and _side == 'team':
                        _tagged.append(f"🎪 Fought {_rel} `{_e.get('name')}` — \U0001f91d your closest ally")
                    else:
                        _plain.append(f"🎪 Fought {_rel} `{_e.get('name')}`")
                _lines = (_tagged + _plain)[:3]
            else:
                # No roster on this submission (manual entry / vision missed names) —
                # fall back to the co-submitter fingerprint, tags gated to the side too.
                _mates = await _db.get_lobbymates(_self_id, message_link)
                for _mm in (_mates or [])[:3]:
                    _rel = ("alongside" if _mm['same_team'] is True
                            else "against" if _mm['same_team'] is False else "in a lobby with")
                    _mk = (_mm.get('discord_id') or '').strip() or ('name:' + (_mm.get('player_name') or '').lower())
                    _tag = ""
                    if _mk and _mk == _nem_key and _mm['same_team'] is False:
                        _tag = " — ⚔️ your nemesis"
                    elif _mk and _mk == _ally_key and _mm['same_team'] is True:
                        _tag = " — \U0001f91d your closest ally"
                    _lines.append(f"🎪 Fought {_rel} `{_mm['player_name']}`{_tag}")
            if _lines:
                _lm_desc = await blurb_read()
                # Blank line before the rivalry block so it isn't smushed against the marks.
                blurb_write(_lm_desc + "\n\n" + "\n".join(f"*{l}*" for l in _lines))
        except Exception as _lme:
            print(f"[LOBBYMATE] blurb update error: {_lme}")
        await blurb_commit()

        # Everything that belongs to THIS run is done. What follows is shared (indexes,
        # season board) and gets redone by the next run anyway.
        if submission_row and not _incomplete:
            try:
                await _db.set_submission_finished(submission_row, True)
            except Exception as e:
                print(f"[BG] could not mark finished: {e!r}")

        # Update bounty cards index. Each bounty has its OWN ledger forum (stored on
        # the bounty row); the static BOUNTY_CARDS_FORUM_ID is the previous one, so
        # refreshing that left the current bounty's index stale every time.
        try:
            bounty = await get_active_bounty()
            if bounty:
                _bfid = bounty.get('forum_channel_id') or BOUNTY_CARDS_FORUM_ID
                _bch = bounty.get('channel_id')
                _blink = (f"[{bounty['title']}](https://discord.com/channels/{_guild.id}/{_bch})"
                          if _bch else f"**{bounty['title']}**")
                def _wtot(d):
                    return d.get('total', 0) if isinstance(d, dict) else d
                bounty_blurb = (
                    f"{_blink}\n\n"
                    f"A monthly bounty where select weapons qualify toward completion. Submit the required number of runs per weapon to complete the bounty. Often comes with a bonus challenge.\n\n"
                    f"**Weapons & Requirements:**\n" +
                    "\n".join(f"▸ {w}: {_wtot(d)} runs" for w, d in bounty['weapons'].items())
                )
                await update_leaderboard_index(_guild, _bfid, "Bounty Cards", bounty_blurb)
        except Exception as e:
            print(f"Bounty cards index update error: {e}")

        # Refresh ledger entrance after any submission that touched leaderboards
        if any_updated:
            try:
                await build_ledger_entrance(_guild)
            except Exception as e:
                print(f"Ledger entrance refresh error: {e}")
            try:
                from cogs.favourites import season_title_stats, update_title_roles
                # Season window so Most Dominant / Warlord match the season standings card.
                _title_stats = await season_title_stats()
                await update_title_roles(_guild, _title_stats, include_weekly=False)
            except Exception as e:
                print(f"Title roles refresh error: {e}")

        # Update ButlersArchive summary sheet + milestone detection
        try:
            subs = await _db.get_all_submissions()
            discord_id_str = str(_user_id)
            player_subs = [r for r in subs if len(r) > 2 and r[2].strip() == discord_id_str]
            submission_count = len(player_subs)
            last_submission = player_subs[-1][0] if player_subs else ''
            is_new_player = submission_count == 1

            # Compute OLD weapon marks as "everything except this brand-new submission",
            # rather than trusting the cached players.weapon_marks column. That cache is
            # only ever written by this same block, so a player whose legacy_marks /
            # leaderboard_data were backfilled (e.g. via /award_marks or an old-registry
            # import) without ever making a live submission before would show old_flat={}
            # here — and since is_first_submission also waives the Bronze/threshold-1
            # suppression below, EVERY backfilled weapon looked like a brand new "first
            # blood" milestone, firing a wall of announcements off a single submission.
            # (Backfilled-player mass "first blood" spam, investigated 2026-06-30.)
            old_flat = {}
            try:
                newest_row = player_subs[-1] if player_subs else None
                subs_excl_new = [r for r in subs if r is not newest_row]
                old_marks_data = await calculate_weapon_marks_for_player(
                    _user_id, cached_data={'submissions': subs_excl_new}
                )
                for k, v in old_marks_data.items():
                    w = k[0] if isinstance(k, tuple) else k
                    old_flat[w] = old_flat.get(w, 0) + v
            except Exception as e:
                print(f"Milestone: old marks read error: {e}")

            # Compute new weapon marks
            weapon_marks_data = await calculate_weapon_marks_for_player(_user_id)
            flat_marks = {}
            for k, v in weapon_marks_data.items():
                w = k[0] if isinstance(k, tuple) else k
                flat_marks[w] = flat_marks.get(w, 0) + v
            weapon_marks_str = ', '.join(
                f"{w}: {int(v)}" for w, v in sorted(flat_marks.items(), key=lambda x: -x[1]) if v > 0
            ) if flat_marks else ''

            # Class marks summary (count submissions per base class)
            class_counts = {}
            for r in player_subs:
                if len(r) > 4:
                    cls = r[4].strip()
                    base = cls.split('(')[0].strip() if '(' in cls else cls
                    class_counts[base] = class_counts.get(base, 0) + 1
            class_marks_str = ', '.join(f"{c}: {n}" for c, n in sorted(class_counts.items(), key=lambda x: -x[1]))

            total_marks = sum(flat_marks.values()) if flat_marks else 0

            # Thread ID from registry
            reg_rows = await _db.get_all_registry_cards()
            thread_id = None
            for r in reg_rows:
                if len(r) > 2 and r[0].strip() == discord_id_str:
                    thread_id = r[2].strip() or None
                    break

            await update_butlers_archive_row(
                _user_id, _user_name, thread_id,
                total_marks, submission_count, last_submission,
                weapon_marks_str, class_marks_str
            )

            # ── MILESTONE ANNOUNCEMENTS ───────────────────────────────────
            try:
                is_first_submission = submission_count == 1
                milestones = detect_weapon_milestones(old_flat, flat_marks)
                # Suppress Bronze (threshold 1) unless this is the player's very first submission
                milestones = [(w, t, r) for w, t, r in milestones if t != 1 or is_first_submission]
                if milestones:
                    main_ch = _guild.get_channel(MAIN_CHANNEL_ID) or await _guild.fetch_channel(MAIN_CHANNEL_ID)
                    if main_ch:
                        from cogs.personality import _linkify_reply as _lky3
                        for weapon, threshold, rank_name in milestones:
                            msg = build_milestone_message(_user_name, weapon, threshold, rank_name)
                            if msg:
                                nerve_log_milestone(_user_name, weapon, rank_name)
                                # board/card links + the run that did it
                                msg = await _lky3(msg, _guild) + f" [The run.]({message_link})"
                                await main_ch.send(msg)
                                await asyncio.sleep(0.5)
            except Exception as e:
                print(f"Milestone announcement error: {e}")

        except Exception as e:
            print(f"ButlersArchive bg update error: {e}")

        # Update Butler Monthly report
        try:
            # Import here so these names are bound regardless of the any_updated
            # branch above (that branch's local import otherwise makes them
            # function-local and unassigned on the no-new-highscore path).
            from cogs.favourites import calculate_butler_stats, build_favourites_embed, update_title_roles
            if BUTLERS_FAVOURITES_CHANNEL_ID:
                fav_channel = _guild.get_channel(BUTLERS_FAVOURITES_CHANNEL_ID)
                if fav_channel:
                    _now = datetime.now(timezone.utc)
                    _season = await _db.get_current_season()
                    if _season:
                        stats = await calculate_butler_stats(week_start=_season['started_at'].timestamp(), week_end=_now.timestamp())
                        stats['week_label'] = (_season.get('label') or f"Season {_season['id']}") + " — season so far"
                    else:
                        week_start_dt = (_now - timedelta(days=_now.weekday())).replace(hour=12, minute=0, second=0, microsecond=0)
                        if week_start_dt > _now:
                            week_start_dt -= timedelta(weeks=1)
                        stats = await calculate_butler_stats(week_start=week_start_dt.timestamp(), week_end=_now.timestamp())
                        stats['week_label'] = f"{week_start_dt.strftime('%b %d')} – {(week_start_dt + timedelta(days=7)).strftime('%b %d')}"
                    embed_text = await build_favourites_embed(stats, bot_avatar_url=_guild.me.display_avatar.url if _guild else None)
                    from cogs.favourites import refresh_favourites_message
                    await refresh_favourites_message(_guild, embed_text)
                    await update_title_roles(_guild, stats, include_weekly=False)
        except Exception as e:
            print(f"Butler favourites update error: {e}")

    async def _bg_runner():
        # Backstop so the detached background job can't hang forever. Each block
        # inside _bg_tasks has its own try/except for errors; this bounds total
        # runtime if a Discord/DB call stalls instead of erroring.
        #
        # The semaphore is acquired OUTSIDE the timeout on purpose: queuing for a
        # slot is not the work stalling, and counting it would make every task
        # behind a burst "time out" for doing nothing wrong.
        _wait0 = asyncio.get_running_loop().time()
        async with _BG_SEMAPHORE:
            _waited = asyncio.get_running_loop().time() - _wait0
            if _waited > 5:
                print(f"[BG] waited {_waited:.1f}s for a slot "
                      f"(limit {_BG_LIMIT}) — submissions are bursting")
            await _bg_body()

    async def _bg_body():
        try:
            from utils.helpers import run_capped
            await run_capped(_bg_tasks(), 120)
        except asyncio.TimeoutError as _bgto:
            print(f"[BG] background tasks aborted (blurb/reactions already sent): {_bgto}")
            try:
                from utils.helpers import nerve_alert
                await nerve_alert(interaction.client, "background tasks (will be finished automatically)", _bgto)
            except Exception:
                pass
        except Exception as _bge:
            print(f"[BG] background tasks error: {_bge}")
            try:
                from utils.helpers import nerve_alert
                await nerve_alert(interaction.client, "background tasks", _bge)
            except Exception:
                pass
        finally:
            # Background run is done — no more blurb commits, so drop any edit-claim
            # for this blurb (keeps _USER_EDITED_BLURBS from growing unbounded).
            _USER_EDITED_BLURBS.discard(summary_reply.id)
            _inflight_rows.discard(submission_row)
    # Reap the deferred reactions. They have been running concurrently with
    # everything above, so this is almost always already done; awaiting keeps a
    # strong reference so the loop cannot garbage-collect a pending task, and
    # stops exceptions being reported as "never retrieved".
    flush_reacts()   # anything queued after the burst (rare paths)
    if _react_tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*_react_tasks, return_exceptions=True), timeout=15)
        except asyncio.TimeoutError:
            print("[REACT] reactions still pending after 15s")

    _inflight_rows.add(submission_row)
    _bgt = asyncio.create_task(_bg_runner())
    _bg_task_refs.add(_bgt)
    _bgt.add_done_callback(_bg_task_refs.discard)


# _bg_tasks is detached, so a burst of submissions used to spawn an unbounded
# number of them: each doing full-table scans, opening pool connections and
# queuing on _BOARD_LOCK. Bound it so a burst forms an orderly queue instead of a
# stampede. Sized well under the DB pool so background work can never starve the
# foreground submission path of connections.
_BG_LIMIT = int(os.environ.get('BG_TASK_LIMIT', 6))
_BG_SEMAPHORE = asyncio.Semaphore(_BG_LIMIT)
# asyncio only holds a weak reference to a running task: without this a detached
# task can be garbage-collected mid-flight and silently vanish.
_bg_task_refs: set = set()
_inflight_rows: set = set()   # submission ids being processed right now; repair skips them

_active_vision: set[int] = set()  # prevents double-processing same message
_GREY_CHARGE_URLS: dict[str, str] = {}  # weapon key -> stashed neutral-grey icon URL (reused)
_queued_msgs: set[int] = set()  # prevents same message being finalised twice


class RejectedSubmissionView(discord.ui.View):
    """Shown when a run is rejected for impossible data (e.g. Agatha on Askandir).
    The run is NOT logged. The submitter can just resubmit a corrected scorecard;
    the button is an escape hatch to flag a manager if they believe it's right
    (a rare vision edge case), so nothing legit gets silently swallowed."""

    def __init__(self, submitter: discord.abc.User, reason: str, link: str):
        super().__init__(timeout=1800)
        self._submitter = submitter
        self._reason = reason
        self._link = link
        self._flagged = False

    @discord.ui.button(label="This is correct — flag a manager",
                       style=discord.ButtonStyle.secondary, emoji="\U0001f6ce️")
    async def flag(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._flagged:
            await interaction.response.send_message("A manager's already been flagged for this one.",
                                                    ephemeral=True)
            return
        self._flagged = True
        button.disabled = True
        try:
            nc = interaction.guild.get_channel(config.NERVE_CENTER_CHANNEL_ID) \
                 or await interaction.guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID)
            if nc:
                await nc.send(
                    f"\U0001f6ce️ <@{config.MANAGER_ID}> — {self._submitter.mention} says a "
                    f"rejected submission is actually correct and wants a look.\n"
                    f"Blocked because: {self._reason}\n{self._link}")
        except Exception as _e_flag:
            print(f"[REJECT] manager flag failed: {_e_flag}")
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass
        await interaction.followup.send("Flagged a manager — they'll take a look. "
                                        "No need to resubmit unless they ask.", ephemeral=True)
# Serializes board read-modify-writes across detached background tasks so two
# concurrent submissions to the same board can't lose an update / dup.
_BOARD_LOCK = asyncio.Lock()


async def _reparse_submission_by_link(guild, message_link: str) -> dict:
    """Re-read a submission's ORIGINAL scorecard image and repair its stats plus everything
    derived from them (boards, marks, registry card). Built for runs whose stats vision
    missed the first time. Keeps the run's weapon/subclass (they come from the caption, not
    the board) and its map/faction when already present; takes takedowns/kills/deaths/score
    from the fresh read. Board placement is redone with the same additive engine the edit and
    startup-reconcile paths use. Returns a result dict for the caller to report."""
    def _si(x, dflt=0):
        try:
            return int(str(x).replace(',', '').strip())
        except (ValueError, TypeError, AttributeError):
            return dflt

    row = await _db.get_full_submission_by_link(message_link)
    if not row:
        return {'error': 'No submission found with that message link.'}
    try:
        _id = int(row[23])
    except (ValueError, TypeError, IndexError):
        return {'error': 'That submission row has no id — cannot update it safely.'}
    did = (row[2] or '').strip()
    pname = (row[1] or '').strip()
    old = f"{_si(row[7])}/{_si(row[8])}/{_si(row[9])}"

    # Fetch the original scorecard image from the message the link points to.
    try:
        _parts = message_link.rstrip('/').split('/')
        _ch_id, _msg_id = int(_parts[-2]), int(_parts[-1])
    except Exception:
        return {'error': 'Malformed message link.'}
    try:
        _ch = guild.get_channel(_ch_id) or await guild.fetch_channel(_ch_id)
        _msg = await _ch.fetch_message(_msg_id)
    except Exception as e:
        return {'error': f'Could not fetch the original message ({e}). The scorecard may be deleted — use manual correction.'}
    _att = next((a for a in _msg.attachments
                 if (a.content_type or '').startswith('image/')
                 or a.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))), None)
    if not _att:
        return {'error': 'No image attached to that message — use manual correction instead.'}

    # Re-read the scorecard (flash).
    try:
        _igns = await _db.get_player_igns(did) or []
    except Exception:
        _igns = []
    _hint = ', '.join(_igns + [pname]) if _igns else pname
    try:
        _n2i = await _db.get_name_to_id_map()
        _other = [nm for nm, i in _n2i.items() if str(i) != str(did)]
    except Exception:
        _other = []
    parsed = await asyncio.to_thread(vision_parse_scorecard_smart, _att.url, _hint, _other)
    if not parsed or parsed.get('takedowns') is None or parsed.get('kills') is None:
        return {'error': 'Vision still could not read the stats off that scorecard. Try manual correction.'}

    # Corrected values: keep caption-derived weapon/subclass + existing map/faction.
    weapon = (row[3] or '').strip() or None
    cls = (row[4] or '').strip() or None
    _map = (row[5] or '').strip() or (parsed.get('map') or '').strip() or None
    if _map and _map not in config.MAP_FACTIONS:
        _map = config.MAP_ALIASES.get(_map.lower(), _map)
    fac = (row[6] or '').strip() or (parsed.get('faction') or '').strip() or None
    td = int(parsed['takedowns']); k = int(parsed['kills']); d = int(parsed.get('deaths') or 0)
    vip = str(row[10]).strip().lower() in ('yes', 'true', '1')
    score = parsed.get('score') if isinstance(parsed.get('score'), int) else (_si(row[24]) or None)

    # Recompute feats from the corrected stats (preserve mod/lobby KEEP tags).
    _old_f = [f.strip() for f in (row[11] or '').split(',') if f.strip() and f.strip() != 'None']
    _KEEP = {'Resubmit', 'Unlisted', 'High Score', 'Score', 'Brutal', 'Outmatched', 'Uphill'}
    _nf = [f for f in _old_f if f in _KEEP]
    _is_triple = is_triple_run(k, td, score, confirmed=('Triple' in _old_f))
    _nf.extend(derive_stat_feats(k, td, d, weapon, FEAT_WEAPONS, _is_triple))
    feats_str = ', '.join(_nf) if _nf else 'None'

    await _db.update_submission_fields(
        _id, weapon, cls, _map, fac, td, k, d, vip, feats_str,
        score=score if isinstance(score, int) else None)

    # Restore the WHOLE-LOBBY fields that drive Kill Share / Warlord / TUFF / difficulty —
    # the ratings manual entry can't produce. Same formulas as finalise.
    _TDMAX = 600
    _team_td = [s for s in (parsed.get('team_scores') or []) if isinstance(s, int) and 0 < s <= _TDMAX]
    # Vision sometimes folds the submitter's OWN row into team_scores. Drop one instance of
    # the player's own takedowns (as finalise and the half-crop both do) so team_td_share
    # isn't double-counted and second_place_td can't become the player's own TD (which would
    # silently kill a legit TUFF: kills - own_TD <= 0).
    if isinstance(td, int) and td in _team_td:
        _team_td.remove(td)
    _team_k = [s for s in (parsed.get('team_kills') or []) if isinstance(s, int) and 0 <= s <= _TDMAX]
    _enemy_k = [s for s in (parsed.get('enemy_kills') or []) if isinstance(s, int) and 0 <= s <= _TDMAX]
    _tt_kills = parsed.get('team_total_kills') if isinstance(parsed.get('team_total_kills'), int) else None
    _et_kills = parsed.get('enemy_total_kills') if isinstance(parsed.get('enemy_total_kills'), int) else None
    if not _tt_kills and _team_k:
        _tt_kills = k + sum(_team_k)
    _tks = round(k / _tt_kills * 100, 1) if (_tt_kills and k and _tt_kills >= k) else None
    _ttd_total = td + sum(_team_td)
    _ttds = round(td / _ttd_total * 100, 1) if _ttd_total > 0 else None
    _tlk = (k + sum(_team_k) + sum(_enemy_k)) or None
    _bt = list(_team_td)
    _btv = parsed.get('best_teammate_takedown')
    if isinstance(_btv, int) and 0 < _btv <= _TDMAX and _btv != td:
        _bt.append(_btv)
    _sptd = max(_bt) if _bt else None
    # Best teammate KILLS for the Kill Gap board (kills cousin of second_place_td). Drop
    # one instance of the player's own kills first, same as finalise, so their own row
    # can't BE the max and null the gap.
    _tk_gap = list(_team_k)
    if isinstance(k, int) and k in _tk_gap:
        _tk_gap.remove(k)
    _bk = max(_tk_gap) if _tk_gap else None
    try:
        await _db.update_submission_lobby(
            _id, team_kill_share=_tks, team_td_share=_ttds, second_place_td=_sptd,
            total_lobby_kills=_tlk, team_total_kills=_tt_kills, enemy_total_kills=_et_kills,
            best_teammate_kill=_bk)
    except Exception as _lbe:
        print(f"[REPARSE] lobby-field update error: {_lbe}")
    # Roster (feeds rivalries / nemesis-ally).
    _rost = []
    try:
        _rost = _roster_from_vision(parsed)
        if _rost:
            await _db.save_submission_roster(_id, _rost)
    except Exception as _rse:
        print(f"[REPARSE] roster save error: {_rse}")

    # Re-place boards + refresh the card (same additive engine as the edit path).
    from cogs.leaderboards import rebuild_score_boards, reseed_feat_boards_for_run
    from cogs.registry import create_or_update_registry_card
    async with _BOARD_LOCK:
        try:
            await _db.delete_leaderboard_entries_by_link(message_link)
        except Exception as _de:
            print(f"[REPARSE] board clear error: {_de}")
        _boards = set()
        if weapon and not vip and weapon.lower() not in ('none', 'hybrid'):
            _boards.add(weapon); _boards.add(f"{weapon} Kills")
        if _map and fac:
            _boards.add(f"{_map} - {fac}")
        if _boards:
            try:
                await rebuild_score_boards(guild, board_names=list(_boards), only_player=str(did))
            except Exception as _rbe:
                print(f"[REPARSE] board rebuild error: {_rbe}")
        try:
            await reseed_feat_boards_for_run(guild, pname, str(did), message_link, k, td, weapon, _nf,
                                             second_place_td=_sptd, vip=vip, best_teammate_kill=_bk)
        except Exception as _fre:
            print(f"[REPARSE] feat reseed error: {_fre}")
    try:
        if did.isdigit():
            await create_or_update_registry_card(guild, int(did), pname)
    except Exception as _cre:
        print(f"[REPARSE] card refresh error: {_cre}")

    return {'ok': True, 'player': pname, 'weapon': weapon, 'map': _map, 'faction': fac,
            'old': old, 'new': f"{td}/{k}/{d}", 'score': score,
            'feats': feats_str if feats_str != 'None' else '',
            'kill_share': _tks, 'roster': bool(_rost),
            'warlord': round(td / _tt_kills * 100, 1) if (_tt_kills and _tt_kills > 0) else None}


async def _refresh_blurb_by_link(guild, bot_user, message_link: str) -> dict:
    """Re-derive the map-KILLS placement line on an EXISTING run's blurb and edit it in
    place. Old blurbs predate that line and their Edit button dies on a bot restart, so a
    normal edit can't refresh them. Read-only except for editing the one blurb message — no
    board, mark, or DB changes. Idempotent: strips any existing map-kills line first, so
    re-running updates the rank or clears a line that no longer applies."""
    import re as _re2
    row = await _db.get_full_submission_by_link(message_link)
    if not row:
        return {'error': 'No submission found with that link. Use the ORIGINAL scorecard message link.'}
    _map = (row[5] or '').strip()
    _fac = (row[6] or '').strip()
    _weapon = (row[3] or '').strip()
    try:
        _kills = int(str(row[8]).replace(',', '').strip()) if row[8] else 0
    except (ValueError, TypeError):
        _kills = 0
    _link = (row[12] or '').strip() or message_link.strip()

    # Find the bot's blurb reply to the original scorecard message.
    try:
        _parts = message_link.rstrip('/').split('/')
        _ch_id, _orig_id = int(_parts[-2]), int(_parts[-1])
    except Exception:
        return {'error': 'Malformed message link.'}
    try:
        _ch = guild.get_channel(_ch_id) or await guild.fetch_channel(_ch_id)
        _orig = await _ch.fetch_message(_orig_id)
    except Exception as e:
        return {'error': f'Could not fetch the original message ({e}).'}
    _blurb = None
    try:
        async for m in _ch.history(after=_orig, limit=60):
            if not (m.author and bot_user and m.author.id == bot_user.id):
                continue
            if not (m.reference and m.reference.message_id == _orig_id):
                continue
            # The bot posts SEVERAL replies to one scorecard (stats blurb, lethality badge,
            # quips, stickers). Only the MAIN stats blurb carries the Edit button, so match
            # on components — otherwise we'd overwrite the wrong reply (and _blurb_edit would
            # force it into a bogus "Run Submitted" embed).
            if not m.components:
                continue
            _blurb = m
            break
    except Exception as e:
        return {'error': f'Could not scan for the blurb reply ({e}).'}
    if _blurb is None:
        return {'error': "Couldn't find the main run blurb (the reply with the Edit button) — too far back, or deleted."}

    # Map-kills placement line (archer / 0-kill excluded; only when this run is the
    # player's best on the map, i.e. its link is in the live ranking).
    _line = None
    try:
        from utils.boards import is_archer_weapon as _iaw
    except Exception:
        _iaw = lambda w: False
    if _map and _fac and _kills > 0 and not _iaw(_weapon):
        try:
            from cogs.leaderboards import (_map_kills_ranking as _mkr,
                                           _get_lb_records as _glr, _board_jump_path as _bjp)
            _mk_name = f"{_map} - {_fac}"
            _rows = _mkr(_mk_name, await _db.get_board_submissions())
            _pos = next((i + 1 for i, _r in enumerate(_rows)
                         if (_r[2] or '').strip() == _link), None)
            if _pos is not None:
                _tid = None
                try:
                    _rec = next((r for r in await _glr()
                                 if r['Leaderboard Name'] == _mk_name and r.get('Thread ID')), None)
                    _tid = _bjp(_rec) if _rec else None
                except Exception:
                    _tid = None
                _disp = (f"[{_mk_name}](https://discord.com/channels/{guild.id}/{_tid})"
                         if _tid else _mk_name)
                _line = f"💀 {_disp} kills — #{_pos}"
        except Exception as e:
            return {'error': f'Map-kills computation failed: {e}'}

    # The blurb text lives in the embed DESCRIPTION (not message.content). Read/write it
    # through the same helpers the finalise/edit paths use, so the thumbnail and the Edit
    # button are preserved.
    _desc = _re2.sub(r'\n?💀 [^\n]*kills — #\d+', '', _blurb_desc(_blurb)).rstrip()
    if _line:
        _desc = _desc + "\n" + _line
    try:
        await _blurb_edit(_blurb, _desc, edited=True)
    except Exception as e:
        return {'error': f'Could not edit the blurb ({e}).'}
    return {'ok': True, 'player': (row[1] or '').strip(), 'line': _line}


class SubmissionsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._prompted_messages: set[int] = set()

    @app_commands.command(name="reparse_submission",
                          description="Re-read a submission's scorecard image to repair missing stats (mod only).")
    @app_commands.describe(message_link="Link to the player's ORIGINAL scorecard message (the image, not the bot's reply).")
    async def reparse_submission(self, interaction: discord.Interaction, message_link: str):
        from utils.helpers import is_mod
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            res = await _reparse_submission_by_link(interaction.guild, message_link.strip())
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"❌ Reparse failed: {e}", ephemeral=True)
            return
        if res.get('error'):
            await interaction.followup.send(f"⚠️ {res['error']}", ephemeral=True)
            return
        msg = (f"✅ Reparsed **{res['player']}** — {res.get('weapon') or '?'} on "
               f"{res.get('map') or '?'} / {res.get('faction') or '?'}\n"
               f"Stats: `{res['old']}` → **`{res['new']}`** TD/K/D"
               + (f" · score {res['score']:,}" if isinstance(res.get('score'), int) else "")
               + (f" · feats: {res['feats']}" if res.get('feats') else "")
               + "\nBoards and registry card updated."
               + (f"\nRatings restored — Kill Share {res['kill_share']}%"
                  + (f", Warlord {res['warlord']}%" if res.get('warlord') is not None else "")
                  + (", roster stored" if res.get('roster') else "")
                  if res.get('kill_share') is not None
                  else "\n⚠️ Couldn't read the team totals off this board, so Warlord/Kill Share may still be blank."))
        await interaction.followup.send(msg, ephemeral=True)

    @app_commands.command(name="reparse_missing_stats",
                          description="Bulk-reparse recent runs missing lobby/rating data after a vision outage (mod only).")
    @app_commands.describe(hours="How far back to scan (default 72, max 720).",
                           limit="Max runs to reparse THIS run (default 25, cap 40 to stay under the 15-min window).",
                           dry_run="Only report how many WOULD be reparsed; change nothing.")
    async def reparse_missing_stats(self, interaction: discord.Interaction,
                                    hours: int = 72, limit: int = 25, dry_run: bool = False):
        from utils.helpers import is_mod
        if not is_mod(interaction):
            await interaction.response.send_message("That's not for you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        import asyncio as _asyncio
        from datetime import datetime as _dt, timezone as _tz, timedelta as _tdelta
        from utils.challenges import parse_ts as _parse_ts
        _hours = max(1, min(int(hours), 720))          # 1h .. 30 days
        _cap = max(1, min(int(limit), 40))             # per-run cap keeps total time < 15-min token
        _cutoff = _dt.now(_tz.utc).replace(tzinfo=None) - _tdelta(hours=_hours)
        try:
            _subs = await _db.get_all_submissions()
        except Exception as e:
            await interaction.followup.send(f"❌ Couldn't read submissions: {e}", ephemeral=True)
            return
        # A run that went through the manual-entry fallback (vision down) has NO whole-lobby
        # data: team_total_kills (col 25) is blank, so it has no Kill Share / Warlord. Those
        # are the ones to repair. Scope to the recent window, skip resubmit/unlisted and any
        # row with no image link to reparse. Oldest first so a partial batch heals in order.
        _targets = []
        for s in _subs:
            if len(s) <= 25:
                continue
            _ts = _parse_ts(s[0]) if s and s[0] else None
            if _ts is None or _ts < _cutoff:
                continue
            _ttk = str(s[25]).strip() if s[25] is not None else ''
            if _ttk not in ('', 'None'):
                continue  # already has lobby data
            _link = (s[12] or '').strip() if len(s) > 12 else ''
            if not _link:
                continue
            _feats = str(s[11] or '')
            if 'Resubmit' in _feats or 'Unlisted' in _feats:
                continue
            _targets.append((_ts, _link, (s[1] or '').strip()))
        _targets.sort(key=lambda t: t[0])
        _total = len(_targets)
        if dry_run:
            await interaction.followup.send(
                f"🔍 **{_total}** run(s) in the last {_hours}h are missing lobby data "
                f"(Kill Share / Warlord). Re-run without `dry_run` to reparse up to {_cap} at a time.",
                ephemeral=True)
            return
        if _total == 0:
            await interaction.followup.send(
                f"✅ No runs missing lobby data in the last {_hours}h.", ephemeral=True)
            return
        _ok = _rated = _failed = 0
        _errs = []
        for _ts, _link, _pname in _targets[:_cap]:
            try:
                res = await _reparse_submission_by_link(interaction.guild, _link)
                if res.get('error'):
                    _failed += 1
                    _errs.append(f"{_pname or _link}: {res['error']}")
                else:
                    _ok += 1
                    if res.get('kill_share') is not None:
                        _rated += 1
            except Exception as e:
                _failed += 1
                _errs.append(f"{_pname or _link}: {e}")
            await _asyncio.sleep(1.5)   # ease off Gemini + Discord rate limits between games
        _more = _total - min(_total, _cap)
        _summary = (f"✅ Reparsed **{_ok}/{min(_total, _cap)}** run(s); ratings restored on **{_rated}**."
                    + (f" {_failed} failed." if _failed else ""))
        if _more > 0:
            _summary += f"\n**{_more}** more still pending — run the command again to continue."
        if _errs:
            _summary += "\n\nFirst issues:\n" + "\n".join(f"• {e}" for e in _errs[:8])
        await interaction.followup.send(_summary[:1900], ephemeral=True)

    @app_commands.command(name="refresh_blurb",
                          description="Refresh a run's map-kills line on its blurb, for runs posted before that line existed (mod only).")
    @app_commands.describe(message_link="Link to the player's ORIGINAL scorecard message (the image, not the bot's reply).")
    async def refresh_blurb(self, interaction: discord.Interaction, message_link: str):
        # Defer FIRST so Discord is acked within the 3s window — any later error then
        # surfaces as a visible followup instead of "the application did not respond".
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        from utils.helpers import is_mod
        if not is_mod(interaction):
            await interaction.followup.send("That's not for you.", ephemeral=True)
            return
        try:
            res = await _refresh_blurb_by_link(
                interaction.guild, interaction.client.user, message_link.strip())
        except Exception as e:
            import traceback
            traceback.print_exc()
            await interaction.followup.send(f"❌ Refresh failed: {e}", ephemeral=True)
            return
        if res.get('error'):
            await interaction.followup.send(f"⚠️ {res['error']}", ephemeral=True)
            return
        if res.get('line'):
            await interaction.followup.send(
                f"✅ Updated **{res['player']}**'s blurb — added `{res['line']}`.", ephemeral=True)
        else:
            await interaction.followup.send(
                f"✅ Checked **{res['player']}**'s blurb — no map-kills placement applies "
                "(not top-10, or an archer/0-kill run). Any stale line was cleared.", ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message):
        """Trigger submission flow when a player posts an image in the submissions channel."""
        if message.author.bot:
            return
        if message.channel.id != SUBMISSIONS_CHANNEL_ID:
            return
        # Receipt log: proves whether the bot even RECEIVED a given person's message
        # (and how many attachments it carried). If a stuck user's post never shows up
        # here, the gateway isn't delivering it — an AutoMod/permission/screening issue
        # on Discord's side, not a bot bug.
        print(f"[SUBMIT-RX] {message.author} ({message.author.id}) "
              f"attachments={len(message.attachments)} "
              f"forward={bool(getattr(message, 'message_snapshots', None))} "
              f"content={(message.content or '')[:40]!r}")
        if message.id in self._prompted_messages:
            return
        # Only trigger on image attachments. Broader extension set, and we also peek
        # inside a FORWARDED message's snapshot — a forward carries its image THERE,
        # not in .attachments, which is the #1 reason one specific person's submission
        # silently does nothing while everyone else's (who upload directly) works.
        _IMG_EXT = ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.jfif', '.bmp')
        def _has_img(atts):
            return any(
                (a.content_type and a.content_type.startswith('image/'))
                or (a.filename and a.filename.lower().endswith(_IMG_EXT))
                for a in (atts or []))
        has_image = _has_img(message.attachments)
        _forwarded = False
        if not has_image:
            for _snap in (getattr(message, 'message_snapshots', None) or []):
                if _has_img(getattr(_snap, 'attachments', None)):
                    _forwarded = True
                    break
        if _forwarded:
            # The image is in a forward snapshot, which the vision path can't reach via
            # message.attachments — tell them to upload directly instead of failing deep
            # in the pipeline. Log it so a stuck user's case is diagnosable.
            print(f"[SUBMIT] forwarded scorecard from {message.author} ({message.author.id}) "
                  f"— image in snapshot, not attachments")
            try:
                await message.reply(
                    "That's a **forwarded** message, so I can't read the scorecard. Drag the "
                    "screenshot into this channel as an actual file (not a forward or link) and "
                    "I'll catch it.", mention_author=False)
            except Exception:
                pass
            return
        if not has_image:
            # Two failure shapes get a nudge (plain text chatter stays silent):
            #  - an attachment we can't read (odd format), or
            #  - an image LINK pasted as text (a Discord CDN url or a bare image url),
            #    which renders as a preview but is NOT an attachment — the exact thing
            #    that made one player's "pasted" scorecards silently do nothing.
            _c = message.content or ''
            _img_link = bool(
                re.search(r'https?://(?:cdn|media)\.disc(?:ord)?app\.(?:com|net)/\S+', _c, re.I)
                or re.search(r'https?://\S+\.(?:png|jpg|jpeg|webp|gif)\b', _c, re.I))
            if message.attachments or _img_link:
                print(f"[SUBMIT] unusable image from {message.author} ({message.author.id}) — "
                      f"attachments={[(a.filename, a.content_type) for a in message.attachments]} "
                      f"img_link={_img_link}")
                try:
                    await message.reply(
                        "That came through as an image **link**, not a file, so I can't read the "
                        "scorecard. Drag the actual screenshot **file** into the channel (save it "
                        "first if you copied a link), and I'll pick it up.", mention_author=False)
                except Exception:
                    pass
            return

        self._prompted_messages.add(message.id)
        # Prevent unbounded growth — keep only the last 200 message IDs
        if len(self._prompted_messages) > 200:
            self._prompted_messages = set(list(self._prompted_messages)[-200:])

        # Healing manual flow: a HEALING-popup screenshot captioned "horn" /
        # "healing horn" / "banner" / "healing banner" skips scorecard vision
        # entirely — the player types the total into a modal and it lands on
        # the matching personal-best board.
        _cap = (message.content or '').lower()
        healing_board = None
        if re.search(r'\b(?:healing\s*)?banner\b', _cap):
            healing_board = "Healing Banner"
        elif re.search(r'\b(?:healing\s*)?horn\b', _cap):
            healing_board = "Healing Horn"
        if healing_board:
            hh_view = HealingScoreView(message, healing_board)
            hh_prompt = await message.reply(
                f"\U0001F3BA {healing_board} run detected! Click below to enter your healing total.",
                mention_author=False,
                view=hh_view
            )
            hh_view.prompt_msg = hh_prompt
            return

        view = SubmitView(message)
        prompt = await message.reply(
            "\U0001f4cb Scorecard detected! Click below to submit your run.",
            mention_author=False,
            view=view
        )
        view.prompt_msg = prompt
        # Where to resume from if the bot is down when the next scorecard is posted.
        try:
            await _db.upsert_index_post('submit_watermark', str(message.id), '')
        except Exception as e:
            print(f"[SUBMIT] watermark save failed: {e!r}")


async def setup(bot):
    await bot.add_cog(SubmissionsCog(bot))