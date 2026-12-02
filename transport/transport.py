"""Transport — live UK train departures (Realtime Trains) and bus departures (bustimes.org)."""

from __future__ import annotations

import asyncio
import difflib
import html
import json
import logging
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, quote_plus

import aiohttp
import discord
from discord import app_commands
from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.data_manager import bundled_data_path

log = logging.getLogger("red.ariacogs.transport")

RTT_API = "https://data.rtt.io"
RTT_VERSION = "2026-12-02"  # allocationData needs a recent API version
ALLOC_PER_BOARD = 3          # unit lookups per board (each is one RTT request)
ALLOC_CACHE_SECONDS = 1200   # formations rarely change; keep them 20 minutes
# RTT's default limits are 10 requests/minute and 100/hour. Keep a margin for boards.
RTT_MINUTE_RESERVE = 3
RTT_HOUR_RESERVE = 15
BUSTIMES = "https://bustimes.org"
USER_AGENT = "AriaCogs-Transport/1.0 (Red-DiscordBot cog)"
TRAIN_ROWS = 8
BUS_ROWS = 10
CACHE_SECONDS = 30
try:
    from zoneinfo import ZoneInfo

    UK_TZ = ZoneInfo("Europe/London")
except Exception:  # pragma: no cover
    UK_TZ = None
HAS_V2 = hasattr(discord.ui, "LayoutView") and hasattr(discord.ui, "Container")

TRAIN_COLOUR = discord.Color(0xC8102E)
BUS_COLOUR = discord.Color(0x1E88E5)
ATCO_RE = re.compile(r"^\d{3}[0-9A-Z]{4,12}$", re.I)


class TransportError(Exception):
    pass


def _strip_html(text: str) -> str:
    text = re.sub(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"[\2](\1)", text or "", flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


# A bare city name means its main station.
CITY_STATIONS = {
    "edinburgh": "EDB", "glasgow": "GLC", "birmingham": "BHM", "manchester": "MAN", "liverpool": "LIV",
    "cardiff": "CDF", "bristol": "BRI", "newcastle": "NCL", "sheffield": "SHF", "nottingham": "NOT",
    "leicester": "LEI", "york": "YRK", "aberdeen": "ABD", "southampton": "SOU", "brighton": "BTN",
    "reading": "RDG", "oxford": "OXF", "cambridge": "CBG", "bath": "BTH", "exeter": "EXD",
    "plymouth": "PLY", "preston": "PRE", "crewe": "CRE", "coventry": "COV", "derby": "DBY",
    "wolverhampton": "WVH", "swansea": "SWA", "norwich": "NRW", "hull": "HUL", "bradford": "BDI",
}


# ── Stations ─────────────────────────────────────────────────────────────────

class Stations:
    """Station name ↔ CRS lookup from the bundled list (ODbL, davwheat/uk-railway-stations)."""

    def __init__(self, rows: List[List[str]]):
        self.by_crs: Dict[str, str] = {crs.upper(): name for name, crs in rows}
        self.names: Dict[str, str] = {self._norm(name): crs.upper() for name, crs in rows}

    @staticmethod
    def _norm(s: str) -> str:
        s = s.lower().replace("&", "and")
        s = re.sub(r"\bst\.?\b", "st", s)
        return re.sub(r"[^a-z0-9 ]", "", s).strip()

    def find(self, query: str) -> Optional[Tuple[str, str]]:
        """Return (crs, name) for a CRS code or station name."""
        q = query.strip()
        if len(q) == 3 and q.upper() in self.by_crs:
            return q.upper(), self.by_crs[q.upper()]
        n = self._norm(q)
        if not n:
            return None
        if n in CITY_STATIONS and CITY_STATIONS[n] in self.by_crs:
            crs = CITY_STATIONS[n]
            return crs, self.by_crs[crs]
        if n in self.names:
            crs = self.names[n]
            return crs, self.by_crs[crs]
        # Prefer names that start with the query, then contain it, then fuzzy matches.
        starts = sorted((k for k in self.names if k.startswith(n)), key=len)
        contains = sorted((k for k in self.names if n in k), key=len)
        pick = (starts or contains or difflib.get_close_matches(n, self.names.keys(), n=1, cutoff=0.75) or [None])[0]
        if pick is None:
            return None
        crs = self.names[pick]
        return crs, self.by_crs[crs]

    def search(self, query: str, limit: int = 25) -> List[Tuple[str, str]]:
        n = self._norm(query)
        if not n:
            popular = ["MAN", "EUS", "KGX", "LDS", "BHM", "GLC", "EDB", "LIV", "PAD", "WAT"]
            return [(c, self.by_crs[c]) for c in popular if c in self.by_crs]
        hits = [k for k in self.names if n in k]
        hits.sort(key=lambda k: (not k.startswith(n), len(k)))
        out = [(self.names[k], self.by_crs[self.names[k]]) for k in hits[:limit]]
        if len(query.strip()) == 3 and query.upper() in self.by_crs:
            code = query.upper()
            out = [(code, self.by_crs[code])] + [x for x in out if x[0] != code]
        return out[:limit]


# ── Trains (Realtime Trains): rendering ─────────────────────────────────────

def _local(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UK_TZ) if UK_TZ else dt


def _hm(dt: Optional[datetime]) -> str:
    return dt.strftime("%H:%M") if dt else "--:--"


def _departs(service: dict) -> bool:
    """Keep services that actually leave from here with passengers."""
    t = service.get("temporalData") or {}
    if t.get("displayAs") in ("TERMINATES", "PASS"):
        return False
    meta = service.get("scheduleMetadata") or {}
    if meta.get("inPassengerService") is False:
        return False
    dep = t.get("departure") or {}
    return bool(dep.get("scheduleAdvertised") or dep.get("scheduleInternal"))


def _train_status(service: dict) -> str:
    t = service.get("temporalData") or {}
    dep = t.get("departure") or {}
    sched = _local(dep.get("scheduleAdvertised") or dep.get("scheduleInternal"))
    if dep.get("isCancelled") or t.get("displayAs") == "CANCELLED":
        return "❌ **Cancelled**"
    actual = _local(dep.get("realtimeActual"))
    if actual:
        late = dep.get("realtimeAdvertisedLateness")
        return f"🚀 Departed {_hm(actual)}" + (f" (+{late})" if late and late > 0 else "")
    expected = _local(dep.get("realtimeForecast") or dep.get("realtimeEstimate"))
    status = {
        "APPROACHING": "approaching", "ARRIVING": "arriving", "AT_PLATFORM": "at platform",
        "DEPART_PREPARING": "preparing to leave", "DEPART_READY": "ready to leave", "DEPARTING": "departing",
    }.get(t.get("status") or "")
    extra = f" · {status}" if status else ""
    if t.get("displayAs") == "DIVERTED":
        extra += " · ↪️ diverted"
    if expected and sched:
        late = int((expected - sched).total_seconds() // 60)
        if late >= 2:
            return f"🟠 Exp **{_hm(expected)}** (+{late}){extra}"
    if dep.get("realtimeNoReport") and not expected:
        return f"⚪ No report{extra}"
    return f"🟢 On time{extra}"


def _uid(service: dict) -> str:
    return (service.get("scheduleMetadata") or {}).get("uniqueIdentity", "")


def _allocation_text(service: dict, allocations: Optional[list]) -> str:
    """'185137 + 185116 · Class 185 · 6 coaches' from a service's allocationData."""
    if not allocations:
        return ""
    index = (service.get("locationMetadata") or {}).get("allocationIndex")
    alloc = next((a for a in allocations if isinstance(a, dict) and a.get("allocationIndex") == index), None)
    if alloc is None:
        alloc = allocations[0] if isinstance(allocations[0], dict) else None
    if not alloc:
        return ""
    units = [
        str(i["identity"]) for i in alloc.get("allocationItems") or []
        if isinstance(i, dict) and i.get("identity") and not i.get("identitySuppressed")
    ]
    parts = []
    if units:
        parts.append(" + ".join(units[:6]))
    if alloc.get("leadingClass"):
        parts.append(f"Class {alloc['leadingClass']}")
    if alloc.get("passengerVehicles"):
        parts.append(f"{alloc['passengerVehicles']} coaches")
    return "🚃 " + " · ".join(parts) if parts else ""


def departing(services: List[dict]) -> List[dict]:
    return [s for s in services if _departs(s)][:TRAIN_ROWS]


def train_lines(services: List[dict], allocations: Optional[Dict[str, list]] = None) -> List[str]:
    lines = []
    allocations = allocations or {}
    for s in departing(services):
        t = s.get("temporalData") or {}
        dep = t.get("departure") or {}
        meta = s.get("scheduleMetadata") or {}
        loc = s.get("locationMetadata") or {}
        dest = " & ".join((d.get("location") or {}).get("description", "?") for d in s.get("destination") or []) or "?"
        plat = (loc.get("platform") or {})
        platform = plat.get("actual") or plat.get("planned")
        if not platform:
            plat_text = "Plat –"
        elif plat.get("actual") and plat.get("planned") and plat["actual"] != plat["planned"]:
            plat_text = f"Plat **{platform}** (was {plat['planned']})"
        else:
            plat_text = f"Plat **{platform}**"
        mode = meta.get("modeType")
        icon = "🚌 " if mode in ("REPLACEMENT_BUS", "BUS", "SCHEDULED_BUS") else ""
        line = f"`{_hm(_local(dep.get('scheduleAdvertised') or dep.get('scheduleInternal')))}` {icon}**{dest}** · {plat_text} · {_train_status(s)}"
        sub = []
        if (meta.get("operator") or {}).get("name"):
            sub.append(meta["operator"]["name"])
        if meta.get("trainReportingIdentity"):
            sub.append(f"`{meta['trainReportingIdentity']}`")
        allocation = _allocation_text(s, allocations.get(_uid(s)))
        if allocation:
            sub.append(allocation)
        elif loc.get("numberOfVehicles"):
            sub.append(f"{loc['numberOfVehicles']} coaches")
        if mode == "REPLACEMENT_BUS":
            sub.append("replacement bus")
        for r in s.get("reasons") or []:
            if r.get("shortText"):
                sub.append(f"⚠️ {r['shortText']}")
                break
        if sub:
            line += "\n-# " + " · ".join(sub)
        lines.append(line)
    return lines


def train_header(location: dict, to_name: Optional[str]) -> str:
    codes = location.get("shortCodes") or []
    title = f"## 🚆 {location.get('description', 'Departures')}" + (f" ({codes[0]})" if codes else "")
    if to_name:
        title += f"\n**Trains to {to_name}**"
    return title


def train_alerts(status: dict) -> List[str]:
    alerts = []
    if (status or {}).get("realtimeNetworkRail") in ("REALTIME_DATA_LIMITED", "REALTIME_DATA_NONE"):
        alerts.append("Live running data is limited right now — some times may be timetabled only.")
    if (status or {}).get("rttCore") in ("REALTIME_DEGRADED", "SCHEDULE_ONLY"):
        alerts.append("Realtime Trains is running in a degraded mode — times may not be live.")
    return alerts


def rtt_url(crs: str, to_crs: Optional[str]) -> str:
    url = f"https://www.realtimetrains.co.uk/search/simple/gb-nr:{crs}"
    return url + (f"/to/gb-nr:{to_crs}" if to_crs else "")


def train_embed(data: dict, crs: str, to_crs: Optional[str], to_name: Optional[str], allocations: Optional[Dict[str, list]] = None) -> discord.Embed:
    location = (data.get("query") or {}).get("location") or {"description": crs, "shortCodes": [crs]}
    lines = train_lines(data.get("services") or [], allocations)
    desc = "\n".join(lines) if lines else "No departures in the next two hours."
    title = train_header(location, to_name).replace("## ", "").replace("\n**", " · ").replace("**", "")
    e = discord.Embed(title=title, url=rtt_url(crs, to_crs), description=desc[:4000], color=TRAIN_COLOUR)
    for alert in train_alerts(data.get("systemStatus"))[:2]:
        e.add_field(name="⚠️ Notice", value=alert, inline=False)
    e.set_footer(text="Live data from Realtime Trains")
    e.timestamp = discord.utils.utcnow()
    return e


# ── Buses: parsing + rendering ───────────────────────────────────────────────

_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)


def parse_departures(page: str) -> List[dict]:
    """Parse bustimes.org's /stops/<atco>/departures HTML."""
    body = page.split("<tbody>", 1)[-1]
    out = []
    for row in _ROW_RE.findall(body):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 3:
            continue
        service = _strip_html(re.sub(r"<a [^>]*>(.*?)</a>", r"\1", cells[0], flags=re.S))
        vehicle_html = re.search(r'<div class="vehicle">(.*?)</div>', cells[1], re.S)
        vehicle = _strip_html(re.sub(r"<a [^>]*>(.*?)</a>", r"\1", vehicle_html.group(1), flags=re.S)) if vehicle_html else ""
        dest_html = re.sub(r'<div class="vehicle">.*?</div>', "", cells[1], flags=re.S)
        destination = _strip_html(re.sub(r"<a [^>]*>(.*?)</a>", r"\1", dest_html, flags=re.S))
        times = [re.search(r"\d{1,2}:\d{2}", c) for c in cells[2:]]
        scheduled = times[0].group(0) if times and times[0] else ""
        expected = times[1].group(0) if len(times) > 1 and times[1] else ""
        reg = ""
        if vehicle:
            m = re.search(r"([A-Z]{2}\d{2}\s?[A-Z]{3}|[A-Z]{1,3}\s?\d{1,4}\s?[A-Z]{0,3})\s*$", vehicle)
            reg = re.sub(r"\s", "", m.group(1)) if m and re.search(r"\d", m.group(1)) else ""
        if service or destination:
            out.append({
                "service": service, "destination": destination, "vehicle": vehicle,
                "reg": reg, "scheduled": scheduled, "expected": expected,
            })
    return out


def _minutes_late(scheduled: str, expected: str) -> Optional[int]:
    try:
        s = datetime.strptime(scheduled, "%H:%M")
        e = datetime.strptime(expected, "%H:%M")
    except ValueError:
        return None
    diff = int((e - s).total_seconds() // 60)
    if diff < -720:
        diff += 1440
    elif diff > 720:
        diff -= 1440
    return diff


def bus_lines(departures: List[dict]) -> List[str]:
    lines = []
    for d in departures[:BUS_ROWS]:
        sched = d["scheduled"] or d["expected"] or "--:--"
        late = _minutes_late(d["scheduled"], d["expected"]) if d["expected"] and d["scheduled"] else None
        if late is None:
            status = "⚪ timetabled"
        elif late >= 2:
            status = f"🟠 Exp **{d['expected']}** (+{late})"
        elif late <= -2:
            status = f"🔵 Exp **{d['expected']}** ({late})"
        else:
            status = "🟢 On time"
        line = f"`{sched}` **{d['service'] or '?'}** → {d['destination'] or '?'} · {status}"
        if d["vehicle"]:
            line += f"\n-# 🚌 {d['vehicle']}"
        lines.append(line)
    return lines


def bus_header(stop: dict) -> str:
    name = stop.get("long_name") or stop.get("name") or stop.get("atco_code")
    services = stop.get("line_names") or []
    sub = f"\n-# Services: {', '.join(services[:20])}" if services else ""
    return f"## 🚏 {name}{sub}"


def bus_embed(stop: dict, departures: List[dict]) -> discord.Embed:
    lines = bus_lines(departures)
    header = bus_header(stop)
    title = header.split("\n")[0].replace("## ", "")
    desc = "\n".join(lines) if lines else "No departures found for the next hour or so."
    e = discord.Embed(title=title, url=f"{BUSTIMES}/stops/{stop['atco_code']}", description=desc[:4000], color=BUS_COLOUR)
    e.set_footer(text="Live data from bustimes.org")
    e.timestamp = discord.utils.utcnow()
    return e


# ── Views ────────────────────────────────────────────────────────────────────

class _Refreshable:
    owner_id: int

    async def interaction_check(self, interaction: discord.Interaction) -> bool:  # anyone can refresh
        return True


def _make_layout(header: str, lines: List[str], alerts: List[str], footer: str, colour, items: list):
    layout = discord.ui.LayoutView(timeout=600)
    children: list = [discord.ui.TextDisplay(header)]
    for alert in alerts[:2]:
        children.append(discord.ui.TextDisplay(f"> ⚠️ {alert}"))
    children.append(discord.ui.Separator())
    # Split into chunks so no single text block gets too long.
    chunk: List[str] = []
    for line in lines:
        if sum(len(x) for x in chunk) + len(line) > 1800:
            children.append(discord.ui.TextDisplay("\n".join(chunk)))
            chunk = []
        chunk.append(line)
    children.append(discord.ui.TextDisplay("\n".join(chunk) if chunk else "Nothing due right now."))
    children.append(discord.ui.TextDisplay(f"-# {footer}"))
    for item in items:
        children.append(item)
    layout.add_item(discord.ui.Container(*children, accent_colour=colour))
    return layout


class Transport(commands.Cog):
    """Live UK train and bus departures."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.session: Optional[aiohttp.ClientSession] = None
        self.stations: Optional[Stations] = None
        self._cache: Dict[str, Tuple[float, object]] = {}
        self._rtt_access: Optional[dict] = None
        self._rtt_remaining: Optional[dict] = None
        self._rtt_blocked_until = 0.0
        self._alloc_cache: Dict[str, Tuple[float, list]] = {}

    async def cog_load(self):
        self.session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        with open(bundled_data_path(self) / "stations.json", encoding="utf-8") as f:
            self.stations = Stations(json.load(f))

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, **kwargs):
        return  # nothing stored

    # ── HTTP helpers ─────────────────────────────────────────────────────────
    async def _get(self, url: str, *, headers=None, params=None, as_json=True, ttl=CACHE_SECONDS):
        key = url + json.dumps(params or {}, sort_keys=True)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        try:
            async with self.session.get(url, headers=headers, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status in (401, 403):
                    raise TransportError("The API key was rejected.")
                if resp.status == 404:
                    raise TransportError("Not found.")
                if resp.status == 429:
                    raise TransportError("Too many requests — try again in a minute.")
                if resp.status >= 400:
                    raise TransportError(f"The service returned an error (HTTP {resp.status}).")
                data = await resp.json(content_type=None) if as_json else await resp.text()
        except aiohttp.ClientError:
            raise TransportError("Couldn't reach the service.")
        except asyncio.TimeoutError:
            raise TransportError("The service took too long to respond.")
        self._cache[key] = (time.monotonic(), data)
        if len(self._cache) > 300:
            oldest = sorted(self._cache, key=lambda k: self._cache[k][0])[:100]
            for k in oldest:
                self._cache.pop(k, None)
        return data

    # ── Trains (Realtime Trains) ─────────────────────────────────────────────
    async def _rtt_token(self, force_refresh: bool = False) -> str:
        """RTT issues either a long-life access token or a refresh token; handle both."""
        token = (await self.bot.get_shared_api_tokens("rtt")).get("token")
        if not token:
            raise TransportError(
                "Train times need a free Realtime Trains API token. The bot owner can get one at "
                "<https://api-portal.rtt.io> and add it with `set api rtt token,<token>`."
            )
        cached = self._rtt_access
        if not force_refresh and cached and cached["source"] == token and (cached["until"] is None or cached["until"] > time.time() + 60):
            return cached["token"]
        # Try exchanging it as a refresh token; if that's refused it's already an access token.
        try:
            async with self.session.get(
                f"{RTT_API}/api/get_access_token",
                headers={"Authorization": f"Bearer {token}", "Version": RTT_VERSION},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    until = _local(data.get("validUntil"))
                    self._rtt_access = {"source": token, "token": data["token"], "until": until.timestamp() if until else None}
                    return data["token"]
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError):
            pass
        self._rtt_access = {"source": token, "token": token, "until": None}
        return token

    async def _rtt_get(self, path: str, params: dict) -> Tuple[int, Optional[dict]]:
        """GET an RTT endpoint with token refresh and rate-limit tracking. Returns (status, json)."""
        for attempt in range(2):
            token = await self._rtt_token(force_refresh=attempt == 1)
            try:
                async with self.session.get(
                    f"{RTT_API}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {token}", "Version": RTT_VERSION, "Accept": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    self._note_rate_limits(resp.headers)
                    if resp.status == 401 and attempt == 0:
                        continue  # access token may have expired: refresh once
                    if resp.status in (401, 403):
                        raise TransportError("Realtime Trains rejected the API token.")
                    if resp.status == 429:
                        wait = resp.headers.get("retry-after")
                        self._rtt_blocked_until = time.time() + (int(wait) if wait and wait.isdigit() else 60)
                        raise TransportError(
                            f"Realtime Trains' rate limit was hit — try again in {wait or 'a minute'}"
                            + ("s." if wait and wait.isdigit() else ".")
                        )
                    if resp.status == 204:
                        return 204, None
                    if resp.status >= 400:
                        return resp.status, None
                    return resp.status, await resp.json(content_type=None)
            except aiohttp.ClientError:
                raise TransportError("Couldn't reach Realtime Trains.")
            except asyncio.TimeoutError:
                raise TransportError("Realtime Trains took too long to respond.")
        raise TransportError("Realtime Trains rejected the API token.")

    def _note_rate_limits(self, headers):
        try:
            self._rtt_remaining = {
                "minute": int(headers.get("x-ratelimit-remaining-minute", 99)),
                "hour": int(headers.get("x-ratelimit-remaining-hour", 999)),
                "at": time.time(),
            }
        except ValueError:
            pass

    def _rtt_spare(self) -> int:
        """How many optional (allocation) requests we can afford right now."""
        if time.time() < self._rtt_blocked_until:
            return 0
        r = self._rtt_remaining
        if not r:
            return ALLOC_PER_BOARD
        minute = r["minute"] if time.time() - r["at"] < 60 else 10
        hour = r["hour"] if time.time() - r["at"] < 3600 else 100
        return max(0, min(minute - RTT_MINUTE_RESERVE, hour - RTT_HOUR_RESERVE))

    async def rail_board(self, crs: str, to_crs: Optional[str]) -> dict:
        params = {"code": crs, "timeWindow": "120"}
        if to_crs:
            params["filterTo"] = to_crs
        key = f"rtt:{crs}:{to_crs}"
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        if time.time() < self._rtt_blocked_until:
            raise TransportError("Realtime Trains' rate limit was hit — try again in a minute.")
        status, data = await self._rtt_get("/gb-nr/location", params)
        if status == 204:
            data = {"services": []}
        elif status == 400:
            raise TransportError("Realtime Trains didn't recognise that station.")
        elif status >= 400 or data is None:
            raise TransportError(f"Realtime Trains returned an error (HTTP {status}).")
        self._cache[key] = (time.monotonic(), data)
        return data

    async def allocations_for(self, services: List[dict]) -> Dict[str, list]:
        """Unit allocations for the shown trains: cached ones for all, fresh lookups for a few."""
        out: Dict[str, list] = {}
        to_fetch = []
        for svc in services:
            uid = _uid(svc)
            if not uid or uid in out:
                continue
            hit = self._alloc_cache.get(uid)
            if hit and time.monotonic() - hit[0] < ALLOC_CACHE_SECONDS:
                if hit[1]:
                    out[uid] = hit[1]
            elif svc.get("locationMetadata", {}).get("allocationIndex") is not None:
                to_fetch.append(uid)
        budget = min(ALLOC_PER_BOARD, self._rtt_spare())
        for uid in to_fetch[:budget]:
            try:
                status, data = await self._rtt_get("/gb-nr/service", {"uniqueIdentity": uid.split(":", 1)[-1]})
            except TransportError as e:
                log.debug("Allocation lookup for %s skipped: %s", uid, e)
                break  # rate limited or unreachable: show the board without the rest
            allocs = ((data or {}).get("service") or {}).get("allocationData") or []
            self._alloc_cache[uid] = (time.monotonic(), allocs)
            if allocs:
                out[uid] = allocs
            if self._rtt_spare() <= 0:
                break
        if len(self._alloc_cache) > 500:
            for k in sorted(self._alloc_cache, key=lambda k: self._alloc_cache[k][0])[:200]:
                self._alloc_cache.pop(k, None)
        return out

    def _parse_stations(self, text: str) -> Tuple[Optional[Tuple[str, str]], Optional[Tuple[str, str]], Optional[str]]:
        parts = re.split(r"\s+(?:to|->|→)\s+", text.strip(), maxsplit=1, flags=re.I)
        frm = self.stations.find(parts[0])
        if not frm:
            return None, None, f"I couldn't find a station called **{parts[0]}**."
        to = None
        if len(parts) > 1:
            to = self.stations.find(parts[1])
            if not to:
                return None, None, f"I couldn't find a station called **{parts[1]}**."
        return frm, to, None

    async def train_message(self, crs: str, to: Optional[Tuple[str, str]]) -> dict:
        to_crs, to_name = (to if to else (None, None))
        data = await self.rail_board(crs, to_crs)
        location = (data.get("query") or {}).get("location") or {
            "description": self.stations.by_crs.get(crs, crs), "shortCodes": [crs],
        }
        updated = datetime.now(UK_TZ).strftime("%H:%M") if UK_TZ else datetime.now().strftime("%H:%M")
        footer = f"Live data from Realtime Trains · updated {updated}"
        shown = departing(data.get("services") or [])
        allocations = await self.allocations_for(shown) if shown else {}
        lines = train_lines(data.get("services") or [], allocations) or ["No departures in the next two hours."]
        if HAS_V2:
            refresh = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
            link = discord.ui.Button(label="Realtime Trains", emoji="🌐", url=rtt_url(crs, to_crs))

            async def do_refresh(interaction: discord.Interaction):
                await interaction.response.defer()
                self._cache.pop(f"rtt:{crs}:{to_crs}", None)
                try:
                    msg = await self.train_message(crs, to)
                except TransportError as e:
                    return await interaction.followup.send(f"❌ {e}", ephemeral=True)
                await interaction.edit_original_response(**msg)

            refresh.callback = do_refresh
            layout = _make_layout(
                train_header(location, to_name), lines, train_alerts(data.get("systemStatus")),
                footer, TRAIN_COLOUR, [discord.ui.ActionRow(refresh, link)],
            )
            return {"view": layout}
        return {"embed": train_embed(data, crs, to_crs, to_name, allocations)}

    @commands.hybrid_command(name="trains", aliases=["train", "departures"])
    @commands.cooldown(3, 20, commands.BucketType.user)
    @app_commands.describe(station="Station name or code, e.g. Manchester Piccadilly or MAN", to="Only trains calling at this station")
    async def trains(self, ctx: commands.Context, *, station: str, to: Optional[str] = None):
        """Live train departures from a station.

        `[p]trains Manchester Piccadilly`
        `[p]trains MAN to EUS` — only trains that call at London Euston
        """
        if to:
            station = f"{station} to {to}"
        frm, dest, err = self._parse_stations(station)
        if err:
            return await ctx.send(f"❌ {err}", ephemeral=True)
        async with ctx.typing():
            try:
                msg = await self.train_message(frm[0], dest)
            except TransportError as e:
                return await ctx.send(f"❌ {e}", ephemeral=True)
        await self._send(ctx, msg)

    @trains.autocomplete("station")
    @trains.autocomplete("to")
    async def _station_autocomplete(self, interaction: discord.Interaction, current: str):
        if not self.stations:
            return []
        return [app_commands.Choice(name=f"{name} ({crs})", value=crs) for crs, name in self.stations.search(current)]

    # ── Buses ────────────────────────────────────────────────────────────────
    async def stop_info(self, atco: str) -> dict:
        data = await self._get(f"{BUSTIMES}/api/stops/{quote(atco)}/", ttl=86400)
        if not data.get("atco_code"):
            raise TransportError("I couldn't find that bus stop.")
        return data

    async def bus_departures(self, atco: str) -> List[dict]:
        page = await self._get(f"{BUSTIMES}/stops/{quote(atco)}/departures", as_json=False)
        return parse_departures(page)

    async def find_stops(self, query: str) -> List[dict]:
        """Search bustimes.org for places, then list the stops in the best matches."""
        page = await self._get(f"{BUSTIMES}/search?q={quote_plus(query)}", as_json=False, ttl=3600)
        localities = list(dict.fromkeys(re.findall(r'href="/localities/([^"/]+)"', page)))[:3]
        stops: List[dict] = []
        seen = set()
        for slug in localities:
            loc = await self._get(f"{BUSTIMES}/localities/{slug}", as_json=False, ttl=3600)
            for atco, inner in re.findall(r'<a href="/stops/([^"/]+)">(.*?)</a>', loc, re.S):
                if atco in seen:
                    continue
                seen.add(atco)
                name = _strip_html(re.sub(r"<small>.*?</small>", "", inner, flags=re.S)).rstrip(" ↖↗↘↙←→↑↓")
                services = _strip_html(" ".join(re.findall(r"<small>(.*?)</small>", inner, re.S)))
                stops.append({"atco": atco, "name": name, "services": services})
                if len(stops) >= 25:
                    return stops
        return stops

    async def bus_message(self, atco: str) -> dict:
        stop, departures = await asyncio.gather(self.stop_info(atco), self.bus_departures(atco))
        updated = datetime.now().strftime("%H:%M")
        if not HAS_V2:
            return {"embed": bus_embed(stop, departures)}

        refresh = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
        link = discord.ui.Button(label="bustimes.org", emoji="🌐", url=f"{BUSTIMES}/stops/{quote(atco)}")

        async def do_refresh(interaction: discord.Interaction):
            await interaction.response.defer()
            self._cache.clear()
            try:
                msg = await self.bus_message(atco)
            except TransportError as e:
                return await interaction.followup.send(f"❌ {e}", ephemeral=True)
            await interaction.edit_original_response(**msg)

        refresh.callback = do_refresh
        items: list = []
        # If the Garage cog is loaded, offer a vehicle lookup for the buses on this board.
        garage = self.bot.get_cog("Garage")
        regs = list(dict.fromkeys(d["reg"] for d in departures[:BUS_ROWS] if d["reg"]))
        if garage and hasattr(garage, "lookup_message") and regs:
            options = [
                discord.SelectOption(label=f"{d['service']} → {d['destination']}"[:100], description=d["vehicle"][:100], value=d["reg"])
                for d in {d["reg"]: d for d in departures[:BUS_ROWS] if d["reg"]}.values()
            ][:25]
            select = discord.ui.Select(placeholder="🔎 Look up one of these buses…", options=options)

            async def do_lookup(interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    msg = await garage.lookup_message(select.values[0])
                except Exception as e:  # GarageError or anything unexpected
                    return await interaction.followup.send(f"❌ {e}", ephemeral=True)
                await interaction.followup.send(ephemeral=True, **msg)

            select.callback = do_lookup
            items.append(discord.ui.ActionRow(select))
        items.append(discord.ui.ActionRow(refresh, link))
        layout = _make_layout(
            bus_header(stop), bus_lines(departures) or ["No departures found for the next hour or so."],
            [], f"Live data from bustimes.org · updated {updated}", BUS_COLOUR, items,
        )
        return {"view": layout}

    @commands.hybrid_command(name="bus", aliases=["buses", "busstop"])
    @commands.cooldown(3, 20, commands.BucketType.user)
    @app_commands.describe(stop="Area or stop name (e.g. Piccadilly Gardens), a stop code, or a bustimes.org stop link")
    async def bus(self, ctx: commands.Context, *, stop: str):
        """Live bus departures from a stop.

        `[p]bus Piccadilly Gardens` — pick a stop from the list
        `[p]bus 1800NE43431` — a stop's ATCO code
        `[p]bus https://bustimes.org/stops/1800NE43431`
        """
        m = re.search(r"bustimes\.org/stops/([^/?#\s]+)", stop)
        code = m.group(1) if m else stop.strip()
        async with ctx.typing():
            try:
                if ATCO_RE.match(code):
                    msg = await self.bus_message(code.upper())
                    return await self._send(ctx, msg)
                stops = await self.find_stops(stop)
            except TransportError as e:
                return await ctx.send(f"❌ {e}", ephemeral=True)
        if not stops:
            return await ctx.send(f"❌ I couldn't find any bus stops for **{stop}**. Try a town or area name.", ephemeral=True)
        if len(stops) == 1:
            try:
                return await self._send(ctx, await self.bus_message(stops[0]["atco"]))
            except TransportError as e:
                return await ctx.send(f"❌ {e}", ephemeral=True)
        await ctx.send(f"🚏 Which stop near **{stop}**?", view=StopPicker(self, ctx.author.id, stops))

    async def _send(self, ctx: commands.Context, msg: dict):
        try:
            await ctx.send(**msg)
        except discord.HTTPException:
            if "view" not in msg or not isinstance(msg["view"], getattr(discord.ui, "LayoutView", ())):
                raise
            log.warning("Components V2 message failed; sending plain text", exc_info=True)
            await ctx.send("❌ Discord rejected the departures card — check the bot's log.")


class StopPicker(discord.ui.View):
    def __init__(self, cog: Transport, user_id: int, stops: List[dict]):
        super().__init__(timeout=120)
        self.cog, self.user_id = cog, user_id
        select = discord.ui.Select(
            placeholder="Choose a stop…",
            options=[
                discord.SelectOption(label=s["name"][:100] or s["atco"], description=(f"Services: {s['services']}" if s["services"] else s["atco"])[:100], value=s["atco"])
                for s in stops[:25]
            ],
        )
        select.callback = self._picked
        self.select = select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Run the command yourself to pick a stop.", ephemeral=True)
            return False
        return True

    async def _picked(self, interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            msg = await self.cog.bus_message(self.select.values[0])
        except TransportError as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        self.stop()
        # Replace the picker with the departures board.
        if "view" in msg:
            await interaction.edit_original_response(content=None, **msg)
        else:
            await interaction.edit_original_response(content=None, view=None, **msg)
