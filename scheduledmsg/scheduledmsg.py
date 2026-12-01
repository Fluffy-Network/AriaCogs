from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional, Tuple, Union

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import pagify
from redbot.core.utils.menus import menu

from .timeutils import (
    RECURRENCES,
    advance_past,
    drop_tokens,
    get_tz,
    parse_iso,
    parse_when,
    tz_name,
    utcnow,
)

log = logging.getLogger("red.ariacogs.scheduledmsg")

CHECK_INTERVAL = 20
MAX_PER_GUILD = 100

NAMED_COLORS = {
    "red": 0xED4245, "green": 0x57F287, "blue": 0x3498DB, "yellow": 0xFEE75C,
    "orange": 0xE67E22, "purple": 0x9B59B6, "pink": 0xEB459E, "cyan": 0x1ABC9C,
    "teal": 0x1ABC9C, "white": 0xFFFFFF, "black": 0x000000, "blurple": 0x5865F2,
    "grey": 0x95A5A6, "gray": 0x95A5A6, "gold": 0xF1C40F, "magenta": 0xFF00FF,
    "navy": 0x000080,
}
BOOL_FLAGS = set(RECURRENCES) | {"once", "silent", "loud"}
VALUE_FLAGS = {"title", "color", "colour"}

Destination = Union[discord.TextChannel, discord.Thread, discord.VoiceChannel]


def parse_color(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    value = value.lower().strip()
    if value in NAMED_COLORS:
        return NAMED_COLORS[value]
    value = value.removeprefix("#").removeprefix("0x")
    if re.fullmatch(r"[0-9a-f]{6}", value):
        return int(value, 16)
    return None


def parse_flags(text: str) -> Tuple[dict, str]:
    """Consume leading ``--flag`` / ``--flag value`` tokens. Preserves the rest verbatim."""
    flags: dict = {}
    text = text.strip()
    while True:
        m = re.match(r"^--(\w+)(?=\s|$)", text)
        if not m or m.group(1).lower() not in BOOL_FLAGS | VALUE_FLAGS:
            break
        name = m.group(1).lower()
        text = text[m.end():].lstrip()
        if name in BOOL_FLAGS:
            flags[name] = True
            continue
        vm = re.match(r'"([^"]*)"|\'([^\']*)\'|(\S+)', text)
        if not vm:
            break
        flags["color" if name == "colour" else name] = next(g for g in vm.groups() if g is not None)
        text = text[vm.end():].lstrip()
    return flags, text


def apply_flags(msg: dict, flags: dict) -> Optional[str]:
    """Apply parsed flags to a stored message dict. Returns an error string or None."""
    for r in RECURRENCES:
        if flags.get(r):
            msg["recurring"] = r
    if flags.get("once"):
        msg["recurring"] = None
    if flags.get("silent"):
        msg["silent"] = True
    if flags.get("loud"):
        msg["silent"] = False
    if "title" in flags:
        msg["embed_title"] = None if flags["title"].lower() == "none" else flags["title"][:256]
    if "color" in flags:
        color = parse_color(flags["color"])
        if color is None:
            return f"Unknown colour `{flags['color']}`. Use a hex code like `#5865F2` or a name like `blue`."
        msg["embed_color"] = color
    return None


class ScheduledMessage(commands.Cog):
    """Schedule one-off or recurring messages in your server's channels."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=1234567890, force_registration=True)
        self.config.register_guild(scheduled_messages=[], timezone="UTC")
        self._task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self._task = asyncio.create_task(self._scheduler_loop())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        # Scheduled messages belong to the server; we only anonymise the author.
        for guild_id, data in (await self.config.all_guilds()).items():
            if any(m.get("author_id") == user_id for m in data.get("scheduled_messages", [])):
                async with self.config.guild_from_id(guild_id).scheduled_messages() as msgs:
                    for m in msgs:
                        if m.get("author_id") == user_id:
                            m["author_id"] = 0

    # ── Scheduler ────────────────────────────────────────────────────────────

    async def _scheduler_loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._check_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error while checking scheduled messages")
            await asyncio.sleep(CHECK_INTERVAL)

    async def _check_due(self):
        now = utcnow()
        for guild_id, data in (await self.config.all_guilds()).items():
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable:
                continue
            due = [
                m for m in data.get("scheduled_messages", [])
                if not m.get("paused") and parse_iso(m["time"]) <= now
            ]
            if not due:
                continue
            tz = get_tz(data.get("timezone")) or get_tz("UTC")
            dropped = set()
            for msg in due:
                channel = guild.get_channel_or_thread(msg["channel_id"])
                if channel is None:
                    log.info("Dropping scheduled message %s in %s: channel deleted", msg["id"], guild_id)
                    dropped.add(msg["id"])
                    continue
                try:
                    await self._send(channel, msg)
                except discord.HTTPException:
                    log.warning("Failed to send scheduled message %s in %s", msg["id"], guild_id, exc_info=True)

            due_ids = {m["id"] for m in due}
            async with self.config.guild(guild).scheduled_messages() as messages:
                keep = []
                for m in messages:
                    if m["id"] not in due_ids:
                        keep.append(m)
                    elif m["id"] not in dropped and m.get("recurring"):
                        m["time"] = advance_past(parse_iso(m["time"]), m["recurring"], tz, now).isoformat()
                        keep.append(m)
                messages[:] = keep

    async def _send(self, channel: Destination, msg: dict, *, preview: bool = False):
        perms = channel.permissions_for(channel.guild.me)
        if not perms.send_messages:
            log.info("Missing Send Messages in %s; skipping scheduled message %s", channel.id, msg.get("id"))
            return
        content = msg["content"]
        if preview:
            mentions = discord.AllowedMentions.none()
        else:
            mentions = discord.AllowedMentions(
                everyone=("@everyone" in content or "@here" in content) and perms.mention_everyone,
                roles=[discord.Object(int(r)) for r in re.findall(r"<@&(\d+)>", content)] or False,
                users=[discord.Object(int(u)) for u in re.findall(r"<@!?(\d+)>", content)] or False,
            )
        kwargs = {"allowed_mentions": mentions, "silent": bool(msg.get("silent"))}
        if msg.get("embed_title"):
            color = msg.get("embed_color")
            if color is None:
                color = await self.bot.get_embed_color(channel)
            embed = discord.Embed(title=msg["embed_title"], description=content, color=color)
            # Embeds can't ping, so put any mentions in the message content too.
            pings = " ".join(re.findall(r"<@[!&]?\d+>|@everyone|@here", content))
            await channel.send(pings or None, embed=embed, **kwargs)
        else:
            await channel.send(content, **kwargs)

    # ── Helpers ──────────────────────────────────────────────────────────────

    async def _guild_tz(self, guild: discord.Guild):
        return get_tz(await self.config.guild(guild).timezone()) or get_tz("UTC")

    @staticmethod
    def _mention_problem(author: discord.Member, channel: Destination, content: str) -> Optional[str]:
        """Stop people scheduling pings they couldn't send themselves."""
        perms = channel.permissions_for(author)
        if perms.mention_everyone:
            return None
        if "@everyone" in content or "@here" in content:
            return "You don't have permission to mention @everyone/@here in that channel."
        for rid in re.findall(r"<@&(\d+)>", content):
            role = channel.guild.get_role(int(rid))
            if role and not role.mentionable:
                return f"You don't have permission to ping {role.name}."
        return None

    async def _can_manage(self, ctx: commands.Context, msg: dict) -> bool:
        return msg.get("author_id") == ctx.author.id or await self.bot.is_mod(ctx.author)

    def _describe_when(self, msg: dict) -> str:
        t = parse_iso(msg["time"])
        return f"{discord.utils.format_dt(t, 'F')} ({discord.utils.format_dt(t, 'R')})"

    # ── Commands ─────────────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.mod_or_permissions(manage_messages=True)
    @commands.group(name="schedule", aliases=["sm", "schedmsg"], invoke_without_command=True)
    async def schedule(self, ctx: commands.Context, channel: Optional[Destination] = None, *, rest: Optional[str] = None):
        """Schedule a message to be sent later.

        **Usage:** `[p]schedule #channel <when> [flags] <message>`

        **Examples:**
        `[p]sm #general 0200 Hey early birds!`
        `[p]sm #general tomorrow 9am Good morning!`
        `[p]sm #announcements 2026-12-25 09:00 --title "Merry Christmas" 🎄`
        `[p]sm #standup weekdays 09:30 --silent Stand-up in 5`

        **Repeat:** start the time with `daily`, `weekdays`, `weekly`, `monthly` (or use `--daily` etc.)
        **Flags:** `--title "Title"` (send as embed), `--color blue`, `--silent` (no push notification)

        Times use this server's timezone — see `[p]schedule timezone`.
        """
        if channel is None or not rest:
            return await ctx.send_help()
        await self._create(ctx, channel, rest)

    @schedule.command(name="message", aliases=["add", "create"])
    async def schedule_message(self, ctx: commands.Context, channel: Destination, *, rest: str):
        """Schedule a message. Same syntax as `[p]schedule`."""
        await self._create(ctx, channel, rest)

    async def _create(self, ctx: commands.Context, channel: Destination, rest: str):
        msg: dict = {"recurring": None, "embed_title": None, "embed_color": None, "silent": False}

        flags, text = parse_flags(rest)
        tokens = text.split()
        if tokens and tokens[0].lower() in RECURRENCES:
            flags[tokens[0].lower()] = True
            text = drop_tokens(text, 1)
            tokens = tokens[1:]

        tz = await self._guild_tz(ctx.guild)
        when, used = parse_when(tokens, tz, allow_hhmm=True)
        if when is None:
            return await ctx.send(
                "❌ I couldn't understand that time. Try `0200`, `14:30`, `2pm`, `tomorrow 9am`, "
                "`friday 17:00`, `2026-12-25 09:00` or `2h`."
            )
        more_flags, content = parse_flags(drop_tokens(text, used))
        flags.update(more_flags)
        if err := apply_flags(msg, flags):
            return await ctx.send(f"❌ {err}")

        if not content:
            return await ctx.send("❌ You need to provide some message content.")
        limit = 4096 if msg["embed_title"] else 2000
        if len(content) > limit:
            return await ctx.send(f"❌ That's too long — the limit is {limit} characters.")
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.send_messages or (msg["embed_title"] and not perms.embed_links):
            return await ctx.send(f"❌ I can't send {'embeds' if msg['embed_title'] else 'messages'} in {channel.mention}.")
        if problem := self._mention_problem(ctx.author, channel, content):
            return await ctx.send(f"❌ {problem}")

        async with self.config.guild(ctx.guild).scheduled_messages() as messages:
            if len(messages) >= MAX_PER_GUILD:
                return await ctx.send(f"❌ This server already has {MAX_PER_GUILD} scheduled messages.")
            msg_id = max((m.get("id", 0) for m in messages), default=0) + 1
            msg.update(
                id=msg_id,
                channel_id=channel.id,
                author_id=ctx.author.id,
                time=when.isoformat(),
                content=content,
                paused=False,
                created_at=utcnow().isoformat(),
            )
            messages.append(msg)

        await ctx.send(embed=await self._info_embed(ctx, msg, title="✅ Message scheduled"))

    async def _info_embed(self, ctx: commands.Context, msg: dict, *, title: str) -> discord.Embed:
        channel = ctx.guild.get_channel_or_thread(msg["channel_id"])
        embed = discord.Embed(title=title, description=msg["content"][:4000], color=await ctx.embed_color())
        embed.add_field(name="ID", value=str(msg["id"]))
        embed.add_field(name="Channel", value=channel.mention if channel else "*deleted*")
        author = ctx.guild.get_member(msg.get("author_id", 0))
        embed.add_field(name="By", value=author.mention if author else "Unknown")
        embed.add_field(name="Next send" if msg.get("recurring") else "Sends", value=self._describe_when(msg), inline=False)
        extras = []
        if msg.get("recurring"):
            extras.append(f"🔁 {msg['recurring']}")
        if msg.get("embed_title"):
            c = msg.get("embed_color")
            extras.append(f"📎 embed “{msg['embed_title']}”" + (f" #{c:06x}" if c is not None else ""))
        if msg.get("silent"):
            extras.append("🔕 silent")
        if msg.get("paused"):
            extras.append("⏸️ paused")
        if extras:
            embed.add_field(name="Options", value=" · ".join(extras), inline=False)
        return embed

    @schedule.command(name="list", aliases=["ls"])
    async def schedule_list(self, ctx: commands.Context, channel: Optional[Destination] = None):
        """List scheduled messages (optionally only for one channel)."""
        messages = await self.config.guild(ctx.guild).scheduled_messages()
        if channel:
            messages = [m for m in messages if m["channel_id"] == channel.id]
        if not messages:
            return await ctx.send("📭 There are no scheduled messages.")

        lines = []
        for m in sorted(messages, key=lambda m: parse_iso(m["time"])):
            ch = ctx.guild.get_channel_or_thread(m["channel_id"])
            tags = [ch.mention if ch else "*deleted channel*"]
            if m.get("recurring"):
                tags.append(f"🔁 {m['recurring']}")
            if m.get("embed_title"):
                tags.append("📎")
            if m.get("paused"):
                tags.append("⏸️ paused")
            preview = m["content"].replace("\n", " ")
            preview = preview if len(preview) <= 80 else preview[:77] + "…"
            t = parse_iso(m["time"])
            lines.append(f"`{m['id']}` · {discord.utils.format_dt(t, 'f')} · {' · '.join(tags)}\n{preview}")

        color = await ctx.embed_color()
        pages = list(pagify("\n\n".join(lines), delims=["\n\n"], page_length=1800))
        embeds = [
            discord.Embed(title="📋 Scheduled messages", description=p, color=color).set_footer(
                text=f"Page {i}/{len(pages)} · {len(messages)} total"
            )
            for i, p in enumerate(pages, 1)
        ]
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0])
        else:
            await menu(ctx, embeds)

    @schedule.command(name="info", aliases=["details", "show"])
    async def schedule_info(self, ctx: commands.Context, message_id: int):
        """Show details of a scheduled message."""
        msg = next((m for m in await self.config.guild(ctx.guild).scheduled_messages() if m["id"] == message_id), None)
        if not msg:
            return await ctx.send(f"❌ No scheduled message with ID `{message_id}`.")
        await ctx.send(embed=await self._info_embed(ctx, msg, title=f"📨 Scheduled message #{message_id}"))

    @schedule.command(name="preview", aliases=["test"])
    async def schedule_preview(self, ctx: commands.Context, message_id: int):
        """Send a copy of a scheduled message here, without pinging anyone."""
        msg = next((m for m in await self.config.guild(ctx.guild).scheduled_messages() if m["id"] == message_id), None)
        if not msg:
            return await ctx.send(f"❌ No scheduled message with ID `{message_id}`.")
        await self._send(ctx.channel, msg, preview=True)

    @schedule.command(name="cancel", aliases=["remove", "delete", "rm"])
    async def schedule_cancel(self, ctx: commands.Context, message_id: int):
        """Cancel a scheduled message."""
        async with self.config.guild(ctx.guild).scheduled_messages() as messages:
            msg = next((m for m in messages if m["id"] == message_id), None)
            if not msg:
                return await ctx.send(f"❌ No scheduled message with ID `{message_id}`.")
            if not await self._can_manage(ctx, msg):
                return await ctx.send("❌ You can only cancel your own scheduled messages.")
            messages.remove(msg)
        await ctx.send(f"✅ Cancelled scheduled message `{message_id}`.")

    async def _set_paused(self, ctx: commands.Context, message_id: int, paused: bool):
        tz = await self._guild_tz(ctx.guild)
        async with self.config.guild(ctx.guild).scheduled_messages() as messages:
            msg = next((m for m in messages if m["id"] == message_id), None)
            if not msg:
                return await ctx.send(f"❌ No scheduled message with ID `{message_id}`.")
            if not await self._can_manage(ctx, msg):
                return await ctx.send("❌ You can only change your own scheduled messages.")
            msg["paused"] = paused
            if not paused and parse_iso(msg["time"]) <= utcnow():
                if not msg.get("recurring"):
                    msg["paused"] = True
                    return await ctx.send("❌ That message's send time has passed. Edit its time first.")
                msg["time"] = advance_past(parse_iso(msg["time"]), msg["recurring"], tz).isoformat()
            when = self._describe_when(msg)
        await ctx.send(f"{'⏸️ Paused' if paused else '▶️ Resumed'} `{message_id}`." + ("" if paused else f" Next send: {when}"))

    @schedule.command(name="pause")
    async def schedule_pause(self, ctx: commands.Context, message_id: int):
        """Pause a scheduled message without deleting it."""
        await self._set_paused(ctx, message_id, True)

    @schedule.command(name="resume")
    async def schedule_resume(self, ctx: commands.Context, message_id: int):
        """Resume a paused scheduled message."""
        await self._set_paused(ctx, message_id, False)

    @schedule.command(name="edit")
    async def schedule_edit(self, ctx: commands.Context, message_id: int, *, changes: str):
        """Edit a scheduled message's time, options and/or content.

        Everything is optional, in this order: `[flags] [new time] [flags] [new content]`

        **Examples:**
        `[p]sm edit 5 15:00` — just move it
        `[p]sm edit 5 New text here` — just change the text
        `[p]sm edit 5 --weekly --title "Weekly" friday 17:00 Updated text`
        `[p]sm edit 5 --once` — stop repeating · `--title none` — send as plain text
        """
        tz = await self._guild_tz(ctx.guild)
        flags, text = parse_flags(changes)
        tokens = text.split()
        when, used = parse_when(tokens, tz, allow_hhmm=True)
        more_flags, content = parse_flags(drop_tokens(text, used))
        flags.update(more_flags)

        async with self.config.guild(ctx.guild).scheduled_messages() as messages:
            msg = next((m for m in messages if m["id"] == message_id), None)
            if not msg:
                return await ctx.send(f"❌ No scheduled message with ID `{message_id}`.")
            if not await self._can_manage(ctx, msg):
                return await ctx.send("❌ You can only edit your own scheduled messages.")
            updated = dict(msg)
            if err := apply_flags(updated, flags):
                return await ctx.send(f"❌ {err}")
            if when:
                updated["time"] = when.isoformat()
            if content:
                updated["content"] = content
            limit = 4096 if updated.get("embed_title") else 2000
            if len(updated["content"]) > limit:
                return await ctx.send(f"❌ That's too long — the limit is {limit} characters.")
            channel = ctx.guild.get_channel_or_thread(updated["channel_id"])
            if channel and (problem := self._mention_problem(ctx.author, channel, updated["content"])):
                return await ctx.send(f"❌ {problem}")
            if updated == msg:
                return await ctx.send("❌ Nothing to change. See `[p]help schedule edit`.")
            msg.update(updated)
        await ctx.send(embed=await self._info_embed(ctx, msg, title=f"✏️ Updated #{message_id}"))

    @commands.admin_or_permissions(manage_guild=True)
    @schedule.command(name="timezone", aliases=["tz"])
    async def schedule_timezone(self, ctx: commands.Context, timezone: Optional[str] = None):
        """Show or set the timezone used for scheduled message times.

        Use an IANA name like `Europe/London` or `America/New_York`.
        Already-scheduled messages keep their exact send time; repeating
        messages will follow the new timezone's clock from the next send.
        """
        if timezone is None:
            tz = await self._guild_tz(ctx.guild)
            return await ctx.send(f"🕒 This server's timezone is **{tz_name(tz)}** (it's {utcnow().astimezone(tz):%H:%M} there).")
        tz = get_tz(timezone)
        if tz is None:
            return await ctx.send(
                "❌ Unknown timezone. Use a name like `Europe/London` — "
                "<https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>"
            )
        await self.config.guild(ctx.guild).timezone.set(tz_name(tz))
        await ctx.send(f"✅ Timezone set to **{tz_name(tz)}** (it's {utcnow().astimezone(tz):%H:%M} there).")

