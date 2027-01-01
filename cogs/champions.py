"""Weapon Champion roles: "Greatsword Champion" and so on, for whoever is #1 on both the
takedown and the kill board of a weapon (rules in utils/champions.py).

Like the ranged roles, a loop compares the roles with the boards, so edits, removals and
restarts sort themselves out. A weapon's role is made the first time somebody earns it."""
import json
import random

import discord
from discord.ext import commands, tasks

import config
import utils.db as _db
from utils import champions as _ch
from utils.helpers import is_shutting_down, nerve_log_error

_STATE = 'champion_roles'   # index_posts row; its text holds {"roles": {weapon: id}, "held": {weapon: key}}
_COLOUR = 0xd4a54a
_MANY = 3                   # from this many at once, one list instead of a message each

_NEW = (
    "{who} holds both {weapon} records, {td} takedowns and {kills} kills. That makes them our **{role}**.",
    "Two boards, one name. {who} is the **{role}**, with {td} takedowns and {kills} kills.",
    "{td} takedowns, {kills} kills, and nobody above {who} on either. **{role}** it is.",
)
_TAKEN = (
    "{who} takes **{role}** from {old}: {td} takedowns and {kills} kills, both records. {old} may hand back the sash.",
    "**{role}** changes hands. {who} now holds both records, {td} takedowns and {kills} kills. My condolences to {old}.",
    "{old} had a good run as **{role}**. {who} had a better one: {td} takedowns, {kills} kills.",
)


def role_name(weapon):
    return f'{weapon} Champion'


def _bold(name):
    return f'**{discord.utils.escape_markdown(name)}**'


class ChampionsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._seen = None

    async def cog_load(self):
        self.sync.start()

    def cog_unload(self):
        self.sync.cancel()

    async def _role(self, guild, weapon, state, create=True):
        """The weapon's role by its saved id, else by name, else a new one with no permissions."""
        name = role_name(weapon)
        role = guild.get_role(int(state['roles'].get(weapon) or 0)) or discord.utils.find(
            lambda r: r.name.lower() == name.lower() and not r.managed, guild.roles)
        if not role and create:
            role = await guild.create_role(name=name, colour=discord.Colour(_COLOUR),
                                           permissions=discord.Permissions.none(), reason='Weapon Champion roles')
        if role:
            state['roles'][weapon] = role.id
        return role

    @tasks.loop(minutes=5)
    async def sync(self):
        try:
            await self._sync()
        except Exception as e:      # try again next time round, not straight away
            print(f'[CHAMPIONS] {e!r}')
            nerve_log_error('Champion roles', e)

    async def _boards(self):
        # Under the lock: a run updates the two boards one after the other, and an edit empties
        # them first. Read in between, a Champion would lose the role for five minutes.
        from cogs.leaderboards import _board_lock
        async with _board_lock():
            return _db.data_version('leaderboard_data'), await _db.get_all_leaderboard_data()

    async def _sync(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        if not guild or is_shutting_down() or _db.data_version('leaderboard_data') == self._seen:
            return
        ver, rows = await self._boards()
        saved = next((r[1] for r in await _db.get_all_index_posts() if r[0] == _STATE), '')
        state = json.loads(saved) if saved else {'roles': {}, 'held': {}}
        news, failed = [], None

        def member(key):
            return guild.get_member(int(key)) if key and key.isdigit() else None
        for weapon, champ in sorted(_ch.standings(rows, state['held']).items()):
            was = state['held'].get(weapon) or ''
            key = champ['key'] if champ else ''
            m = member(key)
            try:
                role = await self._role(guild, weapon, state, create=bool(m))
                for old in [x for x in role.members if not m or x.id != m.id] if role else []:
                    await old.remove_roles(role, reason='No longer holds both records')
                if m and role not in m.roles:
                    await m.add_roles(role, reason=f"#1 in takedowns and kills with the {weapon}")
            except Exception as e:      # don't hold up the other weapons; this one is tried again
                failed = e
                continue
            if key != was:
                state['held'][weapon] = key
                if m:
                    news.append((weapon, m, champ, member(was)))
        # Saved before anything is said: a failure below can't make him repeat himself.
        await _db.upsert_index_post(_STATE, json.dumps(state), '')
        if not failed:
            self._seen = ver
        if news:
            await guild.get_channel(config.MAIN_CHANNEL_ID).send(
                self._say(news), allowed_mentions=discord.AllowedMentions.none())
        if failed:
            raise failed

    @staticmethod
    def _say(news):
        if len(news) >= _MANY:
            lines = [f"**{role_name(w)}**: {_bold(m.display_name)}, {c['td']} takedowns and {c['kills']} kills"
                     + (f' (was {_bold(old.display_name)})' if old else '') for w, m, c, old in news]
            head = 'Anyone holding both records for a weapon, takedowns and kills, is now its Champion. New today:'
            while len('\n'.join([head] + lines)) > 1900:
                lines.pop()
            return '\n'.join([head] + lines)
        return '\n'.join(random.choice(_TAKEN if old else _NEW).format(
            who=_bold(m.display_name), old=_bold(old.display_name) if old else '', weapon=w,
            role=role_name(w), td=c['td'], kills=c['kills']) for w, m, c, old in news)

    @sync.before_loop
    async def _ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(ChampionsCog(bot))
