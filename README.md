# Travian overnight bot

A Camoufox browser session that logs into one Travian account and takes orders from Telegram. Leave `bot.py` running while you sleep. The bot starts ready farm lists, building upgrades, adventures, and task checks according to `bot_config.json`.

## Tech stack

- Python 3.10 or newer, installed and run with [uv](https://docs.astral.sh/uv/)
- [Camoufox](https://camoufox.com/) sync Firefox, with [BrowserForge](https://github.com/daijro/browserforge) screen fingerprints
- Telegram Bot API over `urllib`, with TLS certificates from `certifi`
- Three threads and two queues in `bot.py`: Telegram polling, the scheduler, and one browser page
- Runtime state in `bot_config.json` (allowed chats, automations, build cursor, last update)

## Prerequisites

- Python 3.10 or newer
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- A Travian account on the server you set in `.env`
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

The browser binary is downloaded separately after the Python packages install. The bot runs Camoufox in headed mode, so start it from a GUI session where the game window can open.

## Install

From the repository root:

```bash
uv sync
uv run python -m camoufox fetch
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Purpose |
| --- | --- | --- |
| `TRAVIAN_EMAIL` | yes | Account email or username |
| `TRAVIAN_PASSWORD` | yes | Account password |
| `TELEGRAM_BOT_TOKEN` | yes | Token from BotFather |
| `TRAVIAN_SERVER` | no | Game URL. Defaults to the server in `.env.example` |
| `TELEGRAM_CHAT_ID` | no | Chat allowed to command the bot. If set, it is added to `bot_config.json` on start |
| `JOIN_PASSCODE` | no | If set, any chat that sends this exact text is added to the allow list |

Leave `TELEGRAM_CHAT_ID` empty and set `JOIN_PASSCODE` to join from Telegram instead. Do not commit `.env`.

## Start

Run this from a GUI session. Headed mode opens a visible Firefox window and stays on that display.

```bash
uv run python bot.py
```

The process logs into Travian, then keeps three loops running: Telegram polling, the scheduler, and one browser page. Open your bot in Telegram. An allowed chat gets the **Travian Bot** menu. If you are not allowed yet, send the `JOIN_PASSCODE` text to be added.

Stop it with Ctrl+C. The next start continues from `bot_config.json` (enabled automations, build cursor, and the last Telegram update).


## Farm lists and clearing

Farm work runs in two lanes inside the one bot process.

- **Send lane** (thread farm-send, its own Camoufox window and login): only the routine sends. Every open row is sent at a random moment 10:00–10:40 after its own last send and at 10:50 at the latest; past 11:00 it is reported. When a list sends, its other rows past 10:00 go along. Rows are sent by ticking their checkboxes and pressing the list's start button; a request guard lets the request out only when it names that list and those rows.
- **Check lane** (the main browser, every 45–90 seconds): reads swords, sends clearing waves, switches rows on and off, and runs the troop plan. It waits while a send is in flight and keeps rows it is changing out of the send lane. If the send lane has not checked in for two minutes, the check lane sends the due rows itself.
- At start-up the check lane runs the troop plan for every village first and closes every row the troops cannot cover; the send lane starts after that (or after four minutes at most).

A farm list is an **oasis list** when its first row targets an oasis; every other list follows the non-oasis rules. The rules live in `travian/modules/farm_rules.py`.

- Non-oasis list: a yellow sword (won with losses) or red sword (lost) on an open row switches that row off and sends one Telegram alert per report, with a link to the target. The bot never switches it back on. The colour comes from the drawn row's class (`attack_won_withLosses_small` is yellow); the page data icon (2) is the fallback.
- Oasis list: a red row, or a row that is off inside a list that is in use, first gets a clearing wave (200 clearing cavalry plus one of the slowest cavalry in that row) aimed at that row only. Then that row alone is switched on and sent by itself, never the whole list. When the follow-up wave would land before the clearing wave (Teuton Clubswingers are slower than the cavalry), it waits, held out of the send lane, until the clearing wave has landed, then goes alone. The row is not switched off for its old red sword until that wave has landed; a new red report switches it off and alerts.
- Clearing cavalry: Gaul Theutates Thunder, Hun Steppe Rider, Roman Equites Imperatoris, Teuton Clubswinger (200, plus one of the slowest cavalry in the row). Egyptian and Spartan villages do not clear.
- After a clearing wave, the clearing cavalry left at home must be at least the smallest home count of the other cavalry the rainbow uses.
- Rows switched off by the game after an ownership change are left alone and reported once.
- Troop plan (every 20 minutes per village): a row needs `troops × (floor(round trip ÷ 600 s) + 1)`. Round trip = 2 × (first 20 fields ÷ speed + the rest ÷ (speed × (1 + 0.2 × Tournament Square level))) × 3600 ÷ world speed ÷ artefact factor. Open rows that do not fit all close at once, from the end. Off rows are cleared and opened again in order, two a round, when troops have a 5% margin.
- Artefact factor: read from the travel time on the send-confirm page (a clearing wave, or a probe that stops at the confirm page) on a target within 20 fields, snapped to the official values (small 2×, large 1.5×, unique 2×). No reading, or an odd one, counts as no speed-up. The Tournament Square level is read from the village's buildings.
- Regular sends are quiet. Problems are grouped and repeated alerts are held back.

Run the tests with `uv run python -m unittest discover -s tests -t .` (or `pytest tests`). They use fake data and do not touch `bot_config.json` or the game.

