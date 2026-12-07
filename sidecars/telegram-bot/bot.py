#!/usr/bin/env python3
"""Telegram <-> Antigravity sidecar bridge.

Features:
- Groups & Forum Topics (Mention Gating, per-chat/thread session isolation, allowlist)
- Smart Markdown -> Telegram HTML splitting with code-fence preservation & plain-text fallback
- Streaming edits with throttling (1.2s) and automatic overflow into new messages
- Tool-call progress status updates & continuous `typing` chat action
- Bidirectional file support (incoming media -> inbox, outgoing `file://` & outbox -> Telegram)
"""

import difflib
import html
import json
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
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

def _resolve_bot_token() -> str:
    for arg in sys.argv[1:]:
        if arg.startswith("--token="):
            val = arg.split("=", 1)[1].strip()
            if val and val != "${bot_token}":
                return val
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


BOT_TOKEN = _resolve_bot_token()
if not BOT_TOKEN:
    print("TELEGRAM_BOT_TOKEN is not set", file=sys.stderr, flush=True)
    sys.exit(1)

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
_default_agentapi = Path.home() / ".gemini" / "antigravity" / "bin" / ("agentapi.exe" if os.name == "nt" else "agentapi")
AGENTAPI_BIN = os.environ.get("AGENTAPI_BIN") or str(_default_agentapi)
if not os.path.exists(AGENTAPI_BIN):
    AGENTAPI_BIN = "agentapi"

DATA_DIR = Path(
    os.environ.get(
        "ANTIGRAVITY_EXECUTABLE_DATA_DIR",
        str(Path.home() / ".gemini/antigravity/sidecar_data/telegram-bot/data"),
    )
)
INBOX_DIR = DATA_DIR / "inbox"
OUTBOX_DIR = DATA_DIR / "outbox"
OUTBOX_SENT_DIR = OUTBOX_DIR / "sent"
for _d in (DATA_DIR, INBOX_DIR, OUTBOX_DIR, OUTBOX_SENT_DIR):
    _d.mkdir(parents=True, exist_ok=True)

STATE_FILE = DATA_DIR / "state.json"
MCP_ACTIONS_FILE = DATA_DIR / "mcp_actions.json"
MCP_ACTIONS_LOCK_FILE = DATA_DIR / "mcp_actions.lock"
BRAIN_DIR = Path.home() / ".gemini/antigravity/brain"

MAX_TG_TEXT_LEN = 4096
SPLIT_TARGET_LEN = 3600
MAX_TG_FILE_BYTES = 50 * 1024 * 1024
STREAM_EDIT_INTERVAL = 1.2
TYPING_INTERVAL = 4.5
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
VOICE_EXTS = {".ogg", ".oga", ".opus"}
MEDIA_EXTS = IMAGE_EXTS | VOICE_EXTS
SILENT_TOKENS = {"[[SILENT]]", "[NO_REPLY]", "NO_REPLY"}
INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]+")


def _clean_content(text: str | None) -> str:
    if not text:
        return ""
    return INVISIBLE_RE.sub("", text).strip()


def _is_silent_or_prefix(text: str) -> bool:
    s = _clean_content(text)
    if not s:
        return True
    if s in SILENT_TOKENS:
        return True
    return any(tok.startswith(s) for tok in SILENT_TOKENS)

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
FILE_URI_RE = re.compile(r"file://(/[^\s\)\]>\"']+)")
FENCE_RE = re.compile(r"(?m)^```([a-zA-Z0-9_+\-]*)\s*$")

state_lock = threading.Lock()
BOT_ID: int | None = None
BOT_USERNAME: str = ""

# Runtime-only (non-persisted) live turn state keyed by session_key.
live_turns: dict[str, dict] = {}
pending_messages: dict[str, list[dict]] = {}
queue_lock = threading.Lock()
btw_sessions: dict[str, dict] = {}
session_search_cache: dict[str, str] = {}
session_project_cache: dict[str, str] = {}
pending_session_search: dict[str, bool] = {}
pending_channel_add: dict[str, bool] = {}
conv_project_cache: dict[str, str] = {}


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def parse_id_set(env_name: str) -> set[int]:
    raw = os.environ.get(env_name, "").strip()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


ENV_ALLOWED_USERS = parse_id_set("ALLOWED_USER_IDS")
ENV_ALLOWED_CHATS = parse_id_set("ALLOWED_CHAT_IDS")
if os.environ.get("ALLOWED_CHAT_ID", "").strip().lstrip("-").isdigit():
    ENV_ALLOWED_CHATS.add(int(os.environ["ALLOWED_CHAT_ID"].strip()))
ENV_AUTO_THREADS = {
    p.strip() for p in os.environ.get("AUTO_REPLY_THREADS", "").split(",") if p.strip()
}


def load_state() -> dict:
    legacy_state = Path.home() / ".gemini/antigravity/sidecar_data/telegram-bot/data/state.json"
    source_file = STATE_FILE if STATE_FILE.exists() else (legacy_state if legacy_state.exists() else None)
    if source_file is not None:
        try:
            data = json.loads(source_file.read_text(encoding="utf-8"))
            data.setdefault("offset", 0)
            data.setdefault("allowed_user_ids", [])
            data.setdefault("allowed_chat_ids", [])
            data.setdefault("home", None)
            if data.get("allowed_chat_id") and data["allowed_chat_id"] not in data["allowed_chat_ids"]:
                data["allowed_chat_ids"].append(data["allowed_chat_id"])
            if not data["allowed_user_ids"]:
                for cid in data["allowed_chat_ids"]:
                    if isinstance(cid, int) and cid > 0 and cid not in data["allowed_user_ids"]:
                        data["allowed_user_ids"].append(cid)
            if data.get("home") is None:
                first_uid = next(
                    (uid for uid in data.get("allowed_user_ids", []) if isinstance(uid, int) and uid > 0),
                    None,
                )
                if first_uid is None:
                    first_uid = next(
                        (cid for cid in data.get("allowed_chat_ids", []) if isinstance(cid, int) and cid > 0),
                        None,
                    )
                if first_uid is not None:
                    data["home"] = {
                        "chat_id": first_uid,
                        "thread_id": None,
                        "session_key": str(first_uid),
                        "title": "DM",
                    }
            # Migrate legacy "chats" -> "sessions"
            if "sessions" not in data:
                data["sessions"] = {}
                for cid_str, info in data.get("chats", {}).items():
                    if cid_str.lstrip("-").isdigit():
                        info_copy = dict(info)
                        info_copy.setdefault("chat_id", int(cid_str))
                        info_copy.setdefault("thread_id", None)
                        data["sessions"][cid_str] = info_copy
            return data
        except Exception as exc:
            log(f"Failed to read state.json: {exc}")
    return {
        "offset": 0,
        "allowed_user_ids": [],
        "allowed_chat_ids": [],
        "home": None,
        "sessions": {},
    }


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def tg_call(method: str, payload: dict | None = None, timeout: int = 35) -> dict:
    url = f"{API_BASE}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            try:
                retry_after = json.loads(body).get("parameters", {}).get("retry_after", 2)
                log(f"Rate limited (429) on {method}, sleeping {retry_after}s")
                time.sleep(min(float(retry_after), 10.0))
            except Exception:
                pass
        raise urllib.error.HTTPError(url, exc.code, body, exc.headers, None) from exc


def _build_multipart_body(
    fields: dict[str, str], files: list[tuple[str, Path]]
) -> tuple[bytes, str]:
    boundary = f"----AgyTgBoundary{uuid.uuid4().hex}"
    body = bytearray()

    for key, val in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n{val}\r\n'.encode("utf-8")
        )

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


def tg_upload(
    method: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    timeout: int = 120,
) -> dict:
    raw_body, boundary = _build_multipart_body(fields, [(file_field, file_path)])
    req = urllib.request.Request(
        f"{API_BASE}/{method}",
        data=raw_body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_upload_group(
    fields: dict[str, str],
    files: list[tuple[str, Path]],
    timeout: int = 120,
) -> dict:
    raw_body, boundary = _build_multipart_body(fields, files)
    req = urllib.request.Request(
        f"{API_BASE}/sendMediaGroup",
        data=raw_body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 5.2 Markdown -> Telegram HTML & Smart Splitting
# ---------------------------------------------------------------------------

def md_to_tg_html(text: str) -> str:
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

    def repl_image(match: re.Match) -> str:
        alt = match.group(1).strip()
        url = match.group(2).strip()
        if url.startswith(("http://", "https://", "tg://")):
            label = html.escape(alt or url)
            return stash(f'<a href="{html.escape(url, quote=True)}">{label}</a>')
        # Local image embeds are delivered as actual Telegram photos.
        return ""

    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", repl_image, text)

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

    # 8. Restore stashed HTML blocks in reverse order so nested placeholders resolve cleanly.
    for idx in range(len(placeholders) - 1, -1, -1):
        text = text.replace(f"@@AGYPH{idx}@@", placeholders[idx])

    return text


def _open_fence_state(text: str) -> str | None:
    """Return the language string ('' for plain fence) if `text` ends inside an open ``` block, else None."""
    open_lang: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            if open_lang is None:
                open_lang = stripped[3:].strip()
            else:
                open_lang = None
    return open_lang


def split_markdown_smart(text: str, limit: int = SPLIT_TARGET_LEN) -> list[str]:
    """Split Markdown at natural boundaries (\n\n -> \n -> space -> hard cut) preserving ``` code fences."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit and len(md_to_tg_html(text)) <= MAX_TG_TEXT_LEN:
        return [text]

    chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= limit and len(md_to_tg_html(remaining)) <= MAX_TG_TEXT_LEN:
            chunks.append(remaining)
            break

        # Shrink window if HTML expansion would exceed Telegram's 4096 limit.
        max_cut = min(len(remaining), limit)
        while max_cut > 400 and len(md_to_tg_html(remaining[:max_cut])) > MAX_TG_TEXT_LEN - 32:
            max_cut = int(max_cut * 0.85)

        cut = -1
        for sep in ("\n\n", "\n", " "):
            pos = remaining.rfind(sep, 0, max_cut)
            if pos >= max_cut // 3:
                cut = pos + len(sep)
                break
        if cut <= 0:
            cut = max_cut

        piece = remaining[:cut].rstrip()
        rest = remaining[cut:].lstrip("\n")

        open_lang = _open_fence_state(piece)
        if open_lang is not None and rest:
            piece = f"{piece}\n```"
            rest = f"```{open_lang}\n{rest}"

        chunks.append(piece)
        remaining = rest

    return [c for c in chunks if c.strip()]


def send_tg_chunk(
    chat_id: int,
    md_text: str,
    thread_id: int | None = None,
    use_html: bool = True,
    reply_markup: dict | None = None,
    reply_to_message_id: int | None = None,
) -> int | None:
    payload: dict = {
        "chat_id": chat_id,
        "disable_web_page_preview": True,
    }
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
        payload["allow_sending_without_reply"] = True

    if use_html:
        payload["text"] = md_to_tg_html(md_text)
        payload["parse_mode"] = "HTML"
    else:
        payload["text"] = md_text[:MAX_TG_TEXT_LEN]

    try:
        resp = tg_call("sendMessage", payload, timeout=15)
        return resp.get("result", {}).get("message_id")
    except urllib.error.HTTPError as exc:
        if use_html and exc.code == 400:
            log(f"HTML sendMessage failed ({exc.reason}), falling back to plain text")
            return send_tg_chunk(
                chat_id,
                md_text,
                thread_id=thread_id,
                use_html=False,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )
        log(f"sendMessage failed ({exc.code}): {exc.reason}")
        return None
    except Exception as exc:
        log(f"sendMessage error: {exc}")
        return None


def edit_tg_chunk(
    chat_id: int,
    message_id: int,
    md_text: str,
    use_html: bool = True,
    reply_markup: dict | None = None,
) -> bool:
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if use_html:
        payload["text"] = md_to_tg_html(md_text)
        payload["parse_mode"] = "HTML"
    else:
        payload["text"] = md_text[:MAX_TG_TEXT_LEN]

    try:
        tg_call("editMessageText", payload, timeout=15)
        return True
    except urllib.error.HTTPError as exc:
        err_text = exc.reason or ""
        if exc.code == 400 and "message is not modified" in err_text.lower():
            return True
        if use_html and exc.code == 400:
            log(f"HTML editMessageText failed ({err_text}), falling back to plain text")
            return edit_tg_chunk(
                chat_id, message_id, md_text, use_html=False, reply_markup=reply_markup
            )
        log(f"editMessageText failed ({exc.code}): {err_text}")
        return False
    except Exception as exc:
        log(f"editMessageText error: {exc}")
        return False


def send_tg_message(
    chat_id: int,
    text: str,
    thread_id: int | None = None,
    reply_to_message_id: int | None = None,
) -> list[int]:
    ids: list[int] = []
    for idx, chunk in enumerate(split_markdown_smart(text)):
        mid = send_tg_chunk(
            chat_id,
            chunk,
            thread_id=thread_id,
            use_html=True,
            reply_to_message_id=reply_to_message_id if idx == 0 else None,
        )
        if mid is not None:
            ids.append(mid)
    return ids


def send_typing(chat_id: int, thread_id: int | None = None) -> None:
    payload: dict = {"chat_id": chat_id, "action": "typing"}
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    try:
        tg_call("sendChatAction", payload, timeout=5)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Files (Incoming & Outgoing)
# ---------------------------------------------------------------------------

def send_tg_file(
    chat_id: int,
    file_path: Path,
    thread_id: int | None = None,
    caption: str | None = None,
    parse_mode: str | None = None,
    reply_to_message_id: int | None = None,
    show_caption_above_media: bool = False,
) -> int | bool | None:
    if not file_path.is_file():
        return None
    size = file_path.stat().st_size
    if size == 0 or size > MAX_TG_FILE_BYTES:
        log(f"Skipping file {file_path} (size={size})")
        return None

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
    if reply_to_message_id is not None:
        fields["reply_to_message_id"] = str(reply_to_message_id)
    if caption:
        fields["caption"] = caption[:1024]
    if parse_mode:
        fields["parse_mode"] = parse_mode
    if show_caption_above_media and method == "sendPhoto":
        fields["show_caption_above_media"] = "true"
    try:
        resp = tg_upload(method, fields, field, file_path)
        log(f"Sent file {file_path.name} to chat {chat_id} via {method}")
        return resp.get("result", {}).get("message_id") or True
    except urllib.error.HTTPError as exc:
        if parse_mode and exc.code == 400:
            fields.pop("parse_mode", None)
            if caption:
                fields["caption"] = caption[:1024]
            try:
                resp = tg_upload(method, fields, field, file_path)
                return resp.get("result", {}).get("message_id") or True
            except Exception as retry_exc:
                log(f"Fallback plain-caption file send failed for {file_path}: {retry_exc}")
                return None
        log(f"Failed to send file {file_path} via {method} ({exc.code}): {exc.reason}")
        if method in ("sendPhoto", "sendVoice"):
            try:
                resp = tg_upload("sendDocument", fields, "document", file_path)
                log(f"Sent file {file_path.name} to chat {chat_id} via fallback sendDocument")
                return resp.get("result", {}).get("message_id") or True
            except Exception as doc_exc:
                log(f"Fallback sendDocument failed for {file_path}: {doc_exc}")
        return None
    except Exception as exc:
        log(f"Failed to send file {file_path} via {method}: {exc}")
        if method in ("sendPhoto", "sendVoice"):
            try:
                resp = tg_upload("sendDocument", fields, "document", file_path)
                return resp.get("result", {}).get("message_id") or True
            except Exception as doc_exc:
                log(f"Fallback sendDocument failed for {file_path}: {doc_exc}")
        return None


def send_tg_files_attached(
    turn: dict,
    chat_id: int,
    md_text: str,
    candidate_paths: list[Path],
    thread_id: int | None = None,
    existing_msg_ids: list[int] | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    """Send message and attach any new/modified files directly to it (caption or reply/media group)."""
    sent_files = turn.setdefault("sent_files", {})
    pending: list[tuple[Path, float]] = []
    for fpath in candidate_paths:
        if not fpath.is_file():
            continue
        size = fpath.stat().st_size
        if size == 0 or size > MAX_TG_FILE_BYTES:
            continue
        mtime = fpath.stat().st_mtime
        if sent_files.get(fpath) != mtime:
            pending.append((fpath, mtime))

    # Case 1: No files to attach -> just send text if not already sent.
    if not pending:
        if existing_msg_ids is None:
            send_tg_message(
                chat_id, md_text, thread_id=thread_id, reply_to_message_id=reply_to_message_id
            )
        return

    # Case 2: Non-streamed message + 1 file + fits in 1024-char caption -> single combined message!
    if existing_msg_ids is None and len(pending) == 1:
        html_caption = md_to_tg_html(md_text)
        if len(html_caption) <= 1024:
            fpath, mtime = pending[0]
            if send_tg_file(
                chat_id,
                fpath,
                thread_id=thread_id,
                caption=html_caption,
                parse_mode="HTML",
                reply_to_message_id=reply_to_message_id,
            ):
                sent_files[fpath] = mtime
                return

    # Case 3: Send text first (if not already streamed), then attach files via reply_to_message_id.
    msg_ids = existing_msg_ids if existing_msg_ids is not None else send_tg_message(
        chat_id, md_text, thread_id=thread_id, reply_to_message_id=reply_to_message_id
    )
    reply_to = msg_ids[-1] if msg_ids else None

    has_voice = any(fp.suffix.lower() in VOICE_EXTS for fp, _ in pending)
    if len(pending) >= 2 and not has_voice:
        media_items = []
        upload_files: list[tuple[str, Path]] = []
        for idx, (fpath, _) in enumerate(pending[:10]):
            field_name = f"file{idx}"
            media_items.append({"type": "document", "media": f"attach://{field_name}"})
            upload_files.append((field_name, fpath))
        fields: dict[str, str] = {
            "chat_id": str(chat_id),
            "media": json.dumps(media_items),
        }
        if thread_id is not None:
            fields["message_thread_id"] = str(thread_id)
        if reply_to is not None:
            fields["reply_to_message_id"] = str(reply_to)
        try:
            tg_upload_group(fields, upload_files)
            for fpath, mtime in pending[:10]:
                sent_files[fpath] = mtime
            log(f"Sent media group ({len(upload_files)} files) to chat {chat_id}")
            return
        except Exception as exc:
            log(f"sendMediaGroup failed ({exc}), falling back to individual replies")

    for fpath, mtime in pending:
        if send_tg_file(chat_id, fpath, thread_id=thread_id, reply_to_message_id=reply_to):
            sent_files[fpath] = mtime


MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")


def _resolve_local_image(raw_url: str) -> Path | None:
    clean = raw_url.strip()
    if clean.startswith("file://"):
        clean = clean[7:]
    clean = urllib.parse.unquote(clean.split("#", 1)[0])
    if os.name == "nt" and len(clean) >= 3 and clean[0] == "/" and clean[2] == ":":
        clean = clean[1:]
    if not clean or clean.startswith(("http://", "https://")):
        return None
    p = Path(clean)
    if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
        size = p.stat().st_size
        if 0 < size <= MAX_TG_FILE_BYTES:
            return p
    return None


def _split_markdown_by_images(md_text: str) -> list[tuple]:
    """Split markdown into ordered ('text', str) and ('image', Path, alt) segments."""
    segments: list[tuple] = []
    pos = 0
    for m in MD_IMAGE_RE.finditer(md_text):
        img_path = _resolve_local_image(m.group(2))
        if not img_path:
            continue
        before = md_text[pos : m.start()].strip()
        if before:
            segments.append(("text", before))
        segments.append(("image", img_path, m.group(1).strip()))
        pos = m.end()
    tail = md_text[pos:].strip()
    if tail:
        segments.append(("text", tail))
    return segments


def _send_interleaved_content(
    turn: dict,
    chat_id: int,
    md_text: str,
    segments: list[tuple],
    thread_id: int | None = None,
    reply_to_message_id: int | None = None,
) -> list[int]:
    """Send interleaved text and inline images in exact markdown order."""
    # Remove any temporary streaming text bubbles before sending interleaved messages.
    for slot in turn.get("msg_slots", []):
        mid = slot.get("msg_id")
        if mid:
            try:
                tg_call("deleteMessage", {"chat_id": chat_id, "message_id": mid}, timeout=10)
            except Exception:
                pass
    turn["msg_slots"] = []

    sent_files = turn.setdefault("sent_files", {})
    sent_ids: list[int] = []
    i = 0
    while i < len(segments):
        seg = segments[i]
        cur_reply = reply_to_message_id if not sent_ids else None
        if seg[0] == "text":
            text_md = seg[1]
            if i + 1 < len(segments) and segments[i + 1][0] == "image":
                _, img_path, _ = segments[i + 1]
                html_cap = md_to_tg_html(text_md)
                if html_cap and len(html_cap) <= 1024:
                    res = send_tg_file(
                        chat_id,
                        img_path,
                        thread_id=thread_id,
                        caption=html_cap,
                        parse_mode="HTML",
                        reply_to_message_id=cur_reply,
                        show_caption_above_media=True,
                    )
                    if res:
                        if isinstance(res, int) and not isinstance(res, bool):
                            sent_ids.append(res)
                        sent_files[img_path] = img_path.stat().st_mtime
                        i += 2
                        continue
            mids = send_tg_message(
                chat_id, text_md, thread_id=thread_id, reply_to_message_id=cur_reply
            )
            sent_ids.extend(mids)
            i += 1
        else:
            _, img_path, alt = seg
            cap = md_to_tg_html(alt) if alt else None
            res = send_tg_file(
                chat_id,
                img_path,
                thread_id=thread_id,
                caption=cap[:1024] if cap else None,
                parse_mode="HTML" if cap else None,
                reply_to_message_id=cur_reply,
            )
            if res:
                if isinstance(res, int) and not isinstance(res, bool):
                    sent_ids.append(res)
                sent_files[img_path] = img_path.stat().st_mtime
            i += 1
    return sent_ids


def extract_file_paths(markdown_text: str) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for raw_path in FILE_URI_RE.findall(markdown_text):
        clean = urllib.parse.unquote(raw_path.split("#", 1)[0])
        p = Path(clean)
        if p.suffix.lower() in MEDIA_EXTS and p.is_file() and p not in seen:
            seen.add(p)
            result.append(p)
    return result


def download_tg_file(file_id: str, suggested_name: str) -> Path | None:
    try:
        info = tg_call("getFile", {"file_id": file_id}, timeout=20)
        if not info.get("ok"):
            return None
        remote_path = info["result"]["file_path"]
        ext = Path(remote_path).suffix
        base_name = Path(suggested_name).name or f"file{ext}"
        if not Path(base_name).suffix and ext:
            base_name += ext
        safe_name = re.sub(r"[^a-zA-Z0-9._\-]", "_", base_name)
        local_path = INBOX_DIR / f"{int(time.time())}_{safe_name}"

        url = f"{FILE_BASE}/{remote_path}"
        with urllib.request.urlopen(url, timeout=60) as resp:
            local_path.write_bytes(resp.read())
        log(f"Downloaded incoming Telegram file to {local_path}")
        return local_path
    except Exception as exc:
        log(f"Failed to download Telegram file {file_id}: {exc}")
        return None


def extract_incoming_media(message: dict) -> tuple[str | None, str]:
    if "document" in message:
        doc = message["document"]
        return doc.get("file_id"), doc.get("file_name") or "document"
    if "photo" in message and message["photo"]:
        photo = message["photo"][-1]
        return photo.get("file_id"), "photo.jpg"
    if "audio" in message:
        aud = message["audio"]
        return aud.get("file_id"), aud.get("file_name") or "audio.mp3"
    if "voice" in message:
        return message["voice"].get("file_id"), "voice.ogg"
    if "video" in message:
        vid = message["video"]
        return vid.get("file_id"), vid.get("file_name") or "video.mp4"
    return None, ""


# ---------------------------------------------------------------------------
# 5.3 Streaming & 5.4 Tool-Call Progress Watcher
# ---------------------------------------------------------------------------

def sync_live_chunks(
    turn: dict,
    chat_id: int,
    thread_id: int | None,
    md_text: str,
    final: bool = False,
    reply_to_message_id: int | None = None,
) -> None:
    """Stream `md_text` into Telegram messages, creating new messages on >4096 overflow."""
    chunks = split_markdown_smart(md_text)
    if not chunks:
        return

    msg_slots: list[dict] = turn.setdefault("msg_slots", [])
    now = time.monotonic()

    if not final and (now - turn.get("last_edit_at", 0.0)) < STREAM_EDIT_INTERVAL:
        return

    changed = False
    for idx, chunk in enumerate(chunks):
        if idx < len(msg_slots):
            slot = msg_slots[idx]
            if slot["text"] != chunk:
                if edit_tg_chunk(chat_id, slot["msg_id"], chunk, use_html=True):
                    slot["text"] = chunk
                    changed = True
        else:
            msg_id = send_tg_chunk(
                chat_id,
                chunk,
                thread_id=thread_id,
                use_html=True,
                reply_to_message_id=reply_to_message_id if idx == 0 else None,
            )
            if msg_id is not None:
                msg_slots.append({"msg_id": msg_id, "text": chunk})
                changed = True

    if changed:
        turn["last_edit_at"] = time.monotonic()


STEP_ICONS = {
    "done": "✓",
    "in_progress": "›",
    "pending": "○",
    "failed": "!",
    "skipped": "-",
}


def _parse_tc_args(tc: dict) -> dict:
    args = tc.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return {}
    return args if isinstance(args, dict) else {}


def format_plan_message(steps: list[dict], focus: str, elapsed_sec: int = 0) -> str:
    done_count = sum(1 for s in steps if s.get("status") == "done")
    total = len(steps)
    header = (
        f"**Worked for {elapsed_sec}s** ({done_count}/{total} steps)"
        if total
        else f"**Worked for {elapsed_sec}s**"
    )
    lines: list[str] = [header]
    all_done = bool(steps) and done_count == total
    if focus and not all_done:
        lines.append(f"*{focus}*")
    if steps:
        lines.append("")
        for idx, step in enumerate(steps, 1):
            st = step.get("status", "pending")
            icon = STEP_ICONS.get(st, "•")
            title = step.get("title") or ""
            lines.append(f"{icon} {idx}. {title}")
    return "\n".join(lines)


def format_subagents_message(subagents: list[dict]) -> str:
    done_count = sum(1 for s in subagents if s.get("status") == "done")
    total = len(subagents)
    lines: list[str] = [f"**Subagents** ({done_count}/{total} done)", ""]
    for idx, sa in enumerate(subagents, 1):
        st = sa.get("status", "running")
        icon = {"done": "✓", "running": "›", "error": "!"}.get(st, "›")
        role = sa.get("role") or "Subagent"
        lines.append(f"{icon} {idx}. {role}")
    return "\n".join(lines)


def _compute_edit_diff_counts(args: dict) -> tuple[int, int]:
    """Compute git-style (+added, -removed) line counts from edit_file args."""
    pairs: list[tuple[str, str]] = []
    if isinstance(args.get("Edits"), list):
        for item in args["Edits"]:
            if isinstance(item, dict):
                pairs.append((item.get("Target") or "", item.get("Replacement") or ""))
    elif "Target" in args or "Replacement" in args:
        pairs.append((args.get("Target") or "", args.get("Replacement") or ""))

    added = 0
    removed = 0
    for target, repl in pairs:
        t_lines = target.splitlines()
        r_lines = repl.splitlines()
        sm = difflib.SequenceMatcher(None, t_lines, r_lines)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "replace":
                removed += i2 - i1
                added += j2 - j1
            elif tag == "delete":
                removed += i2 - i1
            elif tag == "insert":
                added += j2 - j1
    return added, removed


def format_tool_call_detail(tc: dict) -> str:
    name = tc.get("name") or "tool"
    args = _parse_tc_args(tc)

    if name == "write_file":
        fpath = args.get("Path") or ""
        fname = Path(fpath).name if fpath else "file"
        n_lines = len((args.get("Content") or "").splitlines())
        if n_lines:
            return f"Created `{fname}` `+{n_lines}` `-0`"
        return f"Created `{fname}`"

    if name == "edit_file":
        fpath = args.get("Path") or ""
        fname = Path(fpath).name if fpath else "file"
        added, removed = _compute_edit_diff_counts(args)
        if added or removed:
            return f"Edited `{fname}` `+{added}` `-{removed}`"
        return f"Edited `{fname}`"

    if name == "read_file":
        fpath = args.get("Path") or ""
        fname = Path(fpath).name if fpath else "file"
        start = args.get("StartLine")
        end = args.get("EndLine")
        if start and end:
            return f"Analyzed `{fname}` `#L{start}-{end}`"
        if start:
            return f"Analyzed `{fname}` `#L{start}+`"
        return f"Analyzed `{fname}`"

    if name == "run_command":
        cmd = re.sub(r"\s+", " ", (args.get("CommandLine") or "").strip())
        summary = (args.get("toolSummary") or "").strip()
        if summary:
            summary = summary[0].lower() + summary[1:]
        if len(cmd) > 100:
            cmd = cmd[:97] + "..."
        if summary and cmd:
            return f"Ran {summary}\n`$ {cmd}`"
        return f"Ran `$ {cmd or summary or 'command'}`"

    if name == "search_web":
        q = (args.get("query") or "").strip()
        return f"Searched `{q}`" if q else "Web search"

    if name == "invoke_subagent":
        role = (args.get("Role") or args.get("TypeName") or "").strip()
        return f"Subagent `{role}`" if role else "Subagent"

    return f"Tool `{name}`"


def _parse_system_agent_message(content: str) -> tuple[str, str] | None:
    """Extract (sender, body) from a subagent/system message if present."""
    if "[Message]" in content and "sender=" in content:
        sender_m = re.search(r"sender=([^\s\]]+)", content)
        body_m = re.search(r"content=([\s\S]*?)(?:</SYSTEM_MESSAGE>|$)", content)
        sender = sender_m.group(1) if sender_m else "subagent"
        body = body_m.group(1).strip() if body_m else content
        return sender, body
    if content.startswith("Message from "):
        first_line, _, rest = content.partition("\n")
        sender = first_line[len("Message from ") :].rstrip(":").strip()
        return sender or "subagent", rest.strip() or content
    return None


def _sync_subagents_box(
    turn: dict, chat_id: int, thread_id: int | None, reply_to_message_id: int | None = None
) -> None:
    subagents = turn.get("subagents") or []
    if not subagents:
        return
    md = format_subagents_message(subagents)
    if md == turn.get("subagent_rendered"):
        return
    if turn.get("subagent_msg_id"):
        if edit_tg_chunk(chat_id, turn["subagent_msg_id"], md, use_html=True):
            turn["subagent_rendered"] = md
    else:
        mid = send_tg_chunk(
            chat_id,
            md,
            thread_id=thread_id,
            use_html=True,
            reply_to_message_id=reply_to_message_id,
        )
        if mid is not None:
            turn["subagent_msg_id"] = mid
            turn["subagent_rendered"] = md


def _append_capped_id(ids_list: list[int], mid: int, limit: int = 50) -> None:
    if not ids_list or ids_list[-1] != mid:
        ids_list.append(mid)
        if len(ids_list) > limit:
            del ids_list[:-limit]


def process_session_transcript(session_key: str, info: dict, state: dict) -> None:
    conv_id = info.get("conversation_id")
    if not conv_id:
        return
    transcript_path = (
        BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    if not transcript_path.exists():
        return

    chat_id = int(info["chat_id"])
    thread_id = info.get("thread_id")
    last_step = info.get("last_step", -1)
    verbose = bool(info.get("verbose", False))
    reply_to_id = info.get("reply_to_msg_id")

    turn = live_turns.setdefault(
        session_key,
        {
            "active": False,
            "started_at": 0.0,
            "typing_at": 0.0,
            "msg_slots": [],
            "last_edit_at": 0.0,
            "reported_tool_steps": set(),
            "reported_content_steps": set(),
            "sent_files": {},
            "plan_msg_id": None,
            "plan_steps": [],
            "plan_focus": "",
            "plan_rendered": "",
            "subagents": [],
            "subagent_msg_id": None,
            "subagent_rendered": "",
            "changed_files": {},
        },
    )

    entries: list[dict] = []
    with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            step_idx = entry.get("step_index")
            if isinstance(step_idx, int) and step_idx > last_step:
                entries.append(entry)

    if not entries:
        if turn.get("active") and (time.monotonic() - turn.get("typing_at", 0.0)) >= TYPING_INTERVAL:
            send_typing(chat_id, thread_id)
            turn["typing_at"] = time.monotonic()
        return

    max_done_step = last_step
    latest_streaming_text = ""
    has_active_work = turn.get("active", False)
    new_bot_msg_ids: list[int] = []

    for entry in entries:
        step_idx = entry["step_index"]
        source = entry.get("source")
        etype = entry.get("type")
        status = entry.get("status")
        tool_calls = entry.get("tool_calls") or []
        content = _clean_content(entry.get("content"))

        if source == "USER_EXPLICIT" and etype == "USER_INPUT":
            has_active_work = True
            # New user turn: reset plan/subagent trackers if this is a fresh USER_INPUT step.
            if step_idx not in turn["reported_content_steps"]:
                turn["reported_content_steps"].add(step_idx)
                turn["started_at"] = time.monotonic()
                turn["plan_msg_id"] = None
                turn["plan_steps"] = []
                turn["plan_focus"] = ""
                turn["plan_rendered"] = ""
                turn["subagents"] = []
                turn["subagent_msg_id"] = None
                turn["subagent_rendered"] = ""
                turn["changed_files"] = {}
            if status == "DONE" and step_idx > max_done_step:
                max_done_step = step_idx
            continue

        if source != "MODEL":
            parsed_sa = _parse_system_agent_message(content)
            if parsed_sa:
                has_active_work = True
                sender, sa_body = parsed_sa
                matched_role = sender
                subagents = turn.get("subagents", [])
                target_sa = next(
                    (sa for sa in subagents if sa.get("conv_id") and sa["conv_id"] == sender),
                    None,
                )
                if target_sa is None:
                    target_sa = next(
                        (sa for sa in subagents if sa.get("status") == "running"),
                        None,
                    )
                if target_sa is not None:
                    target_sa["status"] = "error" if "error" in sa_body.lower()[:80] else "done"
                    matched_role = target_sa.get("role") or sender
                _sync_subagents_box(turn, chat_id, thread_id, reply_to_message_id=reply_to_id)
                if verbose:
                    preview = sa_body[:1500] + ("..." if len(sa_body) > 1500 else "")
                    send_tg_message(
                        chat_id,
                        f"**Message from {matched_role}:**\n{preview}",
                        thread_id=thread_id,
                        reply_to_message_id=reply_to_id,
                    )
            if status == "DONE" and step_idx > max_done_step:
                max_done_step = step_idx
            continue

        if source == "MODEL" and etype == "GENERIC" and status == "ERROR":
            if verbose:
                err_msg = content[:300] if content else "Execution error"
                send_tg_message(chat_id, f"**Tool error:**\n```\n{err_msg}\n```", thread_id=thread_id)
            if step_idx > max_done_step:
                max_done_step = step_idx
            continue

        if source == "MODEL" and etype == "GENERIC" and status == "DONE":
            # Attach launched subagent conversationId if present in tool result.
            if "conversationId" in content or "Subagent" in content:
                sa_uuid = UUID_RE.search(content)
                if sa_uuid:
                    for sa in turn.get("subagents", []):
                        if sa.get("status") == "running" and not sa.get("conv_id"):
                            sa["conv_id"] = sa_uuid.group(0)
                            break
            if verbose and "Command exited with code " in content:
                out_match = re.search(r"Command output:\s*\n([\s\S]*)$", content)
                code_match = re.search(r"Command exited with code (-?\d+)", content)
                exit_code = code_match.group(1) if code_match else "0"
                cmd_out = (out_match.group(1).strip() if out_match else "").replace("\r\n", "\n")
                if len(cmd_out) > 1500:
                    cmd_out = cmd_out[:1497] + "..."
                if cmd_out:
                    prefix = f"Exit code {exit_code}\n" if exit_code != "0" else ""
                    send_tg_message(chat_id, f"{prefix}```\n{cmd_out}\n```", thread_id=thread_id)
                elif exit_code != "0":
                    send_tg_message(chat_id, f"Exit code {exit_code}", thread_id=thread_id)
            if step_idx > max_done_step:
                max_done_step = step_idx
            continue

        if source == "MODEL" and etype == "PLANNER_RESPONSE":
            if tool_calls:
                has_active_work = True
                # Model always generates `content` before emitting `tool_calls`.
                if content and step_idx not in turn["reported_content_steps"]:
                    inline_segs = _split_markdown_by_images(content)
                    if any(s[0] == "image" for s in inline_segs):
                        _send_interleaved_content(
                            turn,
                            chat_id,
                            content,
                            inline_segs,
                            thread_id=thread_id,
                            reply_to_message_id=reply_to_id,
                        )
                    else:
                        send_tg_message(
                            chat_id,
                            content,
                            thread_id=thread_id,
                            reply_to_message_id=reply_to_id,
                        )
                    turn["reported_content_steps"].add(step_idx)

                if step_idx not in turn["reported_tool_steps"]:
                    action_lines: list[str] = []
                    plan_updated = False
                    subagents_updated = False
                    for tc in tool_calls:
                        tname = tc.get("name")
                        if tname == "update_steps":
                            steps = _parse_tc_args(tc).get("steps")
                            if isinstance(steps, list):
                                turn["plan_steps"] = steps
                                plan_updated = True
                        elif tname == "update_focus":
                            focus = _parse_tc_args(tc).get("focus")
                            if isinstance(focus, str):
                                turn["plan_focus"] = focus
                                plan_updated = True
                        elif tname == "invoke_subagent":
                            tc_args = _parse_tc_args(tc)
                            role = (tc_args.get("Role") or tc_args.get("TypeName") or "Subagent").strip()
                            turn.setdefault("subagents", []).append(
                                {"role": role, "status": "running", "conv_id": None}
                            )
                            subagents_updated = True
                        else:
                            if tname == "write_file":
                                tc_args = _parse_tc_args(tc)
                                fp = tc_args.get("Path") or ""
                                if fp:
                                    n_lines = len((tc_args.get("Content") or "").splitlines())
                                    entry_cf = turn.setdefault("changed_files", {}).setdefault(fp, [0, 0])
                                    entry_cf[0] += n_lines
                            elif tname == "edit_file":
                                tc_args = _parse_tc_args(tc)
                                fp = tc_args.get("Path") or ""
                                if fp:
                                    add_n, rem_n = _compute_edit_diff_counts(tc_args)
                                    entry_cf = turn.setdefault("changed_files", {}).setdefault(fp, [0, 0])
                                    entry_cf[0] += add_n
                                    entry_cf[1] += rem_n
                            action_lines.append(format_tool_call_detail(tc))

                    if plan_updated:
                        elapsed = int(max(0.0, time.monotonic() - (turn.get("started_at") or time.monotonic())))
                        plan_md = format_plan_message(
                            turn.get("plan_steps", []), turn.get("plan_focus", ""), elapsed_sec=elapsed
                        )
                        if plan_md and plan_md != turn.get("plan_rendered"):
                            if turn.get("plan_msg_id"):
                                if edit_tg_chunk(chat_id, turn["plan_msg_id"], plan_md, use_html=True):
                                    turn["plan_rendered"] = plan_md
                            else:
                                mid = send_tg_chunk(
                                    chat_id,
                                    plan_md,
                                    thread_id=thread_id,
                                    use_html=True,
                                    reply_to_message_id=reply_to_id,
                                )
                                if mid is not None:
                                    turn["plan_msg_id"] = mid
                                    turn["plan_rendered"] = plan_md

                    if subagents_updated:
                        _sync_subagents_box(turn, chat_id, thread_id, reply_to_message_id=reply_to_id)

                    if verbose:
                        for action_line in action_lines:
                            send_tg_message(
                                chat_id,
                                action_line,
                                thread_id=thread_id,
                                reply_to_message_id=reply_to_id,
                            )
                    turn["reported_tool_steps"].add(step_idx)

                if status == "DONE" and step_idx > max_done_step:
                    max_done_step = step_idx
            elif status == "DONE":
                # Finalize elapsed time on the Plan message if present.
                if turn.get("plan_msg_id"):
                    elapsed = int(max(0.0, time.monotonic() - (turn.get("started_at") or time.monotonic())))
                    final_plan = format_plan_message(
                        turn.get("plan_steps", []), turn.get("plan_focus", ""), elapsed_sec=elapsed
                    )
                    if final_plan != turn.get("plan_rendered"):
                        if edit_tg_chunk(chat_id, turn["plan_msg_id"], final_plan, use_html=True):
                            turn["plan_rendered"] = final_plan

                if content and content not in SILENT_TOKENS:
                    inline_segs = _split_markdown_by_images(content)
                    if any(s[0] == "image" for s in inline_segs):
                        final_msg_ids = _send_interleaved_content(
                            turn,
                            chat_id,
                            content,
                            inline_segs,
                            thread_id=thread_id,
                            reply_to_message_id=reply_to_id,
                        )
                    else:
                        sync_live_chunks(
                            turn,
                            chat_id,
                            thread_id,
                            content,
                            final=True,
                            reply_to_message_id=reply_to_id,
                        )
                        final_msg_ids = [s["msg_id"] for s in turn.get("msg_slots", []) if s.get("msg_id")]
                    new_bot_msg_ids.extend(final_msg_ids)
                turn["msg_slots"] = []
                # Keep plan_*, subagents*, and started_at alive across background subagent pauses;
                # they are reset on the next USER_INPUT.
                any_running_sa = any(
                    s.get("status") == "running" for s in turn.get("subagents", [])
                )
                if verbose and not any_running_sa and turn.get("changed_files"):
                    cf = turn["changed_files"]
                    n_files = len(cf)
                    total_add = sum(v[0] for v in cf.values())
                    total_rem = sum(v[1] for v in cf.values())
                    label = "file" if n_files == 1 else "files"
                    send_tg_message(
                        chat_id,
                        f"{n_files} {label} changed `+{total_add}` `-{total_rem}`",
                        thread_id=thread_id,
                    )
                    turn["changed_files"] = {}
                turn["active"] = any_running_sa
                has_active_work = any_running_sa
                if step_idx > max_done_step:
                    max_done_step = step_idx
            else:
                has_active_work = True
                if content and not _is_silent_or_prefix(content):
                    latest_streaming_text = content

    if has_active_work:
        turn["active"] = True
        if (time.monotonic() - turn.get("typing_at", 0.0)) >= TYPING_INTERVAL:
            send_typing(chat_id, thread_id)
            turn["typing_at"] = time.monotonic()

        if latest_streaming_text:
            sync_live_chunks(
                turn,
                chat_id,
                thread_id,
                latest_streaming_text,
                final=False,
                reply_to_message_id=reply_to_id,
            )

    if max_done_step > last_step or new_bot_msg_ids:
        with state_lock:
            if session_key in state["sessions"]:
                sess_entry = state["sessions"][session_key]
                if max_done_step > last_step:
                    sess_entry["last_step"] = max_done_step
                if new_bot_msg_ids:
                    bot_ids = sess_entry.setdefault("bot_msg_ids", [])
                    for mid in new_bot_msg_ids:
                        _append_capped_id(bot_ids, mid)
                save_state(state)
            elif session_key in btw_sessions and max_done_step > last_step:
                btw_sessions[session_key]["last_step"] = max_done_step

    if not turn.get("active") and session_key not in btw_sessions:
        next_item = None
        with queue_lock:
            q = pending_messages.get(session_key)
            if q:
                next_item = q.pop(0)
                if not q:
                    pending_messages.pop(session_key, None)
        if next_item:
            log(f"Dispatching queued message for session {session_key}")
            _dispatch_user_prompt(
                state=state,
                session_key=session_key,
                chat_id=next_item["chat_id"],
                thread_id=next_item["thread_id"],
                prompt=next_item["prompt"],
                msg_id=next_item["msg_id"],
                is_group=next_item["is_group"],
                preview_txt=next_item["preview_txt"],
            )


def watch_transcripts_and_outbox(state: dict) -> None:
    while True:
        try:
            with state_lock:
                sessions_snapshot = {
                    k: dict(v) for k, v in state.get("sessions", {}).items()
                }
                allowed_chats = list(state.get("allowed_chat_ids", []))

            for session_key, info in sessions_snapshot.items():
                process_session_transcript(session_key, info, state)

            with state_lock:
                btw_snapshot = {k: dict(v) for k, v in btw_sessions.items()}
            for btw_key, binfo in btw_snapshot.items():
                process_session_transcript(btw_key, binfo, state)
                with state_lock:
                    if btw_key in btw_sessions:
                        btw_sessions[btw_key]["last_step"] = binfo.get("last_step", -1)
                        turn_state = live_turns.get(btw_key)
                        if turn_state and not turn_state.get("active") and binfo.get("last_step", -1) >= 2:
                            btw_sessions.pop(btw_key, None)
                            live_turns.pop(btw_key, None)

            target_chat = allowed_chats[0] if allowed_chats else None
            if target_chat is not None:
                for item in sorted(OUTBOX_DIR.iterdir()):
                    if not item.is_file() or item.name.startswith("."):
                        continue
                    if send_tg_file(int(target_chat), item):
                        dest = OUTBOX_SENT_DIR / f"{int(time.time())}_{item.name}"
                        shutil.move(str(item), str(dest))
        except Exception as exc:
            log(f"Watcher error: {exc}")

        time.sleep(0.7)


# ---------------------------------------------------------------------------
# 5.1 Groups, Topics, Mention Gating & Allowlist
# ---------------------------------------------------------------------------

def extract_conversation_id(output: str) -> str | None:
    output = output.strip()
    if not output:
        return None
    try:
        parsed = json.loads(output)
        if isinstance(parsed, dict):
            for key in ("conversationId", "conversation_id", "cascadeId", "id"):
                val = parsed.get(key)
                if isinstance(val, str) and UUID_RE.fullmatch(val):
                    return val
    except Exception:
        pass
    match = UUID_RE.search(output)
    return match.group(0) if match else None


def run_agentapi(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [AGENTAPI_BIN, *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


def is_authorized(state: dict, chat_id: int, user_id: int | None, is_group: bool) -> bool:
    with state_lock:
        allowed_users = set(state.get("allowed_user_ids", [])) | ENV_ALLOWED_USERS
        allowed_chats = set(state.get("allowed_chat_ids", [])) | ENV_ALLOWED_CHATS

        # Auto-pair first private chat user if allowlist is completely empty.
        if not allowed_users and not allowed_chats and not is_group:
            if user_id is not None:
                state.setdefault("allowed_user_ids", []).append(user_id)
            state.setdefault("allowed_chat_ids", []).append(chat_id)
            state["home"] = {
                "chat_id": chat_id,
                "thread_id": None,
                "session_key": str(chat_id),
                "title": "DM",
            }
            save_state(state)
            log(f"Auto-paired private chat_id={chat_id}, user_id={user_id}")
            return True

        if user_id is not None and user_id in allowed_users:
            return True
        if chat_id in allowed_chats:
            return True
        return False


def passes_mention_gating(message: dict, raw_text: str) -> tuple[bool, str]:
    """Check group mention gating and strip @bot_username from the text."""
    bot_tag = f"@{BOT_USERNAME}".lower() if BOT_USERNAME else ""

    # 1. Reply to one of the bot's messages
    reply_msg = message.get("reply_to_message") or {}
    reply_from = reply_msg.get("from") or {}
    if BOT_ID is not None and reply_from.get("id") == BOT_ID:
        cleaned = re.sub(rf"(?i){re.escape(bot_tag)}", "", raw_text).strip() if bot_tag else raw_text
        return True, cleaned or raw_text

    # 2. Direct @bot_username mention or /cmd@bot_username
    if bot_tag and bot_tag in raw_text.lower():
        cleaned = re.sub(rf"(?i){re.escape(bot_tag)}", "", raw_text).strip()
        return True, cleaned

    return False, raw_text


MODEL_CHOICES = [
    ("default", "Default"),
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
    ("gemini-4-hydrogen-tiered", "Hydrogen Tiered"),
    ("gemini-3.8-flash-tiered", "Gemini 3.8 Flash"),
    ("gemini-3.5-flash-lite", "Gemini 3.5 Lite"),
    ("pro", "Pro (tier)"),
    ("flash", "Flash (tier)"),
    ("flash_lite", "Flash Lite (tier)"),
]
THINKING_CHOICES = [
    ("default", "Default"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
    ("xhigh", "Extra High"),
]


def _model_display_name(model_id: str | None) -> str:
    if not model_id:
        return "Default"
    for mid, label in MODEL_CHOICES:
        if mid == model_id:
            return label
    return model_id


def _thinking_display_name(thinking_id: str | None) -> str:
    if not thinking_id:
        return "Default"
    for tid, label in THINKING_CHOICES:
        if tid == thinking_id:
            return label
    return thinking_id


def _build_model_keyboard(
    current_model: str | None,
    prefix: str = "model:",
    back_cb: str | None = None,
) -> dict:
    active = current_model or "default"
    buttons = [
        {
            "text": f"✓ {label}" if mid == active else label,
            "callback_data": f"{prefix}{mid}",
        }
        for mid, label in MODEL_CHOICES
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    if back_cb:
        rows.append([{"text": "« Back", "callback_data": back_cb}])
    return {"inline_keyboard": rows}


def _build_thinking_keyboard(
    current_thinking: str | None,
    prefix: str = "thinking:",
    back_cb: str | None = None,
) -> dict:
    active = current_thinking or "default"
    buttons = [
        {
            "text": f"✓ {label}" if tid == active else label,
            "callback_data": f"{prefix}{tid}",
        }
        for tid, label in THINKING_CHOICES
    ]
    rows = [buttons[:2], buttons[2:]]
    if back_cb:
        rows.append([{"text": "« Back", "callback_data": back_cb}])
    return {"inline_keyboard": rows}


def _get_transcript_max_step(conv_id: str) -> int:
    tpath = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    if not tpath.exists():
        return -1
    max_step = -1
    try:
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    s = json.loads(line).get("step_index")
                    if isinstance(s, int) and s > max_step:
                        max_step = s
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass
    return max_step


PROJECTS_DIR = Path.home() / ".gemini/config/projects"


def _default_sidecar_project_id() -> str | None:
    env_pid = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if env_pid and env_pid != "outside-of-project":
        return env_pid
    if PROJECTS_DIR.exists():
        for pfile in PROJECTS_DIR.glob("*.json"):
            try:
                pdata = json.loads(pfile.read_text(encoding="utf-8"))
                if (pdata.get("sidecar") or {}).get("sidecarId") == "telegram-bot/telegram-bot":
                    return pdata.get("id")
            except Exception:
                continue
    return None


def _resolve_session_project(sess: dict) -> str:
    return sess.get("project_id") or _default_sidecar_project_id() or "outside-of-project"


def _load_workspace_projects() -> list[tuple[str, str]]:
    """Return [('outside-of-project', 'No Project'), (pid, pname), ...] including our sidecar project."""
    default_pid = _default_sidecar_project_id()
    projs: list[tuple[str, str]] = []
    if PROJECTS_DIR.exists():
        for pfile in PROJECTS_DIR.glob("*.json"):
            try:
                pdata = json.loads(pfile.read_text(encoding="utf-8"))
                pid = pdata.get("id")
                pname = pdata.get("name")
                if not pid or not pname:
                    continue
                if "sidecar" in pdata and pid != default_pid:
                    continue
                projs.append((pid, pname))
            except Exception:
                continue
    projs.sort(key=lambda x: x[1].lower())
    return [("outside-of-project", "No Project"), *projs]


def _project_display_name(project_id: str | None) -> str:
    if not project_id or project_id == "outside-of-project":
        return "No Project"
    return _load_project_names().get(project_id, project_id[:8])


def _build_new_project_keyboard(current_project: str | None) -> dict:
    active = current_project or _default_sidecar_project_id() or "outside-of-project"
    rows = [
        [
            {
                "text": f"✓ {pname}" if pid == active else pname,
                "callback_data": f"newcfg:setproj:{pid}",
            }
        ]
        for pid, pname in _load_workspace_projects()
    ]
    rows.append([{"text": "« Back", "callback_data": "newcfg:menu"}])
    return {"inline_keyboard": rows}


def _render_new_greeting(greeting: str, sess: dict) -> tuple[str, dict]:
    proj_label = _project_display_name(_resolve_session_project(sess))
    model_label = _model_display_name(sess.get("model"))
    thinking_label = _thinking_display_name(sess.get("thinking"))
    text = (
        f"{greeting}\n\n"
        f"📁 **Project:** `{proj_label}`\n"
        f"🧠 **Model:** `{model_label}` · 💭 **Thinking:** `{thinking_label}`"
    )
    rows: list[list[dict]] = []
    if not sess.get("conversation_id"):
        rows.append([{"text": f"📁 Project: {proj_label}", "callback_data": "newcfg:proj"}])
    rows.append(
        [
            {"text": f"🧠 {model_label}", "callback_data": "newcfg:model"},
            {"text": f"💭 {thinking_label}", "callback_data": "newcfg:thinking"},
        ]
    )
    return text, {"inline_keyboard": rows}


def _ls_rpc(method: str, payload: dict, timeout: int = 10) -> tuple[dict | None, str]:
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        return None, "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set"
    try:
        req = urllib.request.Request(
            f"http://{ls_addr}/product.v1.ConversationService/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), ""
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return None, f"HTTP {exc.code}: {err_body or exc.reason}"
    except Exception as exc:
        return None, str(exc)


def _create_antigravity_conversation(
    prompt: str,
    model: str | None = None,
    project_id: str | None = None,
) -> tuple[str | None, str]:
    """Create a conversation via ConversationService RPC (supports projectId), with agentapi fallback."""
    payload: dict = {"prompt": [{"text": prompt}]}
    if model:
        payload["model"] = model
    if project_id and project_id != "outside-of-project":
        payload["projectId"] = project_id
    data, rpc_err = _ls_rpc("CreateConversation", payload, timeout=15)
    if data:
        cid = (data.get("conversation") or {}).get("id")
        if cid:
            return cid, ""
    elif rpc_err:
        log(f"CreateConversation RPC failed ({rpc_err}), falling back to agentapi")

    cmd_args = ["new-conversation"]
    if model:
        cmd_args.append(f"--model={model}")
    cmd_args.extend(["--", prompt])
    rc, out, err = run_agentapi(cmd_args)
    if rc != 0:
        return None, f"Failed `agentapi new-conversation` (code {rc}):\n```\n{err or out}\n```"
    cid = extract_conversation_id(out)
    if not cid:
        return None, f"Failed to extract `conversation_id` from response:\n```\n{out}\n```"
    return cid, ""


def _load_project_names() -> dict[str, str]:
    names: dict[str, str] = {"outside-of-project": "No Project"}
    if not PROJECTS_DIR.exists():
        return names
    for pfile in PROJECTS_DIR.glob("*.json"):
        try:
            pdata = json.loads(pfile.read_text(encoding="utf-8"))
            pid = pdata.get("id")
            pname = pdata.get("name")
            if pid and pname:
                names[pid] = pname
        except Exception:
            continue
    return names


def _fetch_conv_project_id(conv_id: str) -> str:
    if conv_id in conv_project_cache:
        return conv_project_cache[conv_id]
    rc, out, _ = run_agentapi(["get-conversation-metadata", conv_id])
    pid = "outside-of-project"
    if rc == 0 and out.strip():
        try:
            meta = json.loads(out)
            pid = (
                meta.get("response", {})
                .get("conversationMetadata", {})
                .get("metadata", {})
                .get("projectId")
                or "outside-of-project"
            )
        except Exception:
            pass
    conv_project_cache[conv_id] = pid
    return pid


def _extract_transcript_title(cid: str) -> str:
    """Extract a short fallback title from the first USER_EXPLICIT message in transcript."""
    tpath = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    if not tpath.exists():
        return ""
    try:
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(8):
                line = fh.readline()
                if not line:
                    break
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("source") == "USER_EXPLICIT" and e.get("type") == "USER_INPUT":
                    raw_c = e.get("content") or ""
                    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw_c)
                    title = (m.group(1) if m else raw_c).strip()
                    title = re.sub(r"^\[Telegram Message\]\s*", "", title).strip()
                    if title:
                        return re.sub(r"\s+", " ", title)[:80]
                    break
    except Exception:
        pass
    return ""


def _list_antigravity_conversations(
    query: str = "", project_id: str | None = None
) -> list[dict]:
    """Return list of {id, title, project_id, updated_ts} sorted newest-first."""
    items: list[dict] = []
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()

    if ls_addr and csrf:
        try:
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/ListConversations",
                data=json.dumps({"pageSize": 100, "includeArchived": False}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for c in data.get("conversations") or []:
                cid = c.get("id")
                if not cid:
                    continue
                ann = c.get("annotations") or {}
                st = c.get("state") or {}
                meta = c.get("metadata") or {}
                pid = meta.get("projectId") or "outside-of-project"
                conv_project_cache[cid] = pid
                title = (ann.get("title") or st.get("summary") or cid[:8]).strip()
                items.append(
                    {
                        "id": cid,
                        "title": title,
                        "project_id": pid,
                        "updated_ts": st.get("updateTime") or "",
                    }
                )
        except Exception as exc:
            log(f"ListConversations RPC failed, using brain fallback: {exc}")

    if not items and BRAIN_DIR.exists():
        candidates: list[tuple[float, Path]] = []
        for d in BRAIN_DIR.iterdir():
            if not d.is_dir() or not UUID_RE.fullmatch(d.name):
                continue
            tpath = d / ".system_generated" / "logs" / "transcript_full.jsonl"
            if tpath.exists():
                candidates.append((tpath.stat().st_mtime, tpath))
        candidates.sort(key=lambda x: x[0], reverse=True)
        for mtime, tpath in candidates[:50]:
            cid = tpath.parent.parent.parent.name
            title = _extract_transcript_title(cid)
            if not title:
                continue
            items.append(
                {
                    "id": cid,
                    "title": title,
                    "project_id": conv_project_cache.get(cid, ""),
                    "updated_ts": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
                }
            )
        missing_ids = [it["id"] for it in items if not it["project_id"]]
        if missing_ids:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_fetch_conv_project_id, missing_ids))
            for it in items:
                if not it["project_id"]:
                    it["project_id"] = conv_project_cache.get(it["id"], "outside-of-project")

    if project_id and project_id != "ALL":
        items = [it for it in items if it["project_id"] == project_id]

    q = query.strip().lower()
    if q:
        items = [it for it in items if q in it["title"].lower() or q in it["id"].lower()]
    return items


SESSIONS_PAGE_SIZE = 6


def _build_projects_view(current_conv_id: str | None) -> tuple[str, dict]:
    items = _list_antigravity_conversations()
    proj_names = _load_project_names()
    counts: dict[str, int] = {}
    cur_proj: str | None = None
    for it in items:
        pid = it["project_id"] or "outside-of-project"
        counts[pid] = counts.get(pid, 0) + 1
        if it["id"] == current_conv_id:
            cur_proj = pid

    rows: list[list[dict]] = [
        [{"text": f"All Sessions ({len(items)})", "callback_data": "sess_proj:ALL:0"}]
    ]
    for pid, cnt in counts.items():
        pname = proj_names.get(pid, pid[:12])
        if len(pname) > 34:
            pname = pname[:31] + "..."
        prefix = "✓ " if pid == cur_proj else ""
        rows.append([{"text": f"{prefix}{pname} ({cnt})", "callback_data": f"sess_proj:{pid}:0"}])

    rows.append([{"text": "🔍 Search", "callback_data": "sess_search"}])
    return "**Projects**\nSelect a project to browse sessions:", {"inline_keyboard": rows}


def _build_sessions_view(
    current_conv_id: str | None, query: str = "", project_id: str = "ALL", page: int = 0
) -> tuple[str, dict]:
    items = _list_antigravity_conversations(query=query, project_id=project_id)
    proj_names = _load_project_names()
    total = len(items)
    max_page = max(0, (total - 1) // SESSIONS_PAGE_SIZE) if total else 0
    page = max(0, min(page, max_page))
    slice_items = items[page * SESSIONS_PAGE_SIZE : (page + 1) * SESSIONS_PAGE_SIZE]

    proj_label = "All" if project_id == "ALL" else proj_names.get(project_id, project_id[:12])
    header = f"**Sessions — {proj_label}** ({total})"
    if query:
        header += f" — filter: `{query}`"
    if total == 0:
        header += "\nNo matching conversations found."
    else:
        header += f"\nPage {page + 1}/{max_page + 1}. Select a conversation:"

    rows: list[list[dict]] = []
    for it in slice_items:
        cid = it["id"]
        label = it["title"]
        if len(label) > 42:
            label = label[:39] + "..."
        prefix = "✓ " if cid == current_conv_id else ""
        rows.append([{"text": f"{prefix}{label}", "callback_data": f"sess_pick:{cid}"}])

    nav_row: list[dict] = [{"text": "← Projects", "callback_data": "sess_projects"}]
    if page > 0:
        nav_row.append({"text": "‹ Prev", "callback_data": f"sess_page:{page - 1}"})
    nav_row.append({"text": "🔍 Search", "callback_data": "sess_search"})
    if query:
        nav_row.append({"text": "✕ Clear", "callback_data": "sess_clear"})
    if page < max_page:
        nav_row.append({"text": "Next ›", "callback_data": f"sess_page:{page + 1}"})
    rows.append(nav_row)

    return header, {"inline_keyboard": rows}


_VALID_BASE_MODELS = {
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash-tiered",
    "gemini-4-hydrogen",
    "gemini-4-hydrogen-tiered",
    "flash_lite",
    "flash",
    "pro",
}


def _resolve_agentapi_model(sess: dict) -> str | None:
    base = sess.get("model")
    if base not in _VALID_BASE_MODELS:
        base = None
    thinking = sess.get("thinking")
    if thinking == "extra-high":
        thinking = "xhigh"
    if not base and not thinking:
        return None
    if not base and thinking:
        return f"gemini-4-hydrogen-{thinking}"
    if base == "gemini-4-hydrogen":
        return f"gemini-4-hydrogen-{thinking or 'medium'}"
    if base == "gemini-4-hydrogen-tiered":
        eff = thinking if thinking in ("high", "xhigh") else "high"
        return f"gemini-4-hydrogen-tiered-{eff}"
    return base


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


def _claim_mcp_action(token: str) -> dict | None:
    """Atomically read and mark an MCP action token as used under mcp_actions.lock."""
    if not token:
        return None
    try:
        with _file_lock(MCP_ACTIONS_LOCK_FILE):
            if not MCP_ACTIONS_FILE.exists():
                return None
            raw = MCP_ACTIONS_FILE.read_text(encoding="utf-8").strip()
            actions = json.loads(raw) if raw else {}
            if not isinstance(actions, dict):
                return None
            entry = actions.get(token)
            if not isinstance(entry, dict) or entry.get("used") is True:
                return None
            entry["used"] = True
            entry["used_at"] = time.time()
            tmp = MCP_ACTIONS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(actions, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, MCP_ACTIONS_FILE)
            return dict(entry)
    except Exception as exc:
        log(f"Failed to claim mcp action {token}: {exc}")
        return None


def _channel_display_title(key: str, info: dict | None = None) -> str:
    if info:
        base = (info.get("chat_title") or info.get("username") or "").strip()
        t_name = (info.get("topic_name") or "").strip()
        if base and t_name:
            return f"{base} / {t_name}"
        if base:
            return base
    return key


def _build_channels_view(state: dict, current_session_key: str | None = None) -> tuple[str, dict]:
    with state_lock:
        home = state.get("home") or {}
        home_key = str(home.get("session_key") or "")
        sessions = dict(state.get("sessions") or {})
        allowed_users = list(state.get("allowed_user_ids") or [])
        allowed_chats = list(state.get("allowed_chat_ids") or [])

    entries: list[tuple[str, str, str | None]] = []
    seen_keys: set[str] = set()
    for skey, info in sessions.items():
        if not isinstance(info, dict) or info.get("chat_id") is None:
            continue
        seen_keys.add(str(skey))
        entries.append((str(skey), _channel_display_title(str(skey), info), info.get("conversation_id")))

    for cid in allowed_chats + allowed_users:
        skey = str(cid)
        if skey not in seen_keys:
            seen_keys.add(skey)
            entries.append((skey, f"ID {skey}", None))

    entries.sort(key=lambda item: (item[0] != home_key, item[1].lower(), item[0]))

    home_title = home.get("title") or (home_key if home_key else "not set")
    lines = [
        "**Telegram Channels**",
        f"🏠 **Home:** `{home_title}`" + (f" (`{home_key}`)" if home_key else ""),
        "",
    ]
    rows: list[list[dict]] = []
    if not entries:
        lines.append("_No channels recorded yet._")
    else:
        for skey, title, cid in entries[:20]:
            is_home = skey == home_key
            badge = "🏠 " if is_home else "• "
            conv_tag = f" · `{cid[:8]}`" if cid else ""
            lines.append(f"{badge}`{title}` (`{skey}`){conv_tag}")
            btn_label = f"{'🏠 ' if is_home else ''}{title}"[:38]
            rows.append([{"text": btn_label, "callback_data": f"ch:sel:{skey}"}])

    action_row: list[dict] = [{"text": "➕ Add channel", "callback_data": "ch:add"}]
    if current_session_key and current_session_key != home_key:
        action_row.append({"text": "🏠 Set this chat as Home", "callback_data": "ch:sethere"})
    rows.append(action_row)
    return "\n".join(lines), {"inline_keyboard": rows}


def _build_channel_detail_view(state: dict, target_key: str) -> tuple[str, dict] | None:
    with state_lock:
        home = state.get("home") or {}
        home_key = str(home.get("session_key") or "")
        info = (state.get("sessions") or {}).get(target_key)
        allowed = set(state.get("allowed_user_ids") or []) | set(state.get("allowed_chat_ids") or [])

    if not isinstance(info, dict) and (not target_key.lstrip("-").isdigit() or int(target_key) not in allowed):
        return None

    title = _channel_display_title(target_key, info if isinstance(info, dict) else None)
    chat_id_val = info.get("chat_id") if isinstance(info, dict) else int(target_key)
    thread_id_val = info.get("thread_id") if isinstance(info, dict) else None
    conv_id = info.get("conversation_id") if isinstance(info, dict) else None
    is_home = target_key == home_key

    lines = [
        f"**Channel:** `{title}`",
        f"• Key: `{target_key}`",
        f"• Chat ID: `{chat_id_val}`" + (f" · Thread: `{thread_id_val}`" if thread_id_val is not None else ""),
        f"• Home: `{'yes' if is_home else 'no'}`",
        f"• Session: `{conv_id or 'none'}`",
    ]
    rows: list[list[dict]] = []
    if not is_home:
        rows.append([{"text": "🏠 Set as Home", "callback_data": f"ch:home:{target_key}"}])
    rows.append(
        [
            {"text": "🗑 Remove channel", "callback_data": f"ch:del:{target_key}"},
            {"text": "« Back", "callback_data": "ch:list"},
        ]
    )
    return "\n".join(lines), {"inline_keyboard": rows}


def _strip_markup_prefix(message: dict, prefix: str) -> dict:
    """Remove buttons whose callback_data starts with `prefix` from inline_keyboard."""
    kb = (message.get("reply_markup") or {}).get("inline_keyboard") or []
    new_rows = []
    for row in kb:
        kept = [btn for btn in row if not (btn.get("callback_data") or "").startswith(prefix)]
        if kept:
            new_rows.append(kept)
    return {"inline_keyboard": new_rows}


def _append_mcp_choice_to_message(
    chat_id: int,
    msg_id: int,
    message: dict,
    label: str,
    reply_markup: dict,
) -> None:
    """Append `✅ Selected: {label}` to message text/caption and update reply_markup."""
    is_text = message.get("text") is not None
    orig = (message.get("text") if is_text else message.get("caption")) or ""
    limit = 4096 if is_text else 1024
    suffix = f"\n\n✅ Selected: {label}" if orig else f"✅ Selected: {label}"
    entities_key = "entities" if is_text else "caption_entities"
    orig_entities = message.get(entities_key) or []

    if len(orig) + len(suffix) <= limit:
        new_body = orig + suffix
        kept_entities = orig_entities
    else:
        cut_len = max(0, limit - len(suffix) - 1)
        new_body = (orig[:cut_len] + "…" + suffix) if cut_len > 0 else suffix[:limit]
        kept_entities = [
            e for e in orig_entities
            if isinstance(e, dict) and (e.get("offset", 0) + e.get("length", 0)) <= cut_len
        ]

    method = "editMessageText" if is_text else "editMessageCaption"
    field = "text" if is_text else "caption"
    payload: dict = {
        "chat_id": chat_id,
        "message_id": msg_id,
        field: new_body,
        "reply_markup": reply_markup,
    }
    if kept_entities:
        payload[entities_key] = kept_entities
    try:
        tg_call(method, payload, timeout=10)
        return
    except Exception:
        pass
    try:
        tg_call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": msg_id, "reply_markup": reply_markup},
            timeout=10,
        )
    except Exception:
        pass


def handle_callback_query(state: dict, cq: dict) -> None:
    cq_id = cq.get("id")
    data = (cq.get("data") or "").strip()
    message = cq.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    msg_id = message.get("message_id")
    user_id = (cq.get("from") or {}).get("id")

    if chat_id is None or not cq_id:
        return

    chat_type = chat.get("type", "private")
    is_group = chat_type in ("group", "supergroup")
    thread_id = message.get("message_thread_id") if is_group else None
    if not is_authorized(state, chat_id, user_id, is_group):
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Unauthorized"}, timeout=10)
        except Exception:
            pass
        return

    session_key = f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)

    if data.startswith("newcfg:"):
        action = data.split(":", 1)[1]
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                    "project_id": None,
                },
            )
            toast = ""
            if action.startswith("setproj:"):
                pid = action.split(":", 1)[1].strip()
                sess["project_id"] = pid
                save_state(state)
                toast = f"Project: {_project_display_name(pid)}"
                view = "menu"
            elif action.startswith("setmodel:"):
                mid = action.split(":", 1)[1].strip()
                sess["model"] = None if mid == "default" else mid
                save_state(state)
                toast = f"Model: {_model_display_name(sess['model'])}"
                view = "menu"
            elif action.startswith("setthinking:"):
                tid = action.split(":", 1)[1].strip()
                sess["thinking"] = None if tid == "default" else tid
                save_state(state)
                toast = f"Thinking: {_thinking_display_name(sess['thinking'])}"
                view = "menu"
            else:
                view = action
            sess_copy = dict(sess)

        try:
            cb_payload = {"callback_query_id": cq_id}
            if toast:
                cb_payload["text"] = toast
            tg_call("answerCallbackQuery", cb_payload, timeout=10)
        except Exception:
            pass

        if msg_id is not None:
            greeting = sess_copy.get("new_greeting") or "**New conversation.** What are we building today?"
            if view == "proj":
                if sess_copy.get("conversation_id"):
                    menu_text, menu_kb = _render_new_greeting(greeting, sess_copy)
                    edit_tg_chunk(chat_id, msg_id, menu_text, use_html=True, reply_markup=menu_kb)
                else:
                    edit_tg_chunk(
                        chat_id,
                        msg_id,
                        f"{greeting}\n\n📁 Select a project:",
                        use_html=True,
                        reply_markup=_build_new_project_keyboard(sess_copy.get("project_id")),
                    )
            elif view == "model":
                edit_tg_chunk(
                    chat_id,
                    msg_id,
                    f"{greeting}\n\n🧠 Select a model:",
                    use_html=True,
                    reply_markup=_build_model_keyboard(
                        sess_copy.get("model"), prefix="newcfg:setmodel:", back_cb="newcfg:menu"
                    ),
                )
            elif view == "thinking":
                edit_tg_chunk(
                    chat_id,
                    msg_id,
                    f"{greeting}\n\n💭 Select thinking level:",
                    use_html=True,
                    reply_markup=_build_thinking_keyboard(
                        sess_copy.get("thinking"), prefix="newcfg:setthinking:", back_cb="newcfg:menu"
                    ),
                )
            else:
                text, kb = _render_new_greeting(greeting, sess_copy)
                edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
        return

    if data.startswith("model:"):
        choice = data.split(":", 1)[1].strip()
        new_model = None if choice == "default" else choice
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                },
            )
            sess["model"] = new_model
            save_state(state)

        try:
            tg_call(
                "answerCallbackQuery",
                {"callback_query_id": cq_id, "text": f"Model: {choice}"},
                timeout=10,
            )
        except Exception:
            pass

        if msg_id is not None:
            edit_tg_chunk(
                chat_id,
                msg_id,
                f"**Model:** `{_model_display_name(new_model)}`\nSelect a model:",
                use_html=True,
                reply_markup=_build_model_keyboard(new_model),
            )
        return

    if data.startswith("thinking:"):
        choice = data.split(":", 1)[1].strip()
        new_thinking = None if choice == "default" else choice
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                },
            )
            sess["thinking"] = new_thinking
            save_state(state)

        try:
            tg_call(
                "answerCallbackQuery",
                {"callback_query_id": cq_id, "text": f"Thinking: {choice}"},
                timeout=10,
            )
        except Exception:
            pass

        if msg_id is not None:
            edit_tg_chunk(
                chat_id,
                msg_id,
                f"**Thinking:** `{choice}`\nSelect thinking level:",
                use_html=True,
                reply_markup=_build_thinking_keyboard(new_thinking),
            )
        return

    if data.startswith("sess_pick:"):
        conv_id = data.split(":", 1)[1].strip()
        max_step = _get_transcript_max_step(conv_id)
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                    "auto_reply": False,
                },
            )
            sess["conversation_id"] = conv_id
            sess["last_step"] = max_step
            save_state(state)
        live_turns.pop(session_key, None)
        with queue_lock:
            pending_messages.pop(session_key, None)
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Session switched"}, timeout=10)
        except Exception:
            pass
        if msg_id is not None:
            q = session_search_cache.get(session_key, "")
            pid = session_project_cache.get(session_key, "ALL")
            header, kb = _build_sessions_view(conv_id, query=q, project_id=pid, page=0)
            edit_tg_chunk(
                chat_id,
                msg_id,
                f"**Switched to:** `{conv_id}`\n\n{header}",
                use_html=True,
                reply_markup=kb,
            )
        return

    if data == "sess_projects":
        session_project_cache.pop(session_key, None)
        session_search_cache.pop(session_key, None)
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        header, kb = _build_projects_view(cur_conv)
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
        except Exception:
            pass
        if msg_id is not None:
            edit_tg_chunk(chat_id, msg_id, header, use_html=True, reply_markup=kb)
        return

    if data.startswith("sess_proj:"):
        _, pid, page_str = data.split(":", 2)
        try:
            page = int(page_str)
        except ValueError:
            page = 0
        session_project_cache[session_key] = pid
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        q = session_search_cache.get(session_key, "")
        header, kb = _build_sessions_view(cur_conv, query=q, project_id=pid, page=page)
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
        except Exception:
            pass
        if msg_id is not None:
            edit_tg_chunk(chat_id, msg_id, header, use_html=True, reply_markup=kb)
        return

    if data.startswith("sess_page:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            page = 0
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        q = session_search_cache.get(session_key, "")
        pid = session_project_cache.get(session_key, "ALL")
        header, kb = _build_sessions_view(cur_conv, query=q, project_id=pid, page=page)
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
        except Exception:
            pass
        if msg_id is not None:
            edit_tg_chunk(chat_id, msg_id, header, use_html=True, reply_markup=kb)
        return

    if data == "sess_clear":
        session_search_cache.pop(session_key, None)
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        pid = session_project_cache.get(session_key, "ALL")
        header, kb = _build_sessions_view(cur_conv, query="", project_id=pid, page=0)
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Filter cleared"}, timeout=10)
        except Exception:
            pass
        if msg_id is not None:
            edit_tg_chunk(chat_id, msg_id, header, use_html=True, reply_markup=kb)
        return

    if data == "sess_search":
        pending_session_search[session_key] = True
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
        except Exception:
            pass
        send_tg_chunk(
            chat_id,
            "Send a search query for sessions (or `/cancel`):",
            thread_id=thread_id,
            use_html=True,
            reply_markup={"force_reply": True, "selective": True},
        )
        return

    if data.startswith("ch:"):
        action = data.split(":", 1)[1]
        if action == "list":
            text, kb = _build_channels_view(state, current_session_key=session_key)
            try:
                tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
            except Exception:
                pass
            if msg_id is not None:
                edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
            return

        if action == "add":
            pending_channel_add[session_key] = True
            try:
                tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
            except Exception:
                pass
            send_tg_message(
                chat_id,
                "Send a numeric `user_id` or `chat_id` (e.g. `123456789` or `-1001234567890`), "
                "or forward a message from that user/chat.\nSend `/cancel` to abort.",
                thread_id=thread_id,
            )
            return

        if action == "sethere":
            with state_lock:
                sess = state.get("sessions", {}).get(session_key, {})
                base_title = sess.get("chat_title") or ("DM" if not is_group else f"Chat {chat_id}")
                t_name = sess.get("topic_name")
                home_title = f"{base_title} / {t_name}" if (is_group and t_name) else (base_title or "DM")
                state["home"] = {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "session_key": session_key,
                    "title": home_title,
                }
                save_state(state)
            try:
                tg_call(
                    "answerCallbackQuery",
                    {"callback_query_id": cq_id, "text": f"Home set: {home_title}"[:200]},
                    timeout=10,
                )
            except Exception:
                pass
            if msg_id is not None:
                text, kb = _build_channels_view(state, current_session_key=session_key)
                edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
            return

        if action.startswith("sel:"):
            target_key = action.split(":", 1)[1].strip()
            detail = _build_channel_detail_view(state, target_key)
            try:
                tg_call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=10)
            except Exception:
                pass
            if msg_id is not None:
                if detail:
                    edit_tg_chunk(chat_id, msg_id, detail[0], use_html=True, reply_markup=detail[1])
                else:
                    text, kb = _build_channels_view(state, current_session_key=session_key)
                    edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
            return

        if action.startswith("home:"):
            target_key = action.split(":", 1)[1].strip()
            with state_lock:
                info = (state.get("sessions") or {}).get(target_key)
                if isinstance(info, dict) and info.get("chat_id") is not None:
                    t_chat = info["chat_id"]
                    t_thread = info.get("thread_id")
                    t_title = _channel_display_title(target_key, info)
                elif target_key.lstrip("-").isdigit():
                    t_chat = int(target_key)
                    t_thread = None
                    t_title = f"ID {target_key}"
                else:
                    t_chat = None
                    t_thread = None
                    t_title = target_key
                if t_chat is not None:
                    state["home"] = {
                        "chat_id": t_chat,
                        "thread_id": t_thread,
                        "session_key": target_key,
                        "title": t_title,
                    }
                    save_state(state)
            try:
                tg_call(
                    "answerCallbackQuery",
                    {"callback_query_id": cq_id, "text": f"Home set: {t_title}"[:200]},
                    timeout=10,
                )
            except Exception:
                pass
            if msg_id is not None:
                detail = _build_channel_detail_view(state, target_key)
                if detail:
                    edit_tg_chunk(chat_id, msg_id, detail[0], use_html=True, reply_markup=detail[1])
                else:
                    text, kb = _build_channels_view(state, current_session_key=session_key)
                    edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
            return

        if action.startswith("del:"):
            target_key = action.split(":", 1)[1].strip()
            removed = False
            blocked_msg = ""
            with state_lock:
                sessions = state.get("sessions") or {}
                info = sessions.get(target_key)
                target_chat_id = (
                    info.get("chat_id")
                    if isinstance(info, dict) and info.get("chat_id") is not None
                    else (int(target_key) if target_key.lstrip("-").isdigit() else None)
                )
                u_ids = state.get("allowed_user_ids") or []
                c_ids = state.get("allowed_chat_ids") or []
                other_sessions_same_chat = any(
                    k != target_key and isinstance(v, dict) and v.get("chat_id") == target_chat_id
                    for k, v in sessions.items()
                )
                total_allowed = len(set(u_ids) | set(c_ids))
                if target_key == session_key and not other_sessions_same_chat and total_allowed <= 1:
                    blocked_msg = "Cannot remove the only allowed channel"
                else:
                    if target_key in sessions:
                        sessions.pop(target_key, None)
                        removed = True
                    if target_chat_id is not None and not other_sessions_same_chat:
                        if target_chat_id in u_ids:
                            u_ids.remove(target_chat_id)
                            removed = True
                        if target_chat_id in c_ids:
                            c_ids.remove(target_chat_id)
                            removed = True
                    if (state.get("home") or {}).get("session_key") == target_key:
                        state["home"] = None
                        for uid in u_ids:
                            state["home"] = {
                                "chat_id": uid,
                                "thread_id": None,
                                "session_key": str(uid),
                                "title": _channel_display_title(str(uid), sessions.get(str(uid))),
                            }
                            break
                    if state.get("last_active_session") == target_key:
                        state["last_active_session"] = None
                    if removed:
                        save_state(state)
            try:
                tg_call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": cq_id,
                        "text": blocked_msg or ("Channel removed" if removed else "Channel not found"),
                    },
                    timeout=10,
                )
            except Exception:
                pass
            if msg_id is not None and not blocked_msg:
                text, kb = _build_channels_view(state, current_session_key=session_key)
                edit_tg_chunk(chat_id, msg_id, text, use_html=True, reply_markup=kb)
            return

    if data.startswith("mcp_switch:"):
        conv_id = data.split(":", 1)[1].strip()
        if not conv_id:
            return
        max_step = _get_transcript_max_step(conv_id)
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                    "auto_reply": False,
                },
            )
            sess["conversation_id"] = conv_id
            sess["last_step"] = max_step
            save_state(state)
        live_turns.pop(session_key, None)
        with queue_lock:
            pending_messages.pop(session_key, None)
        try:
            tg_call(
                "answerCallbackQuery",
                {"callback_query_id": cq_id, "text": f"Switched to session {conv_id[:8]}"},
                timeout=10,
            )
        except Exception:
            pass
        if msg_id is not None:
            new_markup = _strip_markup_prefix(message, "mcp_switch:")
            try:
                tg_call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": chat_id,
                        "message_id": msg_id,
                        "reply_markup": new_markup,
                    },
                    timeout=10,
                )
            except Exception:
                pass
        conv_title = conv_id[:8]
        conv_proj = None
        rpc_data, _ = _ls_rpc("GetConversation", {"conversationId": conv_id}, timeout=5)
        if rpc_data:
            c = rpc_data.get("conversation") or rpc_data
            conv_title = (
                (c.get("annotations") or {}).get("title")
                or (c.get("state") or {}).get("summary")
                or conv_title
            ).strip()
            conv_proj = (c.get("metadata") or {}).get("projectId") or c.get("projectId")
        if conv_title == conv_id[:8]:
            t_fallback = _extract_transcript_title(conv_id)
            if t_fallback:
                conv_title = t_fallback
        switch_greeting = f"🔗 **Switched to:** `{conv_title}` (`{conv_id[:8]}`)"
        with state_lock:
            if conv_proj:
                sess["project_id"] = conv_proj
            sess["new_greeting"] = switch_greeting
            save_state(state)
            sess_copy = dict(sess)
        greet_text, greet_kb = _render_new_greeting(switch_greeting, sess_copy)
        send_tg_chunk(
            chat_id,
            greet_text,
            thread_id=thread_id,
            use_html=True,
            reply_markup=greet_kb,
        )
        return

    if data.startswith("mcp_act:"):
        token = data.split(":", 1)[1].strip()
        action = _claim_mcp_action(token)
        if not action:
            try:
                tg_call(
                    "answerCallbackQuery",
                    {"callback_query_id": cq_id, "text": "Action expired or already used"},
                    timeout=10,
                )
            except Exception:
                pass
            if msg_id is not None:
                try:
                    tg_call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "reply_markup": _strip_markup_prefix(message, "mcp_act:"),
                        },
                        timeout=10,
                    )
                except Exception:
                    pass
            return

        label = str(action.get("label") or "Action")
        prompt_body = str(action.get("prompt") or label)
        if msg_id is not None:
            _append_mcp_choice_to_message(
                chat_id,
                msg_id,
                message,
                label,
                _strip_markup_prefix(message, "mcp_act:"),
            )
        try:
            tg_call(
                "answerCallbackQuery",
                {"callback_query_id": cq_id, "text": f"Selected: {label}"[:200]},
                timeout=10,
            )
        except Exception:
            pass

        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                },
            )
            current_conv_id = sess.get("conversation_id")
            action_conv_id = action.get("conversation_id")
            selected_model = _resolve_agentapi_model(sess)

        full_prompt = f"[Telegram Message]\n[Action selected: {label}]\n{prompt_body}"
        preview_txt = f"[Action selected: {label}]"[:120]
        if action_conv_id and action_conv_id != current_conv_id:
            cmd_args = ["send-message", "--as-user"]
            if selected_model:
                cmd_args.append(f"--model={selected_model}")
            cmd_args.extend([action_conv_id, full_prompt])
            rc, out, err = run_agentapi(cmd_args)
            if rc != 0:
                send_tg_message(
                    chat_id,
                    f"Failed `agentapi send-message` (code {rc}):\n```\n{err or out}\n```",
                    thread_id=thread_id,
                )
            else:
                log(f"Sent action to conversation {action_conv_id} without switching session {session_key}")
            return

        if live_turns.get(session_key, {}).get("active"):
            with queue_lock:
                pending_messages.setdefault(session_key, []).append(
                    {
                        "chat_id": chat_id,
                        "thread_id": thread_id,
                        "prompt": full_prompt,
                        "msg_id": None,
                        "is_group": is_group,
                        "preview_txt": preview_txt,
                    }
                )
        else:
            _dispatch_user_prompt(
                state=state,
                session_key=session_key,
                chat_id=chat_id,
                thread_id=thread_id,
                prompt=full_prompt,
                msg_id=None,
                is_group=is_group,
                preview_txt=preview_txt,
            )
        return


def handle_message_reaction(state: dict, mr: dict) -> None:
    chat = mr.get("chat") or {}
    chat_id = chat.get("id")
    msg_id = mr.get("message_id")
    user_id = (mr.get("user") or {}).get("id")
    if chat_id is None or msg_id is None:
        return

    chat_type = chat.get("type", "private")
    is_group = chat_type in ("group", "supergroup")
    if not is_authorized(state, chat_id, user_id, is_group):
        return

    new_emojis = [
        r.get("emoji")
        for r in (mr.get("new_reaction") or [])
        if r.get("type") == "emoji" and r.get("emoji")
    ]
    old_emojis = [
        r.get("emoji")
        for r in (mr.get("old_reaction") or [])
        if r.get("type") == "emoji" and r.get("emoji")
    ]
    if new_emojis == old_emojis:
        return

    # Find an active conversation for this chat_id.
    target_conv_id = None
    target_model = None
    snippet = ""
    with state_lock:
        for info in state.get("sessions", {}).values():
            if info.get("chat_id") == chat_id and info.get("conversation_id"):
                target_conv_id = info["conversation_id"]
                target_model = _resolve_agentapi_model(info)
                snippet = (info.get("msg_texts") or {}).get(str(msg_id), "")
                break

    if not target_conv_id:
        return

    actor = (mr.get("user") or {}).get("username") or (mr.get("user") or {}).get("first_name") or "User"
    snippet_part = f' ("{snippet}")' if snippet else ""
    if new_emojis:
        text = f"[Telegram Reaction] {actor} reacted {' '.join(new_emojis)} to message #{msg_id}{snippet_part}"
    else:
        text = f"[Telegram Reaction] {actor} removed reaction ({' '.join(old_emojis)}) from message #{msg_id}{snippet_part}"

    cmd_args = ["send-message", "--as-user"]
    if target_model:
        cmd_args.append(f"--model={target_model}")
    cmd_args.extend([target_conv_id, text])
    rc, out, err = run_agentapi(cmd_args)
    if rc != 0:
        log(f"Failed to forward reaction to {target_conv_id}: {err or out}")
    else:
        log(f"Forwarded reaction {new_emojis or 'removed'} on msg {msg_id} to {target_conv_id}")


def handle_message(state: dict, message: dict) -> None:
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return

    chat_type = chat.get("type", "private")
    is_group = chat_type in ("group", "supergroup")
    thread_id = message.get("message_thread_id") if is_group else None
    user_id = (message.get("from") or {}).get("id")

    if not is_authorized(state, chat_id, user_id, is_group):
        log(f"Ignored unauthorized message chat_id={chat_id} user_id={user_id}")
        return

    raw_text = (message.get("text") or "").strip()
    raw_caption = (message.get("caption") or "").strip()
    session_key = f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)

    chat_title = (
        chat.get("title")
        or " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p)
    ).strip()
    username = chat.get("username") or (message.get("from") or {}).get("username") or ""
    topic_name = None
    if isinstance(message.get("forum_topic_created"), dict):
        topic_name = message["forum_topic_created"].get("name")
    elif isinstance((message.get("reply_to_message") or {}).get("forum_topic_created"), dict):
        topic_name = message["reply_to_message"]["forum_topic_created"].get("name")

    with state_lock:
        sess = state.setdefault("sessions", {}).setdefault(
            session_key,
            {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "conversation_id": None,
                "last_step": -1,
                "verbose": False,
                "model": None,
                "thinking": None,
            },
        )
        meta_changed = False
        if chat_title and sess.get("chat_title") != chat_title:
            sess["chat_title"] = chat_title
            meta_changed = True
        if chat_type and sess.get("chat_type") != chat_type:
            sess["chat_type"] = chat_type
            meta_changed = True
        if username and sess.get("username") != username:
            sess["username"] = username
            meta_changed = True
        if topic_name and sess.get("topic_name") != topic_name:
            sess["topic_name"] = topic_name
            meta_changed = True
        if meta_changed:
            save_state(state)

        auto_reply = bool(
            sess.get("auto_reply", False)
        ) or (session_key in ENV_AUTO_THREADS) or (
            thread_id is not None and str(thread_id) in ENV_AUTO_THREADS
        )

    if is_group:
        combined = raw_text or raw_caption
        if auto_reply:
            if BOT_USERNAME:
                bot_tag = f"@{BOT_USERNAME}"
                if raw_text:
                    raw_text = re.sub(rf"(?i){re.escape(bot_tag)}", "", raw_text).strip()
                elif raw_caption:
                    raw_caption = re.sub(rf"(?i){re.escape(bot_tag)}", "", raw_caption).strip()
        else:
            allowed, cleaned = passes_mention_gating(message, combined)
            if not allowed:
                return
            if raw_text:
                raw_text = cleaned
            else:
                raw_caption = cleaned

    # Handle pending /channels add input
    if pending_channel_add.pop(session_key, False):
        if raw_text.lower().startswith("/cancel"):
            send_tg_message(
                chat_id,
                "Cancelled.",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        fwd_chat = message.get("forward_from_chat") or {}
        fwd_user = message.get("forward_from") or {}
        target_id: int | None = None
        target_title = ""
        target_type = ""
        if fwd_chat.get("id") is not None:
            target_id = int(fwd_chat["id"])
            target_title = (fwd_chat.get("title") or fwd_chat.get("username") or "").strip()
            target_type = fwd_chat.get("type") or "group"
        elif fwd_user.get("id") is not None:
            target_id = int(fwd_user["id"])
            target_title = " ".join(
                p for p in [fwd_user.get("first_name"), fwd_user.get("last_name")] if p
            ).strip() or (fwd_user.get("username") or "").strip()
            target_type = "private"
        elif raw_text.strip().lstrip("-").isdigit():
            target_id = int(raw_text.strip())
            target_type = "private" if target_id > 0 else "group"
        if target_id is None:
            send_tg_message(
                chat_id,
                "Invalid ID. Send a numeric `user_id`/`chat_id` or forward a message from that chat.",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        with state_lock:
            allow_key = "allowed_user_ids" if target_id > 0 else "allowed_chat_ids"
            lst = state.setdefault(allow_key, [])
            if target_id not in lst:
                lst.append(target_id)
            skey = str(target_id)
            sess_entry = state.setdefault("sessions", {}).setdefault(
                skey,
                {
                    "chat_id": target_id,
                    "thread_id": None,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                    "auto_reply": False,
                },
            )
            if target_title:
                sess_entry["chat_title"] = target_title
            if target_type:
                sess_entry["chat_type"] = target_type
            save_state(state)
        ch_text, ch_kb = _build_channels_view(state, current_session_key=session_key)
        send_tg_chunk(
            chat_id,
            f"Added `{target_id}`.\n\n{ch_text}",
            thread_id=thread_id,
            use_html=True,
            reply_markup=ch_kb,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    # Handle pending /sessions search query input
    if pending_session_search.pop(session_key, False):
        if raw_text.lower().startswith("/cancel"):
            send_tg_message(
                chat_id,
                "Search cancelled.",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        q = raw_text.strip()
        session_search_cache[session_key] = q
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        pid = session_project_cache.get(session_key, "ALL")
        header, kb = _build_sessions_view(cur_conv, query=q, project_id=pid, page=0)
        send_tg_chunk(
            chat_id,
            header,
            thread_id=thread_id,
            use_html=True,
            reply_markup=kb,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    # Handle bot commands (strip @bot_username if present)
    cmd = raw_text.split()[0].lower() if raw_text else ""
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]

    if cmd == "/sessions":
        parts = raw_text.split(maxsplit=1)
        q = parts[1].strip() if len(parts) > 1 else ""
        with state_lock:
            cur_conv = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        if q:
            session_search_cache[session_key] = q
            session_project_cache[session_key] = "ALL"
            header, kb = _build_sessions_view(cur_conv, query=q, project_id="ALL", page=0)
        else:
            session_search_cache.pop(session_key, None)
            session_project_cache.pop(session_key, None)
            header, kb = _build_projects_view(cur_conv)
        send_tg_chunk(
            chat_id,
            header,
            thread_id=thread_id,
            use_html=True,
            reply_markup=kb,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    if cmd == "/start":
        with state_lock:
            sess = state.get("sessions", {}).get(session_key, {})
            conv_id = sess.get("conversation_id")
            v_mode = "on" if sess.get("verbose", False) else "off"
            cur_model = _model_display_name(sess.get("model"))
            cur_thinking = sess.get("thinking") or "default"
        send_tg_message(
            chat_id,
            f"**Antigravity** — connected.\n"
            f"• Session: `{session_key}`\n"
            f"• Conversation: `{conv_id or 'none'}`\n"
            f"• Model: `{cur_model}`\n"
            f"• Thinking: `{cur_thinking}`\n"
            f"• Verbose: `{v_mode}`\n\n"
            f"Commands: `/new` `/model` `/thinking` `/verbose` `/status`",
            thread_id=thread_id,
        )
        return

    if cmd == "/model":
        parts = raw_text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            with state_lock:
                cur_model = state.get("sessions", {}).get(session_key, {}).get("model")
            send_tg_chunk(
                chat_id,
                f"**Model:** `{_model_display_name(cur_model)}`\nSelect a model:",
                thread_id=thread_id,
                use_html=True,
                reply_markup=_build_model_keyboard(cur_model),
            )
            return

        new_model = None if arg.lower() in ("default", "reset", "none") else arg
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                },
            )
            sess["model"] = new_model
            save_state(state)
        send_tg_message(
            chat_id,
            f"**Model:** `{_model_display_name(new_model)}`",
            thread_id=thread_id,
        )
        return

    if cmd in ("/thinking", "/reasoning", "/effort"):
        parts = raw_text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if not arg:
            with state_lock:
                cur_thinking = state.get("sessions", {}).get(session_key, {}).get("thinking")
            send_tg_chunk(
                chat_id,
                f"**Thinking:** `{_thinking_display_name(cur_thinking)}`\nSelect thinking level:",
                thread_id=thread_id,
                use_html=True,
                reply_markup=_build_thinking_keyboard(cur_thinking),
            )
            return

        arg_norm = arg.replace("_", "-")
        if arg_norm in ("extrahigh", "extra-high"):
            arg_norm = "xhigh"
        if arg_norm not in ("default", "reset", "none", "low", "medium", "high", "xhigh"):
            send_tg_message(
                chat_id,
                "Invalid thinking level. Use `low`, `medium`, `high`, `xhigh`, or `default`.",
                thread_id=thread_id,
            )
            return

        new_thinking = None if arg_norm in ("default", "reset", "none") else arg_norm
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                },
            )
            sess["thinking"] = new_thinking
            save_state(state)
        send_tg_message(
            chat_id,
            f"**Thinking:** `{new_thinking or 'default'}`",
            thread_id=thread_id,
        )
        return

    if cmd == "/verbose":
        arg = raw_text.split()[1].lower() if len(raw_text.split()) > 1 else ""
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                },
            )
            if arg in ("on", "1", "true", "вкл"):
                new_val = True
            elif arg in ("off", "0", "false", "выкл"):
                new_val = False
            else:
                new_val = not bool(sess.get("verbose", False))
            sess["verbose"] = new_val
            save_state(state)
        state_label = "enabled" if new_val else "disabled"
        send_tg_message(
            chat_id,
            f"**Verbose mode:** `{state_label}`",
            thread_id=thread_id,
        )
        return

    if cmd == "/allow":
        parts = raw_text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            with state_lock:
                u_ids = list(set(state.get("allowed_user_ids", [])) | ENV_ALLOWED_USERS)
                c_ids = list(set(state.get("allowed_chat_ids", [])) | ENV_ALLOWED_CHATS)
            send_tg_message(
                chat_id,
                f"**Allowlist**\n"
                f"• Users: `{sorted(u_ids)}`\n"
                f"• Chats: `{sorted(c_ids)}`\n"
                f"Usage: `/allow <user_id|chat_id>`",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        if not arg.lstrip("-").isdigit():
            send_tg_message(
                chat_id,
                "Invalid ID. Pass a numeric `user_id` or `chat_id`.",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        target_id = int(arg)
        with state_lock:
            key = "allowed_user_ids" if target_id > 0 else "allowed_chat_ids"
            lst = state.setdefault(key, [])
            if target_id not in lst:
                lst.append(target_id)
                save_state(state)
        send_tg_message(
            chat_id,
            f"Added `{target_id}` to `{key}`.",
            thread_id=thread_id,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    if cmd == "/btw":
        parts = raw_text.split(maxsplit=1)
        question = parts[1].strip() if len(parts) > 1 else ""
        if not question:
            send_tg_message(
                chat_id,
                "Usage: `/btw <quick side question>`",
                thread_id=thread_id,
                reply_to_message_id=message.get("message_id") if is_group else None,
            )
            return
        send_typing(chat_id, thread_id)
        with state_lock:
            sess = state.get("sessions", {}).get(session_key, {})
            selected_model = _resolve_agentapi_model(sess)
            v_mode = bool(sess.get("verbose", False))
        cmd_args = ["new-conversation"]
        if selected_model:
            cmd_args.append(f"--model={selected_model}")
        cmd_args.extend(["--", question])
        rc, out, err = run_agentapi(cmd_args)
        if rc != 0:
            send_tg_message(
                chat_id,
                f"Error starting `/btw` (code {rc}):\n```\n{err or out}\n```",
                thread_id=thread_id,
            )
            return
        btw_conv_id = extract_conversation_id(out)
        if not btw_conv_id:
            send_tg_message(chat_id, "Could not obtain conversation_id for `/btw`.", thread_id=thread_id)
            return
        btw_key = f"btw:{btw_conv_id}"
        with state_lock:
            btw_sessions[btw_key] = {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "conversation_id": btw_conv_id,
                "last_step": -1,
                "verbose": v_mode,
                "reply_to_msg_id": message.get("message_id"),
            }
            live_turns[btw_key] = {
                "active": True,
                "started_at": time.monotonic(),
                "typing_at": time.monotonic(),
                "msg_slots": [],
                "last_edit_at": 0.0,
                "reported_tool_steps": set(),
                "reported_content_steps": set(),
                "sent_files": {},
                "plan_msg_id": None,
                "plan_steps": [],
                "plan_focus": "",
                "plan_rendered": "",
                "subagents": [],
                "subagent_msg_id": None,
                "subagent_rendered": "",
                "changed_files": {},
            }
        return

    if cmd in ("/autoreply", "/autothread"):
        if not is_group:
            send_tg_message(chat_id, "This command is only for group chats / forum topics.", thread_id=thread_id)
            return
        arg = raw_text.split()[1].lower() if len(raw_text.split()) > 1 else ""
        with state_lock:
            sess = state.setdefault("sessions", {}).setdefault(
                session_key,
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "conversation_id": None,
                    "last_step": -1,
                    "verbose": False,
                    "model": None,
                    "thinking": None,
                    "auto_reply": False,
                },
            )
            if arg in ("on", "1", "true", "вкл"):
                new_val = True
            elif arg in ("off", "0", "false", "выкл"):
                new_val = False
            else:
                new_val = not bool(sess.get("auto_reply", False))
            sess["auto_reply"] = new_val
            save_state(state)
        label = "enabled" if new_val else "disabled"
        send_tg_message(
            chat_id,
            f"**Auto-reply in this chat/topic:** `{label}`\n"
            f"Session: `{session_key}`",
            thread_id=thread_id,
            reply_to_message_id=message.get("message_id"),
        )
        return

    if cmd == "/new":
        user_info = message.get("from") or {}
        display_user = (user_info.get("username") or user_info.get("first_name") or "").strip()
        greetings = [
            f"**Welcome back, {display_user}.** Where should we pick up?"
            if display_user
            else "**Welcome back.** Where should we pick up?",
            "**New conversation.** What are we building today?",
            f"**Ready when you are{', ' + display_user if display_user else ''}.** What's next?",
            "**Fresh thread.** What would you like to work on?",
            f"**Clean slate{', ' + display_user if display_user else ''}.** What are we tackling?",
        ]
        chosen_greeting = random.choice(greetings)
        with state_lock:
            prev = state.get("sessions", {}).get(session_key, {})
            new_sess = {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "conversation_id": None,
                "last_step": -1,
                "verbose": bool(prev.get("verbose", False)),
                "model": prev.get("model"),
                "thinking": prev.get("thinking"),
                "project_id": _resolve_session_project(prev),
                "new_greeting": chosen_greeting,
                "auto_reply": bool(prev.get("auto_reply", False)),
                "last_user_msg_id": prev.get("last_user_msg_id"),
                "user_msg_ids": prev.get("user_msg_ids", []),
                "bot_msg_ids": prev.get("bot_msg_ids", []),
                "msg_texts": prev.get("msg_texts", {}),
            }
            state.setdefault("sessions", {})[session_key] = new_sess
            save_state(state)
        live_turns.pop(session_key, None)
        with queue_lock:
            pending_messages.pop(session_key, None)
        text, kb = _render_new_greeting(chosen_greeting, new_sess)
        send_tg_chunk(chat_id, text, thread_id=thread_id, use_html=True, reply_markup=kb)
        return

    if cmd == "/title":
        parts = raw_text.split(maxsplit=1)
        new_title = parts[1].strip() if len(parts) > 1 else ""
        with state_lock:
            conv_id = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        if not conv_id:
            send_tg_message(
                chat_id,
                "No active conversation. Send a message first or pick one via `/sessions`.",
                thread_id=thread_id,
            )
            return
        if not new_title:
            data, rpc_err = _ls_rpc("GetConversation", {"conversationId": conv_id})
            cur_title = ""
            if data:
                c = data.get("conversation") or data
                cur_title = ((c.get("annotations") or {}).get("title") or (c.get("state") or {}).get("summary") or "").strip()
            send_tg_message(
                chat_id,
                f"**Current title:** `{cur_title or conv_id[:8]}`\nUsage: `/title <new title>`",
                thread_id=thread_id,
            )
            return
        _, rpc_err = _ls_rpc(
            "UpdateConversation",
            {"conversationId": conv_id, "annotations": {"title": new_title}},
        )
        if rpc_err:
            send_tg_message(chat_id, f"Failed to update title: `{rpc_err}`", thread_id=thread_id)
        else:
            send_tg_message(chat_id, f"Title updated: `{new_title}`", thread_id=thread_id)
        return

    if cmd == "/version":
        ls_ver = os.environ.get("ANTIGRAVITY_LS_VERSION", "").strip() or "unknown"
        plugin_ver = "unknown"
        pjson = Path(__file__).resolve().parent.parent.parent / "plugin.json"
        if pjson.exists():
            try:
                plugin_ver = json.loads(pjson.read_text(encoding="utf-8")).get("version") or "unknown"
            except Exception:
                pass
        send_tg_message(
            chat_id,
            f"**Versions**\n"
            f"• Antigravity: `{ls_ver}`\n"
            f"• Telegram Bot plugin: `{plugin_ver}`",
            thread_id=thread_id,
        )
        return

    if cmd == "/stats":
        with state_lock:
            conv_id = state.get("sessions", {}).get(session_key, {}).get("conversation_id")
        if not conv_id:
            send_tg_message(chat_id, "No active conversation.", thread_id=thread_id)
            return
        tpath = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.exists():
            tpath = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript_full.jsonl"
        if not tpath.exists():
            send_tg_message(chat_id, f"No transcript found for `{conv_id[:8]}`.", thread_id=thread_id)
            return
        user_msgs = planner_steps = tool_calls = 0
        total_in = total_cache = total_out = last_ctx = 0
        models_cnt: dict[str, int] = {}
        try:
            with tpath.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if d.get("source") == "USER_EXPLICIT" and d.get("type") == "USER_INPUT":
                        user_msgs += 1
                    elif d.get("type") == "PLANNER_RESPONSE":
                        planner_steps += 1
                        in_t = int(d.get("input_tokens") or 0)
                        cache_t = int(d.get("cache_read_tokens") or 0)
                        out_t = int(d.get("output_tokens") or 0)
                        total_in += in_t
                        total_cache += cache_t
                        total_out += out_t
                        if in_t or cache_t:
                            last_ctx = in_t + cache_t
                        m = d.get("model") or "unknown"
                        models_cnt[m] = models_cnt.get(m, 0) + 1
                        tool_calls += len(d.get("tool_calls") or [])
        except Exception as exc:
            send_tg_message(chat_id, f"Failed to read stats: `{exc}`", thread_id=thread_id)
            return

        conv_title = conv_id[:8]
        data, _ = _ls_rpc("GetConversation", {"conversationId": conv_id}, timeout=5)
        if data:
            c = data.get("conversation") or data
            conv_title = ((c.get("annotations") or {}).get("title") or (c.get("state") or {}).get("summary") or conv_title).strip()
        denom = total_in + total_cache
        cache_pct = (total_cache * 100.0 / denom) if denom > 0 else 0.0
        models_str = ", ".join(f"{m} ({cnt})" for m, cnt in models_cnt.items()) or "none"
        send_tg_message(
            chat_id,
            f"**Session Stats**\n"
            f"• Conversation: `{conv_title}` (`{conv_id[:8]}`)\n"
            f"• Activity: `{user_msgs}` user · `{planner_steps}` model steps · `{tool_calls}` tool calls\n"
            f"• Input tokens: `{total_in:,}` · Cached: `{total_cache:,}` (`{cache_pct:.1f}%`)\n"
            f"• Output tokens: `{total_out:,}` · Total: `{total_in + total_cache + total_out:,}`\n"
            f"• Last context: `{last_ctx:,}` tokens\n"
            f"• Models: `{models_str}`",
            thread_id=thread_id,
        )
        return

    if cmd == "/channels":
        ch_text, ch_kb = _build_channels_view(state, current_session_key=session_key)
        send_tg_chunk(
            chat_id,
            ch_text,
            thread_id=thread_id,
            use_html=True,
            reply_markup=ch_kb,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    if cmd == "/sethome":
        with state_lock:
            sess = state.get("sessions", {}).get(session_key, {})
            base_title = sess.get("chat_title") or chat_title or ("DM" if not is_group else f"Chat {chat_id}")
            t_name = sess.get("topic_name") or topic_name
            home_title = f"{base_title} / {t_name}" if (is_group and t_name) else (base_title or "DM")
            state["home"] = {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "session_key": session_key,
                "title": home_title,
            }
            save_state(state)
        send_tg_message(
            chat_id,
            f"Plugin home set to **{home_title}** (`{session_key}`).",
            thread_id=thread_id,
            reply_to_message_id=message.get("message_id") if is_group else None,
        )
        return

    if cmd == "/status":
        with state_lock:
            info = state.get("sessions", {}).get(session_key, {})
        v_mode = "on" if info.get("verbose", False) else "off"
        cur_proj = _project_display_name(_resolve_session_project(info))
        cur_model = _model_display_name(info.get("model"))
        cur_thinking = info.get("thinking") or "default"
        send_tg_message(
            chat_id,
            f"**Session Status**\n"
            f"• Session: `{session_key}`\n"
            f"• Project: `{cur_proj}`\n"
            f"• Conversation: `{info.get('conversation_id') or 'none'}`\n"
            f"• Model: `{cur_model}`\n"
            f"• Thinking: `{cur_thinking}`\n"
            f"• Last step: `{info.get('last_step', -1)}`\n"
            f"• Verbose: `{v_mode}`",
            thread_id=thread_id,
        )
        return

    prompt_parts: list[str] = []
    file_id, suggested_name = extract_incoming_media(message)
    if file_id:
        local_file = download_tg_file(file_id, suggested_name)
        if not local_file:
            send_tg_message(chat_id, "Failed to download file from Telegram.", thread_id=thread_id)
            return
        prompt_parts.append(f"User sent a file: {local_file}")
        if raw_caption:
            prompt_parts.append(f"Caption: {raw_caption}")
        else:
            prompt_parts.append("Inspect the file and respond to the user.")
    elif raw_text:
        prompt_parts.append(raw_text)
    else:
        return

    prompt = "[Telegram Message]\n" + "\n".join(prompt_parts)

    msg_id = message.get("message_id")
    preview_txt = (raw_text or raw_caption or "")[:120]

    # If the current turn is still active, queue this message so the in-flight response
    # finishes streaming cleanly before the next prompt is sent.
    if live_turns.get(session_key, {}).get("active"):
        with queue_lock:
            q = pending_messages.setdefault(session_key, [])
            q.append(
                {
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "prompt": prompt,
                    "msg_id": msg_id,
                    "is_group": is_group,
                    "preview_txt": preview_txt,
                }
            )
            q_len = len(q)
        log(f"Queued message for active session {session_key} (queue={q_len})")
        return

    _dispatch_user_prompt(
        state=state,
        session_key=session_key,
        chat_id=chat_id,
        thread_id=thread_id,
        prompt=prompt,
        msg_id=msg_id,
        is_group=is_group,
        preview_txt=preview_txt,
    )


def _dispatch_user_prompt(
    state: dict,
    session_key: str,
    chat_id: int,
    thread_id: int | None,
    prompt: str,
    msg_id: int | None,
    is_group: bool,
    preview_txt: str,
) -> None:
    """Start a new turn in live_turns, persist user msg metadata, and send prompt to Antigravity."""
    turn = live_turns.setdefault(
        session_key,
        {
            "active": True,
            "started_at": time.monotonic(),
            "typing_at": 0.0,
            "msg_slots": [],
            "last_edit_at": 0.0,
            "reported_tool_steps": set(),
            "reported_content_steps": set(),
            "sent_files": {},
            "plan_msg_id": None,
            "plan_steps": [],
            "plan_focus": "",
            "plan_rendered": "",
            "subagents": [],
            "subagent_msg_id": None,
            "subagent_rendered": "",
            "changed_files": {},
        },
    )
    turn["active"] = True
    turn["started_at"] = time.monotonic()
    turn["msg_slots"] = []
    turn["reported_tool_steps"] = set()
    turn["reported_content_steps"] = set()
    turn["plan_msg_id"] = None
    turn["plan_steps"] = []
    turn["plan_focus"] = ""
    turn["plan_rendered"] = ""
    turn["subagents"] = []
    turn["subagent_msg_id"] = None
    turn["subagent_rendered"] = ""
    turn["changed_files"] = {}
    send_typing(chat_id, thread_id)
    turn["typing_at"] = time.monotonic()

    with state_lock:
        sess = state.setdefault("sessions", {}).setdefault(
            session_key,
            {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "conversation_id": None,
                "last_step": -1,
                "verbose": False,
                "model": None,
                "thinking": None,
            },
        )
        sess["reply_to_msg_id"] = msg_id if is_group else None
        state["last_active_session"] = session_key
        if msg_id is not None:
            sess["last_user_msg_id"] = msg_id
            _append_capped_id(sess.setdefault("user_msg_ids", []), msg_id)
            texts_cache = sess.setdefault("msg_texts", {})
            if preview_txt:
                texts_cache[str(msg_id)] = preview_txt
                if len(texts_cache) > 50:
                    oldest_key = next(iter(texts_cache))
                    texts_cache.pop(oldest_key, None)
            save_state(state)
        conv_id = sess.get("conversation_id")
        selected_model = _resolve_agentapi_model(sess)
        selected_project = _resolve_session_project(sess)

    if not conv_id:
        new_conv_id, create_err = _create_antigravity_conversation(
            prompt, model=selected_model, project_id=selected_project
        )
        if not new_conv_id:
            turn["active"] = False
            send_tg_message(
                chat_id,
                create_err or "Failed to create conversation.",
                thread_id=thread_id,
            )
            return
        with state_lock:
            prev = state.get("sessions", {}).get(session_key, {})
            state.setdefault("sessions", {})[session_key] = {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "conversation_id": new_conv_id,
                "last_step": -1,
                "verbose": bool(prev.get("verbose", False)),
                "model": prev.get("model"),
                "thinking": prev.get("thinking"),
                "project_id": _resolve_session_project(prev),
                "auto_reply": bool(prev.get("auto_reply", False)),
                "last_user_msg_id": prev.get("last_user_msg_id"),
                "user_msg_ids": prev.get("user_msg_ids", []),
                "bot_msg_ids": prev.get("bot_msg_ids", []),
                "msg_texts": prev.get("msg_texts", {}),
            }
            save_state(state)
        log(f"Created conversation {new_conv_id} for session {session_key}")
    else:
        cmd_args = ["send-message", "--as-user"]
        if selected_model:
            cmd_args.append(f"--model={selected_model}")
        cmd_args.extend([conv_id, prompt])
        rc, out, err = run_agentapi(cmd_args)
        if rc != 0:
            turn["active"] = False
            send_tg_message(
                chat_id,
                f"Failed `agentapi send-message` (code {rc}):\n```\n{err or out}\n```",
                thread_id=thread_id,
            )
            return
        log(f"Sent message to conversation {conv_id} from session {session_key}")


BOT_COMMANDS = [
    {"command": "new", "description": "Start a new conversation"},
    {"command": "sessions", "description": "Search and switch active conversation"},
    {"command": "btw", "description": "Ask a quick side question"},
    {"command": "model", "description": "Select model"},
    {"command": "thinking", "description": "Select thinking level"},
    {"command": "reasoning", "description": "Select reasoning level (alias for /thinking)"},
    {"command": "effort", "description": "Select reasoning effort (alias for /thinking)"},
    {"command": "verbose", "description": "Toggle verbose step output"},
    {"command": "autoreply", "description": "Reply to all messages in this group/topic"},
    {"command": "allow", "description": "View or add allowed user/chat IDs"},
    {"command": "title", "description": "Rename current conversation"},
    {"command": "stats", "description": "Show token and activity stats for current session"},
    {"command": "version", "description": "Show Antigravity and plugin versions"},
    {"command": "channels", "description": "Manage bot channels and home"},
    {"command": "sethome", "description": "Set this chat/topic as plugin home"},
    {"command": "status", "description": "Show current session status"},
    {"command": "start", "description": "Connect and show session info"},
]


def init_bot_identity() -> None:
    global BOT_ID, BOT_USERNAME
    for _ in range(5):
        try:
            me = tg_call("getMe", timeout=15)
            if me.get("ok"):
                res = me["result"]
                BOT_ID = res.get("id")
                BOT_USERNAME = res.get("username") or ""
                log(f"Bot identity: @{BOT_USERNAME} (id={BOT_ID})")
                try:
                    tg_call("setMyCommands", {"commands": BOT_COMMANDS}, timeout=15)
                except Exception as cmd_exc:
                    log(f"setMyCommands failed: {cmd_exc}")
                return
        except Exception as exc:
            log(f"getMe failed: {exc}")
            time.sleep(2)


def main() -> None:
    init_bot_identity()
    state = load_state()
    watcher = threading.Thread(
        target=watch_transcripts_and_outbox, args=(state,), daemon=True
    )
    watcher.start()
    log("Telegram sidecar started (Groups/Topics + Smart Split + Streaming + Tool Progress)")

    while True:
        try:
            with state_lock:
                offset = state.get("offset", 0)
            resp = tg_call(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query", "message_reaction"],
                },
                timeout=35,
            )
            if not resp.get("ok"):
                log(f"getUpdates returned not ok: {resp}")
                time.sleep(3)
                continue

            for update in resp.get("result", []):
                upd_id = update.get("update_id")
                if isinstance(upd_id, int):
                    with state_lock:
                        state["offset"] = upd_id + 1
                        save_state(state)
                if "message" in update:
                    handle_message(state, update["message"])
                elif "callback_query" in update:
                    handle_callback_query(state, update["callback_query"])
                elif "message_reaction" in update:
                    handle_message_reaction(state, update["message_reaction"])
        except urllib.error.URLError as exc:
            log(f"Network error in polling: {exc}")
            time.sleep(5)
        except Exception as exc:
            log(f"Unexpected error in polling: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    main()
