from __future__ import annotations

import asyncio
import calendar
import logging
import re
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import humanize_list, pagify
from redbot.core.utils.menus import menu

from .timeutils import get_tz, parse_iso, tz_name, utcnow

log = logging.getLogger("red.ariacogs.birthdays")

CHECK_INTERVAL = 300  # seconds
ROLE_DURATION = timedelta(hours=24)
DEFAULT_MESSAGE = "🎂 Happy birthday {mention}! Have a great day! 🎉"
MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
MONTHS["sept"] = 9


def parse_birthday(text: str) -> Optional[Tuple[int, int, Optional[int]]]:
    """Parse '25/12', '25/12/2000', '25 Dec', '25 December 2000', 'Dec 25', '2000-12-25'.
    Slashes and dashes are day-first (UK style), except ISO year-first dates."""
    t = text.strip().lower().replace(",", " ")
    t = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", t)
    day = month = year = None
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", t):
        year, month, day = map(int, m.groups())
    elif m := re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{4}))?", t):
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
    else:
        parts = t.split()
        words = [p for p in parts if p in MONTHS]
        nums = [int(p) for p in parts if p.isdigit()]
        if len(words) != 1 or len(parts) != len(words) + len(nums) or not 1 <= len(nums) <= 2:
            return None
        month = MONTHS[words[0]]
        day = next((n for n in nums if n <= 31), None)
        year = next((n for n in nums if n > 31), None)
        if day is None:
            return None
    if not 1 <= month <= 12:
        return None
    # Validate against a leap year so 29 Feb is accepted.
    if not 1 <= day <= calendar.monthrange(2000, month)[1]:
        return None
    if year is not None:
        if not 1900 <= year <= date.today().year:
            return None
        try:
            date(year, month, day)
        except ValueError:
            return None
    return day, month, year


def is_birthday(today: date, day: int, month: int) -> bool:
    if (today.month, today.day) == (month, day):
        return True
    # 29 Feb birthdays are celebrated on 28 Feb in non-leap years.
    return (month, day) == (2, 29) and not calendar.isleap(today.year) and (today.month, today.day) == (2, 28)


def next_birthday(today: date, day: int, month: int) -> date:
    for year in (today.year, today.year + 1, today.year + 2):
        d = day if (month, day) != (2, 29) or calendar.isleap(year) else 28
        candidate = date(year, month, d)
        if candidate >= today:
            return candidate
    return today


def format_birthday(day: int, month: int, year: Optional[int] = None) -> str:
    s = f"{day} {calendar.month_name[month]}"
    return f"{s} {year}" if year else s


class Birthdays(commands.Cog):
    """Celebrate members' birthdays with a message and a birthday role for 24 hours."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=4815162342, force_registration=True)
        self.config.register_user(day=None, month=None, year=None, timezone="UTC")
        self.config.register_guild(
            enabled=True,
            channel_id=None,
            role_id=None,
            message=DEFAULT_MESSAGE,
            celebrated={},      # user_id -> year last celebrated in this server
            active_roles={},    # user_id -> ISO time the role should be removed
        )
        self._task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self._task = asyncio.create_task(self._loop())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        await self.config.user_from_id(user_id).clear()
        for guild_id, data in (await self.config.all_guilds()).items():
            key = str(user_id)
            if key in data.get("celebrated", {}) or key in data.get("active_roles", {}):
                async with self.config.guild_from_id(guild_id).all() as g:
                    g.get("celebrated", {}).pop(key, None)
                    g.get("active_roles", {}).pop(key, None)

    # ── Background loop ──────────────────────────────────────────────────────

    async def _loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error in birthday loop")
            await asyncio.sleep(CHECK_INTERVAL)

    async def _tick(self):
        now = utcnow()
        users = {
            uid: data for uid, data in (await self.config.all_users()).items()
            if data.get("day") and data.get("month")
        }
        # Whose birthday is it right now, in their own timezone?
        today_for: Dict[int, int] = {}  # user_id -> local year
        for uid, data in users.items():
            local = now.astimezone(get_tz(data.get("timezone")) or get_tz("UTC")).date()
            if is_birthday(local, data["day"], data["month"]):
                today_for[uid] = local.year

        for guild_id, gdata in (await self.config.all_guilds()).items():
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable:
                continue
            if await self.bot.cog_disabled_in_guild(self, guild):
                continue
            await self._expire_roles(guild, gdata, now)
            if not gdata.get("enabled", True) or not (gdata.get("channel_id") or gdata.get("role_id")):
                continue
            for uid, year in today_for.items():
                if gdata.get("celebrated", {}).get(str(uid)) == year:
                    continue
                member = guild.get_member(uid)
                if member is None or member.bot:
                    continue
                await self._celebrate(guild, gdata, member, users[uid], year, now)

    async def _expire_roles(self, guild: discord.Guild, gdata: dict, now: datetime):
        expired = [uid for uid, until in gdata.get("active_roles", {}).items() if parse_iso(until) <= now]
        if not expired:
            return
        role = guild.get_role(gdata.get("role_id") or 0)
        for uid in expired:
            member = guild.get_member(int(uid))
            if role and member and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Birthday is over")
                except discord.HTTPException:
                    log.warning("Couldn't remove birthday role from %s in %s", uid, guild.id)
        async with self.config.guild(guild).active_roles() as active:
            for uid in expired:
                active.pop(uid, None)

    async def _celebrate(self, guild: discord.Guild, gdata: dict, member: discord.Member, udata: dict, year: int, now: datetime):
        # Mark first so a failure can't cause repeat announcements every 5 minutes.
        async with self.config.guild(guild).celebrated() as celebrated:
            celebrated[str(member.id)] = year

        role = guild.get_role(gdata.get("role_id") or 0)
        if role and self._can_assign(guild, role):
            try:
                await member.add_roles(role, reason="Happy birthday!")
                async with self.config.guild(guild).active_roles() as active:
                    active[str(member.id)] = (now + ROLE_DURATION).isoformat()
            except discord.HTTPException:
                log.warning("Couldn't give birthday role to %s in %s", member.id, guild.id)

        channel = guild.get_channel_or_thread(gdata.get("channel_id") or 0)
        if channel and channel.permissions_for(guild.me).send_messages:
            text = self._render(gdata.get("message") or DEFAULT_MESSAGE, member, udata, year)
            try:
                await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))
            except discord.HTTPException:
                log.warning("Couldn't send birthday message in %s", guild.id)

    @staticmethod
    def _can_assign(guild: discord.Guild, role: discord.Role) -> bool:
        me = guild.me
        return me.guild_permissions.manage_roles and role < me.top_role and not role.managed

    @staticmethod
    def _render(template: str, member: discord.Member, udata: dict, year: int) -> str:
        age = (year - udata["year"]) if udata.get("year") else None
        values = {
            "mention": member.mention,
            "user": member.mention,
            "name": member.display_name,
            "server": member.guild.name,
            "age": str(age) if age else "",
            "ordinal_age": _ordinal(age) if age else "",
        }
        out = re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1).lower(), m.group(0)), template)
        return re.sub(r"  +", " ", out).strip()[:2000]

    # ── User commands ────────────────────────────────────────────────────────

    @commands.hybrid_group(name="birthday", aliases=["bday"], fallback="show")
    @app_commands.describe(user="Whose birthday to show (defaults to you)")
    async def birthday(self, ctx: commands.Context, user: Optional[discord.User] = None):
        """Show your birthday, or someone else's.

        `[p]birthday set 25/12` · `[p]birthday set 25 December 2000`
        `[p]birthday timezone Europe/London` · `[p]birthday upcoming`
        """
        user = user or ctx.author
        data = await self.config.user(user).all()
        if not data["day"]:
            if user == ctx.author:
                return await ctx.send(f"You haven't set your birthday. Use `{ctx.clean_prefix}birthday set 25/12`.", ephemeral=True)
            return await ctx.send(f"{user.display_name} hasn't set their birthday.", ephemeral=True)
        # Only show the year (age) to the person themselves.
        year = data["year"] if user == ctx.author else None
        local_today = utcnow().astimezone(get_tz(data["timezone"]) or get_tz("UTC")).date()
        nxt = next_birthday(local_today, data["day"], data["month"])
        days = (nxt - local_today).days
        when = "today! 🎉" if days <= 0 else ("tomorrow" if days == 1 else f"in {days} days")
        await ctx.send(
            f"🎂 {'Your' if user == ctx.author else user.display_name + chr(39) + 's'} birthday is "
            f"**{format_birthday(data['day'], data['month'], year)}** — {when}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @birthday.command(name="set")
    @app_commands.describe(date="e.g. 25/12, 25 December, or 25/12/2000 to show your age")
    async def birthday_set(self, ctx: commands.Context, *, date: str):
        """Set your birthday. Day first: `25/12`, `25 Dec`, `25/12/2000`.

        Adding the year lets servers show your age in the birthday message.
        Your year is never shown to other people by the birthday commands.
        """
        parsed = parse_birthday(date)
        if not parsed:
            return await ctx.send("❌ I couldn't read that date. Try `25/12`, `25 December` or `25/12/2000` (day first).", ephemeral=True)
        day, month, year = parsed
        async with self.config.user(ctx.author).all() as data:
            data.update(day=day, month=month, year=year)
            tz = data["timezone"]
        msg = f"✅ Birthday set to **{format_birthday(day, month, year)}**."
        if tz == "UTC":
            msg += f"\nTip: set your timezone with `{ctx.clean_prefix}birthday timezone Europe/London` so it starts at your midnight."
        await ctx.send(msg, ephemeral=True)

    @birthday.command(name="remove", aliases=["clear", "delete"])
    async def birthday_remove(self, ctx: commands.Context):
        """Remove your birthday."""
        await self.config.user(ctx.author).clear()
        await ctx.send("✅ Your birthday has been removed.", ephemeral=True)

    @birthday.command(name="timezone", aliases=["tz"])
    @app_commands.describe(timezone="IANA timezone, e.g. Europe/London")
    async def birthday_timezone(self, ctx: commands.Context, timezone: Optional[str] = None):
        """Show or set your timezone, so your birthday starts at your local midnight."""
        if timezone is None:
            return await ctx.send(f"🕒 Your timezone is **{await self.config.user(ctx.author).timezone()}**.", ephemeral=True)
        tz = get_tz(timezone)
        if tz is None:
            return await ctx.send(
                "❌ Unknown timezone. Use a name like `Europe/London` — "
                "<https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>",
                ephemeral=True,
            )
        await self.config.user(ctx.author).timezone.set(tz_name(tz))
        await ctx.send(f"✅ Timezone set to **{tz_name(tz)}**.", ephemeral=True)

    @birthday_timezone.autocomplete("timezone")
    async def _tz_autocomplete(self, interaction: discord.Interaction, current: str):
        try:
            from zoneinfo import available_timezones

            zones = sorted(available_timezones())
        except Exception:
            zones = ["UTC", "Europe/London"]
        return [app_commands.Choice(name=z, value=z) for z in zones if current.lower() in z.lower()][:25]

    @commands.guild_only()
    @birthday.command(name="upcoming", aliases=["list"])
    async def birthday_upcoming(self, ctx: commands.Context):
        """Upcoming birthdays in this server."""
        today = utcnow().date()
        rows = []
        for uid, data in (await self.config.all_users()).items():
            member = ctx.guild.get_member(uid)
            if member is None or not data.get("day"):
                continue
            nxt = next_birthday(today, data["day"], data["month"])
            rows.append((nxt, member))
        if not rows:
            return await ctx.send("📭 Nobody here has set a birthday yet.")
        rows.sort(key=lambda r: (r[0], r[1].display_name.lower()))
        lines = []
        for nxt, member in rows:
            days = (nxt - today).days
            when = "**today** 🎉" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
            lines.append(f"`{nxt.day:>2} {calendar.month_abbr[nxt.month]}` {member.mention} — {when}")
        color = await ctx.embed_color()
        pages = list(pagify("\n".join(lines), page_length=1800))
        embeds = [
            discord.Embed(title="🎂 Upcoming birthdays", description=p, color=color).set_footer(
                text=f"Page {i}/{len(pages)} · {len(rows)} birthdays"
            )
            for i, p in enumerate(pages, 1)
        ]
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0])
        else:
            await menu(ctx, embeds)

    # ── Admin settings ───────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @commands.group(name="birthdayset", aliases=["bdayset"])
    async def birthdayset(self, ctx: commands.Context):
        """Configure birthday announcements and the birthday role."""

    @birthdayset.command(name="role")
    async def bset_role(self, ctx: commands.Context, *, role: Optional[discord.Role] = None):
        """Set the role given for 24 hours on someone's birthday. Leave empty to turn off."""
        if role is None:
            await self.config.guild(ctx.guild).role_id.set(None)
            return await ctx.send("✅ Birthday role turned off.")
        if role.managed or role.is_default():
            return await ctx.send("❌ That role can't be assigned.")
        if not ctx.guild.me.guild_permissions.manage_roles:
            return await ctx.send("❌ I need the **Manage Roles** permission.")
        if role >= ctx.guild.me.top_role:
            return await ctx.send(f"❌ {role.mention} is above my highest role, so I can't give it out. Move my role higher first.",
                                  allowed_mentions=discord.AllowedMentions.none())
        await self.config.guild(ctx.guild).role_id.set(role.id)
        await ctx.send(f"✅ Members will get {role.mention} for 24 hours on their birthday.", allowed_mentions=discord.AllowedMentions.none())

    @birthdayset.command(name="channel")
    async def bset_channel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        """Set the channel for birthday messages. Leave empty to turn messages off."""
        if channel is None:
            await self.config.guild(ctx.guild).channel_id.set(None)
            return await ctx.send("✅ Birthday messages turned off.")
        if not channel.permissions_for(ctx.guild.me).send_messages:
            return await ctx.send(f"❌ I can't send messages in {channel.mention}.")
        await self.config.guild(ctx.guild).channel_id.set(channel.id)
        await ctx.send(f"✅ Birthday messages will be posted in {channel.mention}.")

    @birthdayset.command(name="message")
    async def bset_message(self, ctx: commands.Context, *, message: Optional[str] = None):
        """Set the birthday message. Leave empty to reset to the default.

        **Variables:** `{mention}` `{name}` `{server}` `{age}` `{ordinal_age}`
        Age is only filled in if the member saved their birth year.
        Example: `Happy {ordinal_age} birthday {mention}! 🎂`
        """
        await self.config.guild(ctx.guild).message.set(message or DEFAULT_MESSAGE)
        preview = self._render(message or DEFAULT_MESSAGE, ctx.author, {"year": utcnow().year - 25}, utcnow().year)
        await ctx.send(f"✅ Message saved. Preview:\n{preview}", allowed_mentions=discord.AllowedMentions.none())

    @birthdayset.command(name="toggle")
    async def bset_toggle(self, ctx: commands.Context, enabled: bool):
        """Turn birthday celebrations on or off in this server."""
        await self.config.guild(ctx.guild).enabled.set(enabled)
        await ctx.send(f"✅ Birthday celebrations are **{'on' if enabled else 'off'}**.")

    @birthdayset.command(name="test")
    async def bset_test(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Run a birthday celebration now to test your setup.

        Sends the message and gives the role (removed again after 24 hours).
        It doesn't count as the member's real birthday this year.
        """
        member = member or ctx.author
        gdata = await self.config.guild(ctx.guild).all()
        if not (gdata["channel_id"] or gdata["role_id"]):
            return await ctx.send("❌ Set a channel and/or role first.")
        udata = await self.config.user(member).all()
        now = utcnow()
        # Don't let the test count as this year's real celebration.
        previous = gdata["celebrated"].get(str(member.id))
        await self._celebrate(ctx.guild, gdata, member, udata, now.year, now)
        async with self.config.guild(ctx.guild).celebrated() as celebrated:
            if previous is None:
                celebrated.pop(str(member.id), None)
            else:
                celebrated[str(member.id)] = previous
        await ctx.tick()

    @birthdayset.command(name="settings", aliases=["show"])
    async def bset_settings(self, ctx: commands.Context):
        """Show this server's birthday settings."""
        g = await self.config.guild(ctx.guild).all()
        channel = ctx.guild.get_channel(g["channel_id"] or 0)
        role = ctx.guild.get_role(g["role_id"] or 0)
        problems = []
        if role and not self._can_assign(ctx.guild, role):
            problems.append("I can't assign the birthday role (check Manage Roles and role order).")
        if channel and not channel.permissions_for(ctx.guild.me).send_messages:
            problems.append(f"I can't send messages in {channel.mention}.")
        embed = discord.Embed(title="🎂 Birthday settings", color=await ctx.embed_color())
        embed.add_field(name="Enabled", value="Yes" if g["enabled"] else "No")
        embed.add_field(name="Channel", value=channel.mention if channel else "Off")
        embed.add_field(name="Role (24h)", value=role.mention if role else "Off")
        embed.add_field(name="Message", value=g["message"][:1024], inline=False)
        active = [ctx.guild.get_member(int(u)) for u in g["active_roles"]]
        if active := [m.mention for m in active if m]:
            embed.add_field(name="Celebrating now", value=humanize_list(active)[:1024], inline=False)
        if problems:
            embed.add_field(name="⚠️ Problems", value="\n".join(problems), inline=False)
        await ctx.send(embed=embed)


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"
