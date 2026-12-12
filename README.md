# AriaCogs

Utility cogs for [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot) 3.5+.

```
[p]repo add AriaCogs https://github.com/<owner>/AriaCogs
[p]cog install AriaCogs <cog>
[p]load <cog>
```

| Cog | What it does |
| --- | --- |
| **reminders** | `[p]remind tomorrow 9am Call the dentist`. Natural time parsing, per-user timezones (`[p]remindtz`), recurring reminders (`daily`/`weekdays`/`weekly`/`monthly`), snooze buttons, `--dm`, and right-click → Apps → **Remind me** on any message. Prefix + slash. |
| **scheduledmsg** | `[p]sm #general weekdays 09:30 Stand-up!`. One-off or recurring channel messages with a per-server timezone, embeds (`--title`, `--color`), `--silent`, pause/resume and preview. |
| **tags** | `[p]tag add rules Read #rules, {user}!`. Server tags with aliases, search, rename, slash autocomplete and variables. Tags can only ping the person who ran them. |
| **nicktracker** | `[p]nicktrack @user`. Nickname history including joins/leaves; `[p]nicktrack search <name>` to find who used a nickname. |
| **quotes** | Right-click a message → Apps → Quote (or reply with `[p]quote`) to get a quote-card image. Includes the message's image if it has one. |
| **birthdays** | `[p]birthday set 25/12`. Posts a birthday message and gives a per-server role for 24 hours. Per-user timezones, optional ages, upcoming list, 29 Feb handled. Admins: `[p]birthdayset channel/role/message/test`. |
| **autocleanup** | `[p]autocleanup add #bot-commands 24h`. Deletes messages once they're older than a set age. Pins kept by default, `--keep 20` keeps the newest 20, plus pause/resume, `run` now, and stats in `list`. |
| **garage** | `[p]vehicle AB12 CDE` (or `/vehicle`, or a VIN). UK vehicle check via [Garage](https://garage.fluffynet.dev): tax & MOT status, details, recalls, MOT history with defects, mileage history with clocking warnings, bus info with the latest Flickr photos (needs `[p]set api flickr api_key,<key>`). |
| **transport** | `[p]trains Manchester Piccadilly to Euston` (add `--all` for freight, empty stock and passing trains with working times) · `[p]bus Piccadilly Gardens`. Live train departures from Realtime Trains (platforms, delays, reasons, headcodes, unit allocations on paid RTT plans; needs `[p]set api rtt token,<token>`) and live bus departures from bustimes.org showing the bus on each journey, with a one-click Garage lookup. |
| **archivebox** | `[p]archive <url>` / `/archive` / Apps → Archive link. Sends pages to a self-hosted ArchiveBox instance. |
| **pastes** | `[p]paste [count]` (or `/paste`, or Apps → *Paste messages up to here*). Uploads the last 10 messages (up to 100) to [Paste](https://pst.fyi) as a readable log with timestamps, replies, embeds and attachments. Images are re-uploaded so their links don't expire. Reply to a message to paste up to it. Moderators only by default; settings under `[p]pasteset`. For image-heavy channels, set `[p]set api pastes token,<token>` to match `API_TOKENS` on the server. |
| **links** | `[p]short <url> [name]` (or `/short`, or Apps → *Shorten links* on a message). Makes short links on your own Links shortener, reusing your existing link for the same URL; `[p]shortstats <name>` shows clicks, uniques, referrers and countries. Moderators only by default; settings under `[p]linkset`. Needs `[p]linkset url <address>` and `[p]set api links token,<token>`. |

## Time formats (reminders & scheduledmsg)

- Relative: `30m`, `2h`, `1d2h`, `2 hours 30 minutes`, `in 3 days`
- Time of day: `14:00`, `2pm`, `9:30am` (scheduledmsg also accepts `0200`)
- Day + time: `tomorrow 9am`, `friday 17:00`, `2026-12-25 09:00`, `12/25 14:00` (MM/DD)
- Day only: `tomorrow`, `monday` (09:00)

Times of day use the user's (reminders) or server's (scheduledmsg) timezone. The default is UTC.
