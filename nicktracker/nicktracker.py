from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import escape, pagify
from redbot.core.utils.menus import menu

MAX_HISTORY = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt(nick: Optional[str]) -> str:
    return f"**{escape(nick, formatting=True)}**" if nick else "*(none)*"


class NicknameTracker(commands.Cog):
    """Keep a history of nickname changes in your server."""

    nicktrack_group = app_commands.Group(
        name="nicktrack",
        description="Nickname history",
        guild_only=True,
    )

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=5647382910, force_registration=True)
        self.config.register_guild(tracking_enabled=True, nicknames={})

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        key = str(user_id)
        for guild_id, data in (await self.config.all_guilds()).items():
            if key in data.get("nicknames", {}):
                async with self.config.guild_from_id(guild_id).nicknames() as nicks:
                    nicks.pop(key, None)

    # ── Listeners ────────────────────────────────────────────────────────────

    async def _tracking(self, guild: discord.Guild) -> bool:
        if await self.bot.cog_disabled_in_guild(self, guild):
            return False
        return await self.config.guild(guild).tracking_enabled()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.nick != after.nick and await self._tracking(after.guild):
            await self._log(after.guild, after.id, before.nick, after.nick)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not await self._tracking(member.guild):
            return
        history = (await self.config.guild(member.guild).nicknames()).get(str(member.id))
        if not history:
            if member.nick:
                await self._log(member.guild, member.id, None, member.nick, note="joined")
        else:
            await self._log(member.guild, member.id, history[-1].get("new"), member.nick, note="rejoined")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not await self._tracking(member.guild):
            return
        history = (await self.config.guild(member.guild).nicknames()).get(str(member.id))
        # Only note departures for people we already have history for.
        if history:
            await self._log(member.guild, member.id, member.nick, member.nick, note="left")

    async def _log(self, guild: discord.Guild, user_id: int, old, new, note: Optional[str] = None):
        entry = {"old": old, "new": new, "changed_at": _now().isoformat()}
        if note:
            entry["note"] = note
        async with self.config.guild(guild).nicknames() as nicks:
            history = nicks.get(str(user_id), [])
            history.append(entry)
            nicks[str(user_id)] = history[-MAX_HISTORY:]

    # ── Shared builders ──────────────────────────────────────────────────────

    async def _history_embeds(self, guild: discord.Guild, user: discord.abc.User, color) -> List[discord.Embed]:
        history = (await self.config.guild(guild).nicknames()).get(str(user.id), [])
        if not history:
            return []
        lines = []
        for e in reversed(history):
            when = discord.utils.format_dt(_parse_iso(e["changed_at"]), "R")
            note = e.get("note")
            if note == "left":
                lines.append(f"🚪 Left the server — {when}")
            elif note == "joined":
                lines.append(f"📥 Joined as {_fmt(e.get('new'))} — {when}")
            elif note == "rejoined":
                lines.append(f"🔁 Rejoined as {_fmt(e.get('new'))} — {when}")
            else:
                lines.append(f"{_fmt(e.get('old'))} → {_fmt(e.get('new'))} — {when}")
        pages = list(pagify("\n".join(lines), page_length=1800))
        embeds = []
        for i, page in enumerate(pages, 1):
            embed = discord.Embed(title=f"📝 Nickname history: {user.display_name}", description=page, color=color)
            embed.set_thumbnail(url=user.display_avatar.url)
            embed.set_footer(text=f"Page {i}/{len(pages)} · {len(history)} entr{'y' if len(history) == 1 else 'ies'} · ID {user.id}")
            embeds.append(embed)
        return embeds

    async def _search_embeds(self, guild: discord.Guild, query: str, color) -> List[discord.Embed]:
        q = query.lower()
        nicks = await self.config.guild(guild).nicknames()
        lines = []
        for uid, history in nicks.items():
            names = {n for e in history for n in (e.get("old"), e.get("new")) if n and q in n.lower()}
            if names:
                member = guild.get_member(int(uid))
                who = member.mention if member else f"`{uid}` (not in server)"
                lines.append(f"{who}: " + ", ".join(_fmt(n) for n in sorted(names)))
        if not lines:
            return []
        pages = list(pagify("\n".join(lines), page_length=1800))
        return [
            discord.Embed(title=f"🔎 Who has used “{query}”", description=p, color=color).set_footer(
                text=f"Page {i}/{len(pages)} · {len(lines)} user(s)"
            )
            for i, p in enumerate(pages, 1)
        ]

    # ── Prefix commands ──────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.group(name="nicktrack", aliases=["nt", "nickhistory"], invoke_without_command=True)
    async def nicktrack(self, ctx: commands.Context, *, user: Optional[discord.User] = None):
        """Show nickname history for a user (or yourself).

        Works for people who've left the server too — use their ID.
        """
        user = user or ctx.author
        embeds = await self._history_embeds(ctx.guild, user, await ctx.embed_color())
        if not embeds:
            return await ctx.send(f"📭 No nickname history for {user.mention}.", allowed_mentions=discord.AllowedMentions.none())
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0])
        else:
            await menu(ctx, embeds)

    @commands.mod_or_permissions(manage_nicknames=True)
    @nicktrack.command(name="search", aliases=["find"])
    async def nicktrack_search(self, ctx: commands.Context, *, nickname: str):
        """Find everyone who has used a nickname containing this text."""
        embeds = await self._search_embeds(ctx.guild, nickname, await ctx.embed_color())
        if not embeds:
            return await ctx.send(f"🔎 Nobody has used a nickname matching `{nickname}`.")
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0])
        else:
            await menu(ctx, embeds)

    @commands.admin_or_permissions(manage_guild=True)
    @nicktrack.command(name="enable")
    async def nicktrack_enable(self, ctx: commands.Context):
        """Turn nickname tracking on."""
        await self.config.guild(ctx.guild).tracking_enabled.set(True)
        await ctx.send("✅ Nickname tracking is **on**.")

    @commands.admin_or_permissions(manage_guild=True)
    @nicktrack.command(name="disable")
    async def nicktrack_disable(self, ctx: commands.Context):
        """Turn nickname tracking off (existing history is kept)."""
        await self.config.guild(ctx.guild).tracking_enabled.set(False)
        await ctx.send("✅ Nickname tracking is **off**.")

    @commands.admin_or_permissions(manage_guild=True)
    @nicktrack.command(name="clear")
    async def nicktrack_clear(self, ctx: commands.Context, user: discord.User):
        """Clear one user's history."""
        async with self.config.guild(ctx.guild).nicknames() as nicks:
            nicks.pop(str(user.id), None)
        await ctx.send(f"✅ Cleared nickname history for {user.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.admin_or_permissions(manage_guild=True)
    @nicktrack.command(name="wipe")
    async def nicktrack_wipe(self, ctx: commands.Context, confirm: bool = False):
        """Wipe ALL nickname history in this server. Run with `yes` to confirm."""
        if not confirm:
            return await ctx.send(f"⚠️ This deletes every entry and can't be undone. Run `{ctx.clean_prefix}nicktrack wipe yes` to confirm.")
        await self.config.guild(ctx.guild).nicknames.set({})
        await ctx.send("✅ All nickname history has been wiped.")

    # ── Slash commands ───────────────────────────────────────────────────────

    @nicktrack_group.command(name="history", description="Show nickname history for a user")
    @app_commands.describe(user="Who to look up (defaults to you)")
    async def slash_history(self, interaction: discord.Interaction, user: Optional[discord.User] = None):
        user = user or interaction.user
        embeds = await self._history_embeds(interaction.guild, user, await self.bot.get_embed_color(interaction.channel))
        if not embeds:
            return await interaction.response.send_message(f"📭 No nickname history for {user.mention}.", ephemeral=True)
        await interaction.response.send_message(embeds=embeds[:10])

    @nicktrack_group.command(name="search", description="Find who has used a nickname")
    @app_commands.default_permissions(manage_nicknames=True)
    async def slash_search(self, interaction: discord.Interaction, nickname: str):
        embeds = await self._search_embeds(interaction.guild, nickname, await self.bot.get_embed_color(interaction.channel))
        if not embeds:
            return await interaction.response.send_message(f"🔎 Nobody has used a nickname matching `{nickname}`.", ephemeral=True)
        await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)

    async def _deny_unless_manager(self, interaction: discord.Interaction) -> bool:
        member = interaction.user
        if isinstance(member, discord.Member) and (member.guild_permissions.manage_guild or await self.bot.is_admin(member)):
            return False
        await interaction.response.send_message("❌ You need **Manage Server** to do that.", ephemeral=True)
        return True

    @nicktrack_group.command(name="toggle", description="Turn nickname tracking on or off")
    async def slash_toggle(self, interaction: discord.Interaction, enabled: bool):
        if await self._deny_unless_manager(interaction):
            return
        await self.config.guild(interaction.guild).tracking_enabled.set(enabled)
        await interaction.response.send_message(f"✅ Nickname tracking is **{'on' if enabled else 'off'}**.")

    @nicktrack_group.command(name="clear", description="Clear one user's nickname history")
    async def slash_clear(self, interaction: discord.Interaction, user: discord.User):
        if await self._deny_unless_manager(interaction):
            return
        async with self.config.guild(interaction.guild).nicknames() as nicks:
            nicks.pop(str(user.id), None)
        await interaction.response.send_message(f"✅ Cleared nickname history for {user.mention}.", ephemeral=True)
