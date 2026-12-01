from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Awaitable, Callable, Optional

import aiohttp
import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red

log = logging.getLogger("red.ariacogs.archivebox")

URL_RE = re.compile(r"https?://[^\s<>|]+", re.IGNORECASE)
DONE_STATUSES = ("sealed", "succeeded", "verified")
POLL_TIMEOUT = 180
POLL_INTERVAL = 5

# Something that takes (embed, view) and shows it to the user — either editing a
# prefix-command message or the original interaction response.
Updater = Callable[[discord.Embed, Optional[discord.ui.View]], Awaitable[None]]


class ArchiveError(Exception):
    def __init__(self, title: str, description: str):
        super().__init__(description)
        self.title = title
        self.description = description

    def embed(self) -> discord.Embed:
        return discord.Embed(title=f"❌ {self.title}", description=self.description, color=discord.Color.red())


def _status_ok(status: Optional[str]) -> bool:
    return (status or "").lower() in DONE_STATUSES


def _same_url(a: str, b: str) -> bool:
    norm = lambda u: u.strip().rstrip("/").lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")
    return norm(a) == norm(b)


def _extract_items(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "results", "result", "data", "snapshots"):
            val = data.get(key)
            if isinstance(val, list):
                return val
            if isinstance(val, dict):
                return [val]
        return [data]
    return []


def _progress_embed(text: str) -> discord.Embed:
    return discord.Embed(title="📦 Archiving…", description=text, color=discord.Color.orange())


class ArchiveBox(commands.Cog):
    """Archive web pages with a self-hosted ArchiveBox instance."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9876543210, force_registration=True)
        self.config.register_global(base_url="https://archive.fluffynet.dev")
        self.session: Optional[aiohttp.ClientSession] = None
        self._in_flight: set = set()

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": "AriaCogs-ArchiveBox/2.0"})

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored about users

    # ── API ──────────────────────────────────────────────────────────────────

    async def _settings(self) -> tuple:
        key = (await self.bot.get_shared_api_tokens("archivebox")).get("api_key")
        if not key:
            raise ArchiveError(
                "API key not configured",
                "The bot owner needs to run `set api archivebox api_key,<your_api_key>` (with the bot's prefix).",
            )
        return key, (await self.config.base_url()).rstrip("/")

    @staticmethod
    def _headers(key: str) -> dict:
        return {"X-ArchiveBox-API-Key": key, "Accept": "application/json"}

    async def _request(self, method: str, url: str, key: str, *, timeout: int = 15, **kwargs):
        try:
            async with self.session.request(
                method, url, headers=self._headers(key), timeout=aiohttp.ClientTimeout(total=timeout), **kwargs
            ) as resp:
                if resp.status in (401, 403):
                    raise ArchiveError("Authentication failed", "The configured API key is invalid or was revoked.")
                if resp.status == 429:
                    raise ArchiveError("Rate limited", "ArchiveBox is rate-limiting requests. Try again later.")
                if resp.status >= 500:
                    raise ArchiveError("ArchiveBox server error", f"The server returned HTTP {resp.status}.")
                if resp.status != 200:
                    text = (await resp.text())[:800]
                    raise ArchiveError(f"ArchiveBox error (HTTP {resp.status})", f"```\n{text}\n```")
                try:
                    return await resp.json(content_type=None)
                except ValueError:
                    raise ArchiveError("Invalid response", "ArchiveBox returned something that isn't JSON.")
        except aiohttp.ClientConnectorError:
            raise ArchiveError("Connection failed", f"Couldn't connect to ArchiveBox at `{url.split('/api')[0]}`.")
        except asyncio.TimeoutError:
            raise ArchiveError("Timed out", "ArchiveBox didn't respond in time — it may be busy.")

    async def _find_snapshot(self, key: str, base: str, target: str) -> Optional[dict]:
        try:
            data = await self._request(
                "GET", f"{base}/api/v1/core/snapshots", key,
                params={"url": target, "with_archiveresults": "false", "limit": 50},
            )
        except ArchiveError as e:
            log.debug("Snapshot lookup failed: %s", e.description)
            return None
        for snap in _extract_items(data):
            if isinstance(snap, dict) and _same_url(snap.get("url", ""), target):
                if _status_ok(snap.get("status")) and snap.get("timestamp"):
                    return snap
        return None

    async def _screenshot_url(self, base: str, snap: dict) -> Optional[str]:
        if not snap.get("id"):
            return None
        url = f"{base}/snapshot/{snap['id']}/screenshot/screenshot.png"
        try:
            async with self.session.head(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                return url if resp.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    async def _result(self, base: str, snap: dict, original: str, *, existing: bool):
        link = f"{base}/archive/{snap['timestamp']}" if snap.get("timestamp") else f"{base}/{snap.get('archive_path', '')}"
        shot = await self._screenshot_url(base, snap)
        status = snap.get("status") or "unknown"
        tags = snap.get("tags")
        if isinstance(tags, list):
            tags = ", ".join(str(t) for t in tags)

        embed = discord.Embed(
            title="📦 Already archived" if existing else "📦 Archived",
            description="This URL was already in ArchiveBox — no duplicate was created." if existing else None,
            url=link,
            color=discord.Color.green() if _status_ok(status) else discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Title", value=(snap.get("title") or "N/A")[:1024], inline=False)
        embed.add_field(name="Original URL", value=snap.get("url", original)[:1024], inline=False)
        if tags:
            embed.add_field(name="Tags", value=str(tags)[:1024], inline=False)
        if shot:
            embed.set_image(url=shot)
        embed.set_footer(text=f"Status: {status.capitalize()}")

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="View snapshot", url=link, emoji="🌐"))
        if shot:
            view.add_item(discord.ui.Button(label="Screenshot", url=shot, emoji="📸"))
        return embed, view

    async def _archive(self, url: str, update: Updater):
        """The whole archive flow, independent of prefix vs slash."""
        key, base = await self._settings()
        await update(_progress_embed(f"Checking ArchiveBox for <{url}>…"), None)

        existing = await self._find_snapshot(key, base, url)
        if existing:
            return await update(*await self._result(base, existing, url, existing=True))

        await update(_progress_embed(f"Submitting <{url}>…"), None)
        data = await self._request(
            "POST", f"{base}/api/v1/cli/add", key, timeout=30, json={"urls": [url], "depth": 0, "max_urls": 0}
        )
        snap = next((s for s in _extract_items(data) if isinstance(s, dict)), None)
        if snap and snap.get("timestamp") and _status_ok(snap.get("status")):
            return await update(*await self._result(base, snap, url, existing=False))

        start = time.monotonic()
        while time.monotonic() - start < POLL_TIMEOUT:
            await asyncio.sleep(POLL_INTERVAL)
            snap = await self._find_snapshot(key, base, url)
            if snap:
                return await update(*await self._result(base, snap, url, existing=False))
            elapsed = int(time.monotonic() - start)
            try:
                await update(_progress_embed(f"Submitted <{url}>\n⏳ Waiting for the snapshot… ({elapsed}s)"), None)
            except discord.HTTPException:
                pass

        embed = discord.Embed(
            title="📦 Queued for archiving",
            description=f"<{url}> was submitted and is still being processed.\nCheck [ArchiveBox]({base}) later.",
            color=discord.Color.orange(),
        )
        await update(embed, None)

    async def _run(self, url: str, update: Updater):
        url = url.strip("<> \t\n")
        if not URL_RE.fullmatch(url):
            raise ArchiveError("Invalid URL", "URLs must start with `http://` or `https://`.")
        if url in self._in_flight:
            raise ArchiveError("Already in progress", "That URL is already being archived.")
        self._in_flight.add(url)
        try:
            await self._archive(url, update)
        finally:
            self._in_flight.discard(url)

    # ── Prefix commands ──────────────────────────────────────────────────────

    @commands.command(name="archive")
    @commands.mod_or_permissions(manage_messages=True)
    async def archive(self, ctx: commands.Context, url: Optional[str] = None):
        """Archive a URL with ArchiveBox.

        Give a URL, or reply to a message that contains one.
        """
        if url is None and ctx.message.reference and isinstance(ctx.message.reference.resolved, discord.Message):
            found = URL_RE.search(ctx.message.reference.resolved.content)
            url = found.group(0) if found else None
        if url is None:
            return await ctx.send_help()

        msg: Optional[discord.Message] = None

        async def update(embed, view):
            nonlocal msg
            kwargs = {"embed": embed}
            if view is not None:
                kwargs["view"] = view
            if msg is None:
                msg = await ctx.send(**kwargs)
            else:
                await msg.edit(**kwargs)

        try:
            await self._run(url, update)
        except ArchiveError as e:
            await update(e.embed(), None)
        except Exception:
            log.exception("Unexpected error archiving %s", url)
            await update(ArchiveError("Unexpected error", "Check the bot logs for details.").embed(), None)

    @commands.command(name="archivestatus")
    @commands.mod_or_permissions(manage_messages=True)
    async def archivestatus(self, ctx: commands.Context):
        """Check that ArchiveBox is reachable and the API key works."""
        async with ctx.typing():
            embed = await self._status_embed()
        await ctx.send(embed=embed)

    async def _status_embed(self) -> discord.Embed:
        try:
            key, base = await self._settings()
            start = time.monotonic()
            await self._request("GET", f"{base}/api/v1/core/snapshots", key, timeout=10, params={"limit": 1})
            ms = int((time.monotonic() - start) * 1000)
            return discord.Embed(
                title="✅ ArchiveBox is online",
                description=f"Connected to `{base}` in {ms} ms.",
                color=discord.Color.green(),
            )
        except ArchiveError as e:
            return e.embed()

    @commands.is_owner()
    @commands.group(name="archiveset")
    async def archiveset(self, ctx: commands.Context):
        """Configure ArchiveBox (bot owner only)."""

    @archiveset.command(name="url")
    async def archiveset_url(self, ctx: commands.Context, url: str):
        """Set the ArchiveBox server URL."""
        url = url.strip("<> ").rstrip("/")
        if not URL_RE.fullmatch(url):
            return await ctx.send("❌ URLs must start with `http://` or `https://`.")
        await self.config.base_url.set(url)
        await ctx.send(f"✅ ArchiveBox URL set to `{url}`.")

    @archiveset.command(name="show")
    async def archiveset_show(self, ctx: commands.Context):
        """Show the current configuration."""
        key = (await self.bot.get_shared_api_tokens("archivebox")).get("api_key")
        embed = discord.Embed(title="⚙️ ArchiveBox", color=await ctx.embed_color())
        embed.add_field(name="Server", value=await self.config.base_url(), inline=False)
        embed.add_field(name="API key", value="✅ Set" if key else f"❌ Not set — `{ctx.clean_prefix}set api archivebox api_key,<key>`", inline=False)
        await ctx.send(embed=embed)

    # ── Slash commands ───────────────────────────────────────────────────────

    async def _slash(self, interaction: discord.Interaction, url: str):
        await interaction.response.defer(thinking=True)

        async def update(embed, view):
            kwargs = {"embed": embed}
            if view is not None:
                kwargs["view"] = view
            await interaction.edit_original_response(**kwargs)

        try:
            await self._run(url, update)
        except ArchiveError as e:
            await update(e.embed(), None)
        except Exception:
            log.exception("Unexpected error archiving %s", url)
            await update(ArchiveError("Unexpected error", "Check the bot logs for details.").embed(), None)

    @app_commands.command(name="archive", description="Archive a URL with ArchiveBox")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(url="The URL to archive")
    async def slash_archive(self, interaction: discord.Interaction, url: str):
        await self._slash(interaction, url)

    @app_commands.command(name="archivestatus", description="Check that ArchiveBox is online")
    @app_commands.default_permissions(manage_messages=True)
    async def slash_archivestatus(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        await interaction.followup.send(embed=await self._status_embed(), ephemeral=True)

    async def archive_context(self, interaction: discord.Interaction, message: discord.Message):
        """Message context menu: archive the first link in a message."""
        found = URL_RE.search(message.content)
        if not found:
            return await interaction.response.send_message("❌ That message has no links.", ephemeral=True)
        await self._slash(interaction, found.group(0))
