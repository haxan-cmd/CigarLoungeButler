"""Player rank roles: finishing a bounty moves you up (Regulars, Insiders, Made Man, High
Roller, Kingpin, Legend, by total bounties; the order is config.PLAYER_TITLES).

Only completions that appear after this first ran count as news. Roles are only ever added,
never taken away, and nobody who already holds an equal or higher one is touched. A loop looks
for new completions rather than hooking into them, so ones credited by hand, by the repair job
or around a restart all count."""
import json
import random

import discord
from discord.ext import commands, tasks

import config
import utils.db as _db
from utils.helpers import is_shutting_down, nerve_log_error
from utils.ranks import get_player_title

_STATE = 'rank_roles'       # index_posts row; its text is the list of completions dealt with

_PROMOTED = (
    "{who} has finished {n} and moves up to **{role}**. I have adjusted the seating.",
    "Another bounty settled. {who} is now **{role}**, with {n} to show for it.",
    "{who} is **{role}** as of today. {n} completed. Do try to look surprised.",
    "The ledger says {n}, so the door opens a little wider. {who}, **{role}**.",
)
_LEGEND = (
    "{who} has finished {n}. There is nothing above **Legend**, so this is as far as I can carry the bags.",
    "{n} completed. {who} is a **Legend**. I shall have the good chair brought up.",
)


def completions(rows):
    """[(key, discord id)] for every recorded completion of every bounty."""
    out = []
    for r in rows:
        try:
            done = json.loads(r[7] or '[]')
        except ValueError:
            continue
        for e in done:
            did = str(e.get('id') or '') if isinstance(e, dict) else str(e)
            if did.isdigit():
                out.append((f'{r[15]}:{did}', did))
    return out


def rank_roles(guild):
    """The server's role for each title, lowest first; None where there isn't one. The roles
    are partly plural ("Regulars"), the titles aren't."""
    def plain(s):
        return s.strip().lower().rstrip('s')
    by_name = {plain(r.name): r for r in reversed(guild.roles) if not r.managed}
    return [by_name.get(plain(t)) for t in config.PLAYER_TITLES]


def held(member, roles):
    """Their highest rank as an index into PLAYER_TITLES, or -1."""
    return max((i for i, r in enumerate(roles) if r and r in member.roles), default=-1)


class LadderCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.sync.start()

    def cog_unload(self):
        self.sync.cancel()

    @tasks.loop(minutes=5)
    async def sync(self):
        try:
            await self._sync()
        except Exception as e:      # try again next time round
            print(f'[RANKS] {e!r}')
            nerve_log_error('Rank roles', e)

    async def _rank(self, did):
        from cogs.registry import get_bounty_completions_for_player
        n = len(await get_bounty_completions_for_player(did))
        return n, config.PLAYER_TITLES.index(get_player_title(n))

    async def _sync(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        if not guild or is_shutting_down():
            return
        done = completions(await _db.get_all_bounties())
        saved = next((r[1] for r in await _db.get_all_index_posts() if r[0] == _STATE), '')
        if not saved:
            await self._first_run(guild, done)
            return
        seen = set(json.loads(saved))
        roles, failed = rank_roles(guild), None
        for key, did in done:
            if key in seen:
                continue
            n, want = await self._rank(did)
            if not n:
                continue            # their progress isn't saved yet: next time
            member, news = guild.get_member(int(did)), ''
            if member and want > held(member, roles):
                try:
                    if not roles[want]:
                        raise LookupError(f'there is no "{config.PLAYER_TITLES[want]}" role')
                    await member.add_roles(roles[want], reason=f'{n} bounties completed')
                except Exception as e:      # don't hold up the others; this one is tried again
                    failed = e
                    continue
                print(f'[RANKS] {member.display_name} -> {roles[want].name} ({n} bounties)')
                top = want == len(config.PLAYER_TITLES) - 1
                news = random.choice(_LEGEND if top else _PROMOTED).format(
                    who=f'**{discord.utils.escape_markdown(member.display_name)}**',
                    n='1 bounty' if n == 1 else f'{n} bounties', role=config.PLAYER_TITLES[want])
            seen.add(key)
            await _db.upsert_index_post(_STATE, json.dumps(sorted(seen)), '')
            if news:                # after saving, so he can't announce the same one twice
                try:
                    await guild.get_channel(config.MAIN_CHANNEL_ID).send(
                        news, allowed_mentions=discord.AllowedMentions.none())
                except Exception as e:
                    nerve_log_error('Rank announcement', e)
        if failed:
            raise failed

    async def _first_run(self, guild, done):
        """Take every completion so far as dealt with, and tell the mods whose role doesn't
        match their bounties. Changes nobody's roles."""
        roles, behind = rank_roles(guild), []
        for did in dict.fromkeys(d for _k, d in done):
            member = guild.get_member(int(did))
            if not member:
                continue
            n, want = await self._rank(did)
            have = held(member, roles)
            if want > have:
                behind.append((want, f'**{discord.utils.escape_markdown(member.display_name)}**: {n} '
                                     f'{"bounty" if n == 1 else "bounties"}, should be {config.PLAYER_TITLES[want]}, '
                                     f'has {config.PLAYER_TITLES[have] if have >= 0 else "none"}'))
        await _db.upsert_index_post(_STATE, json.dumps(sorted(k for k, _d in done)), '')
        ch = guild.get_channel(config.NERVE_CENTER_CHANNEL_ID)
        missing = [t for t, r in zip(config.PLAYER_TITLES, roles) if not r]
        text = 'Finishing a bounty now upgrades your rank role. Nobody\'s current role was changed.'
        if missing:
            text += f'\nNo role found for: {", ".join(missing)}.'
        if behind:
            text += '\n\nBelow what their bounties say (add these by hand if you want):\n' + '\n'.join(
                line for _w, line in sorted(behind, key=lambda x: -x[0]))
        for i in range(0, len(text), 1900):
            await ch.send(text[i:i + 1900], allowed_mentions=discord.AllowedMentions.none())

    @sync.before_loop
    async def _ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(LadderCog(bot))
