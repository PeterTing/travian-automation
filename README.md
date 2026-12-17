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

A farm list is an **oasis list** when its first row targets an oasis; every other list follows the non-oasis rules. The rules live in `travian/modules/farm_rules.py`.

- Non-oasis list: a yellow sword (won with losses) or red sword (lost) on an open row switches that row off and sends one Telegram alert per report, with a link to the target. The bot never switches it back on.
- Oasis list: each open row should be sent within 11 minutes. A red row, or a row that is off inside a list that is in use, first gets a clearing wave (200 clearing cavalry plus one of the slowest cavalry in that row), is switched on, and the list is started right away. The row is not switched off for its old red sword until that follow-up wave has landed; a new red report switches it off and alerts.
- Clearing cavalry: Gaul Theutates Thunder, Hun Steppe Rider, Roman Equites Imperatoris, Teuton Teutonic Knight. Egyptian and Spartan villages do not clear.
- After a clearing wave, the clearing cavalry left at home must be at least the smallest home count of the other cavalry the rainbow uses.
- Rows switched off by the game after an ownership change are left alone and reported once.
- Troop plan (every 20 minutes per village): a row needs `troops × (floor(round trip ÷ 570 s) + 1)`, with round trip `2 × distance ÷ slowest speed × 3600`. Open rows that do not fit are switched off from the end, at most three a round; off rows are cleared and opened again in order, two a round, when troops have a 5% margin.
- Regular sends are quiet. Problems are grouped and repeated alerts are held back.

Run the tests with `uv run python -m unittest discover -s tests -t .` (or `pytest tests`). They use fake data and do not touch `bot_config.json` or the game.

