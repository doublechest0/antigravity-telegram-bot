# Antigravity Telegram Bot Plugin

[Русская версия](README.ru.md)

Lightweight, one-click two-way Telegram bot plugin for Google Antigravity — powered directly by native `agentapi` (no CDP, no `agy` CLI required).

> [!CAUTION]
> **Single-User & `Turbo` Mode Risk:** This plugin is designed for a **single user** running in **Turbo** mode. All allowlisted users share the same local environment, projects, and `home` channel, so adding other users to the allowlist is high-risk. Because `agentapi` does not support interactive approval (`approve`/`deny`), the plugin cannot prompt for confirmation in Telegram and relies on `Turbo` mode. **BE CAREFUL:** `/stop` is not supported (`agentapi` limitation) + `Turbo` mode is required — the agent can damage or break your system on your prompt (or a prompt from any allowlisted user), and you will **not** be able to stop it remotely from Telegram.

## Features

- **Native `agentapi` Bridge & Auto-Queue**: Forwards Telegram messages to Antigravity via `agentapi`, queues incoming messages automatically if a turn is in progress, and streams replies from `transcript_full.jsonl`.
- **Groups & Forum Topics**: Mention gating (`@bot` / reply), per-`chat_id:thread_id` session isolation, reply-threading, and `/autoreply` for dedicated chats/topics.
- **Smart Markdown & Interleaved Images**: Converts Markdown to Telegram HTML with code-fence-preserving chunking (`<= 4096` chars), plain-text fallback, incoming file downloads (`inbox/`), and inline `![alt](path)` images rendered in order between text.
- **Live Progress**: `Worked for Xs` timer, live plan checklist, active subagent status, and toggleable `/verbose` mode.
- **Session, Project & Model Controls**:
  - `/new` — interactive inline setup for Project, Model, and Thinking effort.
  - `/sessions` — browse by project, search, and switch active conversations.
  - `/model`, `/thinking` (`/reasoning`, `/effort`), `/title`, `/stats`, `/version`, `/status`, `/btw`, `/allow`.
- **Plugin `home` & Proactive MCP Tools**:
  - `/sethome` sets the plugin-wide `home` channel (defaults to the first activator's DM).
  - `list_channels` — inspect all authorized chats/topics and `home`.
  - `send_message` — proactively send text, files (`sendPhoto`/`sendVoice`/`sendDocument`), and one-time inline action `buttons` (appends choice to message and dispatches prompt back to the session) plus a `Switch to session` button.
  - `set_reaction` & bidirectional Telegram `message_reaction` events (with `[[SILENT]]` support).

## Setup

> [!CAUTION]
> **Permissions & Turbo Mode:** By default, new Telegram sessions are created in Antigravity's auto-generated sidecar project (`telegram-bot/telegram-bot` / `Telegram Bot`), which may start in **Request Review** mode. Because `agentapi` does not support interactive approval (`approve` / `deny`), **the plugin cannot confirm tool reviews and is designed to run in `Turbo` mode**. Set the `Telegram Bot` project (and any other project you use via `/new`) to **Turbo** in Antigravity before relying on it remotely — **be careful!**

1. Install the plugin:
   ```bash
   agy plugin install https://github.com/doublechest0/antigravity-telegram-bot
   ```
2. Create a bot via `@BotFather` and set `bot_token` in Antigravity's plugin settings (stored in `~/.gemini/config/config.json` under `sidecars["telegram-bot/telegram-bot"].argumentValues.bot_token`).
3. Send `/start` to the bot in a private chat — the first user is automatically paired as the only allowed user and set as default `home`.
4. Optional:
   - Use `/allow <user_id|chat_id>` to authorize additional users or groups.
   - Use `/autoreply` inside a group or forum topic to reply without `@mentions` (disable Group Privacy in `@BotFather` or make the bot a group admin).
   - Use `/channels` (or `/sethome`) to view/add/remove channels and set the default `home` destination for `send_message`.

## Commands

| Command | Description |
|---|---|
| `/start` | Connect and show session info |
| `/new` | Start a new conversation (Project / Model / Thinking) |
| `/sessions` | Filter by project, search, and switch conversations |
| `/channels` | Interactive menu to view/add/remove channels and set `home` |
| `/sethome` | Set current chat/topic as plugin `home` |
| `/model` | Select model |
| `/thinking`, `/reasoning`, `/effort` | Select thinking/reasoning effort |
| `/title <name>` | Rename current conversation |
| `/stats` | Token and activity stats for current session |
| `/status` | Current session status |
| `/btw <question>` | Ask a quick side question |
| `/verbose` | Toggle verbose step/tool output |
| `/autoreply` | Toggle auto-reply in a group/topic |
| `/allow [id]` | View or add allowed user/chat IDs |
| `/version` | Show Antigravity and plugin versions |

## Limitations

Compared to a full interactive bridge (e.g. `agy acp`), this lightweight `agentapi` + `transcript_full.jsonl` architecture has the following limitations:

- **No mid-turn control (`/stop`, `/undo`, `/approve`, `/deny`)**: `agentapi` sends prompts asynchronously without an interactive control stream, so stopping generation, rolling back steps, or approving/denying tool calls from Telegram is not possible.
- **Permissions are per-project**: You cannot change permission modes from Telegram; each session inherits the permissions of its Antigravity project (including the default `Telegram Bot` sidecar project).
- **Native `agy` slash commands are not supported**: Built-in Antigravity slash commands are passed as plain text to the model; `/btw` is implemented independently by the plugin as a separate side conversation.
- **Session sync & MCP `conversation_id`**: The bot only tracks conversations linked to Telegram chats/topics. Stdio MCP does not automatically receive the caller's `conversation_id`, so the agent passes it in `send_message` (falling back to `last_active_session` if omitted).
- **Local host & long polling**: Runs on the same machine as Antigravity (requires local `agentapi`, `ANTIGRAVITY_LS_ADDRESS`, and `transcript_full.jsonl`) using Telegram `getUpdates` polling rather than webhooks.
- **Telegram API & media**: Messages split at 4096 chars (1024-char photo captions), files capped at 50 MB. Normal replies only auto-attach inline `![alt](path)` images; other files must be sent via `send_message(files=[...])`. Native `sendVoice` requires `.ogg`/`.oga`/`.opus` (without `ffmpeg`, `.mp3` sends as a document). Group `/autoreply` requires disabling Group Privacy in `@BotFather` or making the bot a group admin.
- **Shared trust boundary & MCP scope**: All allowlisted users share the same local Antigravity workspace/projects; `edit_message` and `delete_message` are not implemented in MCP.
