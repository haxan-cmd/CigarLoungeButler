"""The Ranged Enjoyer and Ranged Connoisseur roles (rules in utils/ranged.py).

A loop compares the roles with the runs rather than hooking into submissions, so edits,
removals and restarts all sort themselves out. The first pass ever is silent: it hands out
what people had already earned."""
import json
import random

import discord
from discord.ext import commands, tasks

import config
import utils.db as _db
from utils import ranged as _rg
from utils.helpers import is_shutting_down, nerve_log_error

ENJOYER, CONNOISSEUR = 'Ranged Enjoyer', 'Ranged Connoisseur'
_STATE = 'ranged_roles'     # index_posts row; its text holds {"roles", "told", "top"}

_WELCOME = (
    "{who} has now shot at people from a safe distance {n} times and is hereby a **Ranged Enjoyer**. The rest of us used the stairs.",
    "{n} ranged runs for {who}. A **Ranged Enjoyer**, officially. I have notified the shields.",
    "{who} has posted {n} runs without once meeting anyone. **Ranged Enjoyer**. How intimate.",
    "Do stay low. {who} is a **Ranged Enjoyer** now, {n} runs in and still nowhere near the objective.",
)
_CROWN = (
    "{who} has {n} ranged runs, more than anyone else in this building. That makes them our **Ranged Connoisseur**. {old} may lower the bow.",
    "The far end of the battlefield has a new owner. {who} takes **Ranged Connoisseur** from {old} with {n} ranged runs.",
)


class RangedCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._seen = None

    async def cog_load(self):
        self.sync.start()

    def cog_unload(self):
        self.sync.cancel()

    async def _role(self, guild, name, colour, state):
        """The role by its saved id, else by name, else a new one with no permissions."""
        role = guild.get_role(int(state['roles'].get(name) or 0)) or discord.utils.find(
            lambda r: r.name.lower() == name.lower() and not r.managed, guild.roles)
        if not role:
            role = await guild.create_role(name=name, colour=discord.Colour(colour),
                                           permissions=discord.Permissions.none(), reason='Ranged weapon roles')
        state['roles'][name] = role.id
        return role

    @tasks.loop(minutes=5)
    async def sync(self):
        try:
            await self._sync()
        except Exception as e:      # try again next time round, not straight away
            print(f'[RANGED] {e!r}')
            nerve_log_error('Ranged roles', e)

    async def _sync(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        ver = _db.data_version('submissions', 'players')
        if not guild or is_shutting_down() or ver == self._seen:
            return
        from utils.aggregates import Identity
        table = _rg.standings(await _db.get_all_submissions(), Identity(
            await _db.get_all_players(), await _db.get_name_to_id_map(),
            getattr(config, 'LEADERBOARD_NAME_OVERRIDES', {})))
        saved = next((r[1] for r in await _db.get_all_index_posts() if r[0] == _STATE), '')
        first = not saved
        state = json.loads(saved) if saved else {'roles': {}, 'told': [], 'top': ''}
        news = []

        def member(e):
            return guild.get_member(int(e['key'])) if e and e['key'].isdigit() else None
        enjoyer = await self._role(guild, ENJOYER, 0x7a9e7e, state)
        for e in _rg.enjoyers(table):
            m = member(e)
            if m and enjoyer not in m.roles:
                await m.add_roles(enjoyer, reason=f"{e['ranged']} ranged runs")
            if m and e['key'] not in state['told']:
                state['told'].append(e['key'])
                news.append(random.choice(_WELCOME).format(
                    who=f'**{m.display_name}**', n=e['ranged']))
        top = _rg.connoisseur(table)
        m = member(top)
        if m:
            role = await self._role(guild, CONNOISSEUR, 0xc9a24b, state)
            for old in [x for x in role.members if x.id != m.id]:
                await old.remove_roles(role, reason='Someone else has more ranged runs')
            if role not in m.roles:
                await m.add_roles(role, reason='Most ranged runs')
            if state['top'] != top['key']:
                was = guild.get_member(int(state['top'])) if state['top'] else None
                if was:
                    news.append(random.choice(_CROWN).format(
                        who=f'**{m.display_name}**', n=top['ranged'], old=f'**{was.display_name}**'))
                state['top'] = top['key']
        # Saved before anything is said: a failure below can't make him repeat himself.
        await _db.upsert_index_post(_STATE, json.dumps(state), '')
        self._seen = ver
        if news and not first:
            ch = guild.get_channel(config.MAIN_CHANNEL_ID)
            for line in news:
                await ch.send(line, allowed_mentions=discord.AllowedMentions.none())

    @sync.before_loop
    async def _ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(RangedCog(bot))
