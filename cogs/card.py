"""/card: the lounge writes somebody a card together, a few words each. The Butler posts the
card; every reply to it adds the next words, whatever they are. Rules in utils/card.py."""
import asyncio
import io
import json
import time

import discord
from discord import app_commands
from discord.ext import commands

import utils.db as _db
from utils import card as _card
from utils.helpers import is_mod, nerve_log_error

_STATE = 'group_card'   # index_posts row; its text is the open card, '' when there isn't one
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

    async def cog_load(self):
        self._loader = asyncio.create_task(self._load())

    def cog_unload(self):
        for t in (self._loader, self._drawing):
            if t:
                t.cancel()

    async def _load(self):
        """Pick an open card back up after a restart."""
        await self.bot.wait_until_ready()
        try:
            saved = next((r[1] for r in await _db.get_all_index_posts() if r[0] == _STATE), '')
            if saved and not self.card:
                self.card = json.loads(saved)
        except Exception as e:
            nerve_log_error('Group card', e)

    async def _save(self):
        async with self._save_lock:
            await _db.upsert_index_post(_STATE, json.dumps(self.card) if self.card else '', '')

    def is_reply(self, message):
        """Is this a reply to the open card? The Butler's chat leaves those alone."""
        ref = getattr(message, 'reference', None)
        return bool(self.card and ref and ref.message_id in self.card['msgs'])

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
                f"We are writing **{_esc(card['to'])}** a card. All of us, which I already regret.\n"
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
            await self.bot.get_channel(card['channel']).send(
                f"{who}, the lounge has written you a card. I took down every word and I accept responsibility for none of them.",
                file=await self._picture(card, final=True),
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[ping] if ping else False))
        except Exception as e:
            self.card = card
            nerve_log_error('Group card', e)
            await interaction.followup.send(f"Couldn't post it, so the card is still open: {e}", ephemeral=True)
            return
        await self._save()
        await interaction.followup.send('Posted.', ephemeral=True)

    @card_group.command(name='cancel', description='Throw the open card away without posting it.')
    async def cancel(self, interaction: discord.Interaction):
        if not await self._mod(interaction):
            return
        had, self.card = self.card, None
        await interaction.response.send_message('The card is gone.' if had else "There's no card open.", ephemeral=True)
        await self._save()


async def setup(bot):
    await bot.add_cog(CardCog(bot))
