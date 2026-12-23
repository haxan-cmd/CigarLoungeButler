"""
cogs/recovery.py — nothing about a submission may depend on one bot process staying alive.

  * Buttons   Submit Run / Dismiss / Edit keep working after a restart (fixed custom_ids,
              state rebuilt from the message or the DB). Dead pickers say what to press.
  * Catch-up  Scorecards posted while the bot was down get their prompt on the next boot.
  * Repair    A run is saved with finished=FALSE. If its boards, card or post were cut off,
              the loop here finishes it through the same rebuild the Edit button uses.

Bounty counts have their own healer: BountyCog._credit_heal.
"""
import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace

import discord
from discord.ext import commands, tasks

import config
import utils.db as _db
import utils.tilt as _tilt
from utils import sides as _sides
from cogs import submissions as subs
from utils.helpers import is_shutting_down, run_capped

EDIT_WINDOW = timedelta(hours=24)
MAX_REPAIR_TRIES = 6
RETRY_AFTER = 600     # seconds, times the number of tries so far
_PROMPT_TEXT = "Click below to submit"      # part of every Submit prompt's wording


async def _tell(interaction, text):
    """Ephemeral reply. Quiet if another handler (or the other bot copy) answered first."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


def _has_image(message):
    return any((a.content_type or '').startswith('image/')
               or (a.filename or '').lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif', '.jfif', '.bmp'))
               for a in message.attachments)


def _link(message, message_id=None):
    return f"https://discord.com/channels/{message.guild.id}/{message.channel.id}/{message_id or message.id}"


async def _original(message):
    """The scorecard a bot reply belongs to, or None if it was deleted."""
    ref = message.reference
    if not ref or not ref.message_id:
        return None
    if isinstance(ref.resolved, discord.Message):
        return ref.resolved
    try:
        return await message.channel.fetch_message(ref.message_id)
    except discord.NotFound:
        return None


# ── Retired restart notices ───────────────────────────────────────────────────

async def remove_status_notice(bot, checks=24, every=5):
    """Restart notices were tried and dropped. The last copy that had them still posts one on
    its way out, possibly after we are up, so watch for a couple of minutes, delete what it
    left and clear the pointer. Later boots find no pointer and return at once."""
    async def pointer():
        return next((p for p in await _db.get_all_index_posts() if p[0] == 'bot_status'), None)
    if not (await pointer() or ('', '', ''))[2]:
        return
    channel = (bot.get_channel(config.SUBMISSIONS_CHANNEL_ID)
               or await bot.fetch_channel(config.SUBMISSIONS_CHANNEL_ID))
    removed = None
    for _ in range(checks):
        current = (await pointer())[2]
        if current and current != removed:
            try:
                await channel.get_partial_message(int(current)).delete()
            except discord.HTTPException:
                pass
            removed = current
        await asyncio.sleep(every)
    await _db.upsert_index_post('bot_status', '', '')


# ── Buttons ───────────────────────────────────────────────────────────────────

async def handle_submit(interaction):
    prompt = interaction.message
    original = await _original(prompt)
    if original is None:
        await _tell(interaction, "The scorecard for this was deleted. Post it again and I'll pick it up.")
        return
    if await _db.get_submission_by_link(_link(original)):
        await _tell(interaction, "This run is already saved.")
        return
    await subs.SubmitView(original, prompt).submit_button.callback(interaction)


async def handle_dismiss(interaction):
    prompt = interaction.message
    original = await _original(prompt)
    if original is None:
        await interaction.response.defer()
        await prompt.delete()
        return
    await subs.SubmitView(original, prompt).dismiss_button.callback(interaction)


async def handle_edit(interaction):
    blurb = interaction.message
    ref = blurb.reference
    row = await _db.get_full_submission_by_link(_link(blurb, ref.message_id)) if ref else None
    if not row:
        await _tell(interaction, "I can't find the run behind this post. Ask a mod to correct it.")
        return
    if str(row[2]) != str(interaction.user.id):
        await _tell(interaction, "Only the person who submitted can edit this.")
        return
    if discord.utils.utcnow() - blurb.created_at > EDIT_WINDOW:
        await _tell(interaction, "The 24 hour edit window on this run has closed. Ask a mod to correct it.")
        return
    view = build_edit_view(row, interaction.user, blurb.channel.get_partial_message(ref.message_id), blurb)
    await view.edit_button.callback(interaction)


_HANDLERS = {'run:submit': handle_submit, 'run:dismiss': handle_dismiss, 'run:edit': handle_edit}
# Posts from before the fixed ids existed are recognised by their label.
_LABELS = {'Submit Run': handle_submit, 'Dismiss': handle_dismiss, '✏️ Edit': handle_edit}


class RunButtons(discord.ui.View):
    """Registered once at startup. discord.py only falls back to it when the message has no
    live view of its own, so normal clicks take exactly the same path as before."""

    def __init__(self):
        super().__init__(timeout=None)
        for cid, handler in _HANDLERS.items():
            button = discord.ui.Button(label=cid, custom_id=cid)
            button.callback = handler
            self.add_item(button)


def build_edit_view(row, author, original, blurb):
    """An EditSubmissionView from a saved row (utils.db submission shape)."""
    def num(i):
        try:
            return int(row[i])
        except (ValueError, TypeError, IndexError):
            return None
    feats = [f.strip() for f in (row[11] or '').split(',') if f.strip() and f.strip() != 'None']
    view = subs.EditSubmissionView(
        original, author, num(23), row[3], row[4], row[5], row[6],
        num(7) or 0, num(8) or 0, num(9) or 0, str(row[10]).lower() == 'yes', feats, row[12],
        num(22), num(24), num(27))
    view._message = blurb
    return view


# ── Repair ────────────────────────────────────────────────────────────────────

async def _find_blurb(channel, original_id, me_id):
    async for m in channel.history(after=discord.Object(original_id), limit=100, oldest_first=True):
        if (m.author.id == me_id and m.reference and m.reference.message_id == original_id
                and m.embeds and (m.embeds[0].title or '').startswith("Run Submitted")):
            return m
    return None


def _lobby_line(row):
    """The lobby difficulty line, from the stored team totals."""
    try:
        return _tilt.lobby_line(int(row[25]), int(row[26]), row[5], row[6])
    except (ValueError, TypeError, IndexError):
        return None


async def repair_run(bot, guild, row):
    """Finish one saved run: boards, marks, reactions, card, bounty and post."""
    channel_id, original_id = (int(x) for x in row[12].rstrip('/').split('/')[-2:])
    channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
    author = guild.get_member(int(row[2]))
    if author is None:
        try:
            author = await guild.fetch_member(int(row[2]))
        except discord.NotFound:                      # left the server; the run still counts
            author = SimpleNamespace(id=int(row[2]), display_name=row[1])
    try:
        original = await channel.fetch_message(original_id)
        caption = (original.content or '').strip()
    except discord.NotFound:
        original, caption = channel.get_partial_message(original_id), ''

    blurb = await _find_blurb(channel, original_id, bot.user.id)
    view = build_edit_view(row, author, original, blurb)
    view.repair = True
    view.lobby_line = _lobby_line(row)
    if blurb is not None:
        lines = subs._blurb_desc(blurb).split('\n')
        view.keep_header = [ln for ln in lines if ln.startswith('│')][5:]   # feats, PB, caption
        view.keep_trailer = [ln for ln in lines if ln.startswith('*🎪')]    # who they fought
    else:
        view.keep_header = ([f"│ {', '.join(view.feats)}"] if view.feats else []) \
            + ([f"│ *{caption}*"] if caption else [])
        embed = subs._blurb_embed("Finishing this run...")
        try:
            view._message = await original.reply(embed=embed, mention_author=False, view=view)
        except discord.HTTPException:                 # the scorecard was deleted
            view._message = await channel.send(embed=embed, view=view)

    async def quiet(*_a, **_k):
        return None
    await subs._apply_edit(SimpleNamespace(
        guild=guild, user=author, client=bot,
        response=SimpleNamespace(defer=quiet), followup=SimpleNamespace(send=quiet)), view)


class RecoveryCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._tries = {}
        self._next_try = {}
        self._late_done = False
        self._catching_up = asyncio.Lock()

    async def cog_load(self):
        self.bot.add_view(RunButtons())
        self._repair_loop.start()

    def cog_unload(self):
        self._repair_loop.cancel()

    @tasks.loop(minutes=2)
    async def _repair_loop(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        if not guild or is_shutting_down():
            return
        try:
            from cogs.leaderboards import repaint_rate_limited
            await asyncio.wait_for(repaint_rate_limited(guild), timeout=90)
        except Exception as e:
            print(f"[REPAIR] board repaint failed: {e!r}")
        try:
            rows = await _db.get_unfinished_submissions()
        except Exception as e:
            print(f"[REPAIR] lookup failed: {e!r}")
            return
        for row in rows:
            if is_shutting_down():
                return
            rid = int(row[23])
            if rid not in subs._inflight_rows and time.time() >= self._next_try.get(rid, 0):
                await self._repair_one(guild, row)

    async def _repair_one(self, guild, row):
        rid = int(row[23])
        self._tries[rid] = self._tries.get(rid, 0) + 1
        try:
            await run_capped(repair_run(self.bot, guild, row), 180)
            self._tries.pop(rid, None)
            self._next_try.pop(rid, None)
            print(f"[REPAIR] finished {row[1]}'s {row[3]} run ({row[12]})")
            from utils.helpers import record_event
            record_event('reconcile', f"finished a cut-off run: {row[1]}, {row[3]}")
        except Exception as e:
            print(f"[REPAIR] {row[12]} attempt {self._tries[rid]}: {e!r}")
            self._next_try[rid] = time.time() + RETRY_AFTER * self._tries[rid]
            await self._restore_rows(guild, row)
            if self._tries[rid] < MAX_REPAIR_TRIES:
                return
            self._tries.pop(rid, None)
            try:
                await _db.set_submission_finished(rid, True)
                from utils.helpers import nerve_alert
                await nerve_alert(self.bot, "run repair gave up", f"{row[1]} {row[12]}: {e!r}")
            except Exception as e2:
                print(f"[REPAIR] could not close out {rid}: {e2!r}")

    async def _restore_rows(self, guild, row):
        """A repair takes the run's board rows out before putting them back. If it was cut off
        in between, put them back now, data only: the next try does the drawing."""
        from cogs.leaderboards import rebuild_score_boards, reseed_feat_boards_for_run

        def num(i):
            return int(row[i]) if str(row[i] or '').lstrip('-').isdigit() else None

        async def restore():
            async with subs._BOARD_LOCK:
                vip = row[10] == 'Yes'
                names = [f"{row[5]} - {row[6]}"] + ([] if vip else [row[3], f"{row[3]} Kills"])
                await rebuild_score_boards(guild, board_names=names, only_player=row[2], render=False)
                await reseed_feat_boards_for_run(
                    guild, row[1], row[2], row[12], num(8) or 0, num(7) or 0, row[3], row[11] or '',
                    render=False, second_place_td=num(22), vip=vip, best_teammate_kill=num(27))
        try:
            await asyncio.wait_for(restore(), timeout=60)
        except Exception as e:
            print(f"[REPAIR] could not restore board rows for {row[12]}: {e!r}")

    @_repair_loop.before_loop
    async def _before_repair(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)      # the previous copy may still be finishing its own runs
        try:
            await self._requeue_wrong_side()
        except Exception as e:
            print(f"[REPAIR] wrong-side check failed: {e!r}")

    async def _requeue_wrong_side(self):
        """Runs whose faction was corrected before edits also turned the lobby round: the post
        still describes the other team. Hand them to the repair loop, which now does."""
        # One-off, 2026-12-23: three runs whose repair gave up while board drawing blocked
        # everything, and one Shieldy confirmed was read from the other team.
        if not any(p[0] == 'requeued_20261223' for p in await _db.get_all_index_posts()):
            await _db.upsert_index_post('requeued_20261223', 'done', '')
            stuck = ('1585112461349232800', '1585113535506026497', '1585145760519823371', '1585134422502539365')
            for row in await _db.get_recent_submissions(48 * 60):
                if row[12] and row[12].endswith(stuck):
                    await _db.set_submission_finished(int(row[23]), False)
        channel = await self._channel()
        posts = {}
        async for m in channel.history(limit=1000, after=discord.utils.utcnow() - timedelta(hours=48)):
            if m.author.id == self.bot.user.id and m.reference and m.embeds:
                if _tilt.line_side(subs._blurb_desc(m)):
                    posts[m.reference.message_id] = subs._blurb_desc(m)
        rosters = await _db.get_all_rosters()
        for row in await _db.get_recent_submissions(48 * 60):
            text = posts.get(int(row[12].rstrip('/').split('/')[-1])) if row[12] else None
            if not text or not _tilt.line_is_other_side(text, row[5], row[6]):
                continue
            if (row[7].isdigit() and row[8].isdigit()
                    and _sides.on_enemy_side(rosters.get(row[23]), int(row[7]), int(row[8]))):
                print(f"[REPAIR] wrong side of the lobby: {row[12]}")
                await _db.set_submission_finished(int(row[23]), False)
            else:
                # A corrected map also flips attack and defence, so don't guess: say so.
                from utils.helpers import nerve_alert
                await nerve_alert(self.bot, "run may be graded for the wrong team",
                                  f"{row[1]}, {row[3]}: if it is, the player can fix it with Edit > Faction. {row[12]}")

    # ── Catch-up ──────────────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_ready(self):        # also fires after a dropped connection
        async with self._catching_up:
            try:
                await self._prompt_missed()
            except Exception as e:
                print(f"[CATCHUP] failed: {e!r}")
        if not self._late_done:
            self._late_done = True
            for name, err in zip(("notice cleanup", "late sweep"), await asyncio.gather(
                    remove_status_notice(self.bot), self._late_sweep(), return_exceptions=True)):
                if isinstance(err, Exception):
                    print(f"[CATCHUP] {name} failed: {err!r}")

    async def _channel(self):
        return (self.bot.get_channel(config.SUBMISSIONS_CHANNEL_ID)
                or await self.bot.fetch_channel(config.SUBMISSIONS_CHANNEL_ID))

    async def _prompt_missed(self):
        """Prompt for scorecards newer than the last one any copy of the bot prompted for."""
        channel = await self._channel()
        mark = next((p[1] for p in await _db.get_all_index_posts() if p[0] == 'submit_watermark'), '')
        if not mark:
            await _db.upsert_index_post('submit_watermark', str(channel.last_message_id or 0), '')
            return
        since = max(int(mark), discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(hours=12)))
        history = [m async for m in channel.history(after=discord.Object(since), limit=100, oldest_first=True)]
        answered = {m.reference.message_id for m in history
                    if m.author.id == self.bot.user.id and m.reference}
        cog = self.bot.get_cog('SubmissionsCog')
        for m in history:
            if m.author.bot or m.id in answered or not _has_image(m):
                continue
            print(f"[CATCHUP] prompting for missed scorecard {m.id} from {m.author}")
            await cog.on_message(m)

    async def _late_sweep(self):
        """Once per boot, after any previous copy is gone."""
        boot = discord.utils.utcnow()
        await asyncio.sleep(90)
        channel = await self._channel()
        history = [m async for m in channel.history(limit=100)]
        prompts = [m for m in history if m.author.id == self.bot.user.id
                   and m.created_at < boot and _PROMPT_TEXT in m.content]

        # Confirmed (it has our cigar) but never saved: the restart hit between the two.
        open_for = {m.reference.message_id for m in history
                    if m.author.id == self.bot.user.id and m.reference and _PROMPT_TEXT in m.content}
        for m in history:
            if (m.author.bot or m.id in open_for or not _has_image(m)
                    or not boot - timedelta(minutes=20) < m.created_at < boot
                    or not any(r.me and getattr(r.emoji, 'name', '') == 'cigar' for r in m.reactions)
                    or await _db.get_submission_by_link(_link(m))
                    or await self._has_twin(m, history)):
                continue
            view = subs.SubmitView(m)
            view.prompt_msg = await m.reply(
                "\U0001f4cb I restarted before this run was saved. Click below to submit it again.",
                mention_author=False, view=view)

        # Prompts from the previous copy have lost their 3 minute self-delete timer.
        await asyncio.sleep(480)
        for p in prompts:
            try:
                await p.delete()
            except discord.HTTPException:
                pass

    async def _has_twin(self, message, history):
        """A double-posted scorecard gets the cigar but no row of its own: the player's
        other post holds the run."""
        for m in history:
            if (m.author.id == message.author.id and m.id != message.id and _has_image(m)
                    and abs(m.created_at - message.created_at) < timedelta(minutes=6)
                    and await _db.get_submission_by_link(_link(m))):
                return True
        return False

    # ── Clicks nothing else can answer ────────────────────────────────────────

    def _is_live(self, interaction):
        """True if this process has a view or modal waiting for this interaction."""
        store = getattr(self.bot._connection, '_view_store', None)
        cid = interaction.data.get('custom_id')
        if interaction.type is discord.InteractionType.modal_submit:
            return cid in getattr(store, '_modals', {})
        key = (interaction.data.get('component_type'), cid)
        return any(key in v for v in getattr(store, '_views', {}).values())

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        if (interaction.channel_id != config.SUBMISSIONS_CHANNEL_ID or is_shutting_down()
                or interaction.type not in (discord.InteractionType.component,
                                            discord.InteractionType.modal_submit)
                or interaction.response.is_done() or self._is_live(interaction)):
            return
        # A previous copy that is still finishing up may own this picker: let it go first.
        await asyncio.sleep(1)
        if interaction.response.is_done():
            return
        message = interaction.message
        if message is not None and not message.flags.ephemeral:
            label = next((c.label for r in message.components for c in getattr(r, 'children', ())
                          if getattr(c, 'custom_id', None) == interaction.data.get('custom_id')), None)
            handler = _LABELS.get(label)
            if handler:
                await handler(interaction)
                return
        await _tell(interaction, "That step expired, or I restarted while you were on it. Press "
                                 "**Submit Run** on your scorecard again (or **Edit**, if you were "
                                 "fixing a posted run). If there's no button, repost the screenshot.")


async def setup(bot):
    await bot.add_cog(RecoveryCog(bot))
