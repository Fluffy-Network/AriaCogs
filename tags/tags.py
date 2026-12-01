from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List, Optional, Union

import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import pagify
from redbot.core.utils.menus import menu

RESERVED = {"add", "create", "remove", "delete", "rm", "list", "ls", "info", "details", "edit",
            "raw", "run", "purge", "search", "find", "rename", "alias", "unalias"}
MAX_NAME = 50
MAX_CONTENT = 2000
_VAR_RE = re.compile(r"\{(\w+)\}")

Author = Union[discord.Member, discord.User]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Tags(commands.Cog):
    """Custom text tags that work like server-specific commands."""

    tag_group = app_commands.Group(name="tag", description="Server tags", guild_only=True)

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=1928374650, force_registration=True)
        # tags: {name: {content, author_id, uses, created_at, modified_at}}
        # aliases: {alias: tag_name}
        self.config.register_guild(tags={}, aliases={})

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        # Tags are server content; anonymise authorship rather than deleting other people's tags.
        for guild_id, data in (await self.config.all_guilds()).items():
            if any(t.get("author_id") == user_id for t in data.get("tags", {}).values()):
                async with self.config.guild_from_id(guild_id).tags() as tags:
                    for t in tags.values():
                        if t.get("author_id") == user_id:
                            t["author_id"] = 0

    # ── Core logic (shared by prefix + slash) ────────────────────────────────

    async def _resolve(self, guild: discord.Guild, name: str) -> Optional[str]:
        name = name.lower()
        if name in await self.config.guild(guild).tags():
            return name
        return (await self.config.guild(guild).aliases()).get(name)

    @staticmethod
    def _render(content: str, user: Author, guild: discord.Guild, channel, args: str) -> str:
        now = _now()
        values = {
            "user": user.mention,
            "author": user.mention,
            "mention": user.mention,
            "username": user.display_name,
            "guild": guild.name,
            "server": guild.name,
            "channel": getattr(channel, "mention", str(channel)),
            "membercount": str(guild.member_count or 0),
            "args": args,
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M UTC"),
            "timestamp": discord.utils.format_dt(now, "f"),
        }
        # Single pass, so text inside {args} can't inject more variables.
        return _VAR_RE.sub(lambda m: values.get(m.group(1).lower(), m.group(0)), content)

    async def _run(self, guild: discord.Guild, user: Author, channel, name: str, args: str = "") -> Optional[str]:
        real = await self._resolve(guild, name)
        if real is None:
            return None
        async with self.config.guild(guild).tags() as tags:
            tags[real]["uses"] = tags[real].get("uses", 0) + 1
            content = tags[real]["content"]
        return self._render(content, user, guild, channel, args)[:2000]

    @staticmethod
    def _mentions_for(user: Author) -> discord.AllowedMentions:
        # Tags may only ever ping the person running them — never @everyone, roles, or others.
        return discord.AllowedMentions(everyone=False, roles=False, users=[user], replied_user=False)

    async def _create(self, guild: discord.Guild, author: Author, name: str, content: str) -> str:
        name = name.lower()
        if len(name) > MAX_NAME:
            return f"❌ Tag names can be at most {MAX_NAME} characters."
        if name in RESERVED or not re.fullmatch(r"[^\s@#`]+", name):
            return "❌ That name is reserved or contains invalid characters (no spaces, `@`, `#` or backticks)."
        if len(content) > MAX_CONTENT:
            return f"❌ Tag content can be at most {MAX_CONTENT} characters."
        if name in await self.config.guild(guild).aliases():
            return f"❌ `{name}` is already an alias."
        async with self.config.guild(guild).tags() as tags:
            if name in tags:
                return f"❌ Tag `{name}` already exists — use `tag edit` to change it."
            now = _now().isoformat()
            tags[name] = {"content": content, "author_id": author.id, "uses": 0, "created_at": now, "modified_at": now}
        return f"✅ Created tag `{name}`."

    async def _can_manage(self, guild: discord.Guild, user: Author, tag: dict) -> bool:
        return tag.get("author_id") == user.id or (
            isinstance(user, discord.Member) and await self.bot.is_mod(user)
        )

    async def _edit(self, guild: discord.Guild, user: Author, name: str, content: str) -> str:
        if len(content) > MAX_CONTENT:
            return f"❌ Tag content can be at most {MAX_CONTENT} characters."
        real = await self._resolve(guild, name)
        if real is None:
            return f"❌ Tag `{name}` doesn't exist."
        async with self.config.guild(guild).tags() as tags:
            if not await self._can_manage(guild, user, tags[real]):
                return "❌ You can only edit your own tags."
            tags[real]["content"] = content
            tags[real]["modified_at"] = _now().isoformat()
        return f"✅ Updated tag `{real}`."

    async def _delete(self, guild: discord.Guild, user: Author, name: str) -> str:
        name = name.lower()
        aliases = await self.config.guild(guild).aliases()
        tags = await self.config.guild(guild).tags()
        if name in aliases:
            target = tags.get(aliases[name], {})
            if not await self._can_manage(guild, user, target):
                return "❌ You can only remove aliases of your own tags."
            async with self.config.guild(guild).aliases() as a:
                a.pop(name, None)
            return f"✅ Removed alias `{name}`."
        if name not in tags:
            return f"❌ Tag `{name}` doesn't exist."
        if not await self._can_manage(guild, user, tags[name]):
            return "❌ You can only delete your own tags."
        async with self.config.guild(guild).tags() as t:
            t.pop(name, None)
        async with self.config.guild(guild).aliases() as a:
            for k in [k for k, v in a.items() if v == name]:
                del a[k]
        return f"✅ Deleted tag `{name}`."

    async def _rename(self, guild: discord.Guild, user: Author, old: str, new: str) -> str:
        old, new = old.lower(), new.lower()
        tags = await self.config.guild(guild).tags()
        if old not in tags:
            return f"❌ Tag `{old}` doesn't exist."
        if not await self._can_manage(guild, user, tags[old]):
            return "❌ You can only rename your own tags."
        if new in tags or new in await self.config.guild(guild).aliases():
            return f"❌ `{new}` is already taken."
        if new in RESERVED or len(new) > MAX_NAME or not re.fullmatch(r"[^\s@#`]+", new):
            return "❌ That name is reserved or invalid."
        async with self.config.guild(guild).tags() as t:
            t[new] = t.pop(old)
        async with self.config.guild(guild).aliases() as a:
            for k, v in a.items():
                if v == old:
                    a[k] = new
        return f"✅ Renamed `{old}` → `{new}`."

    async def _alias(self, guild: discord.Guild, user: Author, alias: str, target: str) -> str:
        alias = alias.lower()
        real = await self._resolve(guild, target)
        if real is None:
            return f"❌ Tag `{target}` doesn't exist."
        if alias in RESERVED or len(alias) > MAX_NAME or not re.fullmatch(r"[^\s@#`]+", alias):
            return "❌ That alias is reserved or invalid."
        if alias in await self.config.guild(guild).tags():
            return f"❌ `{alias}` is already a tag."
        async with self.config.guild(guild).aliases() as a:
            if alias in a:
                return f"❌ `{alias}` is already an alias for `{a[alias]}`."
            a[alias] = real
        return f"✅ `{alias}` now points to `{real}`."

    async def _list_embeds(self, guild: discord.Guild, color, query: Optional[str] = None) -> List[discord.Embed]:
        tags = await self.config.guild(guild).tags()
        aliases = await self.config.guild(guild).aliases()
        names = sorted(tags)
        if query:
            q = query.lower()
            names = [n for n in names if q in n or q in tags[n]["content"].lower()
                     or any(q in a for a, t in aliases.items() if t == n)]
        if not names:
            return []
        alias_map: dict = {}
        for a, t in aliases.items():
            alias_map.setdefault(t, []).append(a)
        lines = []
        for n in names:
            uses = tags[n].get("uses", 0)
            extra = f" (aka {', '.join(f'`{a}`' for a in sorted(alias_map[n]))})" if n in alias_map else ""
            lines.append(f"`{n}`{extra} — {uses} use{'s' if uses != 1 else ''}")
        pages = list(pagify("\n".join(lines), page_length=1800))
        title = f"🔎 Tags matching “{query}”" if query else "🏷️ Server tags"
        return [
            discord.Embed(title=title, description=p, color=color).set_footer(
                text=f"Page {i}/{len(pages)} · {len(names)} tag(s)"
            )
            for i, p in enumerate(pages, 1)
        ]

    async def _info_embed(self, guild: discord.Guild, name: str, color) -> Optional[discord.Embed]:
        real = await self._resolve(guild, name)
        if real is None:
            return None
        tag = (await self.config.guild(guild).tags())[real]
        aliases = sorted(a for a, t in (await self.config.guild(guild).aliases()).items() if t == real)
        author = guild.get_member(tag.get("author_id", 0))
        e = discord.Embed(title=f"🏷️ {real}", color=color)
        e.add_field(name="Author", value=author.mention if author else "Unknown")
        e.add_field(name="Uses", value=str(tag.get("uses", 0)))
        if aliases:
            e.add_field(name="Aliases", value=", ".join(f"`{a}`" for a in aliases))
        e.add_field(name="Created", value=discord.utils.format_dt(_parse_iso(tag["created_at"]), "R"))
        e.add_field(name="Modified", value=discord.utils.format_dt(_parse_iso(tag["modified_at"]), "R"))
        return e

    async def _raw_embed(self, guild: discord.Guild, name: str, color) -> Optional[discord.Embed]:
        real = await self._resolve(guild, name)
        if real is None:
            return None
        content = (await self.config.guild(guild).tags())[real]["content"].replace("```", "`​``")
        return discord.Embed(title=f"🏷️ Raw: {real}", description=f"```\n{content[:4000]}\n```", color=color)

    async def _send_pages(self, ctx: commands.Context, embeds: List[discord.Embed]):
        if len(embeds) == 1:
            await ctx.send(embed=embeds[0])
        else:
            await menu(ctx, embeds)

    # ── Prefix commands ──────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.group(name="tag", aliases=["tags", "t"], invoke_without_command=True)
    async def tag(self, ctx: commands.Context, name: Optional[str] = None, *, args: str = ""):
        """Run or manage server tags.

        `[p]tag <name> [args]` — run a tag
        `[p]tag add <name> <content>` · `edit` · `remove` · `rename` · `alias`
        `[p]tag list` · `search <text>` · `info <name>` · `raw <name>`

        **Variables:** `{user}` `{username}` `{guild}` `{channel}` `{membercount}`
        `{args}` (text after the tag name) `{date}` `{time}` `{timestamp}`
        """
        if name is None:
            return await ctx.send_help()
        content = await self._run(ctx.guild, ctx.author, ctx.channel, name, args)
        if content is None:
            return await ctx.send(f"❌ Tag `{name}` doesn't exist. Try `{ctx.clean_prefix}tag search {name}`.")
        await ctx.send(content, allowed_mentions=self._mentions_for(ctx.author))

    @tag.command(name="add", aliases=["create"])
    async def tag_add(self, ctx: commands.Context, name: str, *, content: str):
        """Create a new tag."""
        await ctx.send(await self._create(ctx.guild, ctx.author, name, content))

    @tag.command(name="edit")
    async def tag_edit(self, ctx: commands.Context, name: str, *, content: str):
        """Change a tag's content."""
        await ctx.send(await self._edit(ctx.guild, ctx.author, name, content))

    @tag.command(name="remove", aliases=["delete", "rm"])
    async def tag_remove(self, ctx: commands.Context, name: str):
        """Delete a tag or alias. Authors and mods only."""
        await ctx.send(await self._delete(ctx.guild, ctx.author, name))

    @tag.command(name="rename")
    async def tag_rename(self, ctx: commands.Context, old: str, new: str):
        """Rename a tag."""
        await ctx.send(await self._rename(ctx.guild, ctx.author, old, new))

    @tag.command(name="alias")
    async def tag_alias(self, ctx: commands.Context, alias: str, tag: str):
        """Make another name point to an existing tag."""
        await ctx.send(await self._alias(ctx.guild, ctx.author, alias, tag))

    @tag.command(name="list", aliases=["ls"])
    async def tag_list(self, ctx: commands.Context):
        """List all tags."""
        embeds = await self._list_embeds(ctx.guild, await ctx.embed_color())
        if not embeds:
            return await ctx.send("📭 There are no tags yet.")
        await self._send_pages(ctx, embeds)

    @tag.command(name="search", aliases=["find"])
    async def tag_search(self, ctx: commands.Context, *, query: str):
        """Search tag names, aliases and content."""
        embeds = await self._list_embeds(ctx.guild, await ctx.embed_color(), query)
        if not embeds:
            return await ctx.send(f"🔎 No tags match `{query}`.")
        await self._send_pages(ctx, embeds)

    @tag.command(name="info", aliases=["details"])
    async def tag_info(self, ctx: commands.Context, name: str):
        """Show info about a tag."""
        e = await self._info_embed(ctx.guild, name, await ctx.embed_color())
        await (ctx.send(embed=e) if e else ctx.send(f"❌ Tag `{name}` doesn't exist."))

    @tag.command(name="raw")
    async def tag_raw(self, ctx: commands.Context, name: str):
        """Show a tag's content without filling in variables."""
        e = await self._raw_embed(ctx.guild, name, await ctx.embed_color())
        await (ctx.send(embed=e) if e else ctx.send(f"❌ Tag `{name}` doesn't exist."))

    @commands.admin_or_permissions(manage_guild=True)
    @tag.command(name="purge")
    async def tag_purge(self, ctx: commands.Context, user: discord.User):
        """Delete every tag made by a user. (Admins)"""
        async with self.config.guild(ctx.guild).tags() as tags:
            doomed = [n for n, t in tags.items() if t.get("author_id") == user.id]
            for n in doomed:
                del tags[n]
        async with self.config.guild(ctx.guild).aliases() as aliases:
            for k in [k for k, v in aliases.items() if v in doomed]:
                del aliases[k]
        await ctx.send(f"✅ Deleted {len(doomed)} tag(s) by {user.mention}.", allowed_mentions=discord.AllowedMentions.none())

    # ── Slash commands ───────────────────────────────────────────────────────

    async def _name_autocomplete(self, interaction: discord.Interaction, current: str):
        if interaction.guild is None:
            return []
        tags = await self.config.guild(interaction.guild).tags()
        names = list(tags) + list(await self.config.guild(interaction.guild).aliases())
        current = current.lower()
        hits = sorted((n for n in names if current in n), key=lambda n: (not n.startswith(current), -tags.get(n, {}).get("uses", 0), n))
        return [app_commands.Choice(name=n, value=n) for n in hits[:25]]

    async def _own_autocomplete(self, interaction: discord.Interaction, current: str):
        if interaction.guild is None:
            return []
        tags = await self.config.guild(interaction.guild).tags()
        is_mod = isinstance(interaction.user, discord.Member) and await self.bot.is_mod(interaction.user)
        current = current.lower()
        names = [n for n, t in tags.items() if current in n and (is_mod or t.get("author_id") == interaction.user.id)]
        return [app_commands.Choice(name=n, value=n) for n in sorted(names)[:25]]

    async def _reply(self, interaction: discord.Interaction, result: str):
        await interaction.response.send_message(result, ephemeral=result.startswith("❌"))

    @tag_group.command(name="run", description="Run a tag")
    @app_commands.describe(name="Tag to run", args="Text to fill in {args}")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def slash_run(self, interaction: discord.Interaction, name: str, args: str = ""):
        content = await self._run(interaction.guild, interaction.user, interaction.channel, name, args)
        if content is None:
            return await interaction.response.send_message(f"❌ Tag `{name}` doesn't exist.", ephemeral=True)
        await interaction.response.send_message(content, allowed_mentions=self._mentions_for(interaction.user))

    @tag_group.command(name="add", description="Create a tag")
    @app_commands.describe(name="Tag name (no spaces)", content="What the tag says")
    async def slash_add(self, interaction: discord.Interaction, name: str, content: app_commands.Range[str, 1, MAX_CONTENT]):
        await self._reply(interaction, await self._create(interaction.guild, interaction.user, name, content))

    @tag_group.command(name="edit", description="Change a tag's content")
    @app_commands.autocomplete(name=_own_autocomplete)
    async def slash_edit(self, interaction: discord.Interaction, name: str, content: app_commands.Range[str, 1, MAX_CONTENT]):
        await self._reply(interaction, await self._edit(interaction.guild, interaction.user, name, content))

    @tag_group.command(name="remove", description="Delete a tag or alias")
    @app_commands.autocomplete(name=_own_autocomplete)
    async def slash_remove(self, interaction: discord.Interaction, name: str):
        await self._reply(interaction, await self._delete(interaction.guild, interaction.user, name))

    @tag_group.command(name="rename", description="Rename a tag")
    @app_commands.autocomplete(old=_own_autocomplete)
    async def slash_rename(self, interaction: discord.Interaction, old: str, new: str):
        await self._reply(interaction, await self._rename(interaction.guild, interaction.user, old, new))

    @tag_group.command(name="alias", description="Make another name point to a tag")
    @app_commands.autocomplete(tag=_name_autocomplete)
    async def slash_alias(self, interaction: discord.Interaction, alias: str, tag: str):
        await self._reply(interaction, await self._alias(interaction.guild, interaction.user, alias, tag))

    @tag_group.command(name="list", description="List or search tags")
    @app_commands.describe(search="Only show tags matching this text")
    async def slash_list(self, interaction: discord.Interaction, search: Optional[str] = None):
        embeds = await self._list_embeds(interaction.guild, await self.bot.get_embed_color(interaction.channel), search)
        if not embeds:
            return await interaction.response.send_message("📭 No tags found.", ephemeral=True)
        await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)

    @tag_group.command(name="info", description="Show info about a tag")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def slash_info(self, interaction: discord.Interaction, name: str):
        e = await self._info_embed(interaction.guild, name, await self.bot.get_embed_color(interaction.channel))
        if e is None:
            return await interaction.response.send_message(f"❌ Tag `{name}` doesn't exist.", ephemeral=True)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @tag_group.command(name="raw", description="Show a tag's raw content")
    @app_commands.autocomplete(name=_name_autocomplete)
    async def slash_raw(self, interaction: discord.Interaction, name: str):
        e = await self._raw_embed(interaction.guild, name, await self.bot.get_embed_color(interaction.channel))
        if e is None:
            return await interaction.response.send_message(f"❌ Tag `{name}` doesn't exist.", ephemeral=True)
        await interaction.response.send_message(embed=e, ephemeral=True)
