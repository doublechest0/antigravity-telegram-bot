#!/usr/bin/env python3
"""Minimal stdio MCP server exposing Telegram tools (`set_reaction`, `list_channels`, `send_message`)."""

import html
import json
import mimetypes
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

PLUGIN_ROOT = Path(__file__).resolve().parent

MAX_TG_TEXT_LEN = 4096
MAX_TG_CAPTION_LEN = 1024
MAX_TG_FILE_BYTES = 50 * 1024 * 1024
MAX_ACTIONS_HISTORY = 300
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
VOICE_EXTS = {".ogg", ".oga", ".opus"}


def _resolve_token() -> str:
    env_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if env_tok and env_tok != "${TELEGRAM_BOT_TOKEN}":
        return env_tok
    config_json = Path.home() / ".gemini" / "config" / "config.json"
    if config_json.exists():
        try:
            cfg = json.loads(config_json.read_text(encoding="utf-8"))
            tok = (
                (((cfg.get("sidecars") or {}).get("telegram-bot/telegram-bot") or {})
                .get("argumentValues") or {})
                .get("bot_token", "")
                .strip()
            )
            if tok:
                return tok
        except Exception:
            pass
    sidecar_json = PLUGIN_ROOT / "sidecars" / "telegram-bot" / "sidecar.json"
    if sidecar_json.exists():
        try:
            data = json.loads(sidecar_json.read_text(encoding="utf-8"))
            tok = (data.get("env") or {}).get("TELEGRAM_BOT_TOKEN", "").strip()
            if tok:
                return tok
        except Exception:
            pass
    return ""


def _state_candidates() -> list[Path]:
    return [
        Path.home() / ".gemini/antigravity/sidecar_data/telegram-bot/telegram-bot/data/state.json",
        Path.home() / ".gemini/antigravity/sidecar_data/telegram-bot/data/state.json",
    ]


def _state_path() -> Path | None:
    for p in _state_candidates():
        if p.exists():
            return p
    return None


def _data_dir() -> Path:
    sp = _state_path()
    if sp is not None:
        return sp.parent
    return _state_candidates()[0].parent


def _actions_path() -> Path:
    return _data_dir() / "mcp_actions.json"


def _find_state() -> dict:
    for p in _state_candidates():
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


@contextmanager
def _file_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            if fh.tell() == 0:
                fh.write(b" ")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            yield


def _save_mcp_actions(new_entries: dict[str, dict], actions_path: Path | None = None) -> None:
    """Merge new action entries into mcp_actions.json under file lock, capping to last 300 entries."""
    if not new_entries:
        return
    target = actions_path or _actions_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(".lock")
    with _file_lock(lock_path):
        existing: dict[str, dict] = {}
        if target.exists():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        existing.update(new_entries)
        if len(existing) > MAX_ACTIONS_HISTORY:
            keep_keys = list(existing.keys())[-MAX_ACTIONS_HISTORY:]
            existing = {k: existing[k] for k in keep_keys}

        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".mcp_actions_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                json.dump(existing, tmp_f, ensure_ascii=False, indent=2)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def _resolve_home(state: dict) -> dict | None:
    """Return normalized home channel dict from state['home'] or positive allowed IDs."""
    home = state.get("home")
    if isinstance(home, dict) and home.get("chat_id") is not None:
        cid = int(home["chat_id"])
        tid = home.get("thread_id")
        tid = int(tid) if tid is not None else None
        skey = home.get("session_key") or (f"{cid}:{tid}" if tid is not None else str(cid))
        return {
            "chat_id": cid,
            "thread_id": tid,
            "session_key": str(skey),
            "title": home.get("title") or "Home",
        }

    uid: int | None = None
    for candidate in (state.get("allowed_user_ids") or []):
        if isinstance(candidate, int) and candidate > 0:
            uid = candidate
            break
    if uid is None:
        for candidate in (state.get("allowed_chat_ids") or []):
            if isinstance(candidate, int) and candidate > 0:
                uid = candidate
                break
    if uid is not None:
        return {
            "chat_id": uid,
            "thread_id": None,
            "session_key": str(uid),
            "title": "DM",
        }
    return None


def _is_allowed_target(state: dict, chat_id: int) -> bool:
    """Return True if chat_id matches home, allowed IDs, or any known session."""
    home = _resolve_home(state)
    if home and home.get("chat_id") == chat_id:
        return True
    if chat_id in (state.get("allowed_chat_ids") or []):
        return True
    if chat_id in (state.get("allowed_user_ids") or []):
        return True
    for info in (state.get("sessions") or {}).values():
        if isinstance(info, dict) and info.get("chat_id") == chat_id:
            return True
    return False


def _pick_session(state: dict, chat_id: int | None) -> dict | None:
    sessions = state.get("sessions") or {}
    last_key = state.get("last_active_session")
    ordered: list[dict] = []
    if last_key and isinstance(sessions.get(last_key), dict):
        ordered.append(sessions[last_key])
    for k, info in sessions.items():
        if k != last_key and isinstance(info, dict):
            ordered.append(info)
    for info in ordered:
        if chat_id is not None and info.get("chat_id") != chat_id:
            continue
        if info.get("user_msg_ids") or info.get("bot_msg_ids") or info.get("last_user_msg_id"):
            return info
    return None


def _resolve_target(
    chat_id: int | None,
    message_id: int | None,
    message_index: int = -1,
    target: str = "user",
) -> tuple[int | None, int | None, str | None]:
    if chat_id is not None and message_id is not None:
        return chat_id, message_id, None
    state = _find_state()
    info = _pick_session(state, chat_id)
    if not info:
        return chat_id, message_id, "Could not determine chat_id and message_id (no active Telegram session found)."
    target_chat = chat_id if chat_id is not None else info.get("chat_id")
    if message_id is not None:
        return target_chat, message_id, None
    norm_target = (target or "user").strip().lower()
    if norm_target in ("bot", "assistant", "self"):
        ids = info.get("bot_msg_ids") or []
        label = "bot"
    else:
        ids = info.get("user_msg_ids") or (
            [info["last_user_msg_id"]] if info.get("last_user_msg_id") else []
        )
        label = "user"
    if not ids:
        return target_chat, None, f"No {label} messages recorded in this Telegram session."
    try:
        target_msg = ids[message_index]
    except IndexError:
        return (
            target_chat,
            None,
            f"message_index={message_index} is out of range (tracked {label} messages: {len(ids)}).",
        )
    return target_chat, target_msg, None


def _md_to_tg_html(text: str) -> str:
    """Convert common Markdown constructs to Telegram-safe HTML."""
    placeholders: list[str] = []

    def stash(html_snippet: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_snippet)
        return f"@@AGYPH{idx}@@"

    def repl_code_block(match: re.Match) -> str:
        lang = (match.group(1) or "").strip()
        code = html.escape(match.group(2).strip("\n"))
        if lang:
            return stash(f'<pre><code class="language-{html.escape(lang)}">{code}</code></pre>')
        return stash(f"<pre><code>{code}</code></pre>")

    text = re.sub(r"```([a-zA-Z0-9_+\-]*)\n([\s\S]*?)```", repl_code_block, text)

    def repl_inline_code(match: re.Match) -> str:
        return stash(f"<code>{html.escape(match.group(1))}</code>")

    text = re.sub(r"`([^`\n]+)`", repl_inline_code, text)

    def repl_link(match: re.Match) -> str:
        label = html.escape(match.group(1))
        url = match.group(2).strip()
        if url.startswith(("http://", "https://", "tg://")):
            return stash(f'<a href="{html.escape(url, quote=True)}">{label}</a>')
        return stash(f"<u>{label}</u>")

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", repl_link, text)

    text = html.escape(text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"(?m)^&gt;\s?(.*)$", r"<blockquote>\1</blockquote>", text)
    text = text.replace("</blockquote>\n<blockquote>", "\n")

    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<![a-zA-Z0-9_])_(?!\s)(.+?)(?<!\s)_(?![a-zA-Z0-9_])", r"<i>\1</i>", text)

    for idx in range(len(placeholders) - 1, -1, -1):
        text = text.replace(f"@@AGYPH{idx}@@", placeholders[idx])

    return text


def _tg_json_call(token: str, method: str, payload: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise urllib.error.HTTPError(req.full_url, exc.code, body, exc.headers, None) from exc


def _build_multipart_body(fields: dict[str, str], files: list[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = f"----AgyTgBoundary{uuid.uuid4().hex}"
    body = bytearray()

    for key, val in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n{val}\r\n'.encode("utf-8"))

    for file_field, file_path in files:
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        file_bytes = file_path.read_bytes()
        safe_name = file_path.name.replace('"', "_")
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            (
                f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8")
        )
        body.extend(file_bytes)
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), boundary


def _tg_upload(
    token: str,
    method: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    timeout: int = 120,
) -> dict:
    raw_body, boundary = _build_multipart_body(fields, [(file_field, file_path)])
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=raw_body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise urllib.error.HTTPError(req.full_url, exc.code, body, exc.headers, None) from exc


def _parse_button_item(item: object) -> dict | None:
    """Normalize a single button spec (dict or 'text | prompt' string) into {text, prompt}."""
    if isinstance(item, dict):
        text = str(item.get("text") or "").strip()
        if not text:
            return None
        prompt = str(item.get("prompt") or text).strip() or text
        return {"text": text, "prompt": prompt}
    if isinstance(item, str):
        raw = item.strip()
        if not raw:
            return None
        if "|" in raw:
            label, prompt = raw.split("|", 1)
            label = label.strip()
            prompt = prompt.strip() or label
            if not label:
                return None
            return {"text": label, "prompt": prompt}
        return {"text": raw, "prompt": raw}
    return None


def _normalize_buttons(buttons: object) -> tuple[list[list[dict]], str | None]:
    """Parse and validate buttons (JSON string, 1D/2D list of dicts or 'text | prompt' strings)."""
    if buttons is None:
        return [], None
    if isinstance(buttons, str):
        stripped = buttons.strip()
        if not stripped:
            return [], None
        if stripped.startswith(("[", "{")):
            try:
                buttons = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return [], f"Invalid 'buttons' JSON string: {exc}"
            if isinstance(buttons, dict):
                buttons = [buttons]
        else:
            parsed = _parse_button_item(stripped)
            if not parsed:
                return [], "Invalid 'buttons': button text cannot be empty."
            return [[parsed]], None

    if not isinstance(buttons, list):
        return [], "Invalid 'buttons': expected a JSON string or 1D/2D list of button specs."
    if not buttons:
        return [], None

    normalized_rows: list[list[dict]] = []
    for row in buttons:
        if isinstance(row, list):
            parsed_row: list[dict] = []
            for btn in row:
                parsed = _parse_button_item(btn)
                if not parsed:
                    return [], (
                        "Invalid 'buttons': each button in a row must be a "
                        "{text, prompt?} object or 'text | prompt' string with non-empty text."
                    )
                parsed_row.append(parsed)
            if parsed_row:
                normalized_rows.append(parsed_row)
        else:
            parsed = _parse_button_item(row)
            if not parsed:
                return [], (
                    "Invalid 'buttons': each button must be a {text, prompt?} object "
                    "or 'text | prompt' string with non-empty text."
                )
            normalized_rows.append([parsed])
    return normalized_rows, None


def _validate_buttons(buttons: object) -> str | None:
    """Validate that buttons is None, a JSON string, or a 1D/2D list of valid button specs."""
    _, err = _normalize_buttons(buttons)
    return err


def _build_inline_keyboard(
    buttons: object,
    conversation_id: str | None,
    include_switch_button: bool = True,
    actions_path: Path | None = None,
) -> dict | None:
    """Build Telegram inline_keyboard markup and persist action tokens to mcp_actions.json."""
    rows: list[list[dict]] = []
    new_actions: dict[str, dict] = {}
    now = time.time()

    normalized_rows, _ = _normalize_buttons(buttons)
    if normalized_rows:
        for row in normalized_rows:
            tg_row: list[dict] = []
            for btn in row:
                label = btn["text"]
                prompt = btn["prompt"]
                token = uuid.uuid4().hex[:10]
                cb_data = f"mcp_act:{token}"
                new_actions[token] = {
                    "conversation_id": conversation_id,
                    "label": label,
                    "prompt": prompt,
                    "used": False,
                    "created_at": now,
                }
                tg_row.append({"text": label, "callback_data": cb_data})
            if tg_row:
                rows.append(tg_row)

    if include_switch_button and conversation_id:
        switch_cb = f"mcp_switch:{conversation_id}"
        if len(switch_cb.encode("utf-8")) <= 64:
            rows.append([{"text": "🔗 Switch chat to this session", "callback_data": switch_cb}])

    if new_actions:
        _save_mcp_actions(new_actions, actions_path=actions_path)

    return {"inline_keyboard": rows} if rows else None


def _send_tg_text(
    token: str,
    chat_id: int,
    md_text: str,
    thread_id: int | None = None,
    reply_markup: dict | None = None,
) -> list[int]:
    """Send markdown text (splitting if >4096 chars) with HTML -> plain-text fallback."""
    chunks: list[str] = []
    remaining = md_text.strip()
    while remaining:
        if len(remaining) <= 3600 and len(_md_to_tg_html(remaining)) <= MAX_TG_TEXT_LEN:
            chunks.append(remaining)
            break
        cut = min(len(remaining), 3600)
        for sep in ("\n\n", "\n", " "):
            pos = remaining.rfind(sep, 0, cut)
            if pos >= cut // 3:
                cut = pos + len(sep)
                break
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")

    msg_ids: list[int] = []
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        payload: dict = {
            "chat_id": chat_id,
            "text": _md_to_tg_html(chunk),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        if is_last and reply_markup is not None:
            payload["reply_markup"] = reply_markup

        try:
            resp = _tg_json_call(token, "sendMessage", payload, timeout=20)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                payload.pop("parse_mode", None)
                payload["text"] = chunk[:MAX_TG_TEXT_LEN]
                resp = _tg_json_call(token, "sendMessage", payload, timeout=20)
            else:
                raise
        mid = (resp.get("result") or {}).get("message_id")
        if isinstance(mid, int):
            msg_ids.append(mid)
    return msg_ids


def _send_tg_file_item(
    token: str,
    chat_id: int,
    file_path: Path,
    thread_id: int | None = None,
    caption_md: str | None = None,
    reply_markup: dict | None = None,
) -> int | None:
    ext = file_path.suffix.lower()
    if ext in IMAGE_EXTS:
        method, field = "sendPhoto", "photo"
    elif ext in VOICE_EXTS:
        method, field = "sendVoice", "voice"
    else:
        method, field = "sendDocument", "document"

    fields: dict[str, str] = {"chat_id": str(chat_id)}
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if reply_markup is not None:
        fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    if caption_md:
        html_caption = _md_to_tg_html(caption_md)
        if len(html_caption) <= MAX_TG_CAPTION_LEN:
            fields["caption"] = html_caption
            fields["parse_mode"] = "HTML"
        else:
            fields["caption"] = caption_md[:MAX_TG_CAPTION_LEN]

    try:
        resp = _tg_upload(token, method, fields, field, file_path)
    except urllib.error.HTTPError as exc:
        if fields.get("parse_mode") == "HTML" and exc.code == 400:
            fields.pop("parse_mode", None)
            if caption_md:
                fields["caption"] = caption_md[:MAX_TG_CAPTION_LEN]
            resp = _tg_upload(token, method, fields, field, file_path)
        elif method in ("sendPhoto", "sendVoice"):
            resp = _tg_upload(token, "sendDocument", fields, "document", file_path)
        else:
            raise
    mid = (resp.get("result") or {}).get("message_id")
    return mid if isinstance(mid, int) else None


def set_reaction(
    emoji: str,
    chat_id: int | None = None,
    message_id: int | None = None,
    message_index: int = -1,
    target: str = "user",
    is_big: bool = False,
) -> dict:
    token = _resolve_token()
    if not token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured"}

    target_chat, target_msg, err = _resolve_target(chat_id, message_id, message_index, target)
    if err or target_chat is None or target_msg is None:
        return {
            "ok": False,
            "error": err or "Could not determine chat_id and message_id (no active Telegram session found).",
        }

    reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
    payload = {
        "chat_id": target_chat,
        "message_id": target_msg,
        "reaction": reaction,
        "is_big": bool(is_big),
    }
    try:
        return _tg_json_call(token, "setMessageReaction", payload, timeout=15)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": str(exc.reason)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def list_channels() -> dict:
    state = _find_state()
    home = _resolve_home(state)
    sessions = state.get("sessions") or {}
    channels: list[dict] = []

    for skey, info in sessions.items():
        if not isinstance(info, dict):
            continue
        cid = info.get("chat_id")
        tid = info.get("thread_id")
        chat_title = info.get("chat_title")
        topic_name = info.get("topic_name")
        username = info.get("username")
        if chat_title and topic_name:
            title = f"{chat_title} / {topic_name}"
        else:
            title = chat_title or topic_name or (f"@{username}" if username else str(skey))
        chat_type = info.get("chat_type") or (
            "private" if isinstance(cid, int) and cid > 0 else "group"
        )
        is_home = bool(
            home
            and (
                home.get("session_key") == skey
                or (home.get("chat_id") == cid and home.get("thread_id") == tid)
            )
        )
        channels.append(
            {
                "session_key": skey,
                "chat_id": cid,
                "thread_id": tid,
                "title": title,
                "chat_type": chat_type,
                "is_home": is_home,
                "conversation_id": info.get("conversation_id"),
            }
        )

    return {"ok": True, "home": home, "channels": channels}


def send_message(
    text: str | None = None,
    files: list[str] | None = None,
    buttons: list | None = None,
    chat_id: int | None = None,
    thread_id: int | None = None,
    session_key: str | None = None,
    conversation_id: str | None = None,
    include_switch_button: bool = True,
) -> dict:
    clean_text = text.strip() if isinstance(text, str) and text.strip() else None
    file_list = [str(f).strip() for f in (files or []) if str(f).strip()]

    if not clean_text and not file_list:
        return {"ok": False, "error": "At least one of 'text' or 'files' must be provided."}

    token = _resolve_token()
    if not token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured"}

    file_paths: list[Path] = []
    for raw_path in file_list:
        fp = Path(raw_path).expanduser()
        if not fp.is_file():
            return {"ok": False, "error": f"File not found: {raw_path}"}
        size = fp.stat().st_size
        if size == 0 or size > MAX_TG_FILE_BYTES:
            return {"ok": False, "error": f"File size invalid ({size} bytes): {raw_path}"}
        file_paths.append(fp)

    state = _find_state()
    home = _resolve_home(state)
    sessions = state.get("sessions") or {}
    is_home = False

    if session_key:
        info = sessions.get(session_key)
        if isinstance(info, dict) and info.get("chat_id") is not None:
            target_chat = int(info["chat_id"])
            target_thread = info.get("thread_id") if thread_id is None else int(thread_id)
        else:
            parts = session_key.split(":", 1)
            try:
                target_chat = int(parts[0])
                target_thread = int(parts[1]) if len(parts) > 1 else (int(thread_id) if thread_id is not None else None)
            except ValueError:
                return {"ok": False, "error": f"Unknown or invalid session_key: {session_key}"}
        resolved_session_key = session_key
    elif chat_id is not None:
        target_chat = int(chat_id)
        target_thread = int(thread_id) if thread_id is not None else None
        resolved_session_key = f"{target_chat}:{target_thread}" if target_thread is not None else str(target_chat)
    else:
        if not home:
            return {"ok": False, "error": "No home channel configured and no chat_id/session_key provided."}
        target_chat = int(home["chat_id"])
        target_thread = home.get("thread_id")
        resolved_session_key = str(home["session_key"])
        is_home = True

    if home and home.get("chat_id") == target_chat and home.get("thread_id") == target_thread:
        is_home = True

    if not _is_allowed_target(state, target_chat):
        return {"ok": False, "error": f"Target chat_id {target_chat} is not authorized."}

    resolved_conv_id = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
    if not resolved_conv_id:
        last_key = state.get("last_active_session")
        if last_key and isinstance(sessions.get(last_key), dict):
            resolved_conv_id = sessions[last_key].get("conversation_id")

    btn_err = _validate_buttons(buttons)
    if btn_err:
        return {"ok": False, "error": btn_err}

    reply_markup = _build_inline_keyboard(
        buttons=buttons,
        conversation_id=resolved_conv_id,
        include_switch_button=bool(include_switch_button),
    )

    message_ids: list[int] = []
    try:
        if not file_paths:
            assert clean_text is not None
            message_ids.extend(
                _send_tg_text(
                    token=token,
                    chat_id=target_chat,
                    md_text=clean_text,
                    thread_id=target_thread,
                    reply_markup=reply_markup,
                )
            )
        else:
            caption_text: str | None = None
            if clean_text:
                if len(clean_text) <= MAX_TG_CAPTION_LEN:
                    caption_text = clean_text
                else:
                    message_ids.extend(
                        _send_tg_text(
                            token=token,
                            chat_id=target_chat,
                            md_text=clean_text,
                            thread_id=target_thread,
                            reply_markup=None,
                        )
                    )

            for idx, fp in enumerate(file_paths):
                is_last = idx == len(file_paths) - 1
                mid = _send_tg_file_item(
                    token=token,
                    chat_id=target_chat,
                    file_path=fp,
                    thread_id=target_thread,
                    caption_md=caption_text if idx == 0 else None,
                    reply_markup=reply_markup if is_last else None,
                )
                if mid is not None:
                    message_ids.append(mid)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": str(exc.reason)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "chat_id": target_chat,
        "thread_id": target_thread,
        "session_key": resolved_session_key,
        "is_home": is_home,
        "message_ids": message_ids,
        "conversation_id": resolved_conv_id,
    }


TOOLS = [
    {
        "name": "set_reaction",
        "description": (
            "Set or clear an emoji reaction on a Telegram message. "
            "If chat_id or message_id are omitted, reacts to the latest user message in the active Telegram chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "emoji": {
                    "type": "string",
                    "description": "Emoji to react with (e.g. '👍', '❤️', '🔥', '🎉', '👀'). Pass '' to remove reaction.",
                },
                "chat_id": {
                    "type": "integer",
                    "description": "Optional Telegram chat ID. Defaults to the active Telegram session.",
                },
                "message_id": {
                    "type": "integer",
                    "description": "Optional explicit Telegram message ID. Overrides message_index if provided.",
                },
                "target": {
                    "type": "string",
                    "enum": ["user", "bot"],
                    "description": "Whose messages to index into: 'user' (default) or 'bot' (the agent's own messages). Ignored if message_id is provided.",
                },
                "message_index": {
                    "type": "integer",
                    "description": "Optional negative index from the end of messages for the chosen target (-1 = latest, -2 = second-to-last, etc.). Defaults to -1.",
                },
                "is_big": {
                    "type": "boolean",
                    "description": "Optional. Play a big reaction animation.",
                },
            },
            "required": ["emoji"],
        },
    },
    {
        "name": "list_channels",
        "description": (
            "List known Telegram chats/topics (channels) and the plugin-wide `home` channel "
            "with their session_key, chat_id, thread_id, title, chat_type, is_home, and conversation_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "send_message",
        "description": (
            "Proactively send a Telegram message (Markdown text, local files, and/or inline action buttons) "
            "to the plugin `home` channel by default, or to a specific session_key / chat_id. "
            "Use for proactive/background notifications, cross-channel posts, interactive buttons, or non-media files — "
            "do NOT call this to duplicate a normal reply or inline image when already replying in the same Telegram chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Markdown message text (converted to Telegram HTML).",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of local file paths to send (photos, voice notes, or documents).",
                },
                "buttons": {
                    "description": (
                        "Optional inline action buttons. Prefer passing a JSON string of 2D rows "
                        "'[[{\"text\": \"✅ Done\", \"prompt\": \"Proceed\"}]]' or a 2D list of "
                        "'label | prompt' strings [['✅ Done | Proceed'], ['🔄 Retry']]; "
                        "also accepts a 2D list of {text, prompt?} objects."
                    ),
                },
                "chat_id": {
                    "type": "integer",
                    "description": "Optional target Telegram chat ID. Defaults to plugin `home`.",
                },
                "thread_id": {
                    "type": "integer",
                    "description": "Optional Telegram forum topic thread ID.",
                },
                "session_key": {
                    "type": "string",
                    "description": "Optional session_key from list_channels (overrides chat_id/home).",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional Antigravity conversation ID to bind to buttons and the switch-session button.",
                },
                "include_switch_button": {
                    "type": "boolean",
                    "description": "Append a '🔗 Switch chat to this session' button when conversation_id is available. Defaults to true.",
                },
            },
        },
    },
]


def _write_resp(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            _write_resp(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "telegram-bot-mcp", "version": "1.1.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _write_resp({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}
            if tool_name == "set_reaction":
                raw_idx = args.get("message_index", -1)
                res = set_reaction(
                    emoji=str(args.get("emoji", "")),
                    chat_id=args.get("chat_id"),
                    message_id=args.get("message_id"),
                    message_index=-1 if raw_idx is None else int(raw_idx),
                    target=str(args.get("target") or "user"),
                    is_big=bool(args.get("is_big", False)),
                )
            elif tool_name == "list_channels":
                res = list_channels()
            elif tool_name == "send_message":
                res = send_message(
                    text=args.get("text"),
                    files=args.get("files"),
                    buttons=args.get("buttons"),
                    chat_id=args.get("chat_id"),
                    thread_id=args.get("thread_id"),
                    session_key=args.get("session_key"),
                    conversation_id=args.get("conversation_id"),
                    include_switch_button=args.get("include_switch_button", True),
                )
            else:
                _write_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                )
                continue

            is_err = not res.get("ok", False)
            _write_resp(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "isError": is_err,
                    },
                }
            )
        elif req_id is not None:
            _write_resp(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
