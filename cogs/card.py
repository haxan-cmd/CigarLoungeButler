"""/card: the lounge writes somebody a card together, a few words each. The Butler posts the
card; every reply to it adds the next words, whatever they are. Rules in utils/card.py."""
import asyncio
import io
import json
import random
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import utils.db as _db
from utils import card as _card
from utils.helpers import is_mod, is_shutting_down, nerve_log_error

_STATE = 'group_card'   # index_posts row; its text is the open card, '' when there isn't one
_KEPT = 'butler_card'   # index_posts row: the last card written to the Butler, and when he next shows it
_DAYS = (6, 16)         # he brings it up again after this many days, at random
_ASKED = (
    "I have it here. I have had it framed, for evidence.",
    "Since you ask. I keep it in the good drawer.",
    "This one. I have read it several times and it has not improved.",
    "Here. Handle it by the edges.",
)
_UNASKED = (
    "I was tidying the good drawer and found this again. I remain unsure what any of you meant.",
    "A quiet moment, so I reread my card. It still isn't a sentence.",
    "I am told people keep these things. So I have kept it.",
    "For the newer arrivals: this is what the lounge writes when left unsupervised. It is mine, and you can't have it.",
    "I looked at this again today. I will not be taking questions.",
)
_REDRAW = 4             # seconds: replies in a burst share one redraw
_REPOST = 10            # additions before the card is posted again, so it isn't lost up the chat
_QUIET = discord.AllowedMentions.none()


def _esc(t):
    return discord.utils.escape_markdown(t)


class CardCog(commands.Cog):
    card_group = app_commands.Group(name='card', description='A card the whole lounge writes, a few words each (mod only).')

    def __init__(self, bot):
        self.bot = bot
        self.card = None
        self._since_post = 0
        self._drawing = None
        self._save_lock = asyncio.Lock()
        self._loader = None
        self.kept = None        # {'card': ..., 'next': when he brings it up}
        self._shown = 0

    async def cog_load(self):
        self.reminisce.start()
        self._loader = asyncio.create_task(self._load())

    def cog_unload(self):
        self.reminisce.cancel()
        for t in (self._loader, self._drawing):
            if t:
                t.cancel()

    async def _load(self):
        """Pick an open card back up after a restart."""
        await self.bot.wait_until_ready()
        try:
            rows = {r[0]: r[1] for r in await _db.get_all_index_posts()}
            if rows.get(_STATE) and not self.card:
                self.card = json.loads(rows[_STATE])
            if rows.get(_KEPT) and not self.kept:
                self.kept = json.loads(rows[_KEPT])
        except Exception as e:
            nerve_log_error('Group card', e)

    async def _save(self):
        async with self._save_lock:
            await _db.upsert_index_post(_STATE, json.dumps(self.card) if self.card else '', '')

    def is_reply(self, message):
        """Is this a reply to the open card? The Butler's chat leaves those alone."""
        ref = getattr(message, 'reference', None)
        return bool(self.card and ref and ref.message_id in self.card['msgs'])

    # ── the one he keeps ─────────────────────────────────────────────────────

    async def _keep(self, card):
        """Hold on to a card (or the one he has) and pick when to bring it up next."""
        self.kept = {'card': card, 'next': int(time.time() + random.uniform(*_DAYS) * 86400)}
        await _db.upsert_index_post(_KEPT, json.dumps(self.kept), '')

    async def show_if_asked(self, message, to_him):
        """Post his card if this message asks him about it. True if it did."""
        if not (to_him and self.kept and _card.asks_for_his(message.content)) or time.time() - self._shown < 60:
            return False
        self._shown = time.time()
        await message.reply(random.choice(_ASKED), file=await self._picture(self.kept['card'], final=True),
                            mention_author=False, allowed_mentions=_QUIET)
        return True

    @tasks.loop(minutes=30)
    async def reminisce(self):
        """Every week or two he brings his card up in main, unasked."""
        try:
            from cogs.bounty import _community_now
            if (not self.kept or time.time() < self.kept['next'] or is_shutting_down()
                    or not 12 <= _community_now().hour < 22):
                return
            await self._keep(self.kept['card'])     # first, so a restart can't show it twice
            await self.bot.get_channel(config.MAIN_CHANNEL_ID).send(
                random.choice(_UNASKED), file=await self._picture(self.kept['card'], final=True), allowed_mentions=_QUIET)
        except Exception as e:
            nerve_log_error("The Butler's card", e)

    @reminisce.before_loop
    async def _ready(self):
        await self.bot.wait_until_ready()

    # ── writing on it ────────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not self.is_reply(message):
            return
        try:
            got = _card.add(self.card, message.id, message.author.id, message.author.display_name,
                            message.clean_content, time.time())
            if got == 'added':
                self._since_post += 1
                await self._save()
                self._redraw()
            mark = {'added': '\u270d\ufe0f', 'wait': '\u23f3', 'no': '\U0001f6ab', 'full': '\U0001f4d5'}.get(got)
            if mark:
                await message.add_reaction(mark)
        except Exception as e:
            print(f'[CARD] {e!r}')
            nerve_log_error('Group card', e)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        """Deleting a reply takes its words off, which is also how a mod removes some."""
        if self.card and _card.remove(self.card, payload.message_id):
            try:
                await self._save()
                self._redraw()
            except Exception as e:
                nerve_log_error('Group card', e)

    def _redraw(self):
        if not self._drawing or self._drawing.done():
            self._drawing = asyncio.create_task(self._draw_soon())

    async def _picture(self, card, final=False):
        from utils import charts
        png = await charts.render_async(charts.render_card, card['title'], card['to'],
                                        [(p[1], p[3]) for p in card['parts']],
                                        _card.signatures(card) if final else [])
        return discord.File(io.BytesIO(png), filename='card.png',
                            description=f"Dear {card['to']}, {_card.body(card)}"[:1000])

    async def _draw_soon(self):
        try:
            done = None
            while self.card and done != (now := [p[0] for p in self.card['parts']]):
                await asyncio.sleep(_REDRAW)
                card = self.card
                if not card:
                    return
                now = [p[0] for p in card['parts']]
                ch = self.bot.get_channel(card['channel'])
                file = await self._picture(card)
                if card is not self.card:
                    return          # finished while it was being drawn
                if self._since_post >= _REPOST:
                    self._since_post = 0
                    m = await ch.send("The card so far. Reply to this message to add the next "
                                      f"{self._allowance(card)}." + (' It is full.' if _card.full(card) else ''),
                                      file=file, allowed_mentions=_QUIET)
                    card['msgs'].append(m.id)
                    await self._save()
                else:
                    await ch.get_partial_message(card['msgs'][-1]).edit(attachments=[file])
                done = now
        except Exception as e:      # the words are saved; the next reply draws it again
            print(f'[CARD] draw: {e!r}')
            nerve_log_error('Group card picture', e)

    @staticmethod
    def _allowance(card):
        return 'word' if card['words'] == 1 else f"few words ({card['words']} at most)"

    # ── commands ─────────────────────────────────────────────────────────────

    async def _mod(self, interaction):
        if is_mod(interaction):
            return True
        await interaction.response.send_message("That's not for you.", ephemeral=True)
        return False

    @card_group.command(name='start', description='Start a card in this channel. Every reply to it adds the next words.')
    @app_commands.describe(to="Who it's for, as it should read after 'Dear'",
                           title='Printed at the top (Happy New Year if left empty)',
                           words='Most words one reply can add (5 if left empty)')
    async def start(self, interaction: discord.Interaction, to: app_commands.Range[str, 1, 40],
                    title: app_commands.Range[str, 1, 40] = 'Happy New Year',
                    words: app_commands.Range[int, 1, 15] = 5):
        if not await self._mod(interaction):
            return
        if self.card:
            await interaction.response.send_message(
                f"There's already a card open for {_esc(self.card['to'])}. Use `/card finish` or `/card cancel` first.",
                ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        card = {'to': _card.clean(to, 8) or 'friend', 'title': _card.clean(title, 8) or 'Happy New Year', 'words': words,
                'channel': interaction.channel_id, 'msgs': [], 'parts': []}
        try:
            m = await interaction.channel.send(
                ("I am told you are writing me a card. Nobody has done this before and I would like it noted that I didn't ask.\n"
                   if _card.for_butler(card) else
                   f"We are writing **{_esc(card['to'])}** a card. All of us, which I already regret.\n") +
                f"Reply to this message with the next {self._allowance(card)}. I will write down exactly what "
                "I am given, in the order I am given it. Nobody goes twice in a row.",
                file=await self._picture(card), allowed_mentions=_QUIET)
        except Exception as e:
            await interaction.followup.send(f"Couldn't post the card here: {e}", ephemeral=True)
            return
        card['msgs'].append(m.id)
        self.card, self._since_post = card, 0
        await self._save()
        await interaction.followup.send(
            'The card is open. Delete a reply to take its words off. `/card finish` posts the final version.', ephemeral=True)

    @card_group.command(name='finish', description='Close the card and post the final version, signed by everyone who wrote on it.')
    @app_commands.describe(ping='Tag them on the finished card')
    async def finish(self, interaction: discord.Interaction, ping: discord.Member = None):
        if not await self._mod(interaction):
            return
        card = self.card
        if not card or not card['parts']:
            await interaction.response.send_message(
                'Nobody has written on it yet.' if card else "There's no card open.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        self.card = None        # no more words from here on
        try:
            who = ping.mention if ping else f"**{_esc(card['to'])}**"
            mine = _card.for_butler(card)
            await self.bot.get_channel(card['channel']).send(
                "My card is finished. I have read it twice and understood none of it. I will be keeping it." if mine else
                f"{who}, the lounge has written you a card. I took down every word and I accept responsibility for none of them.",
                file=await self._picture(card, final=True),
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[ping] if ping else False))
        except Exception as e:
            self.card = card
            nerve_log_error('Group card', e)
            await interaction.followup.send(f"Couldn't post it, so the card is still open: {e}", ephemeral=True)
            return
        await self._save()
        if mine:
            await self._keep(card)
        await interaction.followup.send('Posted.' + (' He keeps this one and will bring it up now and then.' if mine else ''),
                                        ephemeral=True)

    @card_group.command(name='cancel', description='Throw the open card away without posting it.')
    async def cancel(self, interaction: discord.Interaction):
        if not await self._mod(interaction):
            return
        had, self.card = self.card, None
        await interaction.response.send_message('The card is gone.' if had else "There's no card open.", ephemeral=True)
        await self._save()


async def setup(bot):
    await bot.add_cog(CardCog(bot))
