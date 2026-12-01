"""Quotes — render a Discord message as an image that looks like a Discord message."""

from __future__ import annotations

import asyncio
import functools
import io
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone as dt_timezone
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
import emoji as emoji_lib
from PIL import Image, ImageDraw, ImageFont, ImageOps

from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import bundled_data_path

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

log = logging.getLogger("red.ariacogs.quotes")

# ── Theme (Discord dark mode) ────────────────────────────────────────────────
BG = (49, 51, 56)
TEXT = (219, 222, 225)
NAME = (242, 243, 245)
MUTED = (148, 155, 164)
LINK = (0, 168, 252)
BLURPLE = (88, 101, 242)
CODE_BG = (43, 45, 49)
CODE_BORDER = (30, 31, 34)
QUOTE_BAR = (78, 80, 88)
SPOILER_BG = (65, 67, 74)
MENTION_BG = (61, 66, 112)      # blurple at 30% over BG
MENTION_TEXT = (201, 205, 251)

# Layout in Discord's own pixel units; everything is drawn at SCALE× for crispness.
SCALE = 2
PAD_Y = 12
PAD_R = 24
TEXT_X = 72
MAX_TEXT_W = 560
MAX_ATTACHMENT_W = 400
MAX_ATTACHMENT_H = 300
MAX_MESSAGE_CHARS = 2000
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
EMOJI_SIZE = 22
JUMBO_SIZE = 48

TWEMOJI_URL = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@latest/assets/72x72/{}.png"
CUSTOM_EMOJI_URL = "https://cdn.discordapp.com/emojis/{}.{}?size=96"

# GIF output
FRAME_MS = 60            # timeline step for animated quotes
MAX_ANIM_MS = 6000       # cap one loop at 6s
MAX_SOURCE_FRAMES = 150

# Inter + DejaVu Sans Mono are bundled in data/; system fonts are a fallback.
_FONTS = {
    "regular": ["Inter-Regular.otf", "DejaVuSans.ttf", "segoeui.ttf", "arial.ttf"],
    "italic": ["Inter-Italic.otf", "DejaVuSans-Oblique.ttf", "segoeuii.ttf", "ariali.ttf"],
    "bold": ["Inter-Bold.otf", "DejaVuSans-Bold.ttf", "segoeuib.ttf", "arialbd.ttf"],
    "bolditalic": ["Inter-BoldItalic.otf", "DejaVuSans-BoldOblique.ttf", "segoeuiz.ttf", "arialbi.ttf"],
    "semibold": ["Inter-SemiBold.otf", "DejaVuSans-Bold.ttf", "seguisb.ttf", "arialbd.ttf"],
    "mono": ["DejaVuSansMono.ttf", "consola.ttf", "cour.ttf"],
}
_SYSTEM_FONT_DIRS = ["/usr/share/fonts/truetype/dejavu", "C:/Windows/Fonts", "/Library/Fonts"]


# ── Markdown model ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Style:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    code: bool = False
    spoiler: bool = False
    link: bool = False
    size: int = 16
    color: Optional[Tuple[int, int, int]] = None


@dataclass
class Run:
    kind: str                      # "text" | "emoji" | "mention"
    text: str
    style: Style
    emoji_key: Optional[str] = None  # cache key → URL
    color: Optional[Tuple[int, int, int]] = None  # role mention colour


@dataclass
class Block:
    kind: str                      # "para" | "quote" | "list" | "code" | "subtext"
    runs: List[Run]
    code: str = ""


_INLINE = re.compile(
    r"(?P<code>`(?P<code_body>[^`]+)`)"
    r"|(?P<custom><(?P<anim>a?):(?P<ename>\w+):(?P<eid>\d+)>)"
    r"|(?P<umention><@!?(?P<uid>\d+)>)"
    r"|(?P<rmention><@&(?P<rid>\d+)>)"
    r"|(?P<cmention><#(?P<cid>\d+)>)"
    r"|(?P<slash></(?P<slash_name>[\w -]+):\d+>)"
    r"|(?P<ts><t:(?P<ts_val>-?\d+)(?::(?P<ts_fmt>[tTdDfFR]))?>)"
    r"|(?P<everyone>@(?:everyone|here)\b)"
    r"|(?P<mlink>\[(?P<ml_text>[^\]]+)\]\(<?(?P<ml_url>https?://[^\s)>]+)>?\))"
    r"|(?P<url><?https?://[^\s<>]+[^\s<>.,:;\"')\]]>?)"
    r"|(?P<bi>\*\*\*(?P<bi_body>.+?)\*\*\*)"
    r"|(?P<b>\*\*(?P<b_body>.+?)\*\*)"
    r"|(?P<u>__(?P<u_body>.+?)__)"
    r"|(?P<i1>\*(?P<i1_body>[^*\s](?:.*?[^*\s])?)\*)"
    r"|(?P<i2>\b_(?P<i2_body>.+?)_\b)"
    r"|(?P<s>~~(?P<s_body>.+?)~~)"
    r"|(?P<sp>\|\|(?P<sp_body>.+?)\|\|)"
    r"|(?P<esc>\\(?P<esc_ch>[\\*_~`|>#\-]))",
    re.DOTALL,
)


def _twemoji_key(e: str) -> str:
    cps = [ord(c) for c in e]
    if 0x200D not in cps:
        cps = [c for c in cps if c != 0xFE0F]
    return "tw:" + "-".join(f"{c:x}" for c in cps)


def _emoji_url(key: str) -> str:
    kind, value = key.split(":", 1)
    if kind == "tw":
        return TWEMOJI_URL.format(value)
    return CUSTOM_EMOJI_URL.format(value, "gif" if kind == "ca" else "png")


Frames = List[Tuple[Image.Image, int]]  # (RGBA frame, duration ms)


def _decode_frames(data: bytes) -> Frames:
    """Decode a still or animated image into RGBA frames with durations."""
    from PIL import ImageSequence

    img = Image.open(io.BytesIO(data))
    if not getattr(img, "is_animated", False):
        return [(img.convert("RGBA"), 0)]
    frames: Frames = []
    for i, frame in enumerate(ImageSequence.Iterator(img)):
        if i >= MAX_SOURCE_FRAMES:
            break
        frames.append((frame.convert("RGBA"), max(20, int(frame.info.get("duration", 100) or 100))))
    return frames


def _frame_at(frames: Frames, t: int) -> Image.Image:
    total = sum(d for _, d in frames)
    if len(frames) == 1 or total <= 0:
        return frames[0][0]
    t %= total
    for img, d in frames:
        if t < d:
            return img
        t -= d
    return frames[-1][0]


class MessageParser:
    """Turns Discord message markdown into blocks of styled runs."""

    def __init__(self, message: discord.Message, tz):
        self.guild: Optional[discord.Guild] = message.guild
        self.tz = tz
        self.users = {u.id: u for u in getattr(message, "mentions", [])}

    def _user_name(self, uid: int) -> str:
        member = self.guild.get_member(uid) if self.guild else None
        user = member or self.users.get(uid)
        return f"@{user.display_name}" if user else "@unknown-user"

    def _role(self, rid: int):
        role = self.guild.get_role(rid) if self.guild else None
        if role is None:
            return "@deleted-role", None
        return f"@{role.name}", (role.color.to_rgb() if role.color.value else None)

    def _channel_name(self, cid: int) -> str:
        ch = self.guild.get_channel_or_thread(cid) if self.guild else None
        return f"#{ch.name}" if ch else "#unknown"

    def _timestamp(self, value: int, fmt: Optional[str]) -> str:
        try:
            dt = datetime.fromtimestamp(value, dt_timezone.utc).astimezone(self.tz)
        except (OverflowError, OSError, ValueError):
            return str(value)
        return {
            "t": dt.strftime("%H:%M"),
            "T": dt.strftime("%H:%M:%S"),
            "d": dt.strftime("%d/%m/%Y"),
            "D": dt.strftime("%d %B %Y"),
            "F": dt.strftime("%A, %d %B %Y %H:%M"),
            "R": dt.strftime("%d/%m/%Y %H:%M"),
        }.get(fmt or "f", dt.strftime("%d %B %Y %H:%M"))

    def inline(self, text: str, style: Style) -> List[Run]:
        runs: List[Run] = []
        pos = 0
        for m in _INLINE.finditer(text):
            self._plain(text[pos:m.start()], style, runs)
            pos = m.end()
            g = m.lastgroup
            if g == "code":
                runs.append(Run("text", m["code_body"], replace(style, code=True)))
            elif g == "custom":
                runs.append(Run("emoji", f":{m['ename']}:", style, emoji_key=f"{'ca' if m['anim'] else 'cu'}:{m['eid']}"))
            elif g == "umention":
                runs.append(Run("mention", self._user_name(int(m["uid"])), style))
            elif g == "rmention":
                name, colour = self._role(int(m["rid"]))
                runs.append(Run("mention", name, style, color=colour))
            elif g == "cmention":
                runs.append(Run("mention", self._channel_name(int(m["cid"])), style))
            elif g == "slash":
                runs.append(Run("mention", f"/{m['slash_name']}", style))
            elif g == "everyone":
                runs.append(Run("mention", m.group(0), style))
            elif g == "ts":
                runs.append(Run("text", self._timestamp(int(m["ts_val"]), m["ts_fmt"]), replace(style, code=True)))
            elif g == "mlink":
                runs.extend(self.inline(m["ml_text"], replace(style, link=True)))
            elif g == "url":
                runs.append(Run("text", m.group(0).strip("<>"), replace(style, link=True)))
            elif g == "bi":
                runs.extend(self.inline(m["bi_body"], replace(style, bold=True, italic=True)))
            elif g == "b":
                runs.extend(self.inline(m["b_body"], replace(style, bold=True)))
            elif g == "u":
                runs.extend(self.inline(m["u_body"], replace(style, underline=True)))
            elif g in ("i1", "i2"):
                runs.extend(self.inline(m[f"{g}_body"], replace(style, italic=True)))
            elif g == "s":
                runs.extend(self.inline(m["s_body"], replace(style, strike=True)))
            elif g == "sp":
                runs.extend(self.inline(m["sp_body"], replace(style, spoiler=True)))
            elif g == "esc":
                self._plain(m["esc_ch"], style, runs)
        self._plain(text[pos:], style, runs)
        return runs

    @staticmethod
    def _plain(text: str, style: Style, runs: List[Run]):
        if not text:
            return
        pos = 0
        for e in emoji_lib.emoji_list(text):
            if e["match_start"] > pos:
                runs.append(Run("text", text[pos:e["match_start"]], style))
            runs.append(Run("emoji", e["emoji"], style, emoji_key=_twemoji_key(e["emoji"])))
            pos = e["match_end"]
        if pos < len(text):
            runs.append(Run("text", text[pos:], style))

    def blocks(self, content: str) -> List[Block]:
        out: List[Block] = []
        parts = re.split(r"```(?:[\w+-]*\n)?(.*?)```", content, flags=re.DOTALL)
        for i, part in enumerate(parts):
            if i % 2 == 1:
                out.append(Block("code", [], code=part.strip("\n")))
                continue
            if i > 0:
                part = part.lstrip("\n")
            if i < len(parts) - 1:
                part = part.rstrip("\n")
            for line in part.split("\n"):
                if not line.strip():
                    if out and out[-1].runs:
                        out.append(Block("para", []))  # blank line spacer
                    continue
                if m := re.match(r"^(#{1,3}) (.+)$", line):
                    size = {1: 24, 2: 20, 3: 16}[len(m.group(1))]
                    out.append(Block("para", self.inline(m.group(2), Style(bold=True, size=size))))
                elif m := re.match(r"^-# (.+)$", line):
                    out.append(Block("subtext", self.inline(m.group(1), Style(size=13, color=MUTED))))
                elif m := re.match(r"^>>?>? ?(.*)$", line):
                    out.append(Block("quote", self.inline(m.group(1), Style())))
                elif m := re.match(r"^\s*[-*] (.+)$", line):
                    out.append(Block("list", self.inline(m.group(1), Style())))
                else:
                    out.append(Block("para", self.inline(line, Style())))
        while out and out[-1].kind == "para" and not out[-1].runs:
            out.pop()
        return out


# ── Cog ──────────────────────────────────────────────────────────────────────

class Quotes(commands.Cog):
    """Turn messages into images that look just like a Discord message."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.context_command = None
        self.config = Config.get_conf(self, identifier=7319204856, force_registration=True)
        self.config.register_guild(timezone="UTC")
        self.session: Optional[aiohttp.ClientSession] = None
        self._emoji_cache: "OrderedDict[str, Optional[bytes]]" = OrderedDict()

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": "AriaCogs-Quotes/2.0"})

    async def cog_unload(self):
        if self.session:
            await self.session.close()
        if self.context_command is not None:
            self.bot.tree.remove_command(self.context_command.name, type=self.context_command.type)
            self.context_command = None

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored about users

    # ── Fonts ────────────────────────────────────────────────────────────────
    @functools.lru_cache(maxsize=128)
    def _font(self, role: str, size: int) -> ImageFont.FreeTypeFont:
        dirs = [str(bundled_data_path(self))] + _SYSTEM_FONT_DIRS
        for name in _FONTS[role]:
            for d in dirs:
                path = os.path.join(d, name)
                if os.path.exists(path):
                    try:
                        return ImageFont.truetype(path, size)
                    except OSError:
                        continue
        return ImageFont.load_default(size)

    def _style_font(self, style: Style) -> ImageFont.FreeTypeFont:
        size = style.size * SCALE
        if style.code:
            return self._font("mono", int(size * 0.85))
        if style.bold and style.italic:
            return self._font("bolditalic", size)
        if style.bold:
            return self._font("bold", size)
        if style.italic:
            return self._font("italic", size)
        return self._font("regular", size)

    def _mention_font(self, style: Style) -> ImageFont.FreeTypeFont:
        return self._font("bold" if style.bold else "semibold", style.size * SCALE)

    # ── Network ──────────────────────────────────────────────────────────────
    async def _fetch(self, url: str) -> Optional[bytes]:
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status == 200:
                    return await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        return None

    async def _emoji_images(self, keys) -> Dict[str, Optional[bytes]]:
        missing = [k for k in set(keys) if k not in self._emoji_cache]
        results = await asyncio.gather(*(self._fetch(_emoji_url(k)) for k in missing))
        for k, data in zip(missing, results):
            self._emoji_cache[k] = data
            while len(self._emoji_cache) > 500:
                self._emoji_cache.popitem(last=False)
        return {k: self._emoji_cache.get(k) for k in keys}

    @staticmethod
    def _image_attachment(message: discord.Message) -> Optional[discord.Attachment]:
        for a in message.attachments:
            if (a.content_type or "").startswith("image/") and a.size <= MAX_ATTACHMENT_BYTES:
                return a
        return None

    async def _guild_tz(self, guild: Optional[discord.Guild]):
        name = await self.config.guild(guild).timezone() if guild else "UTC"
        if ZoneInfo and name != "UTC":
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return dt_timezone.utc

    # ── Rendering ────────────────────────────────────────────────────────────
    async def _render_quote(self, message: discord.Message, author: discord.abc.User) -> io.BytesIO:
        tz = await self._guild_tz(message.guild)
        blocks = MessageParser(message, tz).blocks(message.content[:MAX_MESSAGE_CHARS])

        keys = [r.emoji_key for b in blocks for r in b.runs if r.kind == "emoji"]
        emoji_bytes = await self._emoji_images(keys) if keys else {}

        avatar = author.display_avatar
        avatar_bytes = await (
            avatar.replace(size=128, format="gif") if avatar.is_animated() else avatar.replace(size=128, static_format="png")
        ).read()
        attachment_bytes = None
        attachment = self._image_attachment(message)
        if attachment:
            try:
                attachment_bytes = await attachment.read()
            except discord.HTTPException:
                attachment_bytes = None

        # Pillow work is CPU-bound and blocking; keep it off the event loop.
        return await asyncio.get_running_loop().run_in_executor(
            None,
            functools.partial(self._draw, message, author, blocks, emoji_bytes, avatar_bytes, attachment_bytes, tz),
        )

    def _layout(self, blocks: List[Block], emojis: Dict[str, Image.Image], jumbo: bool):
        """Wrap each block's runs into lines of (kind, text, style, width, run) pieces."""
        S = SCALE
        probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        laid = []
        for block in blocks:
            indent = {"quote": 12, "list": 20}.get(block.kind, 0) * S
            max_w = MAX_TEXT_W * S - indent
            if block.kind == "code":
                font = self._font("mono", int(14 * S * 0.95))
                lines = []
                for raw in block.code.split("\n"):
                    line = ""
                    for ch in raw:
                        if probe.textlength(line + ch, font=font) > max_w - 20 * S:
                            lines.append(line)
                            line = ""
                        line += ch
                    lines.append(line)
                laid.append((block, lines, indent, font))
                continue

            pieces = []
            for run in block.runs:
                if run.kind == "emoji" and run.emoji_key in emojis:
                    size = (JUMBO_SIZE if jumbo else EMOJI_SIZE) * S
                    pieces.append(("emoji", run.text, run.style, size + 2 * S, run))
                elif run.kind == "mention":
                    w = probe.textlength(run.text, font=self._mention_font(run.style)) + 4 * S
                    pieces.append(("mention", run.text, run.style, w, run))
                else:  # text, or an emoji we couldn't fetch (drawn as text)
                    f = self._style_font(run.style)
                    words = [run.text] if run.style.code else re.split(r"(\s+)", run.text)
                    for word in words:
                        if word:
                            pieces.append(("text", word, run.style, probe.textlength(word, font=f), run))

            lines: List[List[tuple]] = [[]]
            x = 0
            for kind, text, style, w, run in pieces:
                is_space = kind == "text" and text.isspace()
                if is_space and not lines[-1]:
                    continue
                if x + w > max_w and lines[-1]:
                    if is_space:
                        continue
                    lines.append([])
                    x = 0
                if kind == "text" and w > max_w:  # one very long word: hard-break it
                    f = self._style_font(style)
                    chunk = ""
                    for ch in text:
                        if chunk and probe.textlength(chunk + ch, font=f) > max_w - x:
                            lines[-1].append(("text", chunk, style, probe.textlength(chunk, font=f), run))
                            lines.append([])
                            x, chunk = 0, ""
                        chunk += ch
                    text, w = chunk, probe.textlength(chunk, font=f)
                lines[-1].append((kind, text, style, w, run))
                x += w
            laid.append((block, lines, indent, None))
        return laid

    @staticmethod
    def _line_height(line, block: Block) -> int:
        S = SCALE
        if not line:
            return 22 * S
        if block.kind == "subtext":
            return int(13 * 1.35 * S)
        h = int(max(p[2].size for p in line) * 1.375 * S)
        emoji_w = [p[3] for p in line if p[0] == "emoji"]
        if emoji_w:
            h = max(h, int(max(emoji_w) + 2 * S))
        return h

    def _draw(self, message, author, blocks, emoji_bytes, avatar_bytes, attachment_bytes, tz) -> io.BytesIO:
        S = SCALE
        emoji_frames: Dict[str, Frames] = {}
        for k, data in emoji_bytes.items():
            if data:
                try:
                    emoji_frames[k] = _decode_frames(data)
                except Exception:
                    pass
        emojis = {k: f[0][0] for k, f in emoji_frames.items()}
        # Animated things are drawn per-frame later: (frames, (x, y), size, mask)
        animated: List[tuple] = []

        # Jumbo emoji when the message is nothing but (≤27) emoji, like Discord.
        all_runs = [r for b in blocks for r in b.runs]
        emoji_runs = [r for r in all_runs if r.kind == "emoji"]
        jumbo = (
            0 < len(emoji_runs) <= 27
            and all(b.kind == "para" for b in blocks)
            and all(r.kind == "emoji" or (r.kind == "text" and not r.text.strip()) for r in all_runs)
        )
        laid = self._layout(blocks, emojis, jumbo)

        # ── Header measurements ──
        name_font = self._font("semibold", 16 * S)
        time_font = self._font("regular", 12 * S)
        tag_font = self._font("semibold", 10 * S)
        probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        name = author.display_name or author.name
        colour = getattr(author, "color", None)
        name_colour = colour.to_rgb() if colour is not None and colour.value else NAME
        stamp = message.created_at.astimezone(tz).strftime("%d/%m/%Y %H:%M")
        is_bot = bool(getattr(author, "bot", False))
        name_w = probe.textlength(name, font=name_font)
        tag_w = (probe.textlength("APP", font=tag_font) + 8 * S) if is_bot else 0
        header_w = name_w + 4 * S + (tag_w + 4 * S if is_bot else 0) + probe.textlength(stamp, font=time_font)

        # ── Body measurements ──
        body_h, body_w = 0, 0
        for block, lines, indent, font in laid:
            if block.kind == "code":
                body_h += len(lines) * int(font.size * 1.4) + 24 * S
                body_w = max(body_w, MAX_TEXT_W * S)
            else:
                for line in lines:
                    body_h += self._line_height(line, block)
                    body_w = max(body_w, indent + sum(p[3] for p in line))

        attached = None
        if attachment_bytes:
            try:
                attached = Image.open(io.BytesIO(attachment_bytes)).convert("RGBA")
                attached.thumbnail((MAX_ATTACHMENT_W * S, MAX_ATTACHMENT_H * S), Image.LANCZOS)
            except Exception:
                attached = None
        if attached is not None:
            body_h += attached.height + (4 * S if laid else 0)
            body_w = max(body_w, attached.width)

        width = int(TEXT_X * S + max(header_w, body_w) + PAD_R * S)
        height = int(PAD_Y * S + 22 * S + body_h + PAD_Y * S)
        card = Image.new("RGBA", (width, height), BG + (255,))
        draw = ImageDraw.Draw(card)

        # ── Avatar (anti-aliased circle) ──
        size = 40 * S
        av_frames = [(ImageOps.fit(f, (size, size), Image.LANCZOS), d) for f, d in _decode_frames(avatar_bytes)]
        mask = Image.new("L", (size * 4, size * 4), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
        av_mask = mask.resize((size, size), Image.LANCZOS)
        av_pos = (16 * S, PAD_Y * S + 2 * S)
        if len(av_frames) > 1:
            animated.append((av_frames, av_pos, av_mask))
        else:
            card.paste(av_frames[0][0], av_pos, av_mask)

        # ── Header ──
        x, y = TEXT_X * S, PAD_Y * S
        baseline = y + 17 * S
        draw.text((x, baseline), name, font=name_font, fill=name_colour, anchor="ls")
        x += name_w + 4 * S
        if is_bot:
            draw.rounded_rectangle((x, baseline - 13 * S, x + tag_w, baseline + 2 * S), radius=3 * S, fill=BLURPLE)
            draw.text((x + 4 * S, baseline - 1 * S), "APP", font=tag_font, fill=(255, 255, 255), anchor="ls")
            x += tag_w + 4 * S
        draw.text((x + 4 * S, baseline - 1 * S), stamp, font=time_font, fill=MUTED, anchor="ls")

        # ── Body ──
        y += 22 * S
        for block, lines, indent, font in laid:
            if block.kind == "code":
                lh = int(font.size * 1.4)
                box_h = len(lines) * lh + 16 * S
                y += 4 * S
                draw.rounded_rectangle(
                    (TEXT_X * S, y, TEXT_X * S + MAX_TEXT_W * S, y + box_h),
                    radius=4 * S, fill=CODE_BG, outline=CODE_BORDER, width=S,
                )
                ty = y + 8 * S
                for line in lines:
                    draw.text((TEXT_X * S + 10 * S, ty + int(lh * 0.78)), line, font=font, fill=TEXT, anchor="ls")
                    ty += lh
                y += box_h + 4 * S
                continue

            block_top = y
            for li, line in enumerate(lines):
                lh = self._line_height(line, block)
                base = y + int(lh * 0.75)
                x = TEXT_X * S + indent
                if block.kind == "list" and li == 0:
                    draw.text((TEXT_X * S + 6 * S, base), "•", font=self._font("regular", 16 * S), fill=TEXT, anchor="ls")
                for kind, text, style, w, run in line:
                    top, bottom = base - int(style.size * S * 0.95), base + int(style.size * S * 0.3)
                    if kind == "emoji":
                        esize = int(w - 2 * S)
                        pos = (int(x + S), int(y + (lh - esize) / 2))
                        frames = emoji_frames[run.emoji_key]
                        if len(frames) > 1:
                            resized = [(f.resize((esize, esize), Image.LANCZOS), d) for f, d in frames]
                            animated.append((resized, pos, None))
                        else:
                            card.alpha_composite(frames[0][0].resize((esize, esize), Image.LANCZOS), pos)
                    elif kind == "mention":
                        fg = run.color or MENTION_TEXT
                        bg = tuple(int(c * 0.15 + b * 0.85) for c, b in zip(run.color, BG)) if run.color else MENTION_BG
                        draw.rounded_rectangle((x, top, x + w, bottom), radius=3 * S, fill=bg)
                        draw.text((x + 2 * S, base), text, font=self._mention_font(style), fill=fg, anchor="ls")
                    else:
                        fg = LINK if style.link else (style.color or TEXT)
                        if style.code and not text.isspace():
                            draw.rounded_rectangle((x - S, top, x + w + S, bottom), radius=3 * S, fill=CODE_BG)
                        if style.spoiler:
                            draw.rectangle((x, top, x + w, bottom), fill=SPOILER_BG)
                        draw.text((x, base), text, font=self._style_font(style), fill=fg, anchor="ls")
                        if style.underline:
                            draw.line((x, base + 2 * S, x + w, base + 2 * S), fill=fg, width=S)
                        if style.strike:
                            mid = base - int(style.size * S * 0.3)
                            draw.line((x, mid, x + w, mid), fill=fg, width=S)
                    x += w
                y += lh
            if block.kind == "quote":
                draw.rounded_rectangle((TEXT_X * S, block_top, TEXT_X * S + 4 * S, y), radius=2 * S, fill=QUOTE_BAR)

        if attached is not None:
            if laid:
                y += 4 * S
            mask = Image.new("L", attached.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, attached.width - 1, attached.height - 1), radius=8 * S, fill=255)
            card.paste(attached, (TEXT_X * S, int(y)), mask)

        return self._encode_gif(card, animated)

    @staticmethod
    def _encode_gif(card: Image.Image, animated: List[tuple]) -> io.BytesIO:
        """Composite animated pieces onto the static card and encode as a GIF."""
        buffer = io.BytesIO()
        if not animated:
            frame = card.convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
            frame.save(buffer, format="GIF", optimize=True)
            buffer.seek(0)
            return buffer

        # Loop long enough for every animation to line up (LCM), within a cap.
        import math

        loop_ms = 1
        for frames, _, _ in animated:
            total = max(FRAME_MS, sum(d for _, d in frames))
            loop_ms = loop_ms * total // math.gcd(loop_ms, total)
            if loop_ms > MAX_ANIM_MS:
                loop_ms = max(max(FRAME_MS, sum(d for _, d in f)) for f, _, _ in animated)
                break
        out = []
        for t in range(0, loop_ms, FRAME_MS):
            frame = card.copy()
            for frames, pos, mask in animated:
                img = _frame_at(frames, t)
                if mask is not None:
                    frame.paste(img, pos, mask)
                else:
                    frame.alpha_composite(img, pos)
            out.append(frame.convert("RGB"))

        # One shared palette (from the first frame plus the animated areas) avoids flicker.
        step = max(1, len(out) // 8)
        sample = Image.new("RGB", (card.width, card.height * len(out[::step])))
        for i, f in enumerate(out[::step]):
            sample.paste(f, (0, i * card.height))
        palette_src = sample.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        frames_q = [f.quantize(palette=palette_src, dither=Image.Dither.FLOYDSTEINBERG) for f in out]
        frames_q[0].save(
            buffer, format="GIF", save_all=True, append_images=frames_q[1:],
            duration=FRAME_MS, loop=0, optimize=False, disposal=1,
        )
        buffer.seek(0)
        return buffer

    # ── Settings ─────────────────────────────────────────────────────────────
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @commands.group(name="quoteset")
    async def quoteset(self, ctx: commands.Context):
        """Quote image settings."""

    @quoteset.command(name="timezone", aliases=["tz"])
    async def quoteset_timezone(self, ctx: commands.Context, timezone: Optional[str] = None):
        """Show or set the timezone used for times on quote images.

        Use an IANA name like `Europe/London` or `America/New_York`.
        """
        if timezone is None:
            return await ctx.send(f"🕒 Quote times use **{await self.config.guild(ctx.guild).timezone()}**.")
        if timezone.upper() == "UTC":
            timezone = "UTC"
        else:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                return await ctx.send(
                    "❌ Unknown timezone. Use a name like `Europe/London` — "
                    "<https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>"
                )
        await self.config.guild(ctx.guild).timezone.set(timezone)
        await ctx.send(f"✅ Quote times now use **{timezone}**.")

    def _has_quotable(self, message: discord.Message) -> bool:
        return bool(message.content.strip()) or self._image_attachment(message) is not None

    # ── Prefix command ───────────────────────────────────────────────────────
    @commands.command(name="quote")
    @commands.bot_has_permissions(attach_files=True)
    async def quote(self, ctx: commands.Context, message: Optional[discord.Message] = None):
        """Turn a message into a quote image.

        Reply to a message and run `[p]quote`, or pass a message link/ID.
        """
        if message is None:
            ref = ctx.message.reference
            if ref and isinstance(ref.resolved, discord.Message):
                message = ref.resolved
            elif ref and ref.message_id:
                try:
                    message = await ctx.channel.fetch_message(ref.message_id)
                except discord.HTTPException:
                    return await ctx.send("❌ Couldn't find that message.")
            else:
                return await ctx.send("❌ Reply to a message, or give me a message link.")

        if not self._has_quotable(message):
            return await ctx.send("❌ That message has no text or image to quote.")

        async with ctx.typing():
            try:
                buffer = await self._render_quote(message, message.author)
            except Exception:
                log.exception("Failed to render quote")
                return await ctx.send("❌ Something went wrong rendering that quote.")
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Original message", url=message.jump_url))
        await ctx.send(file=discord.File(buffer, filename="quote.gif"), view=view)

    # ── Context menu handler ─────────────────────────────────────────────────
    async def quote_context(self, interaction: discord.Interaction, message: discord.Message):
        """Right-click/long-press any message → Apps → Quote."""
        if not self._has_quotable(message):
            return await interaction.response.send_message("❌ That message has no text or image to quote.", ephemeral=True)
        await interaction.response.defer(thinking=True)
        try:
            buffer = await self._render_quote(message, message.author)
        except Exception:
            log.exception("Failed to render quote")
            return await interaction.followup.send("❌ Something went wrong rendering that quote.", ephemeral=True)
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Original message", url=message.jump_url))
        await interaction.followup.send(file=discord.File(buffer, filename="quote.gif"), view=view)
