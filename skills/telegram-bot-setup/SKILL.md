---
name: telegram-bot-setup
description: Configure, troubleshoot, and manage the Telegram Bot plugin — changing the bot token, managing user/group allowlists, enabling group/topic auto-reply (/autoreply), configuring Group Privacy in @BotFather, and checking sidecar logs or state.
---

# Telegram Bot Plugin Setup & Management

Use this skill when the user wants to configure, update, or troubleshoot the `telegram-bot` plugin.

## Key Paths

- **Plugin directory**: `~/.gemini/config/plugins/telegram-bot/`
  - Manifest: `plugin.json`
  - Sidecar config: `sidecars/telegram-bot/sidecar.json`
  - Bot script: `sidecars/telegram-bot/bot.py`
  - MCP server (reactions): `mcp_config.json`, `mcp_server.py`
  - Behavior rule: `rules/AGENTS.md`
- **Global config**: `~/.gemini/config/config.json` (under `sidecars["telegram-bot/telegram-bot"]`)
- **Runtime data & logs**: `~/.gemini/antigravity/sidecar_data/telegram-bot/telegram-bot/`
  - `data/state.json` (`offset`, `allowed_user_ids`, `allowed_chat_ids`, per-session `sessions`)
  - `data/inbox/` (incoming Telegram files)
  - `data/outbox/` (files dropped here are auto-sent to Telegram)
  - `logs/sidecar.log`

---

## 1. Changing the Bot Token

When changing the Telegram Bot Token:
1. Update `arguments[0].string_arg.default_value` and `env.TELEGRAM_BOT_TOKEN` in `~/.gemini/config/plugins/telegram-bot/sidecars/telegram-bot/sidecar.json`.
2. **Important**: Also update `sidecars["telegram-bot/telegram-bot"].argumentValues.bot_token` in `~/.gemini/config/config.json` (if present, it overrides `sidecar.json` via `--token=...`).
3. Reset `"offset": 0` in `~/.gemini/antigravity/sidecar_data/telegram-bot/telegram-bot/data/state.json` (keeping `allowed_user_ids`, `allowed_chat_ids`, and `sessions`).
4. Verify the new token with `getMe` and register commands with `setMyCommands`, then restart the running `bot.py` process (`kill $(pgrep -f "python3 bot[.]py")`) and confirm the new bot username in `logs/sidecar.log`.

---

## 2. Authorization & Allowlist

- On the very first private message (when `allowed_user_ids` and `allowed_chat_ids` are empty), the bot auto-pairs with that user and ignores all other users.
- To allow additional users or groups:
  - Add their numeric IDs to `allowed_user_ids` or `allowed_chat_ids` in `data/state.json`, **or**
  - Set `ALLOWED_USER_IDS` / `ALLOWED_CHAT_IDS` (comma-separated) in `sidecar.json` `env`.

---

## 3. Groups & Forum Topics

- **Privacy Mode**: By default in Telegram, bots in groups only receive `/commands`, `@mentions`, and replies to their own messages. To let the bot read all messages in a dedicated topic or receive `message_reaction` updates in a group:
  - Disable **Group Privacy** in `@BotFather` (`/mybots` → select bot → **Bot Settings** → **Group Privacy** → **Turn Off**), **or** grant the bot Admin rights in the group.
- **Session Isolation**: Each group topic (`chat_id:thread_id`) has its own independent Antigravity conversation, `model`, `thinking`, `verbose`, and `auto_reply` settings.
- **Auto-reply in a dedicated group/topic**: Run `/autoreply` (or `/autoreply on`) inside that group or forum topic so the bot replies to every message there without requiring `@mention` or reply.

---

## 4. Supported Telegram Commands

- `/new` — Reset conversation for the current chat/topic (preserves `model`, `thinking`, `verbose`, `auto_reply`).
- `/sessions [query]` — Browse, search, and switch between Antigravity conversations via inline buttons.
- `/btw <question>` — Ask a one-off side question without changing the current session's `conversation_id`.
- `/model` — Inline keyboard to pick model (`Default`, `Gemini 4 Hydrogen`, `Gemini 4 Carbon`, `Gemini 4 Neon`, `Claude Opus 5.5`, `Claude Sonnet 5.5`) or `/model <model_id>`.
- `/thinking` — Inline keyboard to pick reasoning level (`Default`, `Low`, `Medium`, `High`, `Extra High`).
- `/verbose` — Toggle detailed tool step messages (`Created`, `Edited`, `Analyzed`, `Ran` + output, `Message from`, `N files changed`). Off by default.
- `/autoreply` — Toggle responding to all messages in the current group/topic without `@mention`.
- `/channels` — Interactive menu to view/add/remove channels and set `home`.
- `/allow <user_id|chat_id>` — View or add authorized user/group IDs to `state.json`.
- `/status` — Show `session`, `conversation_id`, `model`, `thinking`, `last_step`, and `verbose`.
- `/start` — Show connection status and command list.

---

## 5. Troubleshooting

- Check `logs/sidecar.log` and `ps aux | grep "bot[.]py"`.
- If `ps aux` shows an old `--token=...`, check `argumentValues.bot_token` in `~/.gemini/config/config.json` and restart `bot.py`.
- If the bot doesn't respond in a group topic without `@`, verify `/autoreply` is enabled for that topic and **Group Privacy** is turned off in `@BotFather` (or the bot is a group admin).
