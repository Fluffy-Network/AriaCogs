"""Paste: upload the last few messages in a channel (with images) to pst.fyi or another Paste site."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from datetime import datetime, timezone as dt_timezone
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

log = logging.getLogger("red.ariacogs.pastes")

DEFAULT_URL = "https://pst.fyi"
EXPIRIES = {"10m": "10 minutes", "1h": "1 hour", "1d": "1 day", "1w": "1 week", "1M": "30 days", "never": "never"}
MAX_COUNT = 100
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024   # the site's default MAX_IMAGE_MB
MAX_REHOST = 25                      # images re-uploaded per export; the rest keep their Discord links
NO_TOKEN_REHOST = 8                  # without an API token the site allows ~10 pastes a minute per IP
INDENT = " " * 13


def _fmt_size(n: int) -> str:
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KB" if n < 1048576 else f"{n / 1048576:.1f} MB"


def _one_line(text: str, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


class PasteError(Exception):
    pass


class Pastes(commands.Cog):  # keep this name: Red stores the cog's settings under it
    """Upload recent messages to Paste (pst.fyi)."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x9A57E5, force_registration=True)
        self.config.register_global(base_url=DEFAULT_URL)
        self.config.register_guild(expiry="1w", everyone=False, rehost=True, timezone="Europe/London")
        self.session: Optional[aiohttp.ClientSession] = None
        self.context_command = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": "AriaCogs-Pastes/1.0"})

    async def cog_unload(self):
        if self.context_command:
            self.bot.tree.remove_command(self.context_command.name, type=self.context_command.type)
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored

    # ── talking to the site ──────────────────────────────────────────────────

    async def _post(self, payload: dict) -> dict:
        base = await self.config.base_url()
        headers = {"Content-Type": "application/json"}
        token = (await self.bot.get_shared_api_tokens("pastes")).get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        for attempt in range(3):
            try:
                async with self.session.post(f"{base}/api/pastes", json=payload, headers=headers,
                                             timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 201:
                        return data
                    if resp.status in (502, 503, 504) and attempt < 2:  # the site is redeploying
                        await asyncio.sleep(2 + attempt * 3)
                        continue
                    raise PasteError((data or {}).get("error") or f"the site answered {resp.status}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt == 2:
                    raise PasteError(f"couldn't reach {base}") from e
                await asyncio.sleep(2)
        raise PasteError("the site didn't respond")

    async def _rehost(self, att: discord.Attachment, expiry: str) -> Optional[str]:
        """Upload an image attachment as an image paste. Returns its permanent link, or None to fall back to Discord's."""
        try:
            data = await att.read()
            out = await self._post({"kind": "image", "image": base64.b64encode(data).decode(), "title": att.filename[:200], "expiry": expiry, "private": True})
            return out["url"] + "/image"
        except Exception as e:  # never let one image sink the whole export
            log.info("couldn't re-upload %s: %s", att.filename, e)
            return None

    # ── building the log ─────────────────────────────────────────────────────

    async def _collect(self, channel, count: int, until: Optional[discord.Message], skip: Optional[discord.Message]) -> List[discord.Message]:
        msgs: List[discord.Message] = []
        if until is not None:
            msgs.append(until)
            async for m in channel.history(limit=count - 1, before=until):
                msgs.append(m)
        else:
            async for m in channel.history(limit=count + 1, before=skip.created_at if skip else None):
                if skip and m.id == skip.id:
                    continue
                msgs.append(m)
                if len(msgs) >= count:
                    break
        msgs.reverse()
        return msgs

    async def _render(self, msgs: List[discord.Message], channel, requester, tz, links: Dict[int, str]) -> str:
        guild = getattr(channel, "guild", None)
        first, last = msgs[0].created_at.astimezone(tz), msgs[-1].created_at.astimezone(tz)
        tzname = first.tzname() or "UTC"
        out = [
            f"# {guild.name if guild else 'DM'} › #{getattr(channel, 'name', 'dm')}",
            f"# {len(msgs)} message{'s' if len(msgs) != 1 else ''}, {first:%d %b %Y %H:%M} – {last:%H:%M} {tzname}",
            f"# exported by {requester} on {datetime.now(tz):%d %b %Y at %H:%M} {tzname}",
            "",
        ]
        day = None
        for m in msgs:
            ts = m.created_at.astimezone(tz)
            if ts.date() != day:
                day = ts.date()
                out.append(f"──── {ts:%A %d %B %Y} ────")
            name = m.author.display_name
            who = name if name == m.author.name else f"{name} (@{m.author.name})"
            if m.author.bot:
                who += " [bot]"
            text = m.clean_content or ""
            if m.type not in (discord.MessageType.default, discord.MessageType.reply):
                text = text or m.system_content or str(m.type).split(".")[-1].replace("_", " ")
            lines = text.split("\n") if text else [""]
            ref = m.reference.resolved if m.reference and isinstance(m.reference.resolved, discord.Message) else None
            if ref:
                out.append(f"{INDENT}↱ replying to {ref.author.display_name}: \"{_one_line(ref.clean_content, 70)}\"")
            stamp = f"[{ts:%H:%M:%S}]"
            out.append(f"{stamp} {who}: {lines[0]}".rstrip())
            out.extend(f"{INDENT}{l}" for l in lines[1:])
            if m.edited_at:
                out.append(f"{INDENT}(edited {m.edited_at.astimezone(tz):%H:%M})")
            for a in m.attachments:
                url = links.get(a.id)
                kind = "🖼️" if (a.content_type or "") in IMAGE_TYPES else "📎"
                out.append(f"{INDENT}{kind} {a.filename} · {_fmt_size(a.size)} · {url or a.url}" + ("" if url else "  (Discord link, expires)"))
            for e in m.embeds:
                bits = [b for b in (e.title, e.url) if b]
                if bits or e.description:
                    out.append(f"{INDENT}🔗 {' — '.join(bits) or 'embed'}" + (f": {_one_line(e.description, 120)}" if e.description else ""))
                for img in (e.image, e.thumbnail):
                    if img and img.url and img.url != e.url:
                        out.append(f"{INDENT}🖼️ {img.url}")
            for s in m.stickers:
                out.append(f"{INDENT}[sticker: {s.name}]")
            poll = getattr(m, "poll", None)  # discord.py 2.4+
            if poll:
                out.append(f"{INDENT}📊 poll: {poll.question}")
                out.extend(f"{INDENT}   · {a.text} ({a.vote_count})" for a in poll.answers)
        return "\n".join(out) + "\n"

    async def _export(self, channel, requester: discord.abc.User, count: int,
                      until: Optional[discord.Message] = None, skip: Optional[discord.Message] = None) -> Tuple[dict, int, int]:
        guild = getattr(channel, "guild", None)
        settings = await self.config.guild(guild).all() if guild else {"expiry": "1w", "rehost": True, "timezone": "UTC"}
        try:
            tz = ZoneInfo(settings["timezone"]) if ZoneInfo else dt_timezone.utc
        except ZoneInfoNotFoundError:
            tz = dt_timezone.utc
        msgs = await self._collect(channel, count, until, skip)
        if not msgs:
            raise PasteError("there are no messages to paste")

        links: Dict[int, str] = {}
        images = [a for m in msgs for a in m.attachments if (a.content_type or "") in IMAGE_TYPES and a.size <= MAX_IMAGE_BYTES]
        if settings["rehost"] and images:
            has_token = bool((await self.bot.get_shared_api_tokens("pastes")).get("token"))
            todo = images[: MAX_REHOST if has_token else NO_TOKEN_REHOST]
            sem = asyncio.Semaphore(3)

            async def one(a):
                async with sem:
                    url = await self._rehost(a, settings["expiry"])
                    if url:
                        links[a.id] = url

            await asyncio.gather(*(one(a) for a in todo))

        text = await self._render(msgs, channel, requester, tz, links)
        title = f"#{getattr(channel, 'name', 'dm')} · {len(msgs)} messages · {msgs[-1].created_at.astimezone(tz):%d %b %Y}"
        out = await self._post({"content": text, "title": title[:200], "language": "plaintext", "expiry": settings["expiry"], "private": True})  # server conversations are never listed publicly
        return out, len(msgs), len(links)

    # ── permissions ──────────────────────────────────────────────────────────

    async def _allowed(self, channel, member) -> Optional[str]:
        """Returns a reason they can't, or None."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return None
        me = channel.permissions_for(guild.me)
        if not (me.read_message_history and me.view_channel):
            return "I can't read the message history in this channel."
        theirs = channel.permissions_for(member)
        if not theirs.read_message_history:
            return "you can't read the message history here."
        if await self.config.guild(guild).everyone():
            return None
        if theirs.manage_messages or await self.bot.is_mod(member) or await self.bot.is_owner(member):
            return None
        return "only moderators can do that here (an admin can allow everyone with `pasteset everyone true`)."

    def _reply_text(self, out: dict, n: int, rehosted: int, expiry: str) -> str:
        extra = f", {rehosted} image{'s' if rehosted != 1 else ''} re-uploaded" if rehosted else ""
        exp = "" if expiry == "never" else f" · expires in {EXPIRIES.get(expiry, expiry)}"
        return f"📋 Pasted {n} message{'s' if n != 1 else ''}{extra}: <{out['url']}>{exp}"

    # ── commands ─────────────────────────────────────────────────────────────

    @commands.hybrid_command(name="paste")
    @commands.guild_only()
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def paste(self, ctx: commands.Context, count: commands.Range[int, 1, MAX_COUNT] = 10):
        """Upload the last few messages here (default 10, up to 100) to the pastes site.

        Reply to a message to paste the messages up to and including it.
        Images are re-uploaded so their links keep working.
        """
        why = await self._allowed(ctx.channel, ctx.author)
        if why:
            return await ctx.send(f"❌ Sorry, {why}", ephemeral=True)
        until = None
        ref = ctx.message.reference if ctx.interaction is None else None
        if ref and ref.message_id:
            until = ref.resolved if isinstance(ref.resolved, discord.Message) else await ctx.channel.fetch_message(ref.message_id)
        async with ctx.typing():
            try:
                out, n, rehosted = await self._export(ctx.channel, ctx.author, count, until=until, skip=None if ctx.interaction else ctx.message)
            except PasteError as e:
                return await ctx.send(f"❌ Couldn't make the paste: {e}.", ephemeral=True)
        expiry = await self.config.guild(ctx.guild).expiry()
        await ctx.send(self._reply_text(out, n, rehosted, expiry))
        await self._send_delete_link(ctx.author, out, ctx.interaction)

    async def paste_context(self, interaction: discord.Interaction, message: discord.Message):
        why = await self._allowed(message.channel, interaction.user)
        if why:
            return await interaction.response.send_message(f"❌ Sorry, {why}", ephemeral=True)
        await interaction.response.defer(thinking=True)
        try:
            out, n, rehosted = await self._export(message.channel, interaction.user, 10, until=message)
        except PasteError as e:
            return await interaction.followup.send(f"❌ Couldn't make the paste: {e}.")
        expiry = await self.config.guild(message.guild).expiry() if message.guild else "1w"
        await interaction.followup.send(self._reply_text(out, n, rehosted, expiry))
        await self._send_delete_link(interaction.user, out, interaction)

    async def _send_delete_link(self, user, out: dict, interaction: Optional[discord.Interaction]):
        msg = f"🗑️ Delete link for <{out['url']}> (keep it private): <{out['delete_url']}>"
        try:
            if interaction is not None:
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await user.send(msg)
        except discord.HTTPException:
            pass  # DMs closed: the paste can still be removed by an admin

    # ── settings ─────────────────────────────────────────────────────────────

    @commands.group(name="pasteset")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def pasteset(self, ctx: commands.Context):
        """Settings for `[p]paste`."""

    @pasteset.command(name="show")
    async def pasteset_show(self, ctx: commands.Context):
        """Show the current settings."""
        g = await self.config.guild(ctx.guild).all()
        token = bool((await self.bot.get_shared_api_tokens("pastes")).get("token"))
        await ctx.send(
            f"**Paste settings**\nSite: <{await self.config.base_url()}>\nAPI token: {'set' if token else 'not set (image re-uploads capped at %d)' % NO_TOKEN_REHOST}\n"
            f"Expiry: {EXPIRIES.get(g['expiry'], g['expiry'])}\nWho can paste: {'everyone' if g['everyone'] else 'moderators'}\n"
            f"Re-upload images: {'yes' if g['rehost'] else 'no'}\nTimezone: {g['timezone']}"
        )

    @pasteset.command(name="expiry")
    async def pasteset_expiry(self, ctx: commands.Context, expiry: str):
        """How long pastes last: 10m, 1h, 1d, 1w, 1M (30 days) or never."""
        if expiry not in EXPIRIES:
            return await ctx.send(f"❌ Use one of: {', '.join(f'`{k}`' for k in EXPIRIES)}.")
        await self.config.guild(ctx.guild).expiry.set(expiry)
        await ctx.send(f"✅ New pastes will expire after {EXPIRIES[expiry]}." if expiry != "never" else "✅ New pastes won't expire.")

    @pasteset.command(name="everyone")
    async def pasteset_everyone(self, ctx: commands.Context, allowed: bool):
        """Let everyone use `[p]paste` (default: moderators only)."""
        await self.config.guild(ctx.guild).everyone.set(allowed)
        await ctx.send("✅ Everyone can use paste now." if allowed else "✅ Only moderators can use paste now.")

    @pasteset.command(name="images")
    async def pasteset_images(self, ctx: commands.Context, rehost: bool):
        """Re-upload images to the pastes site so their links don't expire (default: on)."""
        await self.config.guild(ctx.guild).rehost.set(rehost)
        await ctx.send("✅ Images will be re-uploaded." if rehost else "✅ Images will keep their Discord links (these expire after about a day).")

    @pasteset.command(name="timezone")
    async def pasteset_timezone(self, ctx: commands.Context, tz: str):
        """Timezone for the timestamps, e.g. `Europe/London` or `UTC`."""
        try:
            ZoneInfo(tz)
        except Exception:
            return await ctx.send("❌ That isn't a timezone I know. Try something like `Europe/London`.")
        await self.config.guild(ctx.guild).timezone.set(tz)
        await ctx.send(f"✅ Timestamps will use {tz}.")

    @commands.is_owner()
    @pasteset.command(name="url")
    async def pasteset_url(self, ctx: commands.Context, url: Optional[str] = None):
        """Show or set the pastes site address (bot owner only). Leave empty to reset."""
        if url is None:
            return await ctx.send(f"Paste site: <{await self.config.base_url()}>")
        url = url.strip("<> ").rstrip("/")
        if not re.match(r"^https?://", url):
            return await ctx.send("❌ The address must start with `http://` or `https://`.")
        await self.config.base_url.set(url)
        await ctx.send(f"✅ Paste site set to <{url}>.")
