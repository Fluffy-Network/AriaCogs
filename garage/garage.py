from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime
from typing import List, Optional, Tuple
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import humanize_number

log = logging.getLogger("red.ariacogs.garage")

DEFAULT_URL = "https://garage.fluffynet.dev"
TESTS_PER_PAGE = 3
DUE_SOON_DAYS = 30

GREEN = discord.Color(0x2ECC71)
AMBER = discord.Color(0xF39C12)
RED = discord.Color(0xE74C3C)

DEFECT_ORDER = ["DANGEROUS", "MAJOR", "FAIL", "PRS", "MINOR", "ADVISORY", "USER ENTERED"]
DEFECT_ICON = {
    "DANGEROUS": "⛔", "MAJOR": "🔴", "FAIL": "🔴", "PRS": "🟠",
    "MINOR": "🟡", "ADVISORY": "🔵", "USER ENTERED": "⚪",
}


class GarageError(Exception):
    pass


# ── Formatting helpers ───────────────────────────────────────────────────────

def clean_query(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", raw).upper()


def pretty_reg(reg: str) -> str:
    """Add the space in current-style UK plates: AB12CDE → AB12 CDE."""
    reg = clean_query(reg)
    if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z]{3}", reg):
        return f"{reg[:4]} {reg[4:]}"
    return reg


def _date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(value, "%Y-%m").date()
        except ValueError:
            return None


def _ts(d: Optional[date], style: str = "D") -> str:
    if d is None:
        return "Unknown"
    dt = datetime(d.year, d.month, d.day, 12)
    return discord.utils.format_dt(dt, style)


def _title(text: Optional[str]) -> str:
    if not text:
        return ""
    small = {"BMW", "VW", "MG", "DS", "BYD", "GWM", "LDV", "AC", "TVR", "LEVC", "DAF", "MAN", "ADL"}
    return " ".join(w if w in small or any(c.isdigit() for c in w) else w.capitalize() for w in text.split())


def _due(d: Optional[date]) -> Tuple[str, int]:
    """Text like 'in 3 months' plus a severity: 0 ok, 1 soon, 2 overdue."""
    if d is None:
        return "", 0
    days = (d - date.today()).days
    if days < 0:
        return f"expired {_ts(d, 'R')}", 2
    return _ts(d, "R"), 1 if days <= DUE_SOON_DAYS else 0


def _miles(test: dict) -> Optional[int]:
    if test.get("odometerResultType") != "READ" or not test.get("odometerValue"):
        return None
    value = int(test["odometerValue"])
    return round(value * 0.621371) if test.get("odometerUnit") == "KM" else value


# ── Views ────────────────────────────────────────────────────────────────────

class MotHistoryView(discord.ui.View):
    def __init__(self, reg: str, tests: List[dict], color: discord.Color):
        super().__init__(timeout=600)
        self.reg, self.tests, self.color = reg, tests, color
        self.page = 0
        self.pages = max(1, -(-len(tests) // TESTS_PER_PAGE))
        self._sync()

    def _sync(self):
        self.prev.disabled = self.page == 0
        self.next.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        e = discord.Embed(title=f"🔧 MOT history · {pretty_reg(self.reg)}", color=self.color)
        chunk = self.tests[self.page * TESTS_PER_PAGE:(self.page + 1) * TESTS_PER_PAGE]
        for t in chunk:
            passed = t.get("testResult") == "PASSED"
            when = _date(t.get("completedDate"))
            miles = _miles(t)
            head = f"{'✅ Pass' if passed else '❌ Fail'} · {when.strftime('%d %b %Y') if when else '?'}"
            lines = []
            if miles is not None:
                lines.append(f"**Mileage:** {humanize_number(miles)} mi")
            if passed and t.get("expiryDate"):
                lines.append(f"**Expires:** {_ts(_date(t['expiryDate']))}")
            defects = sorted(t.get("defects") or [], key=lambda d: DEFECT_ORDER.index(d.get("type")) if d.get("type") in DEFECT_ORDER else 99)
            for d in defects:
                icon = "⛔" if d.get("dangerous") else DEFECT_ICON.get(d.get("type"), "•")
                lines.append(f"{icon} {d.get('text', '').strip()}")
            if not defects:
                lines.append("No defects or advisories 🎉")
            value = "\n".join(lines)
            if len(value) > 1024:
                value = value[:1000].rsplit("\n", 1)[0] + "\n…and more"
            e.add_field(name=head, value=value, inline=False)
        e.set_footer(text=f"Page {self.page + 1}/{self.pages} · {len(self.tests)} tests · ⛔ dangerous 🔴 major/fail 🟠 PRS 🟡 minor 🔵 advisory")
        return e

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)


class VehicleView(discord.ui.View):
    def __init__(self, cog: "Garage", reg: str, data: dict, base: str, color: discord.Color):
        super().__init__(timeout=900)
        self.cog, self.reg, self.data, self.base, self.color = cog, reg, data, base, color
        self.message: Optional[discord.Message] = None
        tests = (data.get("mot") or {}).get("motTests") or []
        if not tests:
            self.remove_item(self.history)
        if not [t for t in tests if _miles(t) is not None]:
            self.remove_item(self.mileage)
        # Only offer bus info for buses/coaches (type approval M2/M3), or when the type is unknown.
        approval = ((data.get("vehicle") or {}).get("typeApproval") or "").upper()
        if approval and not approval.startswith(("M2", "M3")):
            self.remove_item(self.bus)
        self.add_item(discord.ui.Button(label="View on Garage", emoji="🌐", url=f"{base}/results/{quote(reg)}"))

    async def on_timeout(self):
        if self.message:
            for item in self.children:
                if not getattr(item, "url", None):
                    item.disabled = True
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="MOT history", emoji="🔧", style=discord.ButtonStyle.primary)
    async def history(self, interaction: discord.Interaction, button: discord.ui.Button):
        tests = (self.data.get("mot") or {}).get("motTests") or []
        view = MotHistoryView(self.reg, tests, self.color)
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)

    @discord.ui.button(label="Mileage", emoji="📈", style=discord.ButtonStyle.secondary)
    async def mileage(self, interaction: discord.Interaction, button: discord.ui.Button):
        tests = (self.data.get("mot") or {}).get("motTests") or []
        await interaction.response.send_message(embed=mileage_embed(self.reg, tests, self.color), ephemeral=True)

    @discord.ui.button(label="Bus info", emoji="🚌", style=discord.ButtonStyle.secondary)
    async def bus(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            info = await self.cog.api(self.base, "bustimes", self.reg)
        except GarageError as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        if not info.get("found"):
            button.disabled = True
            if self.message:
                try:
                    await self.message.edit(view=self)
                except discord.HTTPException:
                    pass
            return await interaction.followup.send("🚌 This vehicle isn't listed on bustimes.org.", ephemeral=True)
        await interaction.followup.send(embed=bus_embed(self.reg, info), ephemeral=True)


def mileage_embed(reg: str, tests: List[dict], color: discord.Color) -> discord.Embed:
    readings = [(_date(t.get("completedDate")), _miles(t)) for t in tests]
    readings = sorted([(d, m) for d, m in readings if d and m is not None])
    # Collapse retests on the same day.
    dedup = []
    for d, m in readings:
        if dedup and dedup[-1][0] == d:
            dedup[-1] = (d, max(m, dedup[-1][1]))
        else:
            dedup.append((d, m))
    lines, warnings = [], 0
    prev = None
    for d, m in dedup:
        diff = ""
        if prev is not None:
            delta = m - prev[1]
            if delta < 0:
                warnings += 1
                diff = f" ⚠️ **{humanize_number(delta)}**"
            else:
                diff = f" (+{humanize_number(delta)})"
        lines.append(f"`{d.strftime('%b %Y')}` {humanize_number(m)} mi{diff}")
        prev = (d, m)
    e = discord.Embed(title=f"📈 Mileage · {pretty_reg(reg)}", description="\n".join(reversed(lines))[:4000], color=color)
    if len(dedup) >= 2:
        years = max((dedup[-1][0] - dedup[0][0]).days / 365.25, 0.1)
        e.add_field(name="Average", value=f"{humanize_number(round((dedup[-1][1] - dedup[0][1]) / years))} mi/year")
    if warnings:
        e.add_field(name="⚠️ Warning", value="The mileage went **down** between tests. This can mean a replaced clock or tampering.", inline=False)
    e.set_footer(text="From MOT test odometer readings")
    return e


def bus_embed(reg: str, info: dict) -> discord.Embed:
    v = info["vehicle"]
    fleet = v.get("fleetCode") or v.get("fleetNumber")
    e = discord.Embed(
        title=f"🚌 {v.get('operator') or 'Bus'}" + (f" #{fleet}" if fleet else ""),
        url=v.get("url"),
        color=discord.Color(0x1E88E5),
    )
    e.add_field(name="Registration", value=pretty_reg(reg))
    if v.get("vehicleType"):
        e.add_field(name="Type", value=v["vehicleType"])
    if (v.get("livery") or {}).get("name"):
        e.add_field(name="Livery", value=v["livery"]["name"])
    if v.get("branding"):
        e.add_field(name="Branding", value=v["branding"])
    if v.get("withdrawn"):
        e.add_field(name="Status", value="Withdrawn")
    if v.get("notes"):
        e.add_field(name="Notes", value=str(v["notes"])[:1024], inline=False)
    e.set_footer(text="Data from bustimes.org")
    return e


# ── Cog ──────────────────────────────────────────────────────────────────────

class Garage(commands.Cog):
    """UK vehicle checks (DVLA, MOT history, mileage, buses) using Garage."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=2718281828, force_registration=True)
        self.config.register_global(base_url=DEFAULT_URL)
        self.session: Optional[aiohttp.ClientSession] = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": "AriaCogs-Garage/1.0"})

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored about users

    # ── API ──────────────────────────────────────────────────────────────────
    async def api(self, base: str, endpoint: str, query: str) -> dict:
        url = f"{base}/api/{endpoint}/{quote(query)}"
        try:
            async with self.session.post(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    data = {}
                if resp.status == 429:
                    raise GarageError("Garage is getting too many lookups right now. Try again in a minute.")
                if resp.status == 503:
                    raise GarageError(data.get("error") or "Vehicle search is currently disabled on Garage.")
                if resp.status == 400:
                    raise GarageError(data.get("error") or "That doesn't look like a valid registration or VIN.")
                if resp.status >= 400:
                    messages = [e.get("message", "") for e in data.get("errors", [])] or [data.get("error", "")]
                    if any(messages) and all(re.search(r"not found|no mot history found", m, re.I) for m in messages if m):
                        raise GarageError("No vehicle found with that registration.")
                    raise GarageError("Garage couldn't look that up right now: " + "; ".join(m for m in messages if m)[:300])
                return data
        except aiohttp.ClientError:
            raise GarageError("Couldn't reach Garage.")
        except asyncio.TimeoutError:
            raise GarageError("Garage took too long to respond.")

    # ── Building the main card ───────────────────────────────────────────────
    def vehicle_embed(self, query: str, data: dict) -> Tuple[str, discord.Embed, discord.Color]:
        v = data.get("vehicle") or {}
        m = data.get("mot") or {}
        tests = m.get("motTests") or []
        reg = v.get("registrationNumber") or m.get("registration") or data.get("vrn") or query

        make = _title(v.get("make") or m.get("make"))
        model = _title(m.get("model"))
        name = " ".join(x for x in (make, model) if x) or "Unknown vehicle"
        year = v.get("yearOfManufacture") or (m.get("manufactureDate") or "")[:4]

        severity = 0
        lines = []

        # Tax
        tax_status = v.get("taxStatus")
        if tax_status:
            tax_due = _date(v.get("taxDueDate"))
            rel, sev = _due(tax_due)
            if tax_status == "Taxed":
                icon = "🟢" if sev == 0 else "🟠"
                lines.append(f"{icon} **Tax:** Taxed until {_ts(tax_due)} ({rel})" if tax_due else f"{icon} **Tax:** Taxed")
                severity = max(severity, sev)
            elif tax_status == "SORN":
                lines.append("⚪ **Tax:** SORN (off the road)")
            else:
                lines.append(f"🔴 **Tax:** {tax_status}" + (f", due {_ts(tax_due)}" if tax_due else ""))
                severity = 2

        # MOT
        mot_expiry = _date(v.get("motExpiryDate")) or next(
            (_date(t.get("expiryDate")) for t in tests if t.get("testResult") == "PASSED" and t.get("expiryDate")), None
        )
        mot_status = v.get("motStatus")
        if mot_status == "No details held by DVLA" and not mot_expiry and m.get("motTestDueDate"):
            due = _date(m["motTestDueDate"])
            lines.append(f"🆕 **MOT:** First MOT due {_ts(due)}")
        elif mot_expiry:
            rel, sev = _due(mot_expiry)
            icon = ["🟢", "🟠", "🔴"][sev]
            lines.append(f"{icon} **MOT:** {'Expired' if sev == 2 else 'Valid until'} {_ts(mot_expiry)} ({rel})")
            severity = max(severity, sev)
        elif mot_status:
            lines.append(f"⚪ **MOT:** {mot_status}")

        recall = m.get("hasOutstandingRecall")
        if recall == "Yes":
            lines.append("⚠️ **Outstanding safety recall** — check with the manufacturer")
            severity = max(severity, 1)
        if v.get("markedForExport"):
            lines.append("✈️ **Marked for export**")

        color = [GREEN, AMBER, RED][severity]
        e = discord.Embed(title=f"🚗 {pretty_reg(reg)} · {name}", description="\n".join(lines), color=color)
        e.url = f"{(data.get('_base') or DEFAULT_URL)}/results/{quote(clean_query(reg))}"

        def add(label, value, inline=True):
            if value not in (None, "", "Unknown"):
                e.add_field(name=label, value=str(value), inline=inline)

        add("Year", year)
        add("Colour", _title(v.get("colour") or m.get("primaryColour")))
        add("Fuel", _title(v.get("fuelType") or m.get("fuelType")))
        cc = v.get("engineCapacity") or m.get("engineSize")
        add("Engine", f"{humanize_number(int(cc))} cc" if cc and str(cc).isdigit() and int(cc) > 0 else None)
        add("CO₂", f"{v['co2Emissions']} g/km" if v.get("co2Emissions") else None)
        add("Euro status", v.get("euroStatus"))
        first = _date(v.get("monthOfFirstRegistration") or m.get("registrationDate") or m.get("firstUsedDate"))
        add("First registered", first.strftime("%B %Y") if first else None)
        v5c = _date(v.get("dateOfLastV5CIssued"))
        add("Last V5C", _ts(v5c) if v5c else None)
        add("Type", v.get("wheelplan") and _title(v["wheelplan"]))

        if tests:
            passes = sum(1 for t in tests if t.get("testResult") == "PASSED")
            last = tests[0]
            last_date = _date(last.get("completedDate"))
            miles = next((_miles(t) for t in tests if _miles(t) is not None), None)
            summary = f"{'✅' if last.get('testResult') == 'PASSED' else '❌'} Last test {_ts(last_date)}"
            summary += f"\n{passes} passed · {len(tests) - passes} failed"
            add("MOT tests", summary)
            add("Mileage", f"{humanize_number(miles)} mi\n-# at last MOT" if miles is not None else None)

        errors = [err.get("source") for err in data.get("errors") or []]
        footer = "Data from DVLA & DVSA via Garage"
        if errors:
            footer += f" · {', '.join(errors)} unavailable"
        e.set_footer(text=footer)
        return clean_query(reg), e, color

    # ── Commands ─────────────────────────────────────────────────────────────
    @commands.hybrid_command(name="vehicle", aliases=["reg", "vrn", "carcheck"])
    @commands.cooldown(3, 30, commands.BucketType.user)
    @app_commands.describe(registration="UK registration (e.g. AB12 CDE) or 17-character VIN")
    async def vehicle(self, ctx: commands.Context, *, registration: str):
        """Look up a UK vehicle by registration or VIN.

        Shows tax and MOT status, vehicle details, recalls and mileage, with
        buttons for full MOT history, mileage history and bus info.
        """
        query = clean_query(registration)
        if not 2 <= len(query) <= 17:
            return await ctx.send("❌ That doesn't look like a registration or VIN.", ephemeral=True)
        base = (await self.config.base_url()).rstrip("/")
        async with ctx.typing():
            try:
                data = await self.api(base, "check", query)
            except GarageError as e:
                return await ctx.send(f"❌ {e}", ephemeral=True)
        data["_base"] = base
        reg, embed, color = self.vehicle_embed(query, data)
        view = VehicleView(self, reg, data, base, color)
        view.message = await ctx.send(embed=embed, view=view)

    @vehicle.error
    async def vehicle_error(self, ctx: commands.Context, error):
        if isinstance(error, commands.CommandOnCooldown):
            return await ctx.send(f"⏳ Slow down — try again in {error.retry_after:.0f}s.", ephemeral=True)
        await self.bot.on_command_error(ctx, error, unhandled_by_cog=True)

    @commands.is_owner()
    @commands.group(name="garageset")
    async def garageset(self, ctx: commands.Context):
        """Garage settings (bot owner only)."""

    @garageset.command(name="url")
    async def garageset_url(self, ctx: commands.Context, url: Optional[str] = None):
        """Show or set the Garage address. Leave empty to reset to the default."""
        if url is None:
            return await ctx.send(f"Garage address: <{await self.config.base_url()}>")
        url = url.strip("<> ").rstrip("/")
        if not re.match(r"^https?://", url):
            return await ctx.send("❌ The address must start with `http://` or `https://`.")
        await self.config.base_url.set(url)
        await ctx.send(f"✅ Garage address set to <{url}>.")
