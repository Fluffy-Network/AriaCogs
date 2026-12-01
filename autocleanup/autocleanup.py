from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, Optional, Union

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import humanize_timedelta, pagify

from .timeutils import parse_iso, parse_relative, utcnow

log = logging.getLogger("red.ariacogs.autocleanup")

CHECK_INTERVAL = 600          # seconds between sweeps
SCAN_LIMIT = 1000             # messages scanned per channel per sweep
MIN_AGE = timedelta(minutes=5)
MAX_AGE = timedelta(days=365)
MAX_KEEP_LAST = 500

Cleanable = Union[discord.TextChannel, discord.VoiceChannel, discord.Thread]


class AutoCleanup(commands.Cog):
    """Automatically delete old messages in chosen channels."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=3141592653, force_registration=True)
        # rules: {channel_id: {max_age_s, keep_pinned, keep_last, paused, last_run, last_deleted, total_deleted}}
        self.config.register_guild(rules={})
        self._task: Optional[asyncio.Task] = None
        self._locks: Dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        self._task = asyncio.create_task(self._loop())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, **kwargs):
        return  # no user data stored

    # ── Background sweep ─────────────────────────────────────────────────────

    async def _loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error during cleanup sweep")
            await asyncio.sleep(CHECK_INTERVAL)

    async def _sweep(self):
        for guild_id, data in (await self.config.all_guilds()).items():
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable or await self.bot.cog_disabled_in_guild(self, guild):
                continue
            gone = []
            for channel_id, rule in data.get("rules", {}).items():
                channel = guild.get_channel_or_thread(int(channel_id))
                if channel is None:
                    gone.append(channel_id)
                    continue
                if rule.get("paused"):
                    continue
                try:
                    await self._clean(channel, rule)
                except discord.HTTPException:
                    log.warning("Cleanup failed in channel %s", channel_id, exc_info=True)
            if gone:  # channel was deleted: drop its rule
                async with self.config.guild(guild).rules() as rules:
                    for channel_id in gone:
                        rules.pop(channel_id, None)

    async def _clean(self, channel: Cleanable, rule: dict) -> int:
        """Delete messages matching ``rule`` in ``channel``. Returns the number deleted."""
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.manage_messages and perms.read_message_history):
            return 0

        lock = self._locks.setdefault(channel.id, asyncio.Lock())
        if lock.locked():
            return 0
        async with lock:
            cutoff = utcnow() - timedelta(seconds=rule["max_age_s"])

            # "Keep the last N messages": never delete anything newer than the Nth newest.
            keep_last = rule.get("keep_last", 0)
            if keep_last:
                newest = [m async for m in channel.history(limit=keep_last)]
                if len(newest) < keep_last:
                    return 0
                cutoff = min(cutoff, newest[-1].created_at)

            keep_pinned = rule.get("keep_pinned", True)
            deleted = await channel.purge(
                limit=SCAN_LIMIT,
                before=cutoff,
                check=lambda m: not (keep_pinned and m.pinned),
                oldest_first=False,
                reason="AutoCleanup",
            )
            count = len(deleted)

        async with self.config.guild(channel.guild).rules() as rules:
            r = rules.get(str(channel.id))
            if r is not None:
                r["last_run"] = utcnow().isoformat()
                r["last_deleted"] = count
                r["total_deleted"] = r.get("total_deleted", 0) + count
        if count:
            log.debug("Deleted %s message(s) in %s", count, channel.id)
        return count

    # ── Commands ─────────────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @commands.group(name="autocleanup", aliases=["autoclean", "ac"])
    async def autocleanup(self, ctx: commands.Context):
        """Automatically delete old messages in chosen channels.

        Pinned messages are kept by default. Checks run every 10 minutes.
        """

    @autocleanup.command(name="add", aliases=["set"])
    async def ac_add(self, ctx: commands.Context, channel: Cleanable, max_age: str, *, options: str = ""):
        """Delete messages in a channel once they're older than `max_age`.

        **Examples:**
        `[p]autocleanup add #bot-commands 24h`
        `[p]autocleanup add #memes 7d --keep 20` — always keep the newest 20
        `[p]autocleanup add #temp 30m --include-pinned` — delete pins too

        Ages: `30m`, `6h`, `1d12h`, `2w` (between 5 minutes and 365 days).
        Using `add` on a channel that already has a rule replaces it.
        """
        age = parse_relative(max_age)
        if age is None:
            return await ctx.send("❌ I couldn't read that age. Try `30m`, `6h`, `1d`, `2w`.")
        if not MIN_AGE <= age <= MAX_AGE:
            return await ctx.send("❌ The age must be between 5 minutes and 365 days.")

        keep_pinned, keep_last = True, 0
        tokens = options.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i].lower()
            if tok in ("--include-pinned", "--pins"):
                keep_pinned = False
            elif tok in ("--keep-pinned",):
                keep_pinned = True
            elif tok == "--keep" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                keep_last = int(tokens[i + 1])
                i += 1
            else:
                return await ctx.send(f"❌ Unknown option `{tokens[i]}`. Use `--keep <n>` or `--include-pinned`.")
            i += 1
        if keep_last > MAX_KEEP_LAST:
            return await ctx.send(f"❌ `--keep` can be at most {MAX_KEEP_LAST}.")

        perms = channel.permissions_for(ctx.guild.me)
        if not (perms.manage_messages and perms.read_message_history):
            return await ctx.send(f"❌ I need **Manage Messages** and **Read Message History** in {channel.mention}.")

        async with self.config.guild(ctx.guild).rules() as rules:
            existing = rules.get(str(channel.id), {})
            rules[str(channel.id)] = {
                "max_age_s": int(age.total_seconds()),
                "keep_pinned": keep_pinned,
                "keep_last": keep_last,
                "paused": False,
                "last_run": existing.get("last_run"),
                "last_deleted": existing.get("last_deleted", 0),
                "total_deleted": existing.get("total_deleted", 0),
            }
        await ctx.send(
            f"✅ {channel.mention}: messages older than **{humanize_timedelta(timedelta=age)}** will be deleted"
            f"{f', always keeping the newest {keep_last}' if keep_last else ''}"
            f"{', including pins' if not keep_pinned else ', pins kept'}.\n"
            f"Run `{ctx.clean_prefix}autocleanup run {channel.mention}` to clean it now, or wait for the next check (≤10 min)."
        )

    @autocleanup.command(name="remove", aliases=["delete", "rm"])
    async def ac_remove(self, ctx: commands.Context, channel: Cleanable):
        """Stop cleaning a channel."""
        async with self.config.guild(ctx.guild).rules() as rules:
            removed = rules.pop(str(channel.id), None)
        if removed is None:
            return await ctx.send(f"❌ {channel.mention} isn't being cleaned.")
        await ctx.send(f"✅ {channel.mention} will no longer be cleaned.")

    async def _set_paused(self, ctx: commands.Context, channel: Cleanable, paused: bool):
        async with self.config.guild(ctx.guild).rules() as rules:
            rule = rules.get(str(channel.id))
            if rule is None:
                return await ctx.send(f"❌ {channel.mention} isn't being cleaned.")
            rule["paused"] = paused
        await ctx.send(f"{'⏸️ Paused' if paused else '▶️ Resumed'} cleanup in {channel.mention}.")

    @autocleanup.command(name="pause")
    async def ac_pause(self, ctx: commands.Context, channel: Cleanable):
        """Pause cleanup in a channel without losing its settings."""
        await self._set_paused(ctx, channel, True)

    @autocleanup.command(name="resume")
    async def ac_resume(self, ctx: commands.Context, channel: Cleanable):
        """Resume cleanup in a paused channel."""
        await self._set_paused(ctx, channel, False)

    @autocleanup.command(name="run", aliases=["now"])
    async def ac_run(self, ctx: commands.Context, channel: Cleanable):
        """Clean a channel right now using its rule."""
        rule = (await self.config.guild(ctx.guild).rules()).get(str(channel.id))
        if rule is None:
            return await ctx.send(f"❌ {channel.mention} doesn't have a cleanup rule. Add one with `{ctx.clean_prefix}autocleanup add`.")
        async with ctx.typing():
            try:
                count = await self._clean(channel, rule)
            except discord.HTTPException as e:
                return await ctx.send(f"❌ Cleanup failed: {e.text or e}")
        more = " There may be more — it'll keep going on the next checks." if count >= SCAN_LIMIT else ""
        await ctx.send(f"🧹 Deleted **{count}** message(s) in {channel.mention}.{more}")

    @autocleanup.command(name="list", aliases=["ls", "settings"])
    async def ac_list(self, ctx: commands.Context):
        """Show every channel being cleaned."""
        rules = await self.config.guild(ctx.guild).rules()
        if not rules:
            return await ctx.send(f"📭 No channels are being cleaned. Add one with `{ctx.clean_prefix}autocleanup add #channel 24h`.")
        lines = []
        for channel_id, r in rules.items():
            channel = ctx.guild.get_channel_or_thread(int(channel_id))
            name = channel.mention if channel else f"*deleted channel* `{channel_id}`"
            bits = [f"older than **{humanize_timedelta(seconds=r['max_age_s'])}**"]
            if r.get("keep_last"):
                bits.append(f"keep newest {r['keep_last']}")
            bits.append("pins kept" if r.get("keep_pinned", True) else "pins deleted")
            if r.get("paused"):
                bits.append("⏸️ paused")
            if channel:
                perms = channel.permissions_for(ctx.guild.me)
                if not (perms.manage_messages and perms.read_message_history):
                    bits.append("⚠️ missing permissions")
            last = ""
            if r.get("last_run"):
                last = f"\n-# Last run {discord.utils.format_dt(parse_iso(r['last_run']), 'R')}: {r.get('last_deleted', 0)} deleted · {r.get('total_deleted', 0)} total"
            lines.append(f"{name} — {' · '.join(bits)}{last}")
        for page in pagify("\n".join(lines), page_length=1800):
            await ctx.send(embed=discord.Embed(title="🧹 Auto-cleanup", description=page, color=await ctx.embed_color()))
