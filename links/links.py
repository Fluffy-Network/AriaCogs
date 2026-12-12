"""Links: make short links on your self-hosted Links shortener from Discord."""

from __future__ import annotations

import logging
import re
from typing import List, Optional

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

log = logging.getLogger("red.ariacogs.links")

EXPIRIES = {"1h": "1 hour", "1d": "1 day", "1w": "1 week", "1M": "30 days", "never": "never"}
URL_RE = re.compile(r"https?://[^\s<>()\"']+[^\s<>()\"'.,;:!?]")
SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{2,40}$")


class LinkError(Exception):
    pass


class Links(commands.Cog):  # keep this name: Red stores the cog's settings under it
    """Make short links on your Links shortener."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x11A4C5, force_registration=True)
        self.config.register_global(base_url="")
        self.config.register_guild(everyone=False, expiry="never", tag="discord")
        self.session: Optional[aiohttp.ClientSession] = None
        self.context_command = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": "AriaCogs-Links/1.0"}, timeout=aiohttp.ClientTimeout(total=15))

    async def cog_unload(self):
        if self.context_command:
            self.bot.tree.remove_command(self.context_command.name, type=self.context_command.type)
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored

    # ── talking to the site ──────────────────────────────────────────────────

    async def _api(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        base = (await self.config.base_url()).rstrip("/")
        token = (await self.bot.get_shared_api_tokens("links")).get("token")
        if not base or not token:
            raise LinkError("the bot owner needs to set this up first: `[p]linkset url <address>` and `[p]set api links token,<token>`.")
        try:
            async with self.session.request(method, base + path, json=payload, headers={"Authorization": f"Bearer {token}"}) as r:
                data = await r.json(content_type=None) if r.content_type == "application/json" else {}
                if r.status >= 400:
                    raise LinkError(data.get("error") or f"the shortener said {r.status}")
                return data
        except aiohttp.ClientError as e:
            log.warning("links request failed: %s", e)
            raise LinkError("couldn't reach the shortener.") from e

    async def _make(self, guild: Optional[discord.Guild], url: str, slug: Optional[str], who: discord.abc.User) -> dict:
        g = await self.config.guild(guild).all() if guild else {"expiry": "never", "tag": "discord"}
        payload = {"url": url, "reuse": not slug, "expires": g["expiry"], "tags": [t for t in [g["tag"]] if t],
                   "note": f"made by {who} in {guild.name if guild else 'DMs'}"[:200]}
        if slug:
            payload["slug"] = slug
        return await self._api("POST", "/api/links", payload)

    async def _allowed(self, guild: Optional[discord.Guild], member) -> Optional[str]:
        if await self.bot.is_owner(member):
            return None
        if guild is None:
            return "only the bot owner can make short links in DMs."
        if await self.config.guild(guild).everyone():
            return None
        if await self.bot.is_mod(member) or getattr(member.guild_permissions, "manage_messages", False):
            return None
        return "only moderators can make short links here (an admin can allow everyone with `linkset everyone true`)."

    @staticmethod
    def _line(d: dict) -> str:
        note = " (you already had one for this)" if d.get("reused") else ""
        return f"🔗 <{d['short']}>{note}"

    # ── commands ─────────────────────────────────────────────────────────────

    @commands.hybrid_command(name="short")
    @commands.cooldown(5, 60, commands.BucketType.user)
    async def short(self, ctx: commands.Context, url: str, slug: Optional[str] = None):
        """Make a short link. Optionally pick the name: `[p]short https://example.com/long docs`."""
        why = await self._allowed(ctx.guild, ctx.author)
        if why:
            return await ctx.send(f"❌ Sorry, {why}", ephemeral=True)
        url = url.strip("<>")
        if slug and not SLUG_RE.match(slug):
            return await ctx.send("❌ Custom names are 2–40 letters, numbers, `-` or `_`.", ephemeral=True)
        async with ctx.typing():
            try:
                d = await self._make(ctx.guild, url, slug, ctx.author)
            except LinkError as e:
                return await ctx.send(f"❌ {e}", ephemeral=True)
        await ctx.send(self._line(d))

    @commands.hybrid_command(name="shortstats")
    async def shortstats(self, ctx: commands.Context, link: str):
        """Clicks for one of your short links: `[p]shortstats docs` or the full link."""
        if not await self.bot.is_owner(ctx.author) and (ctx.guild is None or not await self.bot.is_mod(ctx.author)):
            return await ctx.send("❌ Only moderators can see link stats.", ephemeral=True)
        lid = link.strip("<>").rstrip("+").rsplit("/", 1)[-1]
        if not SLUG_RE.match(lid) and not re.match(r"^[A-Za-z0-9_-]{1,40}$", lid):
            return await ctx.send("❌ That doesn't look like a short link.", ephemeral=True)
        try:
            d = await self._api("GET", f"/api/links/{lid}?days=14")
        except LinkError as e:
            return await ctx.send(f"❌ {e}", ephemeral=True)
        base = (await self.config.base_url()).rstrip("/")
        e = discord.Embed(title=f"/{d['id']}", url=f"{base}/{d['id']}+", description=f"→ {d.get('destination') or d.get('url')}"[:4000], colour=0xA371F7)
        e.add_field(name="clicks", value=f"{d.get('clicks', 0):,}" + (f" / {d['max_clicks']:,}" if d.get("max_clicks") else ""))
        e.add_field(name="unique (90d)", value=f"{d.get('unique_90d', 0):,}")
        e.add_field(name="last 14 days", value=f"{sum(x['clicks'] for x in d.get('days', [])):,}")
        top = lambda xs: ", ".join(f"{x.get('ref') or x.get('value')} ({x['clicks']})" for x in xs[:3]) or "–"
        e.add_field(name="top referrers", value=top(d.get("referrers", [])), inline=False)
        if d.get("countries"):
            e.add_field(name="top countries", value=top(d["countries"]), inline=False)
        if not d.get("live", True):
            e.set_footer(text="this link isn't live (expired, used up, scheduled or removed)")
        await ctx.send(embed=e)

    async def short_context(self, interaction: discord.Interaction, message: discord.Message):
        why = await self._allowed(interaction.guild, interaction.user)
        if why:
            return await interaction.response.send_message(f"❌ Sorry, {why}", ephemeral=True)
        urls: List[str] = list(dict.fromkeys(URL_RE.findall(message.content or "")))[:5]
        for emb in message.embeds:
            if emb.url and emb.url not in urls and len(urls) < 5:
                urls.append(emb.url)
        if not urls:
            return await interaction.response.send_message("That message has no links to shorten.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        lines = []
        for u in urls:
            try:
                lines.append(f"{self._line(await self._make(interaction.guild, u, None, interaction.user))}  ← {u[:80]}")
            except LinkError as e:
                lines.append(f"❌ {u[:80]}: {e}")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    # ── settings ─────────────────────────────────────────────────────────────

    @commands.group(name="linkset")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def linkset(self, ctx: commands.Context):
        """Settings for short links."""

    @linkset.command(name="show")
    async def linkset_show(self, ctx: commands.Context):
        g = await self.config.guild(ctx.guild).all()
        token = (await self.bot.get_shared_api_tokens("links")).get("token")
        await ctx.send(f"Shortener: <{await self.config.base_url() or 'not set'}> · token: {'set' if token else 'not set'}\n"
                       f"Expiry: {EXPIRIES.get(g['expiry'], g['expiry'])} · tag: `{g['tag'] or 'none'}` · who can shorten: {'everyone' if g['everyone'] else 'moderators'}")

    @linkset.command(name="everyone")
    async def linkset_everyone(self, ctx: commands.Context, allowed: bool):
        """Let everyone use `[p]short` here (default: moderators only)."""
        await self.config.guild(ctx.guild).everyone.set(allowed)
        await ctx.send(f"✅ {'Everyone' if allowed else 'Only moderators'} can make short links here.")

    @linkset.command(name="expiry")
    async def linkset_expiry(self, ctx: commands.Context, expiry: str):
        """How long new links last: 1h, 1d, 1w, 1M or never."""
        if expiry not in EXPIRIES:
            return await ctx.send("❌ Use one of: " + ", ".join(f"`{k}`" for k in EXPIRIES))
        await self.config.guild(ctx.guild).expiry.set(expiry)
        await ctx.send(f"✅ New links last {EXPIRIES[expiry]}.")

    @linkset.command(name="tag")
    async def linkset_tag(self, ctx: commands.Context, tag: Optional[str] = None):
        """Tag added to links made here, so you can find them in admin (empty = none)."""
        tag = (tag or "").lower()[:30]
        await self.config.guild(ctx.guild).tag.set(tag)
        await ctx.send(f"✅ Links made here are tagged `{tag}`." if tag else "✅ No tag.")

    @commands.is_owner()
    @linkset.command(name="url")
    async def linkset_url(self, ctx: commands.Context, url: Optional[str] = None):
        """Show or set the shortener's address (bot owner only)."""
        if url is None:
            return await ctx.send(f"Shortener: <{await self.config.base_url() or 'not set'}>")
        url = url.strip("<> ").rstrip("/")
        if not re.match(r"^https?://", url):
            return await ctx.send("❌ The address must start with `http://` or `https://`.")
        await self.config.base_url.set(url)
        await ctx.send(f"✅ Shortener set to <{url}>. Now set its token: `[p]set api links token,<token>` (make one in admin → tokens).")
