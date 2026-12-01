from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Optional

import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import pagify
from redbot.core.utils.menus import menu

from .timeutils import (
    FORMAT_HELP,
    RECURRENCES,
    advance_past,
    drop_tokens,
    get_tz,
    parse_iso,
    parse_when,
    tz_name,
    utcnow,
)

log = logging.getLogger("red.ariacogs.reminders")

MAX_REMINDERS = 25
CHECK_INTERVAL = 15
SNOOZE_OPTIONS = (("10m", 10), ("1h", 60), ("1d", 1440))


class SnoozeView(discord.ui.View):
    """Buttons attached to a fired reminder: snooze it, or dismiss the buttons."""

    def __init__(self, cog: "Reminders", user_id: int, reminder: dict):
        super().__init__(timeout=3600)
        self.cog = cog
        self.user_id = user_id
        self.reminder = reminder
        self.message: Optional[discord.Message] = None
        for label, minutes in SNOOZE_OPTIONS:
            button = discord.ui.Button(label=f"Snooze {label}", emoji="💤", style=discord.ButtonStyle.secondary)
            button.callback = self._make_callback(minutes)
            self.add_item(button)

    def _make_callback(self, minutes: int):
        async def callback(interaction: discord.Interaction):
            when = utcnow() + timedelta(minutes=minutes)
            rid = await self.cog.add_reminder(
                self.user_id,
                self.reminder["content"],
                when,
                channel_id=self.reminder.get("channel_id"),
                guild_id=self.reminder.get("guild_id"),
            )
            if rid is None:
                return await interaction.response.send_message(
                    f"❌ You already have {MAX_REMINDERS} reminders.", ephemeral=True
                )
            self.stop()
            await interaction.response.edit_message(view=None)
            await interaction.followup.send(
                f"💤 Snoozed — I'll remind you again {discord.utils.format_dt(when, 'R')} (ID `{rid}`).",
                ephemeral=interaction.guild is not None,
            )

        return callback

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("That's not your reminder.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


QUICK_TIMES = (
    ("20 min", ["20m"]),
    ("1 hour", ["1h"]),
    ("3 hours", ["3h"]),
    ("Tomorrow 9am", ["tomorrow", "9am"]),
    ("Next week", ["1w"]),
)


def _message_summary(message: discord.Message) -> str:
    text = message.content.strip()
    if not text:
        if message.attachments:
            text = f"📎 {message.attachments[0].filename}"
        elif message.embeds:
            text = message.embeds[0].title or "an embed"
        else:
            text = "a message"
    if len(text) > 300:
        text = text[:297] + "…"
    where = f" in #{message.channel.name}" if getattr(message.channel, "name", None) else ""
    return f"💬 **{message.author.display_name}**{where}: {text}"


class CustomTimeModal(discord.ui.Modal, title="Remind me about this message"):
    when = discord.ui.TextInput(label="When?", placeholder="e.g. 2h, tomorrow 6pm, friday 17:00", max_length=50)
    note = discord.ui.TextInput(
        label="Note (optional)", style=discord.TextStyle.paragraph, required=False, max_length=500,
        placeholder="Anything you want to remember about it",
    )

    def __init__(self, view: "MessageReminderView"):
        super().__init__()
        self.view = view

    async def on_submit(self, interaction: discord.Interaction):
        tz = await self.view.cog._user_tz(interaction.user)
        when, used = parse_when(str(self.when.value).split(), tz, bare_minutes=True)
        if when is None or used != len(str(self.when.value).split()):
            return await interaction.response.send_message(
                f"❌ I couldn't understand `{self.when.value}`. Try:\n{FORMAT_HELP}", ephemeral=True
            )
        await self.view.finish(interaction, when, note=str(self.note.value or "").strip(), edit=False)


class MessageReminderView(discord.ui.View):
    """Quick-pick buttons shown after right-click → Apps → Remind me."""

    def __init__(self, cog: "Reminders", user: discord.abc.User, message: discord.Message):
        super().__init__(timeout=300)
        self.cog = cog
        self.user = user
        self.message = message
        for label, tokens in QUICK_TIMES:
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)
            button.callback = self._quick(tokens)
            self.add_item(button)
        custom = discord.ui.Button(label="Custom…", emoji="✏️", style=discord.ButtonStyle.secondary)
        custom.callback = self._custom
        self.add_item(custom)

    def _quick(self, tokens):
        async def callback(interaction: discord.Interaction):
            tz = await self.cog._user_tz(interaction.user)
            when, _ = parse_when(tokens, tz)
            await self.finish(interaction, when, edit=True)

        return callback

    async def _custom(self, interaction: discord.Interaction):
        await interaction.response.send_modal(CustomTimeModal(self))

    async def finish(self, interaction: discord.Interaction, when, *, note: str = "", edit: bool):
        content = _message_summary(self.message)
        if note:
            content = f"{note}\n\n{content}"
        rid = await self.cog.add_reminder(
            self.user.id,
            content,
            when,
            channel_id=None,  # personal: delivered by DM
            guild_id=self.message.guild.id if self.message.guild else None,
            jump_url=self.message.jump_url,
            fallback_channel_id=self.message.channel.id if self.message.guild else None,
        )
        if rid is None:
            text = f"❌ You already have {MAX_REMINDERS} reminders. Cancel one with `/remindcancel`."
        else:
            text = (
                f"⏰ Got it — I'll DM you about [this message]({self.message.jump_url}) "
                f"{discord.utils.format_dt(when, 'R')} ({discord.utils.format_dt(when, 'f')}). ID `{rid}`."
            )
        self.stop()
        if edit:
            await interaction.response.edit_message(content=text, view=None)
        else:
            await interaction.response.send_message(text, ephemeral=True)
            try:
                await self.origin.edit_original_response(view=None)
            except (discord.HTTPException, AttributeError):
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user.id


class Reminders(commands.Cog):
    """Personal reminders that DM you or ping you in a channel."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=1029384756, force_registration=True)
        self.config.register_user(reminders=[], timezone="UTC")
        self._task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self._task = asyncio.create_task(self._scheduler_loop())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        await self.config.user_from_id(user_id).clear()

    # ── Scheduler ────────────────────────────────────────────────────────────

    async def _scheduler_loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._check_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error while checking reminders")
            await asyncio.sleep(CHECK_INTERVAL)

    async def _check_due(self):
        now = utcnow()
        for user_id, data in (await self.config.all_users()).items():
            due = [r for r in data.get("reminders", []) if parse_iso(r["time"]) <= now]
            if not due:
                continue
            tz = get_tz(data.get("timezone")) or get_tz("UTC")
            for reminder in due:
                try:
                    await self._fire(user_id, reminder)
                except Exception:
                    log.exception("Failed to deliver reminder %s for user %s", reminder.get("id"), user_id)

            due_ids = {r["id"] for r in due}
            # Re-read under the config lock so edits made while we were sending aren't lost.
            async with self.config.user_from_id(user_id).reminders() as reminders:
                keep = []
                for r in reminders:
                    if r["id"] not in due_ids:
                        keep.append(r)
                    elif r.get("recurring"):
                        r["time"] = advance_past(parse_iso(r["time"]), r["recurring"], tz, now).isoformat()
                        keep.append(r)
                reminders[:] = keep

    async def _fire(self, user_id: int, reminder: dict):
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.HTTPException:
                return

        content = reminder["content"]
        embed = discord.Embed(title="⏰ Reminder", description=content[:4096], color=discord.Color.blurple())
        try:
            embed.timestamp = parse_iso(reminder["created_at"])
            embed.set_footer(text="Set")
        except (KeyError, ValueError):
            pass
        if reminder.get("recurring"):
            embed.add_field(name="Repeats", value=reminder["recurring"].capitalize())
        if reminder.get("jump_url"):
            embed.add_field(name="Context", value=f"[Jump to message]({reminder['jump_url']})")

        view = SnoozeView(self, user_id, reminder)
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=[user])

        channel_id = reminder.get("channel_id")
        if channel_id:
            channel = self.bot.get_channel(channel_id)
            if isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                perms = channel.permissions_for(channel.guild.me)
                if perms.send_messages and perms.embed_links:
                    try:
                        view.message = await channel.send(
                            user.mention, embed=embed, view=view, allowed_mentions=mentions
                        )
                        return
                    except discord.HTTPException:
                        pass

        try:
            view.message = await user.send(embed=embed, view=view)
            return
        except discord.HTTPException:
            pass

        # DMs closed: fall back to the channel the reminder came from, if we know it.
        fallback = self.bot.get_channel(reminder.get("fallback_channel_id") or 0)
        if fallback is not None and fallback.permissions_for(fallback.guild.me).send_messages:
            try:
                view.message = await fallback.send(
                    f"{user.mention} (I couldn't DM you)", embed=embed, view=view, allowed_mentions=mentions
                )
                return
            except discord.HTTPException:
                pass
        log.info("Could not deliver reminder %s to user %s", reminder.get("id"), user_id)

    # ── Data helpers ─────────────────────────────────────────────────────────

    async def add_reminder(
        self,
        user_id: int,
        content: str,
        when,
        *,
        recurring: Optional[str] = None,
        channel_id: Optional[int] = None,
        guild_id: Optional[int] = None,
        jump_url: Optional[str] = None,
        fallback_channel_id: Optional[int] = None,
    ) -> Optional[int]:
        async with self.config.user_from_id(user_id).reminders() as reminders:
            if len(reminders) >= MAX_REMINDERS:
                return None
            rid = max((r.get("id", 0) for r in reminders), default=0) + 1
            reminders.append(
                {
                    "id": rid,
                    "content": content,
                    "time": when.isoformat(),
                    "recurring": recurring,
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "jump_url": jump_url,
                    "fallback_channel_id": fallback_channel_id,
                    "created_at": utcnow().isoformat(),
                }
            )
        return rid

    async def _user_tz(self, user: discord.abc.User):
        return get_tz(await self.config.user(user).timezone()) or get_tz("UTC")

    async def remind_context(self, interaction: discord.Interaction, message: discord.Message):
        """Right-click a message → Apps → Remind me."""
        view = MessageReminderView(self, interaction.user, message)
        view.origin = interaction
        await interaction.response.send_message(
            f"⏰ When should I remind you about [this message]({message.jump_url})?", view=view, ephemeral=True
        )

    # ── Commands ─────────────────────────────────────────────────────────────

    @commands.hybrid_command(name="remind", aliases=["remindme"])
    @app_commands.describe(when_and_what="e.g. `2h check the oven`, `daily 9am drink water`, `--dm friday 5pm pay rent`")
    async def remind(self, ctx: commands.Context, *, when_and_what: str):
        """Set a personal reminder.

        **Examples:**
        `[p]remind 2h Check the oven`
        `[p]remind tomorrow 9am Call the dentist`
        `[p]remind friday 17:00 Weekly report`
        `[p]remind daily 09:00 Drink water`
        `[p]remind --dm 30m Something private`

        Start with `daily`, `weekdays`, `weekly` or `monthly` to repeat.
        Add `--dm` to be reminded by DM instead of in this channel.
        Times of day use your timezone — set it with `[p]remindtz`.
        """
        tokens = when_and_what.split()
        dm = False
        recurring = None
        skipped = 0
        while skipped < len(tokens):
            head = tokens[skipped].lower()
            if head == "--dm":
                dm = True
            elif head in RECURRENCES and recurring is None:
                recurring = head
            else:
                break
            skipped += 1
        tokens = tokens[skipped:]

        tz = await self._user_tz(ctx.author)
        when, used = parse_when(tokens, tz, bare_minutes=True)
        if when is None:
            return await ctx.send(f"❌ I couldn't understand that time. Try:\n{FORMAT_HELP}")
        content = drop_tokens(when_and_what, skipped + used)
        if not content:
            return await ctx.send("❌ What should I remind you about? Add a message after the time.")
        if len(content) > 1500:
            return await ctx.send("❌ Reminder messages are limited to 1500 characters.")

        in_guild = ctx.guild is not None and not dm
        jump_url = ctx.message.jump_url if ctx.interaction is None else None
        rid = await self.add_reminder(
            ctx.author.id,
            content,
            when,
            recurring=recurring,
            channel_id=ctx.channel.id if in_guild else None,
            guild_id=ctx.guild.id if in_guild else None,
            jump_url=jump_url,
        )
        if rid is None:
            return await ctx.send(
                f"❌ You can only have {MAX_REMINDERS} reminders. Cancel one with `{ctx.clean_prefix}remindcancel <id>`."
            )

        embed = discord.Embed(title="⏰ Reminder set", color=await ctx.embed_color())
        embed.add_field(name="When", value=f"{discord.utils.format_dt(when, 'F')} ({discord.utils.format_dt(when, 'R')})", inline=False)
        embed.add_field(name="Message", value=content[:1024], inline=False)
        embed.add_field(name="ID", value=str(rid))
        if recurring:
            embed.add_field(name="Repeats", value=recurring.capitalize())
        embed.add_field(name="Where", value="Here" if in_guild else "DM")
        if tz_name(tz) == "UTC" and any(":" in t or t.lower().endswith(("am", "pm")) for t in tokens[:used]):
            embed.set_footer(text=f"Times are in UTC. Set your timezone with {ctx.clean_prefix}remindtz")
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="reminders", aliases=["myreminders", "remindlist"])
    async def reminders_list(self, ctx: commands.Context):
        """List your active reminders."""
        reminders = await self.config.user(ctx.author).reminders()
        if not reminders:
            return await ctx.send("📭 You have no active reminders.", ephemeral=True)

        lines = []
        for r in sorted(reminders, key=lambda r: parse_iso(r["time"])):
            t = parse_iso(r["time"])
            tags = []
            if r.get("recurring"):
                tags.append(f"🔁 {r['recurring']}")
            if r.get("channel_id"):
                ch = self.bot.get_channel(r["channel_id"])
                tags.append(f"📍 {ch.mention}" if ch else "📍 unknown channel")
            else:
                tags.append("📬 DM")
            preview = r["content"] if len(r["content"]) <= 80 else r["content"][:77] + "…"
            lines.append(
                f"`{r['id']}` · {discord.utils.format_dt(t, 'f')} ({discord.utils.format_dt(t, 'R')}) · {' · '.join(tags)}\n{preview}"
            )

        color = await ctx.embed_color()
        pages = list(pagify("\n\n".join(lines), delims=["\n\n"], page_length=1800))
        embeds = []
        for i, page in enumerate(pages, 1):
            e = discord.Embed(title="⏰ Your reminders", description=page, color=color)
            e.set_footer(text=f"Page {i}/{len(pages)} · {len(reminders)}/{MAX_REMINDERS} used")
            embeds.append(e)
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0], ephemeral=True)
        else:
            await menu(ctx, embeds)

    @commands.hybrid_command(name="remindcancel", aliases=["cancelreminder", "reminddel"])
    @app_commands.describe(reminder_id="The reminder ID (see /reminders)")
    async def remindcancel(self, ctx: commands.Context, reminder_id: int):
        """Cancel a reminder by its ID."""
        async with self.config.user(ctx.author).reminders() as reminders:
            match = next((r for r in reminders if r["id"] == reminder_id), None)
            if match:
                reminders.remove(match)
        if not match:
            return await ctx.send(f"❌ No reminder with ID `{reminder_id}`.", ephemeral=True)
        await ctx.send(f"✅ Cancelled reminder `{reminder_id}`.", ephemeral=True)

    @commands.hybrid_command(name="remindclear")
    async def remindclear(self, ctx: commands.Context):
        """Cancel all of your reminders."""
        count = len(await self.config.user(ctx.author).reminders())
        await self.config.user(ctx.author).reminders.set([])
        await ctx.send(f"✅ Cancelled {count} reminder(s).", ephemeral=True)

    @commands.hybrid_command(name="remindinfo")
    @app_commands.describe(reminder_id="The reminder ID (see /reminders)")
    async def remindinfo(self, ctx: commands.Context, reminder_id: int):
        """Show details of one reminder."""
        reminders = await self.config.user(ctx.author).reminders()
        r = next((r for r in reminders if r["id"] == reminder_id), None)
        if not r:
            return await ctx.send(f"❌ No reminder with ID `{reminder_id}`.", ephemeral=True)
        t = parse_iso(r["time"])
        embed = discord.Embed(title=f"⏰ Reminder #{reminder_id}", description=r["content"][:4096], color=await ctx.embed_color())
        embed.add_field(name="When", value=f"{discord.utils.format_dt(t, 'F')}\n{discord.utils.format_dt(t, 'R')}", inline=False)
        if r.get("recurring"):
            embed.add_field(name="Repeats", value=r["recurring"].capitalize())
        ch = self.bot.get_channel(r["channel_id"]) if r.get("channel_id") else None
        embed.add_field(name="Where", value=ch.mention if ch else ("DM" if not r.get("channel_id") else "Unknown channel"))
        if r.get("created_at"):
            embed.add_field(name="Created", value=discord.utils.format_dt(parse_iso(r["created_at"]), "R"))
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="remindtz")
    @app_commands.describe(timezone="IANA timezone, e.g. Europe/London or America/New_York")
    async def remindtz(self, ctx: commands.Context, timezone: Optional[str] = None):
        """Show or set your timezone for reminder times.

        Use an IANA name like `Europe/London` or `America/New_York`.
        Full list: <https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>
        """
        if timezone is None:
            current = await self.config.user(ctx.author).timezone()
            now_local = utcnow().astimezone(get_tz(current) or get_tz("UTC"))
            return await ctx.send(
                f"🕒 Your timezone is **{current}** (it's {now_local:%H:%M} there).", ephemeral=True
            )
        tz = get_tz(timezone)
        if tz is None:
            return await ctx.send(
                "❌ Unknown timezone. Use a name like `Europe/London` — "
                "<https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>",
                ephemeral=True,
            )
        await self.config.user(ctx.author).timezone.set(tz_name(tz))
        await ctx.send(
            f"✅ Timezone set to **{tz_name(tz)}** (it's {utcnow().astimezone(tz):%H:%M} there).", ephemeral=True
        )

    @remindtz.autocomplete("timezone")
    async def _tz_autocomplete(self, interaction: discord.Interaction, current: str):
        return _tz_choices(current)


def _tz_choices(current: str):
    try:
        from zoneinfo import available_timezones

        zones = sorted(available_timezones())
    except Exception:
        zones = ["UTC", "Europe/London", "America/New_York", "America/Los_Angeles"]
    current = current.lower()
    return [app_commands.Choice(name=z, value=z) for z in zones if current in z.lower()][:25]
