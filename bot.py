"""
┌─────────────────────────────────────────────────────────┐
│               SESSION  CONTROL  CENTER  BOT              │
│   Self Destroyer · Terminator · Generate Session (x3)    │
└─────────────────────────────────────────────────────────┘

Three top-level tools, reached from /start:

  • Self Destroyer   — logs OUT the session you send.
  • Terminator       — logs IN with the session you send and kills every
                        OTHER active session on that account.
  • Generate Session — creates a brand-new session for an account you
                        control, in one of three output shapes:
                          - String Session  (Telethon or Pyrogram)
                          - Session File    (.session / sqlite)
                          - Zip Session     (2+ accounts bundled together)

All credentials you type (API_ID / API_HASH / OTP / 2FA password) stay in
memory only for the duration of that conversation step and are discarded
once a flow finishes or is cancelled.
"""

import os
import re
import time
import uuid
import imaplib
import email as email_lib
import json
import base64
import hashlib
import sqlite3
import zipfile
import shutil
import logging
import asyncio

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, Message, CallbackQuery, Bot
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    MessageHandler,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from telethon import TelegramClient as TelethonClient
from telethon.sessions import StringSession as TelethonStringSession, MemorySession, SQLiteSession
from telethon.crypto import AuthKey
from telethon.tl.functions.account import GetAuthorizationsRequest, ResetAuthorizationRequest
from telethon.tl.functions.account import SendVerifyEmailCodeRequest, VerifyEmailRequest
from telethon.tl.types import EmailVerifyPurposeLoginChange, EmailVerificationCode
from telethon.errors import SessionPasswordNeededError as TelethonPasswordNeeded
from telethon.errors import FloodWaitError as TelethonFloodWait
from telethon.errors import PhoneCodeInvalidError as TelethonCodeInvalid
from telethon.errors import PhoneCodeExpiredError as TelethonCodeExpired

from pyrogram import Client as PyroClient
from pyrogram.raw.functions.account import GetAuthorizations, ResetAuthorization
try:
    # Email Changer for Pyrogram-origin sessions. Not verified against a
    # live Pyrogram install — if these names are wrong for the installed
    # version, Email Changer just skips Pyrogram sessions instead of
    # crashing the whole bot (Telethon sessions are unaffected either way).
    from pyrogram.raw.functions.account import SendVerifyEmailCode, VerifyEmail
    from pyrogram.raw.types import EmailVerifyPurposeLoginChange as PyroEmailPurpose
    from pyrogram.raw.types import EmailVerificationCode as PyroEmailCode
    PYRO_EMAIL_SUPPORTED = True
except ImportError:
    SendVerifyEmailCode = VerifyEmail = PyroEmailPurpose = PyroEmailCode = None
    PYRO_EMAIL_SUPPORTED = False
from pyrogram.errors import SessionPasswordNeeded as PyroPasswordNeeded
from pyrogram.errors import FloodWait as PyroFloodWait
from pyrogram.errors import PhoneCodeInvalid as PyroCodeInvalid
from pyrogram.errors import PhoneCodeExpired as PyroCodeExpired

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("session-control-center")

# ───────────────────────── configuration ──────────────────────────
# BOT_TOKEN / BOT_API_ID / BOT_API_HASH belong to the BOT ITSELF and are
# only used to connect to sessions handed to Self Destroyer / Terminator.
# Generate Session always uses API_ID / API_HASH typed in by the user for
# that run, never these.
BOT_TOKEN = os.environ["BOT_TOKEN"]
BOT_API_ID = int(os.environ["API_ID"])
BOT_API_HASH = os.environ["API_HASH"]

# Email Changer — "plus addressing" (Gmail/most providers ignore everything
# after "+" in the local part), so ONE real inbox can receive the
# verification code for every account. Optional: Email Changer just tells
# the user clearly if these aren't set, nothing else breaks without them.
BASE_EMAIL = os.environ.get("BASE_EMAIL", "")
EMAIL_ADDRESS = os.environ.get("EMAIL_ADDRESS", "")
EMAIL_APP_PASSWORD = os.environ.get("EMAIL_APP_PASSWORD", "")
EMAIL_IMAP_HOST = os.environ.get("EMAIL_IMAP_HOST", "imap.gmail.com")
EMAIL_IMAP_PORT = int(os.environ.get("EMAIL_IMAP_PORT", "993"))
EMAIL_WAIT_SECONDS = int(os.environ.get("EMAIL_WAIT_SECONDS", "180"))
EMAIL_BULK_DELAY_SECONDS = int(os.environ.get("EMAIL_BULK_DELAY_SECONDS", "5"))

WORK_DIR = "work"

MODE_DESTROYER = "destroyer"
MODE_TERMINATOR = "terminator"
MODE_INFO = "info"
MODE_CONV_T2P = "conv_t2p"
MODE_CONV_P2T = "conv_p2t"
MODE_CONV_T2G = "conv_t2g"
MODE_CONV_P2G = "conv_p2g"


def flood_wait_seconds(e: Exception):
    """Returns the wait time in seconds if e is a flood-wait error from
    either library, else None."""
    if isinstance(e, TelethonFloodWait):
        return getattr(e, "seconds", None)
    if isinstance(e, PyroFloodWait):
        return getattr(e, "value", None)
    return None

DIVIDER = "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈"

_SMALL_CAPS = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
)


def sc(text: str) -> str:
    """Normal font — kept as a no-op (rather than removing ~40 call sites)
    so every existing sc(...) call across the bot renders as plain text."""
    return text


def banner(title: str, body: str = "") -> str:
    out = f"*{sc(title)}*\n{DIVIDER}\n"
    if body:
        out += f"\n{body}"
    return out


async def deliver_sensitive(update: Update, context: ContextTypes.DEFAULT_TYPE, *,
                             text: str = None, document_path: str = None,
                             caption: str = None, parse_mode: str = None) -> bool:
    """Sends a session string/file to the USER'S OWN DM, never into whatever
    chat (possibly a group) the command happened to run in. If the bot can't
    message them privately yet (they've never opened a DM with it), nothing
    sensitive is sent anywhere — they're told to DM the bot first, with no
    fallback that would leak a session into a group. Returns True if the DM
    actually went through."""
    user_id = update.effective_user.id
    same_chat = update.effective_chat.id == user_id  # already a private chat with the bot
    try:
        if document_path:
            await context.bot.send_document(user_id, document_path, caption=caption, parse_mode=parse_mode)
        else:
            await context.bot.send_message(user_id, text, parse_mode=parse_mode)
    except TelegramError:
        await update.message.reply_text(
            "⚠️ I couldn't DM you this — please message me privately first "
            "(tap my name, hit /start there), then run this again. "
            "Nothing sensitive is sent into this chat."
        )
        return False

    if not same_chat:
        await update.message.reply_text("✅ Sent to your DM — check your private chat with me.")
    return True


_PROTECTED_RE = re.compile(r"(@\w+|/[a-zA-Z_]+|https?://\S+|`[^`]*`)")


def sc_safe(text: str) -> str:
    """Like sc(), but leaves @mentions, /commands, and URLs untouched so
    they stay tappable/clickable in Telegram."""
    parts = _PROTECTED_RE.split(text)
    return "".join(p if _PROTECTED_RE.fullmatch(p) else sc(p) for p in parts)


# Patch every outgoing text/caption so the WHOLE bot — not just headings —
# renders in small caps, without editing every single call site. sc() only
# ever touches plain ASCII a-z, so it's safe to run on text that may already
# be partly converted, on URLs, on digits, on Markdown syntax, etc.
def _scify(value):
    return sc_safe(value) if isinstance(value, str) else value


# Escape legacy-Markdown special characters in dynamic/user-supplied text
# (names, usernames, etc.) before it gets interpolated into a parse_mode=
# "Markdown" message. Without this, an unbalanced "_", "*", "[", "`" etc.
# coming from Telegram (e.g. someone's first_name or @username) makes
# Telegram reject the whole message with "Can't parse entities" and crashes
# the handler.
_MD_ESCAPE_RE = re.compile(r"([_*\[\]()`])")


def md_escape(text) -> str:
    """Escape Telegram legacy-Markdown special chars in untrusted/dynamic text."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    return _MD_ESCAPE_RE.sub(r"\\\1", text)


_orig_msg_reply_text = Message.reply_text
_orig_msg_reply_document = Message.reply_document
_orig_cbq_edit_message_text = CallbackQuery.edit_message_text
_orig_bot_send_message = Bot.send_message
_orig_bot_send_document = Bot.send_document

try:
    from telegram.error import BadRequest as _TgBadRequest
except Exception:  # pragma: no cover - defensive, telegram always has this
    _TgBadRequest = None


def _is_entity_parse_error(exc) -> bool:
    return _TgBadRequest is not None and isinstance(exc, _TgBadRequest) and "parse entities" in str(exc).lower()


async def _send_with_markdown_fallback(fn, *args, **kwargs):
    """Call fn(*args, **kwargs); if Telegram rejects it for unbalanced
    Markdown entities, retry once with parse_mode stripped instead of
    letting the handler crash (which otherwise kills the whole update)."""
    try:
        return await fn(*args, **kwargs)
    except Exception as e:
        if _is_entity_parse_error(e) and kwargs.get("parse_mode"):
            log.warning("Markdown parse error, retrying without parse_mode: %s", e)
            kwargs = {**kwargs, "parse_mode": None}
            return await fn(*args, **kwargs)
        raise


async def _patched_msg_reply_text(self, text=None, *args, **kwargs):
    return await _send_with_markdown_fallback(_orig_msg_reply_text, self, _scify(text), *args, **kwargs)


async def _patched_msg_reply_document(self, *args, caption=None, **kwargs):
    return await _orig_msg_reply_document(self, *args, caption=_scify(caption), **kwargs)


async def _patched_cbq_edit_message_text(self, text=None, *args, **kwargs):
    return await _send_with_markdown_fallback(_orig_cbq_edit_message_text, self, _scify(text), *args, **kwargs)


async def _patched_bot_send_message(self, chat_id, text=None, *args, **kwargs):
    return await _send_with_markdown_fallback(_orig_bot_send_message, self, chat_id, _scify(text), *args, **kwargs)


async def _patched_bot_send_document(self, chat_id, *args, caption=None, **kwargs):
    return await _orig_bot_send_document(self, chat_id, *args, caption=_scify(caption), **kwargs)


Message.reply_text = _patched_msg_reply_text
Message.reply_document = _patched_msg_reply_document
CallbackQuery.edit_message_text = _patched_cbq_edit_message_text
Bot.send_message = _patched_bot_send_message
Bot.send_document = _patched_bot_send_document


# ════════════════════════════════════════════════════════════════
#  MANUAL SQLITE FALLBACK (for third-party schemas, e.g. TurboTel)
# ════════════════════════════════════════════════════════════════

def manual_telethon_session_from_sqlite(session_file_path: str):
    conn = sqlite3.connect(session_file_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT dc_id, server_address, port, auth_key FROM sessions LIMIT 1")
        row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        raise RuntimeError("no row in sessions table")

    dc_id, server_address, port, auth_key_bytes = row
    if not auth_key_bytes or len(auth_key_bytes) < 256:
        raise RuntimeError("auth_key missing or too short")

    session = MemorySession()
    session.set_dc(dc_id, server_address, port)
    session.auth_key = AuthKey(data=auth_key_bytes)
    return session


# ════════════════════════════════════════════════════════════════
#  SESSION DEDUPE — like Merger, but identifies each session by its real
#  Telegram account (me.id), keeps only the FIRST copy of each account,
#  and silently drops every later duplicate. Built for big messy batches
#  (hundreds of files): no per-file messages (would spam the chat / risk
#  Telegram rate-limiting the bot's own replies) — one progress message is
#  edited in place instead, and a FloodWait from Telegram is waited out and
#  retried rather than treated as a failure.
# ════════════════════════════════════════════════════════════════

DEDUPE_PROGRESS_EVERY = 25
DEDUPE_PACE_SECONDS = 0.3  # small gap between checks so we don't hammer Telegram


# ════════════════════════════════════════════════════════════════
#  REGENERATE SESSIONS — a SEPARATE feature from normal Generate (that one
#  is untouched). Takes a zip of EXISTING valid .session files. For each:
#    1. Logs in with the OLD session (bot's own BOT_API_ID/HASH — fine for
#       just reading, no new session is created from this) to confirm it's
#       valid and read its phone number. Stays connected.
#    2. A brand-new client, using one of the user-supplied API_ID/HASH pairs
#       (max MAX_SESSIONS_PER_API_PAIR sessions per pair), requests a fresh
#       login code for that same phone. Because the OLD client is STILL
#       connected right now, Telegram treats this as "another device is
#       already active" and delivers the new code AS AN IN-APP MESSAGE
#       (777000) — not SMS/call — regardless of which api_id asked for it.
#    3. The OLD client reads that message and extracts the code — no manual
#       typing needed.
#    4. The NEW client signs in with that code, producing a brand-new
#       session string under the chosen API_ID/HASH, sent straight to DM.
#  NOTE: the live Telegram calls here (requesting a code while another
#  session is active, then reading it back from 777000) follow the same
#  pattern already proven in a different bot, but have not been exercised
#  against live Telegram from inside *this* codebase — verify the first
#  real run carefully.
# ════════════════════════════════════════════════════════════════

MAX_SESSIONS_PER_API_PAIR = 15
REGEN_CODE_WAIT_SECONDS = int(os.environ.get("REGEN_CODE_WAIT_SECONDS", "45"))
REGEN_CODE_POLL_SECONDS = 2
TELEGRAM_SERVICE_ID = 777000
_CODE_RE = re.compile(r"\b(\d{4,7})\b")


def regen_done_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Done collecting — continue", callback_data="regendone:yes")],
    ])


def regen_confirm_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Begin", callback_data="regenbegin:yes")],
    ])


async def process_one_regen_candidate(state: dict, path: str, display_name: str):
    path_no_ext = path[:-len(".session")] if path.endswith(".session") else path

    client, lib = None, None
    try:
        client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
        lib = "Telethon"
    except Exception:
        try:
            client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
            lib = "Pyrogram"
        except Exception:
            client = None

    if client is None:
        state["invalid"] += 1
        return

    try:
        me = await client.get_me()
    except Exception:
        state["invalid"] += 1
        await disconnect_quietly(client, lib)
        return
    await disconnect_quietly(client, lib)

    label = phone_label(me)
    if not label.startswith("+"):
        # No real phone number on this account — can't request a new code for it.
        state["invalid"] += 1
        return

    if label in state["seen_phones"]:
        state["duplicates"] += 1
        return

    state["seen_phones"].add(label)
    state["sessions"].append({"path": path, "lib": lib, "phone": label, "label": label})


def _regen_progress_text(done: int, total: int, state: dict) -> str:
    return (
        f"🔎 Checking {done}/{total}...\n"
        f"✅ Valid so far: {len(state['sessions'])}\n"
        f"♻️ Duplicate accounts skipped: {state['duplicates']}\n"
        f"⚪ Invalid / logged-out: {state['invalid']}"
    )


async def handle_regen_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["regen_state"]
    if state["dir"] is None:
        state["dir"] = await merge_dir_for(update)

    doc = update.message.document
    fname = doc.file_name or "file"
    local_path = os.path.join(state["dir"], f"{len(state['sessions']) + state['invalid']}_{fname}")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    session_paths = []
    if fname.lower().endswith(".session"):
        session_paths = [(local_path, fname)]
    elif fname.lower().endswith(".zip"):
        extract_dir = local_path + "_x"
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        for dirpath, _, files in os.walk(extract_dir):
            for f in files:
                if f.endswith(".session"):
                    session_paths.append((os.path.join(dirpath, f), f))
        if not session_paths:
            await update.message.reply_text("⚠️ No .session files found inside that zip.")
            return
    else:
        await update.message.reply_text("Send a .session file, or a .zip containing .session files.")
        return

    total = len(session_paths)
    progress_msg = await update.message.reply_text(_regen_progress_text(0, total, state))
    for i, (p, name) in enumerate(session_paths, start=1):
        await process_one_regen_candidate(state, p, name)
        if i % 25 == 0 or i == total:
            try:
                await progress_msg.edit_text(_regen_progress_text(i, total, state))
            except Exception:
                pass
        if i < total:
            await asyncio.sleep(0.3)

    await update.message.reply_text(
        f"Batch of {total} file(s) done — {len(state['sessions'])} valid so far.\n\n"
        f"Send more .session files / .zip(s), or tap Done when you're ready to continue.",
        reply_markup=regen_done_keyboard(),
    )


async def on_regen_collect_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    state = context.user_data.get("regen_state")

    if not state or not state["sessions"]:
        await query.edit_message_text("No valid sessions were collected yet.")
        return

    n = len(state["sessions"])
    needed = -(-n // MAX_SESSIONS_PER_API_PAIR)  # ceil division
    state["needed_pairs"] = needed
    state["api_pairs"] = []
    state["step"] = "collect_api"

    extra = []
    if state["duplicates"]:
        extra.append(f"{state['duplicates']} duplicate account(s) skipped")
    if state["invalid"]:
        extra.append(f"{state['invalid']} invalid/skipped")
    extra_text = f" ({', '.join(extra)})" if extra else ""

    await query.edit_message_text(
        f"✅ {n} valid session(s) collected{extra_text}.\n\n"
        f"To keep new logins under {MAX_SESSIONS_PER_API_PAIR} per API_ID, you need "
        f"*{needed}* API_ID/API_HASH pair(s) (max {MAX_SESSIONS_PER_API_PAIR} sessions each).\n\n"
        f"Send API_ID for pair 1/{needed}:",
        parse_mode="Markdown",
    )


async def handle_regen_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["regen_state"]
    step = state["step"]
    text = (update.message.text or "").strip()

    if step != "collect_api":
        await update.message.reply_text("Send a .session file or a .zip containing .session files.")
        return

    if "pending_api_id" not in state:
        if not text.isdigit():
            await update.message.reply_text("⚠️ API_ID must be numeric. Send it again:")
            return
        state["pending_api_id"] = int(text)
        await update.message.reply_text(
            f"Now send API_HASH for pair {len(state['api_pairs']) + 1}/{state['needed_pairs']}:"
        )
        return

    state["api_pairs"].append({"api_id": state.pop("pending_api_id"), "api_hash": text})
    done_pairs = len(state["api_pairs"])
    if done_pairs < state["needed_pairs"]:
        await update.message.reply_text(
            f"✅ Pair {done_pairs}/{state['needed_pairs']} saved.\n\n"
            f"Send API_ID for pair {done_pairs + 1}/{state['needed_pairs']}:"
        )
        return

    state["step"] = "confirm"
    await update.message.reply_text(
        f"All {state['needed_pairs']} pair(s) saved.\n\n"
        f"Tap below when ready — I'll go through all {len(state['sessions'])} session(s) "
        f"one by one. This takes a while (each one waits for its own fresh code).",
        reply_markup=regen_confirm_keyboard(),
    )


def _api_pair_for_index(state: dict, index: int) -> dict:
    pair_idx = index // MAX_SESSIONS_PER_API_PAIR
    return state["api_pairs"][min(pair_idx, len(state["api_pairs"]) - 1)]


async def _fetch_self_sent_code(old_client, lib: str, since_ts: float):
    deadline = asyncio.get_event_loop().time() + REGEN_CODE_WAIT_SECONDS
    while asyncio.get_event_loop().time() < deadline:
        try:
            if lib == "Telethon":
                messages = await old_client.get_messages(TELEGRAM_SERVICE_ID, limit=5)
                for m in messages:
                    msg_ts = m.date.timestamp() if m.date else 0
                    if msg_ts >= since_ts:
                        match = _CODE_RE.search(m.message or "")
                        if match:
                            return match.group(1)
            else:  # Pyrogram
                async for m in old_client.get_chat_history(TELEGRAM_SERVICE_ID, limit=5):
                    msg_date = m.date
                    msg_ts = msg_date.timestamp() if hasattr(msg_date, "timestamp") else (msg_date or 0)
                    if msg_ts >= since_ts:
                        match = _CODE_RE.search(m.text or m.caption or "")
                        if match:
                            return match.group(1)
        except Exception:
            pass
        await asyncio.sleep(REGEN_CODE_POLL_SECONDS)
    return None


async def _new_client_for_format(output_format: str, api_id: int, api_hash: str, file_path: str = None):
    """Creates the brand-new (not-yet-signed-in) client for the chosen
    output format. 'zip' uses a real file-backed Telethon session so the
    result is a normal .session file; the other two are in-memory."""
    if output_format == "pyrogram":
        client = PyroClient(name="mem", api_id=api_id, api_hash=api_hash, in_memory=True)
        await client.connect()
        return client
    if output_format == "zip":
        client = TelethonClient(file_path, api_id, api_hash)
        await client.connect()
        return client
    client = TelethonClient(TelethonStringSession(), api_id, api_hash)
    await client.connect()
    return client


async def run_regen_batch(context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int, state: dict):
    sessions = state["sessions"]
    output_format = state["output_format"]
    total = len(sessions)
    done_ok, failed = 0, 0
    zip_file_paths = []  # only used for output_format == "zip"

    for idx, item in enumerate(sessions):
        phone = item["phone"]
        old_path_no_ext = item["path"][:-len(".session")] if item["path"].endswith(".session") else item["path"]
        old_lib = item["lib"]
        api_pair = _api_pair_for_index(state, idx)

        old_client = None
        new_client = None
        try:
            # Reconnect with the OLD session and keep it alive during this step.
            if old_lib == "Telethon":
                old_client = await get_authorized_telethon_client(session_path_no_ext=old_path_no_ext)
            else:
                old_client = await get_authorized_pyrogram_client(session_path_no_ext=old_path_no_ext)

            since_ts = time.time()  # wall-clock, compared against message dates below

            new_file_path = None
            if output_format == "zip":
                new_file_path = os.path.join(state["dir"], f"regen_{safe_phone(phone)}")
            new_client = await _new_client_for_format(
                output_format, api_pair["api_id"], api_pair["api_hash"], file_path=new_file_path
            )

            if output_format == "pyrogram":
                sent = await new_client.send_code(phone)
            else:
                sent = await new_client.send_code_request(phone)

            code = await _fetch_self_sent_code(old_client, old_lib, since_ts)
            if not code:
                failed += 1
                await context.bot.send_message(chat_id, f"⏱️ {phone} — no code arrived in time. Skipped.")
                continue

            try:
                if output_format == "pyrogram":
                    await new_client.sign_in(phone_number=phone, phone_code_hash=sent.phone_code_hash, phone_code=code)
                else:
                    await new_client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            except (TelethonPasswordNeeded, PyroPasswordNeeded):
                failed += 1
                await context.bot.send_message(
                    chat_id,
                    f"🔒 {phone} — has 2-Step Verification, can't be fully automated. Skipped."
                )
                continue

            done_ok += 1
            if output_format == "pyrogram":
                new_string = await new_client.export_session_string()
                await context.bot.send_message(chat_id, f"🔑 *{phone}*\n`{new_string}`", parse_mode="Markdown")
            elif output_format == "zip":
                new_client.session.save()
                zip_file_paths.append((new_file_path + ".session", phone))
            else:
                new_string = new_client.session.save()
                await context.bot.send_message(chat_id, f"🔑 *{phone}*\n`{new_string}`", parse_mode="Markdown")
        except Exception as e:
            failed += 1
            await context.bot.send_message(chat_id, f"❌ {phone} — {type(e).__name__}: {e}. Skipped.")
        finally:
            if old_client is not None:
                await disconnect_quietly(old_client, old_lib)
            if new_client is not None:
                new_lib = "Pyrogram" if output_format == "pyrogram" else "Telethon"
                await disconnect_quietly(new_client, new_lib)
        await asyncio.sleep(1)

    if output_format == "zip" and zip_file_paths:
        zip_path = os.path.join(state["dir"], "regenerated_sessions.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for fpath, phone in zip_file_paths:
                zf.write(fpath, arcname=f"{safe_phone(phone)}.session")
        try:
            await context.bot.send_document(
                chat_id, zip_path,
                caption=f"📦 {len(zip_file_paths)} regenerated .session file(s) — keep this private.",
            )
        except TelegramError:
            await context.bot.send_message(chat_id, "⚠️ Couldn't deliver the final zip — DM me first, then try again.")

    await context.bot.send_message(
        chat_id,
        f"✅ Done — {done_ok}/{total} new session(s) ready, {failed} skipped.",
        reply_markup=back_to_menu_keyboard(),
    )


async def on_regen_begin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    state = context.user_data.get("regen_state")
    if not state or state.get("step") != "confirm":
        await query.edit_message_text("Nothing to begin — this flow may have expired.")
        return

    user_id = update.effective_user.id
    try:
        await context.bot.send_message(
            user_id,
            f"▶️ Starting your Regenerate Sessions batch — {len(state['sessions'])} session(s). "
            f"New strings will be sent here one by one as they're ready."
        )
    except TelegramError:
        await query.edit_message_text(
            "⚠️ I can't DM you yet — please message me privately first (/start there), "
            "then tap Begin again. Nothing has started."
        )
        return

    state["step"] = "running"
    await query.edit_message_text(f"▶️ Started — check your DM for progress and new strings.")
    asyncio.create_task(run_regen_batch(context, user_id, user_id, dict(state)))
    context.user_data.pop("regen_state", None)


def dedupe_done_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Done — build deduped zip", callback_data="dedupedone:yes")],
    ])


async def process_one_dedupe_session(state: dict, path: str, display_name: str):
    path_no_ext = path[:-len(".session")] if path.endswith(".session") else path

    client, lib = None, None
    try:
        client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
        lib = "Telethon"
    except Exception:
        try:
            client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
            lib = "Pyrogram"
        except Exception:
            client = None

    if client is None:
        state["invalid"] += 1
        return

    try:
        me = await client.get_me()
    except Exception as e:
        wait_s = flood_wait_seconds(e)
        await disconnect_quietly(client, lib)
        if wait_s:
            # Telegram asked us to slow down — honor it, then retry this same
            # file once rather than counting it as invalid.
            await asyncio.sleep(min(wait_s, 120) + 1)
            return await process_one_dedupe_session(state, path, display_name)
        state["invalid"] += 1
        return

    await disconnect_quietly(client, lib)

    uid = me.id
    if uid in state["seen_ids"]:
        state["duplicates"] += 1
        return

    state["seen_ids"].add(uid)
    label = phone_label(me)
    final_name = f"{label.lstrip('+@')}.session"
    state["unique_items"].append({"path": path, "label": label, "name": final_name})


def _dedupe_progress_text(done: int, total: int, state: dict) -> str:
    return (
        f"🔎 Checking {done}/{total}...\n"
        f"✅ Unique accounts so far: {len(state['unique_items'])}\n"
        f"♻️ Duplicates skipped: {state['duplicates']}\n"
        f"⚪ Invalid / logged-out: {state['invalid']}"
    )


async def handle_dedupe_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["dedupe_state"]
    if state["dir"] is None:
        state["dir"] = await merge_dir_for(update)

    doc = update.message.document
    fname = doc.file_name or "file"
    local_path = os.path.join(state["dir"], f"{state['total_seen']}_{fname}")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    session_paths = []
    if fname.lower().endswith(".session"):
        session_paths = [(local_path, fname)]
    elif fname.lower().endswith(".zip"):
        extract_dir = local_path + "_x"
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        for dirpath, _, files in os.walk(extract_dir):
            for f in files:
                if f.endswith(".session"):
                    p = os.path.join(dirpath, f)
                    session_paths.append((p, f))
        if not session_paths:
            await update.message.reply_text("⚠️ No .session files found inside that zip.")
            return
    else:
        await update.message.reply_text("Send a .session file, or a .zip containing .session files.")
        return

    total = len(session_paths)
    state["total_seen"] += total
    progress_msg = await update.message.reply_text(_dedupe_progress_text(0, total, state))

    for i, (p, name) in enumerate(session_paths, start=1):
        await process_one_dedupe_session(state, p, name)
        if i % DEDUPE_PROGRESS_EVERY == 0 or i == total:
            try:
                await progress_msg.edit_text(_dedupe_progress_text(i, total, state))
            except Exception:
                pass  # "message not modified" or a transient edit error — keep going regardless
        if i < total:
            await asyncio.sleep(DEDUPE_PACE_SECONDS)

    await update.message.reply_text(
        f"Batch of {total} file(s) done.\n\n"
        f"✅ Unique accounts so far: {len(state['unique_items'])}\n"
        f"♻️ Duplicates skipped so far: {state['duplicates']}\n"
        f"⚪ Invalid / logged-out so far: {state['invalid']}\n\n"
        f"Send more .session files / .zip(s), or tap Done to build the deduped zip.",
        reply_markup=dedupe_done_keyboard(),
    )


async def on_dedupe_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    state = context.user_data.get("dedupe_state")

    if not state or not state["unique_items"]:
        await query.edit_message_text("No unique, valid sessions were collected yet.")
        return

    chat_id = update.effective_chat.id
    zip_dir = state["dir"] or await merge_dir_for(update)
    zip_path = os.path.join(zip_dir, "deduped_sessions.zip")

    used = {}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in state["unique_items"]:
            name = item["name"]
            if name in used:
                used[name] += 1
                base, ext = os.path.splitext(name)
                name = f"{base}_{used[name]}{ext}"
            else:
                used[name] = 0
            zf.write(item["path"], arcname=name)

    summary = (
        f"✅ Done — {state['total_seen']} file(s) in.\n\n"
        f"📦 Unique accounts: {len(state['unique_items'])}\n"
        f"♻️ Duplicates removed: {state['duplicates']}\n"
        f"⚪ Invalid / logged-out: {state['invalid']}"
    )
    await query.edit_message_text(summary)
    await deliver_sensitive(
        update, context, document_path=zip_path,
        caption=f"📦 {len(state['unique_items'])} unique .session file(s) — keep this private.",
    )
    await context.bot.send_message(chat_id, "All done 👍", reply_markup=back_to_menu_keyboard())

    shutil.rmtree(os.path.join(WORK_DIR, str(chat_id)), ignore_errors=True)
    context.user_data.pop("dedupe_state", None)


# ════════════════════════════════════════════════════════════════
#  SESSION CHANGER — Telethon ⇄ Pyrogram format conversion
#  Same underlying (dc_id, auth_key, user_id) just rewritten into the
#  other library's own session format — nothing new is authorized.
# ════════════════════════════════════════════════════════════════

# Known production DC server IPs (public Telegram infrastructure info,
# not account-specific) — needed because Pyrogram sessions don't store
# an IP, only a dc_id; Telethon's file format wants one.
DC_ADDRESSES = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130",
}

PYRO_SCHEMA = """
CREATE TABLE sessions (
    dc_id     INTEGER PRIMARY KEY,
    api_id    INTEGER,
    test_mode INTEGER,
    auth_key  BLOB,
    date      INTEGER NOT NULL,
    user_id   INTEGER,
    is_bot    INTEGER DEFAULT 0
);

CREATE TABLE peers (
    id             INTEGER PRIMARY KEY,
    access_hash    INTEGER,
    type           INTEGER NOT NULL,
    username       TEXT,
    phone_number   TEXT,
    last_update_on INTEGER NOT NULL DEFAULT (CAST(STRFTIME('%s', 'now') AS INTEGER))
);

CREATE TABLE version (
    number INTEGER PRIMARY KEY
);
"""
PYRO_SCHEMA_VERSION = 3


def write_pyrogram_session_file(path_no_ext, dc_id, auth_key_bytes, user_id, is_bot=False):
    session_path = path_no_ext + ".session"
    if os.path.exists(session_path):
        os.remove(session_path)
    conn = sqlite3.connect(session_path)
    try:
        conn.executescript(PYRO_SCHEMA)
        conn.execute("INSERT INTO version VALUES (?)", (PYRO_SCHEMA_VERSION,))
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (dc_id, None, 0, auth_key_bytes, int(time.time()), user_id, int(bool(is_bot))),
        )
        conn.commit()
    finally:
        conn.close()
    return session_path


def manual_pyrogram_session_read(session_file_path):
    conn = sqlite3.connect(session_file_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT dc_id, auth_key, user_id, is_bot FROM sessions LIMIT 1")
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        raise RuntimeError("no row in sessions table")
    dc_id, auth_key_bytes, user_id, is_bot = row
    if not auth_key_bytes or len(auth_key_bytes) < 256:
        raise RuntimeError("auth_key missing or too short")
    return dc_id, auth_key_bytes, user_id, bool(is_bot)


def write_telethon_session_file(path_no_ext, dc_id, auth_key_bytes, user_id=None):
    session_path = path_no_ext + ".session"
    if os.path.exists(session_path):
        os.remove(session_path)
    sq = SQLiteSession(path_no_ext)
    server_address = DC_ADDRESSES.get(dc_id, DC_ADDRESSES[2])
    sq.set_dc(dc_id, server_address, 443)
    sq.auth_key = AuthKey(data=auth_key_bytes)
    sq.save()
    sq.close()
    return session_path


# Gogram's modern string-session format (reverse-engineered from the
# open-source github.com/mtgo-labs/session-converter implementation):
#   "1BvE" + base64_urlsafe_no_padding(JSON({key, hash, dc_id, ip_addr, app_id}))
# where key/hash are themselves base64-STANDARD strings inside the JSON
# (Go's encoding/json marshals []byte fields as base64.StdEncoding).
GOGRAM_PREFIX = "1BvE"


def encode_gogram_session_string(dc_id, auth_key_bytes, app_id=0):
    auth_key_hash = hashlib.sha1(auth_key_bytes).digest()[:8]
    obj = {
        "key": base64.b64encode(auth_key_bytes).decode(),
        "hash": base64.b64encode(auth_key_hash).decode(),
        "dc_id": dc_id,
        "ip_addr": DC_ADDRESSES.get(dc_id, DC_ADDRESSES[2]),
        "app_id": app_id,
    }
    data = json.dumps(obj, separators=(",", ":")).encode()
    return GOGRAM_PREFIX + base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def self_check_gogram_string(s):
    """Structural round-trip check (can't runtime-test against real gogram
    since it's a Go library) — confirms the string decodes back to a
    256-byte key with the right dc_id, catching encoding bugs on our end."""
    if not s.startswith(GOGRAM_PREFIX):
        raise ValueError("missing prefix")
    padded = s[len(GOGRAM_PREFIX):]
    padded += "=" * (-len(padded) % 4)
    data = base64.urlsafe_b64decode(padded)
    obj = json.loads(data)
    key = base64.b64decode(obj["key"])
    if len(key) != 256:
        raise ValueError(f"auth key is {len(key)} bytes, expected 256")
    return obj["dc_id"]


async def convert_telethon_to_gogram(display_name, out_dir, session_path_no_ext=None, session_string=None):
    """Returns (ok, line, None) — gogram output is a string, not a file."""
    try:
        client = await get_authorized_telethon_client(session_path_no_ext, session_string)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: not a valid/authorized Telethon session ({type(e).__name__})", None

    try:
        me = await client.get_me()
        label = phone_label(me)
        dc_id = client.session.dc_id
        auth_key_bytes = client.session.auth_key.key
    except Exception as e:
        await disconnect_quietly(client, "Telethon")
        return False, f"❌ Failed — {display_name}: couldn't read session data ({type(e).__name__})", None

    await disconnect_quietly(client, "Telethon")

    try:
        gstring = encode_gogram_session_string(dc_id, auth_key_bytes, app_id=BOT_API_ID)
        self_check_gogram_string(gstring)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: couldn't encode Gogram string ({type(e).__name__})", None

    return True, f"Converted {label} → Gogram\n`{gstring}`", None


async def convert_pyrogram_to_gogram(display_name, out_dir, session_path_no_ext=None, session_string=None):
    """Returns (ok, line, None) — gogram output is a string, not a file."""
    try:
        if session_path_no_ext:
            dc_id, auth_key_bytes, user_id, is_bot = manual_pyrogram_session_read(session_path_no_ext + ".session")
            label = f"id:{user_id}" if user_id else display_name
            app_id = BOT_API_ID
        else:
            client = await get_authorized_pyrogram_client(session_string=session_string)
            try:
                me = await client.get_me()
                label = phone_label(me)
                dc_id = await client.storage.dc_id()
                auth_key_bytes = await client.storage.auth_key()
                try:
                    app_id = await client.storage.api_id() or BOT_API_ID
                except Exception:
                    app_id = BOT_API_ID
            finally:
                await disconnect_quietly(client, "Pyrogram")
    except Exception as e:
        return False, f"❌ Failed — {display_name}: not a valid/authorized Pyrogram session ({type(e).__name__})", None

    try:
        gstring = encode_gogram_session_string(dc_id, auth_key_bytes, app_id=app_id)
        self_check_gogram_string(gstring)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: couldn't encode Gogram string ({type(e).__name__})", None

    return True, f"Converted {label} → Gogram\n`{gstring}`", None


async def convert_telethon_to_pyrogram(display_name, out_dir, session_path_no_ext=None, session_string=None):
    """Returns (ok, line, file_path_or_None)."""
    try:
        client = await get_authorized_telethon_client(session_path_no_ext, session_string)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: not a valid/authorized Telethon session ({type(e).__name__})", None

    try:
        me = await client.get_me()
        label = phone_label(me)
        dc_id = client.session.dc_id
        auth_key_bytes = client.session.auth_key.key
        user_id = me.id
        is_bot = bool(getattr(me, "bot", False))
    except Exception as e:
        await disconnect_quietly(client, "Telethon")
        return False, f"❌ Failed — {display_name}: couldn't read session data ({type(e).__name__})", None

    await disconnect_quietly(client, "Telethon")

    out_name = f"pyro_{safe_phone(label)}" if label.startswith("+") else f"pyro_{user_id}"
    out_path_no_ext = os.path.join(out_dir, out_name)
    try:
        session_path = write_pyrogram_session_file(out_path_no_ext, dc_id, auth_key_bytes, user_id, is_bot)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: couldn't write Pyrogram file ({type(e).__name__})", None

    # self-verify: make sure the freshly written file actually loads via Pyrogram
    try:
        check_client = await get_authorized_pyrogram_client(session_path_no_ext=out_path_no_ext)
        await disconnect_quietly(check_client, "Pyrogram")
    except Exception as e:
        return False, f"❌ Failed — {display_name}: converted file didn't verify ({type(e).__name__})", None

    return True, f"Converted {label} → Pyrogram", session_path


async def convert_pyrogram_to_telethon(display_name, out_dir, session_path_no_ext=None, session_string=None):
    """Returns (ok, line, file_path_or_None)."""
    try:
        if session_path_no_ext:
            dc_id, auth_key_bytes, user_id, is_bot = manual_pyrogram_session_read(session_path_no_ext + ".session")
            label = f"id:{user_id}" if user_id else display_name
        else:
            client = await get_authorized_pyrogram_client(session_string=session_string)
            try:
                me = await client.get_me()
                label = phone_label(me)
                dc_id = await client.storage.dc_id()
                auth_key_bytes = await client.storage.auth_key()
                user_id = await client.storage.user_id()
            finally:
                await disconnect_quietly(client, "Pyrogram")
    except Exception as e:
        return False, f"❌ Failed — {display_name}: not a valid/authorized Pyrogram session ({type(e).__name__})", None

    out_name = f"telethon_{safe_phone(label)}" if isinstance(label, str) and label.startswith("+") else f"telethon_{user_id}"
    out_path_no_ext = os.path.join(out_dir, out_name)
    try:
        session_path = write_telethon_session_file(out_path_no_ext, dc_id, auth_key_bytes, user_id)
    except Exception as e:
        return False, f"❌ Failed — {display_name}: couldn't write Telethon file ({type(e).__name__})", None

    # self-verify: make sure the freshly written file actually loads via Telethon
    try:
        check_client = await get_authorized_telethon_client(session_path_no_ext=out_path_no_ext)
        await disconnect_quietly(check_client, "Telethon")
    except Exception as e:
        return False, f"❌ Failed — {display_name}: converted file didn't verify ({type(e).__name__})", None

    return True, f"Converted {label} → Telethon", session_path


async def process_and_report_convert(update: Update, direction, session_files, string_entries):
    total = len(session_files) + len(string_entries)
    if total == 0:
        await update.message.reply_text("⚠️ No session files or string sessions found.")
        return

    await update.message.reply_text(f"🔎 Found {total} session(s). Converting one by one...")

    chat_id = update.effective_chat.id
    out_dir = os.path.join(WORK_DIR, str(chat_id), "converted")
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)

    convert_fn = {
        MODE_CONV_T2P: convert_telethon_to_pyrogram,
        MODE_CONV_P2T: convert_pyrogram_to_telethon,
        MODE_CONV_T2G: convert_telethon_to_gogram,
        MODE_CONV_P2G: convert_pyrogram_to_gogram,
    }[direction]

    success_count = 0
    fail_count = 0
    idx = 0
    produced_files = []

    async def run_one(name, **kwargs):
        nonlocal success_count, fail_count, idx
        idx += 1
        ok, line, file_path = await convert_fn(name, out_dir, **kwargs)
        await update.message.reply_text(f"[{idx}/{total}] {line}")
        if ok:
            success_count += 1
            produced_files.append(file_path)
        else:
            fail_count += 1
        await asyncio.sleep(1)

    for path_no_ext, name in session_files:
        await run_one(name, session_path_no_ext=path_no_ext)

    for s, name in string_entries:
        await run_one(name, session_string=s)

    if produced_files:
        if len(produced_files) == 1:
            await update.message.reply_document(
                produced_files[0], caption="📁 Converted session — keep this private."
            )
        else:
            zip_path = os.path.join(out_dir, "converted_sessions.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                used = {}
                for fp in produced_files:
                    name = os.path.basename(fp)
                    if name in used:
                        used[name] += 1
                        base, ext = os.path.splitext(name)
                        name = f"{base}_{used[name]}{ext}"
                    else:
                        used[name] = 0
                    zf.write(fp, arcname=name)
            await update.message.reply_document(
                zip_path, caption=f"📦 {len(produced_files)} converted .session file(s) — keep this private."
            )

    await update.message.reply_text(
        f"All done 👍\n\nSuccess ({success_count})\nFail ({fail_count})",
        reply_markup=back_to_menu_keyboard(),
    )
    shutil.rmtree(out_dir, ignore_errors=True)


# ════════════════════════════════════════════════════════════════
#  SELF DESTROYER / TERMINATOR — shared connection helpers
# ════════════════════════════════════════════════════════════════

async def get_authorized_telethon_client(session_path_no_ext=None, session_string=None):
    if session_string:
        client = TelethonClient(TelethonStringSession(session_string), BOT_API_ID, BOT_API_HASH)
        await client.connect()
    else:
        session_file_path = session_path_no_ext + ".session"
        try:
            client = TelethonClient(session_path_no_ext, BOT_API_ID, BOT_API_HASH)
            await client.connect()
        except Exception:
            manual_session = manual_telethon_session_from_sqlite(session_file_path)
            client = TelethonClient(manual_session, BOT_API_ID, BOT_API_HASH)
            await client.connect()

    if not await client.is_user_authorized():
        try:
            await client.disconnect()
        except Exception:
            pass
        raise RuntimeError("not authorized")
    return client


async def get_authorized_pyrogram_client(session_path_no_ext=None, session_string=None):
    if session_string:
        client = PyroClient(
            name="mem", api_id=BOT_API_ID, api_hash=BOT_API_HASH,
            session_string=session_string, in_memory=True,
        )
    else:
        workdir = os.path.dirname(session_path_no_ext) or "."
        name = os.path.basename(session_path_no_ext)
        client = PyroClient(name=name, api_id=BOT_API_ID, api_hash=BOT_API_HASH, workdir=workdir)

    await client.connect()
    try:
        await client.get_me()
    except Exception:
        try:
            await client.disconnect()
        except Exception:
            pass
        raise
    return client


async def disconnect_quietly(client, lib):
    try:
        if lib == "Pyrogram":
            if client.is_connected:
                await client.disconnect()
        else:
            await client.disconnect()
    except Exception:
        pass


def phone_label(me) -> str:
    """Prefer the account's real phone number (from Telegram itself), fall
    back to username, then numeric id."""
    phone = getattr(me, "phone", None) or getattr(me, "phone_number", None)
    if phone:
        phone = str(phone)
        return phone if phone.startswith("+") else f"+{phone}"
    username = getattr(me, "username", None)
    if username:
        return f"@{username}"
    return str(getattr(me, "id", "unknown"))


async def do_destroy(client, lib):
    await client.log_out()


def _fmt_last_active(value):
    try:
        return value.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(value) if value else "?"


async def do_info(client, lib, label):
    if lib == "Telethon":
        auths = await client(GetAuthorizationsRequest())
    else:
        auths = await client.invoke(GetAuthorizations())
    items = auths.authorizations

    lines = [f"👤 {label} — {len(items)} active session(s)"]
    for a in items:
        tag = "📍 this session" if getattr(a, "current", False) else "•"
        device = getattr(a, "device_model", "?")
        platform = getattr(a, "platform", "?")
        app = getattr(a, "app_name", "?")
        country = getattr(a, "country", "?")
        last_active = _fmt_last_active(getattr(a, "date_active", None))
        lines.append(f"{tag} — {device} · {platform} · {app} · {country} · last active {last_active}")
    return "\n".join(lines)


async def do_terminate(client, lib):
    if lib == "Telethon":
        auths = await client(GetAuthorizationsRequest())
        for a in auths.authorizations:
            if a.current:
                continue
            try:
                await client(ResetAuthorizationRequest(hash=a.hash))
            except Exception:
                pass
            await asyncio.sleep(0.3)
    else:
        auths = await client.invoke(GetAuthorizations())
        for a in auths.authorizations:
            if a.current:
                continue
            try:
                await client.invoke(ResetAuthorization(hash=a.hash))
            except Exception:
                pass
            await asyncio.sleep(0.3)


async def process_one(display_name, mode, session_path_no_ext=None, session_string=None):
    """Returns (ok: bool, line: str) — line is the ready-to-send result message."""
    client, lib = None, None
    e_tel = e_pyro = None

    try:
        client = await get_authorized_telethon_client(session_path_no_ext, session_string)
        lib = "Telethon"
    except Exception as e1:
        secs = flood_wait_seconds(e1)
        if secs:
            return False, f"⏳ Flood wait — {display_name}: Telegram says retry after {secs}s. Skipping for now."
        e_tel = e1
        try:
            client = await get_authorized_pyrogram_client(session_path_no_ext, session_string)
            lib = "Pyrogram"
        except Exception as e2:
            secs2 = flood_wait_seconds(e2)
            if secs2:
                return False, f"⏳ Flood wait — {display_name}: Telegram says retry after {secs2}s. Skipping for now."
            e_pyro = e2

    if client is None:
        return False, (
            f"❌ Failed — {display_name}\n"
            f"    Telethon: {type(e_tel).__name__}: {e_tel}\n"
            f"    Pyrogram: {type(e_pyro).__name__}: {e_pyro}"
        )

    try:
        me = await client.get_me()
        label = phone_label(me)
        if mode == MODE_TERMINATOR:
            await do_terminate(client, lib)
            return True, f"Terminated {label}"
        elif mode == MODE_INFO:
            text = await do_info(client, lib, label)
            return True, text
        else:
            await do_destroy(client, lib)
            return True, f"Destroyed {label}"
    except Exception as e:
        secs = flood_wait_seconds(e)
        if secs:
            return False, f"⏳ Flood wait — {display_name}: Telegram says retry after {secs}s. Skipping for now."
        return False, f"❌ Failed — {display_name}: {type(e).__name__}: {e}"
    finally:
        await disconnect_quietly(client, lib)


def collect_targets(root_dir):
    session_files = []
    string_entries = []

    for dirpath, _, files in os.walk(root_dir):
        for f in files:
            full = os.path.join(dirpath, f)
            if f.endswith(".session"):
                session_files.append((full[: -len(".session")], f))
            elif f.endswith(".txt"):
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as fh:
                        for i, line in enumerate(fh.read().splitlines(), 1):
                            line = line.strip()
                            if line:
                                string_entries.append((line, f"{f}:line{i}"))
                except Exception:
                    pass

    return session_files, string_entries


async def process_and_report(update: Update, mode, session_files, string_entries):
    total = len(session_files) + len(string_entries)
    if total == 0:
        await update.message.reply_text("⚠️ No session files or string sessions found.")
        return

    await update.message.reply_text(f"🔎 Found {total} session(s). Processing one by one...")

    success_count = 0
    fail_count = 0
    idx = 0

    for path_no_ext, name in session_files:
        idx += 1
        ok, line = await process_one(name, mode, session_path_no_ext=path_no_ext)
        await update.message.reply_text(f"[{idx}/{total}] {line}")
        success_count += 1 if ok else 0
        fail_count += 0 if ok else 1
        await asyncio.sleep(1)

    for s, name in string_entries:
        idx += 1
        ok, line = await process_one(name, mode, session_string=s)
        await update.message.reply_text(f"[{idx}/{total}] {line}")
        success_count += 1 if ok else 0
        fail_count += 0 if ok else 1
        await asyncio.sleep(1)

    await update.message.reply_text(
        f"All done 👍\n\nSuccess ({success_count})\nFail ({fail_count})",
        reply_markup=back_to_menu_keyboard(),
    )


# ════════════════════════════════════════════════════════════════
#  SESSION MERGER — validate multiple .session files, bundle the
#  valid ones into a single .zip. Original file bytes are kept
#  untouched (no re-serialization), so nothing can be corrupted.
# ════════════════════════════════════════════════════════════════

def merge_done_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Done — build merged zip", callback_data="mergedone:yes")],
    ])


async def merge_dir_for(update: Update) -> str:
    chat_id = update.effective_chat.id
    d = os.path.join(WORK_DIR, str(chat_id), "merge")
    os.makedirs(d, exist_ok=True)
    return d


async def validate_and_add_session(update: Update, context: ContextTypes.DEFAULT_TYPE, path: str, display_name: str):
    state = context.user_data["merge_state"]
    path_no_ext = path[:-len(".session")] if path.endswith(".session") else path

    client, lib = None, None
    e_tel = e_pyro = None
    try:
        client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
        lib = "Telethon"
    except Exception as e1:
        e_tel = e1
        try:
            client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
            lib = "Pyrogram"
        except Exception as e2:
            e_pyro = e2

    if client is None:
        await update.message.reply_text(f"⚪ Skipped {display_name} — invalid / already logged out.")
        return

    try:
        me = await client.get_me()
        label = phone_label(me)
    except Exception:
        label = display_name
    finally:
        await disconnect_quietly(client, lib)

    # Original bytes are kept exactly as-is — only the path is registered.
    final_name = f"{label.lstrip('+@')}.session"
    state["items"].append({"path": path, "label": label, "name": final_name})
    await update.message.reply_text(f"✅ Valid — {label} ({len(state['items'])} collected)")


async def handle_merge_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["merge_state"]
    if state["dir"] is None:
        state["dir"] = await merge_dir_for(update)

    doc = update.message.document
    fname = doc.file_name or "file"
    local_path = os.path.join(state["dir"], f"{len(state['items'])}_{fname}")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    if fname.lower().endswith(".session"):
        await validate_and_add_session(update, context, local_path, fname)

    elif fname.lower().endswith(".zip"):
        extract_dir = local_path + "_x"
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        found = []
        for dirpath, _, files in os.walk(extract_dir):
            for f in files:
                if f.endswith(".session"):
                    found.append(os.path.join(dirpath, f))
        if not found:
            await update.message.reply_text("⚠️ No .session files found inside that zip.")
            return
        for p in found:
            await validate_and_add_session(update, context, p, os.path.basename(p))

    else:
        await update.message.reply_text("Send a .session file, or a .zip containing .session files.")
        return

    await update.message.reply_text(
        f"Send more .session files / .zip(s), or tap Done to merge "
        f"{len(state['items'])} valid session(s) into one zip.",
        reply_markup=merge_done_keyboard(),
    )


async def on_merge_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    state = context.user_data.get("merge_state")

    if not state or not state["items"]:
        await query.edit_message_text("No valid sessions were collected yet.")
        return

    chat_id = update.effective_chat.id
    zip_dir = state["dir"] or await merge_dir_for(update)
    zip_path = os.path.join(zip_dir, "merged_sessions.zip")

    used = {}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in state["items"]:
            name = item["name"]
            if name in used:
                used[name] += 1
                base, ext = os.path.splitext(name)
                name = f"{base}_{used[name]}{ext}"
            else:
                used[name] = 0
            zf.write(item["path"], arcname=name)

    await query.edit_message_text(f"✅ Merged {len(state['items'])} valid session(s) into one zip.")
    await deliver_sensitive(
        update, context, document_path=zip_path,
        caption=f"📦 {len(state['items'])} merged .session files — keep this private.",
    )
    await context.bot.send_message(chat_id, "All done 👍", reply_markup=back_to_menu_keyboard())

    shutil.rmtree(os.path.join(WORK_DIR, str(chat_id)), ignore_errors=True)
    context.user_data.pop("merge_state", None)


# ════════════════════════════════════════════════════════════════
#  GENERATE SESSION — String / File / Zip
# ════════════════════════════════════════════════════════════════

def safe_phone(phone: str) -> str:
    return re.sub(r"[^0-9]", "", phone)


def extract_otp_digits(text: str) -> str:
    """Pulls the digits out of an OTP sent in any obfuscated shape
    (2.3456 / 23.456 / 2 3 4 5 6 / 234 56 / etc). Telegram auto-invalidates
    a login code if it's sent as plain bare digits in any chat, so the
    code must be broken up somehow before sending it here."""
    return re.sub(r"\D", "", text)


async def gen_dir_for(update: Update) -> str:
    chat_id = update.effective_chat.id
    d = os.path.join(WORK_DIR, str(chat_id), "generated")
    os.makedirs(d, exist_ok=True)
    return d


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, reason: str, client=None):
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    await update.message.reply_text(f"❌ {reason}")
    context.user_data.pop("gen_flow", None)


async def retry_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, reason: str, client=None):
    """Same idea as cancel_flow, but for a failure that doesn't need to wipe
    everything: the API_ID/API_HASH already entered are kept, and the user
    just sends a phone number again instead of starting completely over."""
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    flow = context.user_data.get("gen_flow")
    if not flow:
        await update.message.reply_text(f"❌ {reason}")
        return
    for key in ("client", "phone", "phone_code_hash"):
        flow.pop(key, None)
    flow["step"] = "phone"
    await update.message.reply_text(f"❌ {reason}\n\n🔁 Send a phone number to try again:")


# ---------- String Session & single Session File (shared step logic) ----------

async def gen_ask_api_id(reply_fn):
    await reply_fn(banner("Step 1 / 3 — API Credentials") + "\nSend your *API_ID*:", parse_mode="Markdown")


async def gen_ask_api_hash(reply_fn):
    await reply_fn("Now send your *API_HASH*:", parse_mode="Markdown")


OTP_TIP = sc(
    "⚠️ *Tip:* Telegram auto-invalidates a code sent as plain bare digits "
    "in any chat. When your code arrives, break it up before sending it here — "
    "e.g. `2.3456`, `23.456`, `2 3 4 5 6`."
)


async def gen_ask_phone(reply_fn, label="Step 2 / 3 — Phone Number"):
    await reply_fn(
        f"{banner(label)}\nSend the phone number with country code, e.g. `+919876543210`.\n\n"
        f"{OTP_TIP}",
        parse_mode="Markdown",
    )


async def handle_single_gen_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles both 'string' and 'file' generate flows (single account)."""
    flow = context.user_data["gen_flow"]
    step = flow["step"]
    text = (update.message.text or "").strip()
    kind = flow["kind"]          # "string" | "file"
    fmt = flow.get("format")     # "telethon" | "pyrogram"  (string only)

    if step == "api_id":
        if not text.isdigit():
            await update.message.reply_text("⚠️ API_ID must be numeric. Send it again:")
            return
        flow["api_id"] = int(text)
        flow["step"] = "api_hash"
        await gen_ask_api_hash(update.message.reply_text)
        return

    if step == "api_hash":
        flow["api_hash"] = text
        flow["step"] = "phone"
        await gen_ask_phone(update.message.reply_text)
        return

    if step == "phone":
        phone = text
        api_id, api_hash = flow["api_id"], flow["api_hash"]
        try:
            if kind == "string" and fmt == "pyrogram":
                client = PyroClient(name="mem", api_id=api_id, api_hash=api_hash, in_memory=True)
                await client.connect()
                sent = await client.send_code(phone)
                phone_code_hash = sent.phone_code_hash
            elif kind == "file":
                gen_dir = await gen_dir_for(update)
                file_path = os.path.join(gen_dir, safe_phone(phone))
                client = TelethonClient(file_path, api_id, api_hash)
                await client.connect()
                sent = await client.send_code_request(phone)
                phone_code_hash = sent.phone_code_hash
            else:  # string + telethon
                client = TelethonClient(TelethonStringSession(), api_id, api_hash)
                await client.connect()
                sent = await client.send_code_request(phone)
                phone_code_hash = sent.phone_code_hash
        except Exception as e:
            await cancel_flow(update, context, f"Could not send code: {type(e).__name__}: {e}")
            return

        flow.update({"phone": phone, "client": client, "phone_code_hash": phone_code_hash, "step": "otp"})
        await update.message.reply_text(
            f"{banner('Step 3 / 3 — Verification Code')}\n📩 Code sent. Enter it here.",
            parse_mode="Markdown",
        )
        return

    if step == "otp":
        otp = extract_otp_digits(text)
        client = flow["client"]
        phone = flow["phone"]
        try:
            if kind == "string" and fmt == "pyrogram":
                await client.sign_in(phone_number=phone, phone_code_hash=flow["phone_code_hash"], phone_code=otp)
            else:
                await client.sign_in(phone=phone, code=otp, phone_code_hash=flow["phone_code_hash"])
        except (TelethonPasswordNeeded, PyroPasswordNeeded):
            flow["step"] = "2fa"
            await update.message.reply_text("🔒 2-Step Verification is enabled. Send the password:")
            return
        except (TelethonCodeInvalid, PyroCodeInvalid):
            await update.message.reply_text(
                "❌ That code was wrong. Send the correct code again — remember to break up "
                "the digits (e.g. `2.3456`, `2 3 4 5 6`):",
                parse_mode="Markdown",
            )
            return
        except (TelethonCodeExpired, PyroCodeExpired):
            try:
                if kind == "string" and fmt == "pyrogram":
                    sent = await client.send_code(phone)
                else:
                    sent = await client.send_code_request(phone)
                flow["phone_code_hash"] = sent.phone_code_hash
                channel = describe_sent_code_channel(sent)
                await update.message.reply_text(
                    f"⏱️ That code expired — I've already requested a new one.\n"
                    f"👉 It'll arrive via: {channel}\n\n"
                    f"Send it once you get it (break up the digits):"
                )
            except Exception as e2:
                await retry_flow(update, context, f"Couldn't request a new code: {type(e2).__name__}: {e2}", client)
            return
        except Exception as e:
            await retry_flow(update, context, f"{type(e).__name__}: {e}", client)
            return
        await finish_single_gen(update, context)
        return

    if step == "2fa":
        password = text
        client = flow["client"]
        try:
            if kind == "string" and fmt == "pyrogram":
                await client.check_password(password)
            else:
                await client.sign_in(password=password)
        except Exception as e:
            await cancel_flow(update, context, f"Incorrect password / error: {type(e).__name__}: {e}", client)
            return
        await finish_single_gen(update, context)
        return


async def finish_single_gen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    flow = context.user_data["gen_flow"]
    kind = flow["kind"]
    fmt = flow.get("format")
    client = flow["client"]

    me = await client.get_me()
    label = md_escape(getattr(me, "username", None) or getattr(me, "id", "unknown"))

    if kind == "string":
        if fmt == "pyrogram":
            session_string = await client.export_session_string()
        else:
            session_string = client.session.save()
        await client.disconnect()
        await deliver_sensitive(
            update, context,
            text=(
                f"{banner('Session Ready')}\n"
                f"👤 Account: {label}\n🔧 Format: {fmt.capitalize()}\n\n"
                f"🔑 *String Session:*\n`{session_string}`"
            ),
            parse_mode="Markdown",
        )
    else:  # file
        client.session.save()
        await client.disconnect()
        gen_dir = await gen_dir_for(update)
        file_path = os.path.join(gen_dir, safe_phone(flow["phone"]) + ".session")
        await deliver_sensitive(
            update, context,
            document_path=file_path,
            caption=f"📁 {label} — keep this file private.",
        )

    await update.message.reply_text("All done 👍", reply_markup=back_to_menu_keyboard())

    chat_id = update.effective_chat.id
    shutil.rmtree(os.path.join(WORK_DIR, str(chat_id)), ignore_errors=True)
    context.user_data.pop("gen_flow", None)


# ---------- Zip Session (2+ accounts, sequential) ----------

async def handle_zip_gen_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    flow = context.user_data["gen_flow"]
    step = flow["step"]
    text = (update.message.text or "").strip()

    if step == "api_id":
        if not text.isdigit():
            await update.message.reply_text("⚠️ API_ID must be numeric. Send it again:")
            return
        flow["api_id"] = int(text)
        flow["step"] = "api_hash"
        await gen_ask_api_hash(update.message.reply_text)
        return

    if step == "api_hash":
        flow["api_hash"] = text
        flow["step"] = "phones"
        await update.message.reply_text(
            f"{banner('Step 2 / 3 — Phone Numbers')}\n"
            "Send 2 or more phone numbers with country code, *one per line*:\n\n"
            "`+919876543210`\n`+14155551234`",
            parse_mode="Markdown",
        )
        return

    if step == "phones":
        numbers = [l.strip() for l in text.splitlines() if l.strip()]
        numbers = [n for n in numbers if n.startswith("+") and n[1:].replace(" ", "").isdigit()]
        if len(numbers) < 2:
            await update.message.reply_text(
                "⚠️ Send at least 2 valid numbers (with country code), one per line."
            )
            return
        flow["phones"] = numbers
        flow["index"] = 0
        flow["collected"] = []
        gen_dir = await gen_dir_for(update)
        flow["gen_dir"] = gen_dir
        await update.message.reply_text(
            f"{banner('Step 3 / 3 — Sequential Login')}\n"
            f"Queued {len(numbers)} numbers. Processing in the order sent.\n\n"
            f"{OTP_TIP}",
            parse_mode="Markdown",
        )
        await zip_send_code_for_current(update, context)
        return

    if step == "zip_otp":
        await zip_handle_otp(update, context, text)
        return

    if step == "zip_2fa":
        await zip_handle_password(update, context, text)
        return


async def zip_send_code_for_current(update: Update, context: ContextTypes.DEFAULT_TYPE):
    flow = context.user_data["gen_flow"]
    i = flow["index"]
    phone = flow["phones"][i]
    api_id, api_hash = flow["api_id"], flow["api_hash"]
    file_path = os.path.join(flow["gen_dir"], safe_phone(phone))

    client = None
    try:
        client = TelethonClient(file_path, api_id, api_hash)
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as e:
        secs = flood_wait_seconds(e)
        if secs:
            await update.message.reply_text(
                f"⏳ {phone} — flood wait, Telegram says retry after {secs}s. Skipping to next number."
            )
        else:
            await update.message.reply_text(
                f"❌ {phone} — could not send code: {type(e).__name__}: {e}. Skipping."
            )
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        await zip_advance(update, context)
        return

    flow["client"] = client
    flow["phone_code_hash"] = sent.phone_code_hash
    flow["step"] = "zip_otp"
    await update.message.reply_text(f"📩 [{i+1}/{len(flow['phones'])}] Code sent to {phone}. Enter it:")


async def zip_handle_otp(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_otp: str):
    flow = context.user_data["gen_flow"]
    client = flow["client"]
    phone = flow["phones"][flow["index"]]
    otp = extract_otp_digits(raw_otp)
    try:
        await client.sign_in(phone=phone, code=otp, phone_code_hash=flow["phone_code_hash"])
    except TelethonPasswordNeeded:
        flow["step"] = "zip_2fa"
        await update.message.reply_text(f"🔒 {phone} has 2-Step Verification. Send the password:")
        return
    except TelethonCodeInvalid:
        await update.message.reply_text(
            f"❌ {phone} — that code was wrong. Send the correct code again "
            f"(break up the digits, e.g. `2.3456`):",
            parse_mode="Markdown",
        )
        return
    except TelethonCodeExpired:
        try:
            sent = await client.send_code_request(phone)
            flow["phone_code_hash"] = sent.phone_code_hash
            channel = describe_sent_code_channel(sent)
            await update.message.reply_text(
                f"⏱️ {phone} — that code expired, I've requested a new one.\n"
                f"👉 It'll arrive via: {channel}\n\nSend it once you get it:"
            )
        except Exception as e2:
            await update.message.reply_text(
                f"❌ {phone} — couldn't request a new code ({type(e2).__name__}: {e2}). Skipping."
            )
            try:
                await client.disconnect()
            except Exception:
                pass
            await zip_advance(update, context)
        return
    except Exception as e:
        secs = flood_wait_seconds(e)
        if secs:
            await update.message.reply_text(
                f"⏳ {phone} — flood wait, Telegram says retry after {secs}s. Skipping to next number."
            )
        else:
            await update.message.reply_text(f"❌ {phone} — {type(e).__name__}: {e}. Skipping.")
        try:
            await client.disconnect()
        except Exception:
            pass
        await zip_advance(update, context)
        return
    await zip_finish_current(update, context)


async def zip_handle_password(update: Update, context: ContextTypes.DEFAULT_TYPE, password: str):
    flow = context.user_data["gen_flow"]
    client = flow["client"]
    phone = flow["phones"][flow["index"]]
    try:
        await client.sign_in(password=password)
    except Exception as e:
        secs = flood_wait_seconds(e)
        if secs:
            await update.message.reply_text(
                f"⏳ {phone} — flood wait, Telegram says retry after {secs}s. Skipping to next number."
            )
        else:
            await update.message.reply_text(
                f"❌ {phone} — incorrect password / error: {type(e).__name__}: {e}. Skipping."
            )
        try:
            await client.disconnect()
        except Exception:
            pass
        await zip_advance(update, context)
        return
    await zip_finish_current(update, context)


async def zip_finish_current(update: Update, context: ContextTypes.DEFAULT_TYPE):
    flow = context.user_data["gen_flow"]
    client = flow["client"]
    phone = flow["phones"][flow["index"]]

    me = await client.get_me()
    label = getattr(me, "username", None) or getattr(me, "id", "unknown")
    client.session.save()
    await client.disconnect()

    file_path = os.path.join(flow["gen_dir"], safe_phone(phone) + ".session")
    flow["collected"].append({"phone": phone, "label": label, "file": file_path})
    await update.message.reply_text(f"✅ [{flow['index']+1}/{len(flow['phones'])}] {phone} — {label} done.")
    await zip_advance(update, context)


async def zip_advance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    flow = context.user_data["gen_flow"]
    flow.pop("client", None)
    flow.pop("phone_code_hash", None)
    flow["index"] += 1

    if flow["index"] < len(flow["phones"]):
        await zip_send_code_for_current(update, context)
        return

    # all done — bundle into a zip
    collected = flow["collected"]
    chat_id = update.effective_chat.id
    if not collected:
        await update.message.reply_text("⚠️ No sessions were generated.", reply_markup=back_to_menu_keyboard())
    else:
        zip_path = os.path.join(flow["gen_dir"], "sessions.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in collected:
                zf.write(item["file"], arcname=os.path.basename(item["file"]))
        await update.message.reply_text(
            f"{banner('Zip Ready')}\n{len(collected)} / {len(flow['phones'])} accounts generated."
        )
        await deliver_sensitive(
            update, context, document_path=zip_path,
            caption=f"📦 {len(collected)} .session files — keep this private.",
        )
        await update.message.reply_text("All done 👍", reply_markup=back_to_menu_keyboard())

    shutil.rmtree(os.path.join(WORK_DIR, str(chat_id)), ignore_errors=True)
    context.user_data.pop("gen_flow", None)


# ════════════════════════════════════════════════════════════════
#  TELEGRAM HANDLERS / MENUS
# ════════════════════════════════════════════════════════════════

EXPLAIN = {
    "destroyer": (
        "Send a session (zip / .session / .txt / pasted string).\n\n"
        "That exact session will be logged *out*. Every other session on "
        "that account stays signed in and untouched."
    ),
    "terminator": (
        "Send a session (zip / .session / .txt / pasted string).\n\n"
        "The bot logs *in* with it and terminates every *other* active "
        "session on that account — the one you sent stays alive. Useful "
        "for securing an ID instantly, no 24h wait."
    ),
    "info": (
        "Send a session (zip / .session / .txt / pasted string).\n\n"
        "Read-only — the bot connects, lists every active device/session on "
        "that account (platform, app, country, last active), then "
        "disconnects. Nothing is logged out or changed."
    ),
    "merger": (
        "Send multiple .session files, one at a time or inside .zip files — "
        "as many messages as you like.\n\n"
        "Each one is validated as it arrives; invalid or already-logged-out "
        "sessions are skipped and reported.\n\n"
        "Tap Done whenever you're ready and every *valid* session collected "
        "so far is bundled into a single .zip. Original files are kept "
        "byte-for-byte untouched."
    ),
    "dedupe": (
        "Send one or more .zip(s) / .session files — e.g. an old messy "
        "backup with hundreds of sessions, many of them the same account "
        "saved more than once.\n\n"
        "Each session is logged into and identified by its real Telegram "
        "account (not just the file name), so even differently-named "
        "duplicates of the same account are caught. Only the *first* copy "
        "of each account is kept; every later duplicate is dropped. "
        "Invalid / already-logged-out sessions are skipped too.\n\n"
        "This checks every file for real (it logs in), so a big batch "
        "takes a while — progress updates as it goes. Tap Done when you're "
        "ready for the final, deduped zip."
    ),
    "generate": (
        "Create a brand-new session for an account you control. "
        "Choose an output shape below."
    ),
    "gen_string": "Produces only a copy-paste *string session* — Telethon or Pyrogram format.",
    "gen_file": "Produces a *.session* (sqlite) file for one account — asks for your own API_ID / API_HASH.",
    "gen_zip": "Produces *2 or more* .session files at once, bundled into a single .zip.",
    "otpreader": (
        "Send a single .session file, or a .zip of them.\n\n"
        "One session → one message with a *Get OTP* button.\n"
        "A zip → every account's message is sent right away as it's read — "
        "no waiting, no 'Next' button.\n\n"
        "Tapping Get OTP edits that SAME message in place with the code — "
        "never a new message — and only shows a code read within the last "
        "15 minutes. Nothing older is ever shown as if it just arrived; "
        "tap *Refresh OTP* any time to check again."
    ),
    "emailchange": (
        "Send a single .session file, or a .zip of them. For each account, "
        "this sets its login-recovery email to a unique "
        "`yourgmail+label@gmail.com` address (Gmail-style plus addressing — "
        "lands in ONE real inbox you control), reads the verification code "
        "back out of that inbox automatically, and confirms it. No typing "
        "needed, one account at a time.\n\n"
        "Needs `BASE_EMAIL`, `EMAIL_ADDRESS` and `EMAIL_APP_PASSWORD` set on "
        "the server — ask me if those aren't configured yet."
    ),
    "regen": (
        "Send a .zip of EXISTING, already-valid .session files (any mix of "
        "Telethon / Pyrogram). For each one, this:\n\n"
        "1. Logs in with the old session (no OTP needed — it's already valid) "
        "and reads its phone number.\n"
        "2. Requests a brand-new login code for that same number. Since the "
        "account already has an active session, Telegram delivers this one "
        "INSIDE the app — not SMS/call — so it can be read automatically.\n"
        "3. Signs in fresh and builds a new session string, sent straight to "
        "your DM, one account at a time.\n\n"
        "Invalid / already-logged-out sessions in the zip are skipped and "
        "reported, not treated as failures.\n\n"
        "Now send a .session file, or a .zip containing them."
    ),
    "changer": (
        "Convert a session from one library's format to the other. The "
        "same login (dc + auth key) is rewritten into the other format's "
        "*.session* file — nothing is logged in/out or changed on Telegram's "
        "side. Pick a direction below."
    ),
    "conv_t2p": (
        "Send a Telethon session (zip / .session / .txt / pasted string).\n\n"
        "Each one is converted into a Pyrogram-compatible *.session* file. "
        "One session → you get the file directly. Multiple → bundled into a zip."
    ),
    "conv_p2t": (
        "Send a Pyrogram session (zip / .session / .txt / pasted string).\n\n"
        "Each one is converted into a Telethon-compatible *.session* file. "
        "One session → you get the file directly. Multiple → bundled into a zip."
    ),
    "conv_t2g": (
        "Send a Telethon session (zip / .session / .txt / pasted string).\n\n"
        "Each one is converted into a *Gogram-compatible string session* — "
        "sent back as text, ready to paste into a Go bot's `SESSION_STRING`."
    ),
    "conv_p2g": (
        "Send a Pyrogram session (zip / .session / .txt / pasted string).\n\n"
        "Each one is converted into a *Gogram-compatible string session* — "
        "sent back as text, ready to paste into a Go bot's `SESSION_STRING`."
    ),
}
EXPLAIN = {k: sc(v) for k, v in EXPLAIN.items()}


def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔴 Self Destroyer", callback_data="menu:destroyer"),
            InlineKeyboardButton("🛡️ Terminator", callback_data="menu:terminator"),
        ],
        [
            InlineKeyboardButton("🔍 Session Info", callback_data="menu:info"),
            InlineKeyboardButton("📦 Merger", callback_data="menu:merger"),
        ],
        [
            InlineKeyboardButton("🧹 Dedupe Sessions", callback_data="menu:dedupe"),
        ],
        [
            InlineKeyboardButton("🆕 Generate", callback_data="menu:generate"),
            InlineKeyboardButton("🔄 Changer", callback_data="menu:changer"),
        ],
        [
            InlineKeyboardButton("⚡ Quick Generate", callback_data="menu:quickgen"),
        ],
        [
            InlineKeyboardButton("✉️ Email Changer", callback_data="menu:emailchange"),
        ],
        [
            InlineKeyboardButton("📨 OTP Reader", callback_data="menu:otpreader"),
        ],
    ])


def back_to_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 Back to Menu", callback_data="backmenu")],
    ])


def back_row(callback_data="backmenu", label="⬅️ Back"):
    """A single Back button row, to append under a screen's own buttons
    (or use alone for screens with no other buttons)."""
    return [InlineKeyboardButton(label, callback_data=callback_data)]


async def on_back_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text(
        f"{banner('Session Control Center')}\n"
        f"*{sc('Tools')}*\n"
        f"{TOOLS_LIST}\n\n"
        f"{sc('Choose a tool below.')}"
        f"{START_FOOTER}",
        reply_markup=main_menu_keyboard(),
        parse_mode="Markdown",
    )


def terminator_confirm_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, proceed", callback_data="confirm:term_yes")],
        [InlineKeyboardButton("↩️ Cancel", callback_data="confirm:term_no")],
    ])


# ════════════════════════════════════════════════════════════════
#  OTP READER — a single .session behaves exactly like the reference
#  OTP-reader bot (one message, a Get OTP button). A .zip instead sends
#  every account's own message IMMEDIATELY as each session is read — no
#  "Next" button, no waiting. Tapping Get OTP edits THAT SAME message in
#  place (never a new message) and only ever shows a code read within the
#  last OTP_FRESHNESS_SECONDS — an old/stale message sitting in 777000's
#  history is never shown as if it just arrived.
# ════════════════════════════════════════════════════════════════

OTP_FRESHNESS_SECONDS = 15 * 60
OTP_SEND_PACE_SECONDS = 0.4


def otp_get_keyboard(short_id: str, refreshed: bool = False) -> InlineKeyboardMarkup:
    label = "🔄 Refresh OTP" if refreshed else "🔑 Get OTP"
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"otpget:{short_id}")]])


async def register_otp_session(context: ContextTypes.DEFAULT_TYPE, path_no_ext: str, lib: str) -> str:
    store = context.bot_data.setdefault("otp_sessions", {})
    short_id = uuid.uuid4().hex[:10]
    store[short_id] = {"path_no_ext": path_no_ext, "lib": lib}
    return short_id


async def fetch_fresh_otp(path_no_ext: str, lib: str):
    """Returns (code, error) — error is a short human reason when nothing
    fresh was found (expired session, no message, etc.), None on success."""
    client = None
    try:
        if lib == "Telethon":
            client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
        else:
            client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
    except Exception as e:
        return None, f"session no longer valid ({type(e).__name__})"

    try:
        cutoff = time.time() - OTP_FRESHNESS_SECONDS
        if lib == "Telethon":
            messages = await client.get_messages(TELEGRAM_SERVICE_ID, limit=5)
            for m in messages:
                msg_ts = m.date.timestamp() if m.date else 0
                if msg_ts < cutoff:
                    continue
                match = _CODE_RE.search(m.message or "")
                if match:
                    return match.group(1), None
        else:
            async for m in client.get_chat_history(TELEGRAM_SERVICE_ID, limit=5):
                msg_date = m.date
                msg_ts = msg_date.timestamp() if hasattr(msg_date, "timestamp") else (msg_date or 0)
                if msg_ts < cutoff:
                    continue
                match = _CODE_RE.search(m.text or m.caption or "")
                if match:
                    return match.group(1), None
        return None, None  # connected fine, just nothing fresh
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        await disconnect_quietly(client, lib)


async def on_otp_get(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    short_id = query.data.split(":", 1)[1]
    store = context.bot_data.get("otp_sessions", {})
    entry = store.get(short_id)
    if not entry:
        await query.answer("❌ This session isn't available anymore — resend the file.", show_alert=True)
        return

    await query.answer("🔍 Checking...")
    code, err = await fetch_fresh_otp(entry["path_no_ext"], entry["lib"])

    base_label = query.message.text.split("\n", 1)[0]  # the phone/label line, unchanged across refreshes
    if code:
        text = f"{base_label}\nOTP - {code}"
    elif err:
        text = f"{base_label}\n⚠️ {err}"
    else:
        text = f"{base_label}\nNo OTP received yet."

    try:
        await query.edit_message_text(text, reply_markup=otp_get_keyboard(short_id, refreshed=True))
    except Exception:
        pass  # "message not modified" if the same text came back twice in a row — harmless


async def handle_otpreader_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["otpreader_state"]
    if state["dir"] is None:
        state["dir"] = await merge_dir_for(update)

    doc = update.message.document
    fname = doc.file_name or "file"
    local_path = os.path.join(state["dir"], f"{state['seen']}_{fname}")
    state["seen"] += 1
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    session_paths = []
    if fname.lower().endswith(".session"):
        session_paths = [(local_path, fname)]
    elif fname.lower().endswith(".zip"):
        extract_dir = local_path + "_x"
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        for dirpath, _, files in os.walk(extract_dir):
            for f in files:
                if f.endswith(".session"):
                    session_paths.append((os.path.join(dirpath, f), f))
        if not session_paths:
            await update.message.reply_text("⚠️ No .session files found inside that zip.")
            return
    else:
        await update.message.reply_text("Send a .session file, or a .zip containing .session files.")
        return

    for i, (p, name) in enumerate(session_paths):
        path_no_ext = p[:-len(".session")] if p.endswith(".session") else p
        client, lib = None, None
        try:
            client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
            lib = "Telethon"
        except Exception:
            try:
                client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
                lib = "Pyrogram"
            except Exception:
                client = None

        if client is None:
            await update.message.reply_text(f"⚪ {name} — invalid / logged-out, skipped.")
            continue

        try:
            me = await client.get_me()
            label = phone_label(me)
        except Exception:
            label = name
        await disconnect_quietly(client, lib)

        short_id = await register_otp_session(context, path_no_ext, lib)
        await update.message.reply_text(label, reply_markup=otp_get_keyboard(short_id))

        if i < len(session_paths) - 1:
            await asyncio.sleep(OTP_SEND_PACE_SECONDS)

    context.user_data.pop("otpreader_state", None)


# ════════════════════════════════════════════════════════════════
#  EMAIL CHANGER — sets the account's login-recovery email using Gmail
#  "plus addressing": harshvardhanchauhan147+919508577491@gmail.com still
#  lands in ONE real inbox (harshvardhanchauhan147@gmail.com), so every
#  account gets a unique-looking address without needing a separate real
#  mailbox per account. IMAP reads the verification code back out.
#  Telethon sessions use the well-established Telethon TL calls below
#  (SendVerifyEmailCodeRequest / VerifyEmailRequest). Pyrogram sessions use
#  the raw-function equivalents, guarded by PYRO_EMAIL_SUPPORTED — this
#  Pyrogram path has NOT been exercised against live Telegram, only the
#  Telethon path has real-world evidence of working (it reached "waiting
#  for the code" with no error). Verify the Pyrogram path on first use.
# ════════════════════════════════════════════════════════════════

def generate_plus_email(label: str) -> str:
    local, _, domain = BASE_EMAIL.partition("@")
    clean = re.sub(r"[^a-zA-Z0-9]", "", label)[:30] or uuid.uuid4().hex[:8]
    return f"{local}+{clean}@{domain}"


def _imap_poll_for_code(target_email: str, since_ts: float, timeout: int):
    """Blocking IMAP search — runs in a thread via asyncio.to_thread.

    Deliberately does NOT filter on the UNSEEN flag: if a person opens
    their own Gmail app to check whether the mail arrived, that alone marks
    it 'read', and an UNSEEN-only search would then find nothing even
    though the mail is sitting right there. Instead this searches ALL mail
    addressed to target_email and keeps only messages whose own Date header
    is at or after since_ts (so a stale/old message to the same
    plus-address from a previous run can't be picked up by mistake), then
    takes the newest match."""
    deadline = time.time() + timeout
    code_re = re.compile(r"\b(\d{5,6})\b")

    while time.time() < deadline:
        try:
            conn = imaplib.IMAP4_SSL(EMAIL_IMAP_HOST, EMAIL_IMAP_PORT)
            conn.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
            conn.select("INBOX")
            status, data = conn.search(None, "TO", f'"{target_email}"')
            if status == "OK" and data and data[0]:
                candidates = []
                for msg_id in data[0].split():
                    status, msg_data = conn.fetch(msg_id, "(RFC822)")
                    if status != "OK" or not msg_data or not msg_data[0]:
                        continue
                    msg = email_lib.message_from_bytes(msg_data[0][1])

                    to_header = str(msg.get("To", ""))
                    if target_email.lower() not in to_header.lower():
                        continue

                    date_header = msg.get("Date")
                    try:
                        msg_ts = email_lib.utils.mktime_tz(email_lib.utils.parsedate_tz(date_header))
                    except Exception:
                        msg_ts = time.time()  # can't tell — don't discard it over this
                    if msg_ts < since_ts - 30:  # small slack for clock skew
                        continue

                    text_parts = [str(msg.get("Subject", ""))]
                    if msg.is_multipart():
                        for part in msg.walk():
                            if part.get_content_type() == "text/plain":
                                try:
                                    text_parts.append(part.get_payload(decode=True).decode(errors="ignore"))
                                except Exception:
                                    pass
                    else:
                        try:
                            text_parts.append(msg.get_payload(decode=True).decode(errors="ignore"))
                        except Exception:
                            pass

                    match = code_re.search(" ".join(text_parts))
                    if match:
                        candidates.append((msg_ts, match.group(1)))

                if candidates:
                    candidates.sort(key=lambda c: c[0], reverse=True)
                    conn.logout()
                    return candidates[0][1]
            conn.logout()
        except Exception:
            logging.exception("IMAP poll error")
        time.sleep(4)
    return None


async def wait_for_email_code(target_email: str, since_ts: float, timeout: int = EMAIL_WAIT_SECONDS):
    return await asyncio.to_thread(_imap_poll_for_code, target_email, since_ts, timeout)


async def change_email_for_one(context: ContextTypes.DEFAULT_TYPE, chat_id: int, path_no_ext: str, display_name: str):
    client, lib = None, None
    try:
        client = await get_authorized_telethon_client(session_path_no_ext=path_no_ext)
        lib = "Telethon"
    except Exception:
        try:
            client = await get_authorized_pyrogram_client(session_path_no_ext=path_no_ext)
            lib = "Pyrogram"
        except Exception:
            client = None

    if client is None:
        await context.bot.send_message(chat_id, f"⚪ {display_name} — invalid / logged-out, skipped.")
        return

    try:
        me = await client.get_me()
    except Exception:
        await context.bot.send_message(chat_id, f"⚪ {display_name} — couldn't read account info, skipped.")
        await disconnect_quietly(client, lib)
        return

    label = phone_label(me)

    if lib == "Pyrogram" and not PYRO_EMAIL_SUPPORTED:
        await context.bot.send_message(
            chat_id, f"⚠️ {label} — Pyrogram email-change isn't available on this deploy, skipped."
        )
        await disconnect_quietly(client, lib)
        return

    if not BASE_EMAIL or not EMAIL_ADDRESS or not EMAIL_APP_PASSWORD:
        await context.bot.send_message(
            chat_id, "❌ BASE_EMAIL / EMAIL_ADDRESS / EMAIL_APP_PASSWORD aren't set on this deploy."
        )
        await disconnect_quietly(client, lib)
        return

    new_email = generate_plus_email(label.lstrip("+@"))
    since_ts = time.time()

    try:
        if lib == "Telethon":
            await client(SendVerifyEmailCodeRequest(purpose=EmailVerifyPurposeLoginChange(), email=new_email))
        else:
            await client.invoke(SendVerifyEmailCode(purpose=PyroEmailPurpose(), email=new_email))
    except Exception as e:
        await context.bot.send_message(
            chat_id, f"❌ {label} — couldn't request the email change.\n\nReason: {type(e).__name__}: {e}"
        )
        await disconnect_quietly(client, lib)
        return

    await context.bot.send_message(chat_id, f"📧 {label} → `{new_email}` — waiting for the code...", parse_mode="Markdown")

    code = await wait_for_email_code(new_email, since_ts)
    if not code:
        await context.bot.send_message(
            chat_id, f"⏱️ {label} — no code arrived within {EMAIL_WAIT_SECONDS}s, skipped."
        )
        await disconnect_quietly(client, lib)
        return

    try:
        if lib == "Telethon":
            await client(VerifyEmailRequest(purpose=EmailVerifyPurposeLoginChange(), verification=EmailVerificationCode(code=code)))
        else:
            await client.invoke(VerifyEmail(purpose=PyroEmailPurpose(), verification=PyroEmailCode(code=code)))
    except Exception as e:
        await context.bot.send_message(
            chat_id, f"❌ {label} — code arrived but verification failed.\n\nReason: {type(e).__name__}: {e}"
        )
        await disconnect_quietly(client, lib)
        return

    await disconnect_quietly(client, lib)
    await context.bot.send_message(chat_id, f"✅ {label} — email changed → `{new_email}`", parse_mode="Markdown")


async def handle_email_changer_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data["email_state"]
    if state["dir"] is None:
        state["dir"] = await merge_dir_for(update)

    doc = update.message.document
    fname = doc.file_name or "file"
    local_path = os.path.join(state["dir"], f"{state['seen']}_{fname}")
    state["seen"] += 1
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    session_paths = []
    if fname.lower().endswith(".session"):
        session_paths = [(local_path, fname)]
    elif fname.lower().endswith(".zip"):
        extract_dir = local_path + "_x"
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        for dirpath, _, files in os.walk(extract_dir):
            for f in files:
                if f.endswith(".session"):
                    session_paths.append((os.path.join(dirpath, f), f))
        if not session_paths:
            await update.message.reply_text("⚠️ No .session files found inside that zip.")
            return
    else:
        await update.message.reply_text("Send a .session file, or a .zip containing .session files.")
        return

    chat_id = update.effective_chat.id
    await update.message.reply_text(f"📦 Found {len(session_paths)} session(s) — changing email one by one...")

    for i, (p, name) in enumerate(session_paths):
        path_no_ext = p[:-len(".session")] if p.endswith(".session") else p
        await change_email_for_one(context, chat_id, path_no_ext, name)
        if i < len(session_paths) - 1:
            await asyncio.sleep(EMAIL_BULK_DELAY_SECONDS)

    await update.message.reply_text("🏁 Email Changer batch done.", reply_markup=back_to_menu_keyboard())


def quick_generate_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔸 String (Telethon)", callback_data="quickgen:telethon")],
        [InlineKeyboardButton("🔹 String (Pyrogram)", callback_data="quickgen:pyrogram")],
        [InlineKeyboardButton("📦 Zip Session", callback_data="quickgen:zip")],
        back_row("backmenu"),
    ])


def generate_submenu_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔑 String", callback_data="gen:string"),
            InlineKeyboardButton("📁 File", callback_data="gen:file"),
        ],
        [InlineKeyboardButton("📦 Zip (multi)", callback_data="gen:zip")],
        back_row("backmenu"),
    ])


def string_format_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔸 Telethon", callback_data="genfmt:telethon"),
            InlineKeyboardButton("🔹 Pyrogram", callback_data="genfmt:pyrogram"),
        ],
        back_row("gen:back"),
    ])


def changer_direction_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Telethon ➡️ Pyrogram", callback_data="convdir:t2p")],
        [InlineKeyboardButton("Pyrogram ➡️ Telethon", callback_data="convdir:p2t")],
        [InlineKeyboardButton("Telethon ➡️ Gogram", callback_data="convdir:t2g")],
        [InlineKeyboardButton("Pyrogram ➡️ Gogram", callback_data="convdir:p2g")],
        back_row("backmenu"),
    ])


TOOLS_LIST = sc(
    "🔴 Self Destroyer — log yourself out\n"
    "🛡️ Terminator — end every other active session\n"
    "🔍 Session Info — list active devices\n"
    "📦 Merger — combine sessions into one zip\n"
    "🆕 Generate — create a new session\n"
    "🔄 Changer — convert Telethon ⇄ Pyrogram"
)

START_FOOTER = (
    f"\n\n_{sc('We do not store any of your data — everything stays in your control. ')}"
    f"{sc('Facing an issue? Contact the bot owner')} @izoph._"
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    first_name = md_escape(update.effective_user.first_name or "there")
    await update.message.reply_text(
        f"{banner('Session Control Center')}\n"
        f"{sc(f'Welcome, {first_name}.')}\n"
        f"{sc('This bot manages Telegram sessions you already control —')} "
        f"{sc('logout, terminate, inspect, merge, generate, or convert them.')}\n\n"
        f"*{sc('Tools')}*\n"
        f"{TOOLS_LIST}\n\n"
        f"{sc('Choose a tool below.')}"
        f"{START_FOOTER}",
        reply_markup=main_menu_keyboard(),
        parse_mode="Markdown",
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Cancelled. Send /start for the menu.")


HELP_TEXT = (
    f"{banner('Session Control Center — Help')}\n"
    f"*🔴 {sc('Self Destroyer')}*\n"
    f"{EXPLAIN[MODE_DESTROYER]}\n\n"
    f"*🛡️ {sc('Terminator')}*\n"
    f"{EXPLAIN[MODE_TERMINATOR]}\n\n"
    f"*🔍 {sc('Session Info')}*\n"
    f"{EXPLAIN[MODE_INFO]}\n\n"
    f"*📦 {sc('Session Merger')}*\n"
    f"{EXPLAIN['merger']}\n\n"
    f"*🆕 {sc('Generate Session')}*\n"
    f"{EXPLAIN['generate']}\n"
    f"  • 🔑 {sc('String Session')} — {EXPLAIN['gen_string']}\n"
    f"  • 📁 {sc('Session File')} — {EXPLAIN['gen_file']}\n"
    f"  • 📦 {sc('Zip Session')} — {EXPLAIN['gen_zip']}\n\n"
    f"*🔄 {sc('Session Changer')}*\n"
    f"{EXPLAIN['changer']}\n"
    f"  • {sc('Telethon ➡️ Pyrogram')} — {EXPLAIN['conv_t2p']}\n"
    f"  • {sc('Pyrogram ➡️ Telethon')} — {EXPLAIN['conv_p2t']}\n"
    f"  • {sc('Telethon ➡️ Gogram')} — {EXPLAIN['conv_t2g']}\n"
    f"  • {sc('Pyrogram ➡️ Gogram')} — {EXPLAIN['conv_p2g']}\n\n"
    f"*⚠️ {sc('OTP tip')}*\n"
    f"{OTP_TIP}\n\n"
    f"*{sc('Commands')}*\n"
    f"/start — {sc('open the main menu')}\n"
    f"/help — {sc('this message')}\n"
    f"/cancel — {sc('abort whatever step you are in')}"
)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")


INPUT_HINT = (
    f"{sc('Send a .zip, a .session file, a .txt (one string per line),')} "
    f"{sc('or paste a string session as text.')}\n\n"
    f"{sc('Send')} /start {sc('to change mode.')}"
)


async def on_menu_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    choice = query.data.split(":", 1)[1]
    context.user_data.clear()

    if choice == MODE_TERMINATOR:
        await query.edit_message_text(
            f"{banner('Terminator')}\n{EXPLAIN[MODE_TERMINATOR]}\n\n"
            "⚠️ *This cannot be undone.* Every other active session on each "
            "account you send will be signed out immediately.",
            reply_markup=terminator_confirm_keyboard(),
            parse_mode="Markdown",
        )
        return

    if choice in (MODE_DESTROYER, MODE_INFO):
        context.user_data["mode"] = choice
        title = "Self Destroyer" if choice == MODE_DESTROYER else "Session Info"
        await query.edit_message_text(
            f"{banner(title)}\n{EXPLAIN[choice]}\n\n{INPUT_HINT}",
            reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
            parse_mode="Markdown",
        )
        return

    if choice == "merger":
        context.user_data["merge_state"] = {"items": [], "dir": None}
        await query.edit_message_text(
            f"{banner('Session Merger')}\n{EXPLAIN['merger']}",
            reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
            parse_mode="Markdown",
        )
        return

    if choice == "dedupe":
        context.user_data["dedupe_state"] = {
            "dir": None, "seen_ids": set(), "unique_items": [],
            "duplicates": 0, "invalid": 0, "total_seen": 0,
        }
        await query.edit_message_text(
            f"{banner('Dedupe Sessions')}\n{EXPLAIN['dedupe']}",
            reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
            parse_mode="Markdown",
        )
        return

    if choice == "changer":
        await query.edit_message_text(
            f"{banner('Session Changer')}\n{EXPLAIN['changer']}",
            reply_markup=changer_direction_keyboard(),
            parse_mode="Markdown",
        )
        return

    if choice == "otpreader":
        context.user_data["otpreader_state"] = {"dir": None, "seen": 0}
        await query.edit_message_text(
            f"{banner('OTP Reader')}\n{EXPLAIN['otpreader']}",
            reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
            parse_mode="Markdown",
        )
        return

    if choice == "emailchange":
        context.user_data["email_state"] = {"dir": None, "seen": 0}
        await query.edit_message_text(
            f"{banner('Email Changer')}\n{EXPLAIN['emailchange']}",
            reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
            parse_mode="Markdown",
        )
        return

    if choice == "quickgen":
        await query.edit_message_text(
            f"{banner('Quick Generate')}\n"
            f"One tap, straight to Step 1 — no extra menu screens.",
            reply_markup=quick_generate_keyboard(),
            parse_mode="Markdown",
        )
        return

    # choice == "generate"
    await query.edit_message_text(
        f"{banner('Generate Session')}\n{EXPLAIN['generate']}",
        reply_markup=generate_submenu_keyboard(),
        parse_mode="Markdown",
    )


async def on_terminator_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    choice = query.data.split(":", 1)[1]

    if choice == "term_no":
        await query.edit_message_text(
            f"{banner('Session Control Center')}\nPick a tool to begin:{START_FOOTER}",
            reply_markup=main_menu_keyboard(),
            parse_mode="Markdown",
        )
        return

    context.user_data["mode"] = MODE_TERMINATOR
    await query.edit_message_text(
        f"{banner('Terminator')}\n{EXPLAIN[MODE_TERMINATOR]}\n\n{INPUT_HINT}",
        reply_markup=InlineKeyboardMarkup([back_row("backmenu")]),
        parse_mode="Markdown",
    )


async def on_gen_kind_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kind = query.data.split(":", 1)[1]  # string | file | zip | back

    if kind == "back":
        context.user_data.clear()
        await query.edit_message_text(
            f"{banner('Generate Session')}\n{EXPLAIN['generate']}",
            reply_markup=generate_submenu_keyboard(),
            parse_mode="Markdown",
        )
        return

    if kind == "string":
        context.user_data["gen_flow"] = {"kind": "string"}
        await query.edit_message_text(
            f"{banner('String Session')}\n{EXPLAIN['gen_string']}\n\nChoose a format:",
            reply_markup=string_format_keyboard(),
            parse_mode="Markdown",
        )
        return

    if kind == "file":
        context.user_data["gen_flow"] = {"kind": "file", "step": "api_id"}
        await query.edit_message_text(
            f"{banner('Session File')}\n{EXPLAIN['gen_file']}",
            parse_mode="Markdown",
        )
        await gen_ask_api_id(query.message.reply_text)
        return

    # kind == "zip"
    context.user_data["gen_flow"] = {"kind": "zip", "step": "api_id"}
    await query.edit_message_text(
        f"{banner('Zip Session')}\n{EXPLAIN['gen_zip']}",
        parse_mode="Markdown",
    )
    await gen_ask_api_id(query.message.reply_text)


async def on_changer_direction_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    direction = query.data.split(":", 1)[1]  # t2p | p2t | back

    if direction == "back":
        context.user_data.clear()
        await query.edit_message_text(
            f"{banner('Session Changer')}\n{EXPLAIN['changer']}",
            reply_markup=changer_direction_keyboard(),
            parse_mode="Markdown",
        )
        return

    mode_map = {
        "t2p": (MODE_CONV_T2P, "Telethon ➡️ Pyrogram"),
        "p2t": (MODE_CONV_P2T, "Pyrogram ➡️ Telethon"),
        "t2g": (MODE_CONV_T2G, "Telethon ➡️ Gogram"),
        "p2g": (MODE_CONV_P2G, "Pyrogram ➡️ Gogram"),
    }
    mode, title = mode_map[direction]
    context.user_data.clear()
    context.user_data["mode"] = mode
    await query.edit_message_text(
        f"{banner(title)}\n{EXPLAIN[mode]}\n\n{INPUT_HINT}",
        reply_markup=InlineKeyboardMarkup([back_row("convdir:back")]),
        parse_mode="Markdown",
    )


async def on_quick_generate_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Quick Generate takes a zip of EXISTING, already-valid .session files
    and auto-regenerates a fresh one for each account — no phone number, no
    typing an OTP. The 3 buttons only choose the OUTPUT format:
    telethon string / pyrogram string / a zip of .session files."""
    query = update.callback_query
    await query.answer()
    choice = query.data.split(":", 1)[1]  # telethon | pyrogram | zip

    context.user_data["regen_state"] = {
        "dir": None, "sessions": [], "api_pairs": [], "step": "collect",
        "seen_phones": set(), "invalid": 0, "duplicates": 0,
        "output_format": choice,
    }
    label = {"telethon": "Telethon String", "pyrogram": "Pyrogram String", "zip": "Zip of .session files"}[choice]
    await query.edit_message_text(
        f"{banner('Quick Generate — ' + label)}\n{EXPLAIN['regen']}",
        parse_mode="Markdown",
    )


async def on_string_format_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    fmt = query.data.split(":", 1)[1]
    flow = context.user_data.get("gen_flow")
    if not flow or flow.get("kind") != "string":
        await query.edit_message_text("Session expired. Send /start to begin again.")
        return
    flow["format"] = fmt
    flow["step"] = "api_id"
    await query.edit_message_text(f"Format: *{fmt.capitalize()}*", parse_mode="Markdown")
    await gen_ask_api_id(query.message.reply_text)


# ---------------- document / text dispatch ----------------

async def require_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "mode" not in context.user_data:
        await update.message.reply_text("Pick a tool first:", reply_markup=main_menu_keyboard())
        return None
    return context.user_data["mode"]


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "merge_state" in context.user_data:
        await handle_merge_document(update, context)
        return

    if "dedupe_state" in context.user_data:
        await handle_dedupe_document(update, context)
        return

    if "regen_state" in context.user_data and context.user_data["regen_state"]["step"] == "collect":
        await handle_regen_document(update, context)
        return

    if "email_state" in context.user_data:
        await handle_email_changer_document(update, context)
        return

    if "otpreader_state" in context.user_data:
        await handle_otpreader_document(update, context)
        return

    if "gen_flow" in context.user_data:
        await update.message.reply_text("Finish the current step with text, or /cancel to abort.")
        return

    mode = await require_mode(update, context)
    if not mode:
        return

    doc = update.message.document
    chat_id = update.effective_chat.id
    session_work_dir = os.path.join(WORK_DIR, str(chat_id))
    shutil.rmtree(session_work_dir, ignore_errors=True)
    os.makedirs(session_work_dir, exist_ok=True)

    fname = doc.file_name or "file"
    local_path = os.path.join(session_work_dir, fname)
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(local_path)

    if fname.lower().endswith(".zip"):
        extract_dir = os.path.join(session_work_dir, "extracted")
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(local_path, "r") as z:
                z.extractall(extract_dir)
        except zipfile.BadZipFile:
            await update.message.reply_text("❌ That file isn't a valid zip.")
            return
        session_files, string_entries = collect_targets(extract_dir)

    elif fname.lower().endswith(".session"):
        session_files = [(local_path[: -len(".session")], fname)]
        string_entries = []

    elif fname.lower().endswith(".txt"):
        session_files = []
        _, string_entries = collect_targets(session_work_dir)

    else:
        await update.message.reply_text(
            "Send a .zip, a .session file, or a .txt file with string session(s)."
        )
        return

    if mode in (MODE_CONV_T2P, MODE_CONV_P2T, MODE_CONV_T2G, MODE_CONV_P2G):
        await process_and_report_convert(update, mode, session_files, string_entries)
    else:
        await process_and_report(update, mode, session_files, string_entries)
    shutil.rmtree(session_work_dir, ignore_errors=True)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "merge_state" in context.user_data:
        await update.message.reply_text("Send a .session file or a .zip containing .session files.")
        return

    if "dedupe_state" in context.user_data:
        await update.message.reply_text("Send a .session file or a .zip containing .session files.")
        return

    if "regen_state" in context.user_data:
        await handle_regen_text(update, context)
        return

    if "email_state" in context.user_data:
        await update.message.reply_text("Send a .session file or a .zip containing .session files.")
        return

    if "otpreader_state" in context.user_data:
        await update.message.reply_text("Send a .session file or a .zip containing .session files.")
        return

    flow = context.user_data.get("gen_flow")
    if flow:
        if flow["kind"] == "zip":
            await handle_zip_gen_text(update, context)
        else:
            await handle_single_gen_text(update, context)
        return

    mode = await require_mode(update, context)
    if not mode:
        return

    text = update.message.text or ""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return
    string_entries = [(line, f"pasted line {i+1}") for i, line in enumerate(lines)]
    if mode in (MODE_CONV_T2P, MODE_CONV_P2T, MODE_CONV_T2G, MODE_CONV_P2G):
        await process_and_report_convert(update, mode, [], string_entries)
    else:
        await process_and_report(update, mode, [], string_entries)


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Open the main menu"),
        BotCommand("help", "How each tool works"),
        BotCommand("cancel", "Abort the current step"),
    ])


def main():
    os.makedirs(WORK_DIR, exist_ok=True)
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(on_menu_chosen, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(on_terminator_confirm, pattern=r"^confirm:"))
    app.add_handler(CallbackQueryHandler(on_merge_done, pattern=r"^mergedone:"))
    app.add_handler(CallbackQueryHandler(on_dedupe_done, pattern=r"^dedupedone:"))
    app.add_handler(CallbackQueryHandler(on_regen_collect_done, pattern=r"^regendone:"))
    app.add_handler(CallbackQueryHandler(on_regen_begin, pattern=r"^regenbegin:"))
    app.add_handler(CallbackQueryHandler(on_otp_get, pattern=r"^otpget:"))
    app.add_handler(CallbackQueryHandler(on_back_to_menu, pattern=r"^backmenu$"))
    app.add_handler(CallbackQueryHandler(on_gen_kind_chosen, pattern=r"^gen:"))
    app.add_handler(CallbackQueryHandler(on_string_format_chosen, pattern=r"^genfmt:"))
    app.add_handler(CallbackQueryHandler(on_quick_generate_chosen, pattern=r"^quickgen:"))
    app.add_handler(CallbackQueryHandler(on_changer_direction_chosen, pattern=r"^convdir:"))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    log.info("Session Control Center bot starting...")
    from keepalive import keep_alive
    keep_alive()
    app.run_polling()


if __name__ == "__main__":
    main()
