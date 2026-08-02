import io
import os
import re
from datetime import datetime

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

from redbot.core import commands
from redbot.core.bot import Red


# ── Theme ─────────────────────────────────────────────────────────────────────
BG_COLOR = (30, 30, 35)
BORDER_COLOR = (54, 57, 63)
ACCENT_COLOR = (88, 101, 242)
DISPLAY_NAME_COLOR = (255, 255, 255)
USERNAME_COLOR = (180, 184, 196)
TEXT_COLOR = (220, 224, 230)
TIMESTAMP_COLOR = (120, 125, 135)

# Layout constants (px)
CARD_PADDING = 40
AVATAR_SIZE = 96
TEXT_GAP = 24
GAP_AFTER_HEADER = 12
GAP_BEFORE_FOOTER = 20
MAX_WIDTH = 1000
MAX_MESSAGE_CHARS = 1500

_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "C:/Windows/Fonts/arial.ttf",
]

_BOLD_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]

# Discord markdown we want to strip from message content for image rendering.
# Order matters: handle code blocks first, then inline code, then the rest.
_MARKDOWN_PATTERNS = [
    (re.compile(r"```.*?```", re.DOTALL), ""),     # fenced code blocks
    (re.compile(r"`[^`]*`"), ""),                   # inline code
    (re.compile(r"\*\*\*(.+?)\*\*\*"), r"\1"),     # ***bold italic***
    (re.compile(r"\*\*(.+?)\*\*"), r"\1"),          # **bold**
    (re.compile(r"__(.+?)__"), r"\1"),              # __underline__
    (re.compile(r"\*(.+?)\*"), r"\1"),              # *italic*
    (re.compile(r"_(.+?)_"), r"\1"),                # _italic_
    (re.compile(r"~~(.+?)~~"), r"\1"),              # ~~strikethrough~~
    (re.compile(r"\|\|(.+?)\|\|"), r"\1"),          # ||spoiler||
]


def _strip_markdown(text: str) -> str:
    for pattern, replacement in _MARKDOWN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class Quotes(commands.Cog):
    """Turn Discord messages into shareable quote-card images."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        self.context_command = None

    def cog_unload(self):
        if self.session and not self.session.closed:
            self.bot.loop.create_task(self.session.close())
        if self.context_command is not None:
            cmd = self.context_command
            self.bot.tree.remove_command(cmd.name, type=cmd.type)
            self.context_command = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    # ── Font helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        candidates = _BOLD_FONT_CANDIDATES if bold else _FONT_CANDIDATES
        for path in candidates:
            if os.path.exists(path):
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
        # Pillow >=10 ships a scalable default font
        return ImageFont.load_default(size)

    # ── Image helpers ─────────────────────────────────────────────────────────
    @staticmethod
    def _circular_avatar(image: Image.Image, size: int) -> Image.Image:
        img = image.convert("RGBA").resize((size, size), Image.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        out.paste(img, (0, 0), mask)
        # Thin accent ring
        ring = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse(
            (0, 0, size - 1, size - 1), outline=ACCENT_COLOR + (255,), width=4
        )
        out.alpha_composite(ring)
        return out

    @staticmethod
    def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255
        )
        return mask

    @classmethod
    def _wrap_text(
        cls, draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int
    ) -> list[str]:
        words = text.split()
        if not words:
            return []
        lines: list[str] = []
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    # ── Network ───────────────────────────────────────────────────────────────
    async def _fetch_avatar(self, user: discord.abc.User) -> Image.Image:
        url = user.display_avatar.with_size(256).url
        session = await self._get_session()
        headers = {"User-Agent": "RedCogs-Quotes/1.0"}
        async with session.get(url, headers=headers) as resp:
            resp.raise_for_status()
            data = await resp.read()
        return Image.open(io.BytesIO(data))

    # ── Rendering ────────────────────────────────────────────────────────────
    async def _render_quote(
        self,
        message: discord.Message,
        author: discord.abc.User,
    ) -> io.BytesIO:
        display_name = author.display_name or author.name
        username = f"(@{author.name})"
        created = message.created_at
        timestamp = created.strftime("%b %d, %Y")

        # Clean message content (strip Discord markdown)
        content = _strip_markdown(message.clean_content)
        if len(content) > MAX_MESSAGE_CHARS:
            content = content[: MAX_MESSAGE_CHARS - 1] + "…"

        fonts = {
            "display": self._load_font(34, bold=True),
            "username": self._load_font(24),
            "text": self._load_font(28),
            "timestamp": self._load_font(20),
        }

        avatar = await self._fetch_avatar(author)
        avatar_img = self._circular_avatar(avatar, AVATAR_SIZE)

        # Measure text block first to size the canvas.
        probe = Image.new("RGB", (1, 1))
        draw = ImageDraw.Draw(probe)
        text_area_width = MAX_WIDTH - (CARD_PADDING * 2) - AVATAR_SIZE - TEXT_GAP

        wrapped = []
        for paragraph in content.split("\n"):
            if paragraph.strip() == "":
                wrapped.append("")
                continue
            wrapped.extend(self._wrap_text(draw, paragraph, fonts["text"], text_area_width))

        line_height = fonts["text"].size + 6
        measured = len(wrapped) * line_height
        footer_height = fonts["timestamp"].size + 8
        card_width = MAX_WIDTH
        card_height = (
            CARD_PADDING
            + AVATAR_SIZE
            + GAP_AFTER_HEADER
            + max(measured, 0)
            + GAP_BEFORE_FOOTER
            + footer_height
            + CARD_PADDING
        )

        # Build the card
        card = Image.new("RGBA", (card_width, card_height), BG_COLOR + (255,))
        canvas = ImageDraw.Draw(card)

        # Border
        canvas.rounded_rectangle(
            (0, 0, card_width - 1, card_height - 1),
            radius=24,
            outline=BORDER_COLOR,
            width=2,
        )

        # Avatar
        card.paste(
            avatar_img,
            (CARD_PADDING, CARD_PADDING),
            avatar_img,
        )

        # Header text (right of avatar, vertically centered with it)
        header_x = CARD_PADDING + AVATAR_SIZE + TEXT_GAP
        display_h = fonts["display"].size
        # Compute inline layout: "DisplayName (@username)"
        display_w = canvas.textlength(display_name, font=fonts["display"])
        username_x = header_x + display_w + 10
        baseline = fonts["display"].size - fonts["username"].size
        header_y = CARD_PADDING + (AVATAR_SIZE - display_h) // 2

        canvas.text((header_x, header_y), display_name, font=fonts["display"], fill=DISPLAY_NAME_COLOR)
        canvas.text(
            (username_x, header_y + baseline),
            username,
            font=fonts["username"],
            fill=USERNAME_COLOR,
        )

        # Quote body
        body_y = CARD_PADDING + AVATAR_SIZE + GAP_AFTER_HEADER
        for line in wrapped:
            if line:
                canvas.text((header_x, body_y), line, font=fonts["text"], fill=TEXT_COLOR)
            body_y += line_height

        # Timestamp footer
        footer_y = card_height - CARD_PADDING - footer_height + 4
        canvas.text(
            (CARD_PADDING, footer_y),
            timestamp,
            font=fonts["timestamp"],
            fill=TIMESTAMP_COLOR,
        )

        # Apply rounded-corner mask to the whole card
        mask = self._rounded_mask((card_width, card_height), 24)
        rounded = Image.new("RGBA", (card_width, card_height), (0, 0, 0, 0))
        rounded.paste(card, (0, 0), mask)

        buffer = io.BytesIO()
        rounded.save(buffer, format="PNG")
        buffer.seek(0)
        return buffer

    # ── Prefix command ───────────────────────────────────────────────────────
    @commands.command(name="quote")
    async def quote(self, ctx: commands.Context):
        """Generate a quote image from the replied message.

        Usage: reply to a message and run `[p]quote`.
        """
        ref = ctx.message.reference
        if not ref or not ref.message_id:
            return await ctx.send("❌ Reply to a message to quote it.")

        try:
            msg = await ctx.channel.fetch_message(ref.message_id)
        except (discord.NotFound, discord.Forbidden):
            return await ctx.send("❌ Couldn't find that message.")

        if msg.content.strip() == "":
            return await ctx.send("❌ That message has no text to quote.")

        notice = await ctx.send("🎨 Rendering quote…")
        try:
            buffer = await self._render_quote(msg, msg.author)
        except Exception as exc:
            return await notice.edit(content=f"❌ Failed to render image: {exc}")

        file = discord.File(buffer, filename="quote.png")
        await notice.delete()
        await ctx.send(file=file)

    # ── Context menu handler ─────────────────────────────────────────────────────
    async def quote_context(self, interaction: discord.Interaction, message: discord.Message):
        """Right-click/long-press any message → Apps → Quote."""
        await interaction.response.defer(ephemeral=False)

        if message.content.strip() == "":
            return await interaction.followup.send(
                "❌ That message has no text to quote.", ephemeral=True
            )

        try:
            buffer = await self._render_quote(message, message.author)
        except aiohttp.ClientError as exc:
            return await interaction.followup.send(f"❌ Failed to fetch avatar: {exc}", ephemeral=True)
        except Exception as exc:
            return await interaction.followup.send(f"❌ Failed to render image: {exc}", ephemeral=True)

        file = discord.File(buffer, filename="quote.png")
        await interaction.followup.send(file=file)