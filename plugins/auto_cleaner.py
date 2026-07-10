# -*- coding: utf-8 -*-
# BIMBO v7.0 — Auto Cleaner (BULLETPROOF PERIODIC TRACKER)
# ================================================
# NO MONKEY PATCHING — uses an on-message handlers + periodic reaper
# that runs every 1.5 seconds. 100% reliable across every Pyrogram version.
# After ~8 seconds ONLY DOWNLOADED MEDIA remains in private chat.
#
import os
import re
import asyncio
import logging
import time
from typing import Dict, Any

from pyrogram import Client, filters, enums
from pyrogram.types import Message
from pyrogram.errors import (
    MessageDeleteForbidden, MessageIdInvalid, ChatAdminRequired,
    MessageNotModified, FloodWait,
)

from config import Config
from utils import is_admin

logger = logging.getLogger(__name__)

# ---------------- Delays ----------------
USER_CMD_DELAY = 8       # user /commands  -> delete in 8s
USER_LINK_DELAY = 300    # user links     -> delete in 5 min
BOT_TEXT_DELAY = 8       # bot plain text -> delete in 8s
BOT_MENU_DELAY = 8       # bot menus w/ buttons -> delete in 8s
BOT_SUCCESS_DELAY = 10   # final success/complete -> delete in 10s
BOT_ERROR_DELAY = 8      # errors         -> delete in 8s
REAP_INTERVAL = 1.5      # run reaper every 1.5 seconds

URL_RE = re.compile(
    r"((?:https?://|www\.)[^\s)>\]]+|"
    r"t\.me/[^\s)>\]]+|"
    r"magnet:\?xt=urn:btih:[a-zA-Z0-9]+)",
    re.IGNORECASE,
)
COMMAND_RE = re.compile(r"^/([a-zA-Z0-9_]+)(?:@[a-zA-Z0-9_]+bot)?(?:\s|$)", re.IGNORECASE)

# ---------------- In-memory tracker ----------------
# key: (chat_id, message_id) -> {"ts": expire_ts, "type": "...", "perm": True/False}
_TRACK: Dict[tuple, Dict[str, Any]] = {}
_TRACK_LOCK = asyncio.Lock()


# ============== Classification Helpers ==============
def _has_url(text: str) -> bool:
    return bool(text and URL_RE.search(text))


def _is_command(text: str) -> bool:
    return bool(text and COMMAND_RE.match(text.strip()))


def _is_progress(text: str) -> bool:
    """Active download/upload progress -> keep until replaced."""
    if not text:
        return False
    if "█" in text or "░" in text:
        return True
    if "╭━━━" in text or "╰━━━" in text or "┃" in text:
        return True
    if re.search(r"\d+(\.\d+)?%", text) and any(k in text.lower() for k in (
        "speed", "download", "upload", "eta", "elapsed", "progress")):
        return True
    low = text.lower()
    ACTIVE = (
        "processing...", "downloading", "starting download", "starting upload",
        "uploading to telegram", "uploading...", "loading...", "initializing",
        "fetching", "extracting", "splitting", "merging", "saving file",
        "sending media group", "custom engine active",
        "preparing download", "sending part", "uploading part",
        "split complete", "uploading parts", "downloading via",
        "gallery download", "photos download",
        "downloading xhamster", "loading qualities", "quality select",
        "resuming", "queuing", "all started", "download all started",
        "starting best-quality", "queuing", "📥 downloading",
        "fetching stream", "loading listing", "downloading...",
    )
    return any(k in low for k in ACTIVE)


def _has_keyboard(reply_markup) -> bool:
    if reply_markup is None:
        return False
    try:
        kb = getattr(reply_markup, "inline_keyboard", None)
        return bool(kb and len(kb) > 0)
    except Exception:
        return False


def _is_success(text: str) -> bool:
    if not text:
        return False
    return ("✅" in text[:80] and any(k in text.lower() for k in (
        "complete", "uploaded", "done", "sent", "success")))


def _is_error(text: str) -> bool:
    if not text:
        return False
    if text.startswith("❌") or text.startswith("⚠️"):
        return True
    low = text[:200].lower()
    return "error" in low or "failed" in low


def _is_media_message(m: Message) -> bool:
    """FINAL UPLOADED MEDIA — keep forever."""
    return bool(m.media) and not _has_keyboard(getattr(m, "reply_markup", None))


# ============== Tracking ==============
async def _track_msg(m: Message, delay: float, perm: bool = False, reason: str = ""):
    """Add a message to the tracker for later deletion."""
    if not m or not getattr(m, "chat", None) or not getattr(m, "id", None):
        return
    cid = getattr(m.chat, "id", None)
    mid = m.id
    if not cid or not mid:
        return
    # Only track private chats (never delete in groups/channels unless we want to)
    if str(getattr(m.chat, "type", "")).lower() != "private":
        return
    async with _TRACK_LOCK:
        _TRACK[(cid, mid)] = {
            "ts": time.time() + delay if not perm else float("inf"),
            "perm": perm,
            "reason": reason,
            "text": (getattr(m, "text", "") or getattr(m, "caption", ""))[:100],
        }


async def _mark_perm(m: Message):
    """Mark a message as permanent (never delete, e.g. final media)."""
    await _track_msg(m, 0, perm=True)


async def _invalidate(m: Message):
    """Remove message from tracker (don't delete it)."""
    if not m or not getattr(m, "chat", None):
        return
    cid = getattr(m.chat, "id", None)
    mid = m.id
    if not cid or not mid:
        return
    async with _TRACK_LOCK:
        _TRACK.pop((cid, mid), None)


# ============== Classify user incoming ==============
def _user_filter(_, __, m: Message):
    if not m or m.media or getattr(m, "service", None):
        return False
    if not getattr(m, "chat", None):
        return False
    if str(getattr(m.chat, "type", "")).lower() != "private":
        return False
    if getattr(m, "from_user", None) and getattr(m.from_user, "is_bot", False):
        return False
    return bool(getattr(m, "text", None))


_user_filter = filters.create(_user_filter)


@Client.on_message(_user_filter, group=0)
@Client.on_edited_message(_user_filter, group=0)
async def track_user_message(client: Client, m: Message):
    """Track every text message from a user in private."""
    try:
        uid = m.from_user.id if m.from_user else 0
        text = (m.text or "").strip()
        if not text:
            return
        # Link: keep 5 min
        if _has_url(text):
            await _track_msg(m, USER_LINK_DELAY, reason="user_link")
            return
        # Command: 8s
        if _is_command(text):
            cmd = COMMAND_RE.match(text).group(1).lower()
            await _track_msg(m, USER_CMD_DELAY, reason=f"cmd_{cmd}")
            return
        # Admin plain text: keep
        if is_admin(uid):
            await _mark_perm(m)
            return
        # Non-admin spam: INSTANT delete
        try:
            await m.delete()
            logger.debug(f"cleaner: instant deleted spam from {uid}")
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"track_user err: {e}")


# ============== Classify BOT messages (all of them) ==============
def _bot_msg_filter(_, __, m: Message):
    if not m:
        return False
    if getattr(m, "service", None):
        return False
    if not getattr(m, "chat", None):
        return False
    if str(getattr(m.chat, "type", "")).lower() != "private":
        return False
    from_user = getattr(m, "from_user", None)
    if not from_user or not getattr(from_user, "is_bot", False):
        return False
    return True


_bot_msg_filter = filters.create(_bot_msg_filter)


@Client.on_message(_bot_msg_filter, group=0)
@Client.on_edited_message(_bot_msg_filter, group=0)
async def track_bot_message(client: Client, m: Message):
    """Track every message from the bot in private."""
    try:
        text = getattr(m, "text", None) or getattr(m, "caption", "") or ""
        reply_markup = getattr(m, "reply_markup", None)

        # 1. Final media (video/audio/doc/photo with NO keyboard) -> PERMANENT
        if _is_media_message(m):
            await _mark_perm(m)
            logger.debug(f"cleaner: keeping final media mid={m.id}")
            return

        # 2. Active progress -> keep (re-classified on next edit via edited handler)
        if _is_progress(text):
            await _invalidate(m)
            return

        # 3. Success -> 10s
        if _is_success(text):
            await _track_msg(m, BOT_SUCCESS_DELAY, reason="bot_success")
            return

        # 4. Error -> 8s
        if _is_error(text):
            await _track_msg(m, BOT_ERROR_DELAY, reason="bot_error")
            return

        # 5. Menu with inline buttons -> 8s
        if _has_keyboard(reply_markup):
            await _track_msg(m, BOT_MENU_DELAY, reason="bot_menu")
            return

        # 6. Plain bot text -> 8s
        await _track_msg(m, BOT_TEXT_DELAY, reason="bot_text")
    except Exception as e:
        logger.debug(f"track_bot err: {e}")


# ============== THE REAPER (background loop) ==============
async def _cleanup_reaper(client: Client):
    """Background loop: every REAP_INTERVAL seconds, delete expired messages."""
    await asyncio.sleep(3)  # wait for bot to start
    logger.info("✅ cleaner reaper running (interval=%.1fs)", REAP_INTERVAL)
    while True:
        try:
            await asyncio.sleep(REAP_INTERVAL)
            now = time.time()
            to_delete = []
            async with _TRACK_LOCK:
                for key, info in list(_TRACK.items()):
                    if info.get("perm", False):
                        continue
                    if now >= info.get("ts", 0):
                        to_delete.append((key, info))
                        _TRACK.pop(key, None)

            # Group deletes by chat for bulk delete
            by_chat: Dict[int, list] = {}
            for (cid, mid), info in to_delete:
                by_chat.setdefault(cid, []).append((mid, info))

            for cid, items in by_chat.items():
                mids = [mid for mid, _ in items]
                if not mids:
                    continue
                try:
                    await client.delete_messages(chat_id=cid, message_ids=mids)
                    for mid, info in items:
                        logger.debug(f"cleaner: deleted mid={mid} reason={info.get('reason', '?')}")
                except FloodWait as fw:
                    await asyncio.sleep(fw.value)
                except (MessageIdInvalid, MessageDeleteForbidden, ChatAdminRequired):
                    # Try one-by-one fallback
                    for mid, info in items:
                        try:
                            await client.delete_messages(chat_id=cid, message_ids=[mid])
                        except Exception:
                            pass
                except Exception as e:
                    logger.debug(f"cleaner bulk delete err: {type(e).__name__}: {str(e)[:50]}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"reaper loop err: {type(e).__name__}: {e}")
            await asyncio.sleep(2)


# Start reaper as soon as possible when module loads (no dependency on first message)
_is_reaper_started = False
_reaper_start_lock = asyncio.Lock()


async def _get_running_client():
    """Walk the live asyncio tasks to find the running Pyrogram Client and return it."""
    import gc
    for obj in gc.get_objects():
        if isinstance(obj, Client):
            try:
                if getattr(obj, "is_connected", False):
                    return obj
            except Exception:
                continue
    return None


async def _wait_and_start_reaper():
    """Wait for client to connect, then start the reaper."""
    global _is_reaper_started
    started = False
    while not started:
        try:
            client = await _get_running_client()
            if client is not None:
                asyncio.create_task(_cleanup_reaper(client))
                started = True
                _is_reaper_started = True
                return
        except Exception as e:
            logger.debug(f"reaper start wait err: {e}")
        await asyncio.sleep(0.3)


# Kick off the waiter immediately on import
try:
    loop = asyncio.get_event_loop()
    if loop.is_running():
        loop.create_task(_wait_and_start_reaper())
except RuntimeError:
    pass


# Backup starters (catch any edge cases)
@Client.on_message(filters.service, group=-1000)
async def _startup_reaper_starter(client: Client, m: Message):
    global _is_reaper_started
    if _is_reaper_started:
        return
    _is_reaper_started = True
    asyncio.create_task(_cleanup_reaper(client))


@Client.on_message(filters.all, group=-999)
async def _start_reaper_first_msg(client: Client, m: Message):
    global _is_reaper_started
    if _is_reaper_started:
        return
    _is_reaper_started = True
    asyncio.create_task(_cleanup_reaper(client))


logger.info(
    "✅ auto_cleaner (BULLETPROOF v7.0) loaded:\n"
    "   • Spam plain text   -> instant delete\n"
    "   • User /commands    -> delete in %ss\n"
    "   • User links        -> delete in %ss\n"
    "   • Bot menus/help    -> delete in %ss\n"
    "   • Bot errors        -> delete in %ss\n"
    "   • Bot success       -> delete in %ss\n"
    "   • Active progress   -> never while running\n"
    "   • Final media       -> NEVER deleted\n"
    "   • Reaper interval   -> every %.1fs"
    % (USER_CMD_DELAY, USER_LINK_DELAY, BOT_MENU_DELAY, BOT_ERROR_DELAY, BOT_SUCCESS_DELAY, REAP_INTERVAL)
)
