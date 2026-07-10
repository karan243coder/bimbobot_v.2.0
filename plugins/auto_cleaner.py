# -*- coding: utf-8 -*-
# BIMBO v8.1 — Auto Cleaner (FULL CLEAN MODE)
# ================================================
# Command + Bot reply -> 10 sec me auto-delete
# Final uploaded media -> NEVER delete (safe)
# Private + Groups dono me kaam karta hai
#
import asyncio
import logging
import time
import re
from typing import Dict, Any

from pyrogram import Client, filters, enums
from pyrogram.types import Message
from pyrogram.errors import (
    MessageDeleteForbidden, MessageIdInvalid, ChatAdminRequired,
    FloodWait,
)

from config import Config

logger = logging.getLogger(__name__)

# ---------------- Delays - 10 SEC CLEAN ----------------
# Config se read karo, default 10
AUTO_SEC = int(getattr(Config, "AUTO_DELETE_SECONDS", 10) or 10)
if AUTO_SEC < 1:
    AUTO_SEC = 10

USER_CMD_DELAY = AUTO_SEC          # user /commands  -> delete
USER_LINK_DELAY = 60               # user links      -> 60 sec (download ke liye time)
BOT_TEXT_DELAY = AUTO_SEC          # bot plain text
BOT_MENU_DELAY = AUTO_SEC          # bot menus w/ buttons
BOT_SUCCESS_DELAY = AUTO_SEC       # success msg
BOT_ERROR_DELAY = AUTO_SEC         # error msg
REAP_INTERVAL = 1.5

URL_RE = re.compile(
    r"((?:https?://|www\.)[^\s)>\]]+|"
    r"t\.me/[^\s)>\]]+|"
    r"magnet:\?xt=urn:btih:[a-zA-Z0-9]+)",
    re.IGNORECASE,
)
COMMAND_RE = re.compile(r"^/([a-zA-Z0-9_]+)(?:@[a-zA-Z0-9_]+bot)?(?:\s|$)", re.IGNORECASE)

# ---------------- In-memory tracker ----------------
_TRACK: Dict[tuple, Dict[str, Any]] = {}
_TRACK_LOCK = asyncio.Lock()
_reaper_started = False

# ============== Classification ==============
def _has_url(text: str) -> bool:
    return bool(text and URL_RE.search(text))

def _is_command(text: str) -> bool:
    return bool(text and COMMAND_RE.match(text.strip()))

def _is_progress(text: str) -> bool:
    if not text: return False
    if "█" in text or "░" in text: return True
    low = text.lower()
    ACTIVE = (
        "processing", "downloading", "uploading", "eta", "speed",
        "initializing", "fetching", "extracting", "splitting", "merging",
        "preparing", "queuing", "sending", "%"
    )
    return any(k in low for k in ACTIVE) and re.search(r"\d+%", text)

def _has_keyboard(reply_markup) -> bool:
    if reply_markup is None: return False
    try:
        kb = getattr(reply_markup, "inline_keyboard", None)
        return bool(kb and len(kb) > 0)
    except Exception:
        return False

def _is_success(text: str) -> bool:
    if not text: return False
    return "✅" in text[:80]

def _is_error(text: str) -> bool:
    if not text: return False
    return text.startswith("❌") or text.startswith("⚠️")

def _is_media_message(m: Message) -> bool:
    """FINAL UPLOADED MEDIA — keep forever."""
    return bool(m.media) and not _has_keyboard(getattr(m, "reply_markup", None))

# ============== Tracking ==============
async def _track_msg(m: Message, delay: float, perm: bool = False, reason: str = ""):
    if not m or not getattr(m, "chat", None): return
    cid = m.chat.id; mid = m.id
    if not cid or not mid: return
    async with _TRACK_LOCK:
        _TRACK[(cid, mid)] = {
            "ts": time.time() + delay if not perm else float("inf"),
            "perm": perm,
            "reason": reason,
        }

async def _mark_perm(m: Message):
    await _track_msg(m, 0, perm=True)

async def _invalidate(m: Message):
    if not m or not getattr(m, "chat", None): return
    async with _TRACK_LOCK:
        _TRACK.pop((m.chat.id, m.id), None)

# ============== USER messages ==============
def _user_filter(_, __, m: Message):
    if not m or getattr(m, "service", None): return False
    if m.media: return False  # media ko mat track karo
    if not getattr(m, "chat", None): return False
    from_user = getattr(m, "from_user", None)
    if from_user and from_user.is_bot: return False
    return bool(getattr(m, "text", None))

_user_filter = filters.create(_user_filter)

@Client.on_message(_user_filter, group=-5)
@Client.on_edited_message(_user_filter, group=-5)
async def track_user_message(client: Client, m: Message):
    try:
        text = (m.text or "").strip()
        if not text: return
        # Link
        if _has_url(text):
            await _track_msg(m, USER_LINK_DELAY, reason="user_link")
            return
        # Command
        if _is_command(text):
            cmd = COMMAND_RE.match(text).group(1).lower()
            await _track_msg(m, USER_CMD_DELAY, reason=f"cmd_{cmd}")
            return
        # Plain text spam in private - instant delete
        if m.chat.type == enums.ChatType.PRIVATE:
            try:
                await m.delete()
            except Exception:
                pass
    except Exception:
        pass

# ============== BOT messages ==============
def _bot_msg_filter(_, __, m: Message):
    if not m or getattr(m, "service", None): return False
    from_user = getattr(m, "from_user", None)
    if not from_user or not from_user.is_bot: return False
    return True

_bot_msg_filter = filters.create(_bot_msg_filter)

@Client.on_message(_bot_msg_filter, group=-4)
@Client.on_edited_message(_bot_msg_filter, group=-4)
async def track_bot_message(client: Client, m: Message):
    try:
        text = getattr(m, "text", None) or getattr(m, "caption", "") or ""
        reply_markup = getattr(m, "reply_markup", None)

        # 1. Final media -> PERMANENT
        if _is_media_message(m):
            await _mark_perm(m)
            return

        # 2. Active progress -> keep, don't delete yet
        if _is_progress(text):
            await _invalidate(m)
            return

        # 3. Success / Error / Menu / Text -> all 10 sec
        if _is_success(text):
            await _track_msg(m, BOT_SUCCESS_DELAY, reason="bot_success")
            return
        if _is_error(text):
            await _track_msg(m, BOT_ERROR_DELAY, reason="bot_error")
            return
        if _has_keyboard(reply_markup):
            await _track_msg(m, BOT_MENU_DELAY, reason="bot_menu")
            return

        # 4. Plain bot text
        await _track_msg(m, BOT_TEXT_DELAY, reason="bot_text")
    except Exception:
        pass

# ============== REAPER ==============
async def _cleanup_reaper(client: Client):
    await asyncio.sleep(2)
    logger.info(f"✅ cleaner reaper running - delete in {AUTO_SEC}s | interval={REAP_INTERVAL}s")
    while True:
        try:
            await asyncio.sleep(REAP_INTERVAL)
            now = time.time()
            to_delete = []
            async with _TRACK_LOCK:
                for key, info in list(_TRACK.items()):
                    if info.get("perm"): continue
                    if now >= info.get("ts", 0):
                        to_delete.append(key)
                        _TRACK.pop(key, None)

            if not to_delete: continue

            # group by chat
            by_chat: Dict[int, list] = {}
            for cid, mid in to_delete:
                by_chat.setdefault(cid, []).append(mid)

            for cid, mids in by_chat.items():
                try:
                    await client.delete_messages(chat_id=cid, message_ids=mids)
                except FloodWait as fw:
                    await asyncio.sleep(fw.value)
                except Exception:
                    # fallback one by one
                    for mid in mids:
                        try: await client.delete_messages(cid, mid)
                        except Exception: pass
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(2)

# ============== STARTUP - BULLETPROOF ==============
async def start_cleaner(client: Client):
    global _reaper_started
    if _reaper_started: return
    _reaper_started = True
    asyncio.create_task(_cleanup_reaper(client))
    logger.info("🧹 Auto-cleaner started")

# Auto-start on first update - works 100%
@Client.on_message(filters.all, group=-999)
async def _first_update_starter(client: Client, m: Message):
    await start_cleaner(client)
    # remove this handler after first run
    try:
        client.remove_handler(_first_update_starter, -999)
    except Exception:
        pass

logger.info(
    f"✅ auto_cleaner v8.1 loaded | DELETE={AUTO_SEC}s | "
    f"User CMD={USER_CMD_DELAY}s | Bot={BOT_TEXT_DELAY}s | Links={USER_LINK_DELAY}s"
)
