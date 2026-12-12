"""
Yuta Bot - Telegram group NSFW content auto-moderator
-----------------------------------------------------
Scans stickers and photos sent in a group.
If 18+ / NSFW content is found, the bot deletes it immediately.

Requirements:
- Make the bot an ADMIN in the group
- Give it the "Delete Messages" permission

Detection: NudeNet (local model, no API calls, no daily limits)

Abuse filter: every group text/caption is checked against a Hinglish/English
abuse word list (see abuse.py). Matches are deleted and admins are notified.
Messages without a listed word are also judged by MEANING (whole sentence + the
message it replies to) when ANTHROPIC_API_KEY is set - see semantic.py.
Group admins manage it with /abuse (on | off | ai | add | remove | list).

Custom /start message:
- In the bot's DM, reply to a photo or text with /setstart
- Whatever you set is what the bot sends when someone uses /start
"""

import asyncio
import html
import json
import logging
import os
import io
import subprocess
import tempfile
import time
from datetime import datetime

from telegram import Update, MessageEntity
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    CommandHandler,
    filters,
)
from PIL import Image
from nudenet import NudeDetector

import abuse
import semantic

# ---------------- CONFIG ----------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

# Optional: your Telegram user ID. If set, only this user can use /setstart.
# If not set, anyone who DMs the bot can use /setstart.
OWNER_ID = os.environ.get("OWNER_ID")

# Folder where the /start message is saved. On Railway, point this to a
# mounted Volume (e.g. /data) so it survives redeploys.
DATA_DIR = os.environ.get("DATA_DIR", ".")
START_FILE = os.path.join(DATA_DIR, "start_message.json")

# HIGH SECURITY MODE: both exposed and covered/suggestive categories are flagged.
NSFW_LABELS = {
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "FEMALE_BREAST_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
    "MALE_BREAST_EXPOSED",
    "FEMALE_BREAST_COVERED",
    "BUTTOCKS_COVERED",
    "FEMALE_GENITALIA_COVERED",
    "ANUS_COVERED",
    "ARMPITS_EXPOSED",
    "BELLY_EXPOSED",
}

# High security: more sensitive (flags even at lower confidence).
CONFIDENCE_THRESHOLD = 0.35

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its URLs contain the bot token
logger = logging.getLogger("yuta-bot")

detector = NudeDetector()  # the model is downloaded/loaded on first run


def get_ffmpeg_path() -> str:
    """Returns the path to an ffmpeg binary.
    Uses the binary bundled with imageio-ffmpeg (works on any host, e.g. Railway).
    Falls back to a system-installed ffmpeg if the package is unavailable."""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:
        logger.warning(f"imageio-ffmpeg not available, falling back to system ffmpeg: {e}")
        return "ffmpeg"


def extract_first_frame(video_bytes: bytes) -> bytes | None:
    """Extracts the first frame from video sticker (.webm) bytes and returns JPEG bytes.
    Returns None on failure."""
    with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as vid_f:
        vid_f.write(video_bytes)
        vid_path = vid_f.name
    out_path = vid_path + ".jpg"

    try:
        result = subprocess.run(
            [get_ffmpeg_path(), "-y", "-i", vid_path, "-vframes", "1", out_path],
            capture_output=True,
            timeout=15,
        )
        if result.returncode != 0 or not os.path.exists(out_path):
            logger.error(f"ffmpeg frame extraction failed: {result.stderr.decode(errors='ignore')[-300:]}")
            return None
        with open(out_path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        logger.error("ffmpeg not installed on this host - video stickers can't be scanned without it.")
        return None
    except Exception as e:
        logger.error(f"Frame extraction error: {e}")
        return None
    finally:
        for p in (vid_path, out_path):
            if os.path.exists(p):
                os.remove(p)


def check_nsfw(image_bytes: bytes):
    """Checks image bytes. Returns (label, confidence_score) if NSFW is found,
    otherwise None."""
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
        f.write(image_bytes)
        tmp_path = f.name

    try:
        results = detector.detect(tmp_path)
    except Exception as e:
        logger.error(f"Detection error: {e}")
        return None
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    logger.info(f"Raw detector results: {results}")

    best_match = None
    for r in results:
        if r.get("class") in NSFW_LABELS and r.get("score", 0) >= CONFIDENCE_THRESHOLD:
            if best_match is None or r.get("score", 0) > best_match[1]:
                best_match = (r.get("class"), r.get("score", 0))

    if best_match:
        logger.info(f"NSFW match: {best_match[0]} score={best_match[1]:.2f}")
    return best_match


async def scan_and_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, file_id: str, is_sticker: bool = False, is_video: bool = False):
    chat = update.effective_chat
    message = update.effective_message
    logger.info(f"Scanning {'video sticker' if is_video else ('sticker' if is_sticker else 'photo')} in chat {chat.id}")

    try:
        tg_file = await context.bot.get_file(file_id)
        file_bytes = await tg_file.download_as_bytearray()
    except Exception as e:
        logger.error(f"File download failed: {e}")
        return

    if is_video:
        # Video sticker (.webm) - extract the first frame and scan that
        frame_bytes = await asyncio.to_thread(extract_first_frame, bytes(file_bytes))
        if frame_bytes is None:
            logger.warning("Could not extract frame from video sticker - skipping scan.")
            return
        try:
            img = Image.open(io.BytesIO(frame_bytes)).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG")
            jpeg_bytes = buf.getvalue()
        except Exception as e:
            logger.error(f"Extracted frame could not be processed: {e}")
            return
    else:
        # Static sticker/photo (.webp/.png/.jpg)
        try:
            img = Image.open(io.BytesIO(file_bytes)).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG")
            jpeg_bytes = buf.getvalue()
        except Exception as e:
            logger.warning(f"Image convert skip (likely animated .tgs sticker): {e}")
            return

    match = await asyncio.to_thread(check_nsfw, jpeg_bytes)
    if match:
        label, score = match
        confidence_pct = round(score * 100, 1)

        sender = message.from_user
        sender_mention = sender.mention_html() if sender else "Unknown user"

        try:
            await message.delete()
            logger.info(f"Deleted NSFW {'sticker' if is_sticker else 'photo'} in chat {chat.id}, sent by {sender.id if sender else 'unknown'}")
        except Exception as e:
            logger.error(f"Delete failed (check admin/delete permission): {e}")
            return

        # Fetch the group's admins so we can tag them
        admin_mentions = []
        try:
            admins = await context.bot.get_chat_administrators(chat.id)
            for a in admins:
                if a.user.is_bot:
                    continue
                admin_mentions.append(a.user.mention_html())
        except Exception as e:
            logger.error(f"Could not fetch admins: {e}")

        admin_text = " ".join(admin_mentions) if admin_mentions else "Admins"

        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=(
                    f"🚫 <b>NSFW Media Removed</b>\n"
                    f"Confidence: {confidence_pct}%\n"
                    f"Sent by: {sender_mention}\n"
                    f"{admin_text}, please review this user."
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Could not send delete notice: {e}")
    else:
        logger.info("No NSFW content found above threshold - message not deleted.")


async def handle_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sticker = update.effective_message.sticker
    if sticker is None:
        return
    logger.info(f"Sticker received. animated={sticker.is_animated} video={sticker.is_video}")
    # .tgs (Lottie animated) stickers are still skipped - extracting frames needs a different method
    if sticker.is_animated:
        logger.info("Skipping .tgs animated sticker (not supported yet).")
        return
    await scan_and_delete(update, context, sticker.file_id, is_sticker=True, is_video=sticker.is_video)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photos = update.effective_message.photo
    if not photos:
        return
    largest = photos[-1]
    await scan_and_delete(update, context, largest.file_id, is_sticker=False)


# ---------------- ABUSE FILTER ----------------

ABUSE_FILE = os.path.join(DATA_DIR, "abuse_config.json")
ABUSE_NOTICE_COOLDOWN = 60  # seconds: max one public notice / admin ping per user
_last_abuse_notice: dict = {}


def load_abuse_config() -> dict:
    try:
        with open(ABUSE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Could not read abuse config: {e}")
        return {}


def save_abuse_config() -> bool:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = ABUSE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(abuse_cfg, f, ensure_ascii=False)
        os.replace(tmp, ABUSE_FILE)
        return True
    except Exception as e:
        logger.error(f"Could not save abuse config: {e}")
        return False


abuse_cfg: dict = load_abuse_config()  # {chat_id: {"enabled": bool, "extra": [...], "removed": [...]}}


def chat_abuse_cfg(chat_id) -> dict:
    return abuse_cfg.setdefault(str(chat_id), {"enabled": True, "extra": [], "removed": []})


def chat_words(chat_id) -> frozenset:
    c = abuse_cfg.get(str(chat_id), {})
    return frozenset((abuse.DEFAULT_WORDS - set(c.get("removed", []))) | set(c.get("extra", [])))


async def is_chat_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception as e:
        logger.error(f"get_chat_member failed: {e}")
        return False


async def can_manage_abuse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user, chat, message = update.effective_user, update.effective_chat, update.effective_message
    if user and OWNER_ID and str(user.id) == str(OWNER_ID):
        return True
    if message.sender_chat and message.sender_chat.id == chat.id:  # anonymous admin
        return True
    return bool(user) and await is_chat_admin(context, chat.id, user.id)


async def handle_abuse(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Scans every group text message / caption (edited ones too) for abusive words."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if message is None or chat is None:
        return
    if not abuse_cfg.get(str(chat.id), {}).get("enabled", True):
        return
    text = message.text or message.caption
    if not text:
        return

    hits = abuse.find_abuse(text, chat_words(chat.id))
    ai_note = None
    if not hits:
        # No listed word: judge the whole sentence (and the message it replies to) by meaning
        ai_on = abuse_cfg.get(str(chat.id), {}).get("ai", True)
        if not (ai_on and semantic.enabled() and semantic.worth_checking(text)):
            return
        parent = message.reply_to_message
        parent_text = (parent.text or parent.caption) if parent else None
        verdict = await semantic.judge(text, parent_text)
        if verdict is None or not verdict.abusive:
            return
        ai_note = f"abusive meaning (AI, {round(verdict.confidence * 100)}%)"

    # Admins (and anonymous-admin posts) are exempt
    if message.sender_chat and message.sender_chat.id == chat.id:
        return
    if user and await is_chat_admin(context, chat.id, user.id):
        return

    try:
        await message.delete()
        logger.info(f"Deleted abusive message in chat {chat.id} from {user.id if user else 'unknown'}: {hits or ai_note}")
    except Exception as e:
        logger.error(f"Abuse delete failed (check admin/delete permission): {e}")
        return

    # Avoid spamming the chat / pinging admins if one user keeps sending abuse
    key = (chat.id, user.id if user else 0)
    now = time.time()
    if now - _last_abuse_notice.get(key, 0) < ABUSE_NOTICE_COOLDOWN:
        return
    _last_abuse_notice[key] = now

    admin_mentions = []
    try:
        for a in await context.bot.get_chat_administrators(chat.id):
            if not a.user.is_bot:
                admin_mentions.append(a.user.mention_html())
    except Exception as e:
        logger.error(f"Could not fetch admins: {e}")
    admin_text = " ".join(admin_mentions) if admin_mentions else "Admins"

    sender_mention = user.mention_html() if user else "Unknown user"
    flagged = html.escape(", ".join(abuse.censor(w) for w in hits[:5]) if hits else ai_note)
    try:
        await context.bot.send_message(
            chat_id=chat.id,
            text=(
                f"🤬 <b>Abusive Language Removed</b>\n"
                f"Sent by: {sender_mention}\n"
                f"Flagged: {flagged}\n"
                f"{admin_text}, please review this user."
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(f"Could not send abuse notice: {e}")


async def abuse_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/abuse [on|off|add <word>|remove <word>|list] - group admins only."""
    message, chat = update.effective_message, update.effective_chat
    if chat.type == "private":
        await message.reply_text("Use /abuse inside a group where I'm an admin.")
        return
    if not await can_manage_abuse(update, context):
        await message.reply_text("Only group admins can use /abuse.")
        return

    args = context.args or []
    sub = args[0].lower() if args else "status"
    cfg = chat_abuse_cfg(chat.id)
    reply = None

    if sub in ("on", "off"):
        cfg["enabled"] = sub == "on"
        reply = f"✅ Abuse filter is now {'ON' if cfg['enabled'] else 'OFF'}."

    elif sub == "ai":
        if not semantic.enabled():
            reply = "ℹ️ AI meaning check is not configured (set ANTHROPIC_API_KEY on the server)."
        elif len(args) > 1 and args[1].lower() in ("on", "off"):
            cfg["ai"] = args[1].lower() == "on"
            reply = f"✅ AI meaning check is now {'ON' if cfg['ai'] else 'OFF'}."
        else:
            reply = "Usage: /abuse ai on | off"

    elif sub in ("add", "remove") and len(args) > 1:
        done = []
        for raw in args[1:]:
            w = abuse.clean_word(raw)
            if not (2 <= len(w) <= 30):
                continue
            if sub == "add":
                if w in cfg["removed"]:
                    cfg["removed"].remove(w)
                elif w not in abuse.DEFAULT_WORDS and w not in cfg["extra"]:
                    cfg["extra"].append(w)
            else:
                if w in cfg["extra"]:
                    cfg["extra"].remove(w)
                elif w in abuse.DEFAULT_WORDS and w not in cfg["removed"]:
                    cfg["removed"].append(w)
            done.append(abuse.censor(w))
        reply = f"✅ {'Added' if sub == 'add' else 'Removed'}: {', '.join(done)}" if done else "No valid word given."
        try:  # hide the command so the word itself doesn't stay visible
            await message.delete()
        except Exception:
            pass

    elif sub == "list":
        words = sorted(abuse.censor(w) for w in chat_words(chat.id))
        reply = f"🛡 {len(words)} words active:\n" + ", ".join(words)

    elif sub == "status":
        state = "ON" if cfg.get("enabled", True) else "OFF"
        if not semantic.enabled():
            ai_state = "not configured"
        else:
            ai_state = "ON" if cfg.get("ai", True) else "OFF"
        reply = (
            f"🛡 Abuse filter: {state}\n"
            f"AI meaning check: {ai_state}\n"
            f"Words: {len(chat_words(chat.id))} ({len(cfg['extra'])} custom)\n\n"
            "/abuse on | off\n"
            "/abuse ai on | off\n"
            "/abuse add <word>\n"
            "/abuse remove <word>\n"
            "/abuse list"
        )

    else:
        reply = "Usage: /abuse on | off | ai on|off | add <word> | remove <word> | list"

    if sub in ("on", "off", "ai", "add", "remove") and not save_abuse_config():
        reply += "\n⚠️ Could not save to disk - change will be lost on restart."
    await context.bot.send_message(chat_id=chat.id, text=reply[:4000])


# ---------------- CUSTOM /start MESSAGE ----------------

def load_start_message() -> dict | None:
    """Loads the saved /start message from disk. Returns None if nothing is set."""
    try:
        with open(START_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error(f"Could not read start message file: {e}")
        return None


def save_start_message(data: dict) -> bool:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(START_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return True
    except Exception as e:
        logger.error(f"Could not save start message: {e}")
        return False


def entities_to_list(entities) -> list:
    return [e.to_dict() for e in (entities or [])]


def entities_from_list(items: list | None):
    if not items:
        return None
    return [MessageEntity.de_json(d, None) for d in items]


MEDIA_TYPES = ("photo", "video", "animation")


def media_of(msg):
    """Returns (type, file_id) if the message has a photo, video or GIF, else None."""
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.video:
        return "video", msg.video.file_id
    if msg.animation:
        return "animation", msg.animation.file_id
    return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends the message saved with /setstart. Sends nothing if none is set."""
    saved = load_start_message()
    if not saved:
        return

    message = update.effective_message
    entities = entities_from_list(saved.get("entities"))
    kind = saved.get("type")

    try:
        if kind in MEDIA_TYPES:
            kwargs = {"caption": saved.get("text") or None, "caption_entities": entities}
            if kind == "photo":
                await message.reply_photo(photo=saved["file_id"], **kwargs)
            elif kind == "video":
                await message.reply_video(video=saved["file_id"], **kwargs)
            else:
                await message.reply_animation(animation=saved["file_id"], **kwargs)
        else:
            await message.reply_text(saved.get("text", ""), entities=entities)
    except Exception as e:
        logger.error(f"Could not send start message: {e}")


async def setstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """DM only. Reply to a photo/video/GIF/text with /setstart, or send a
    photo/video/GIF with the caption /setstart, or use /setstart <your text>."""
    message = update.effective_message
    user = update.effective_user

    if not OWNER_ID or user is None or str(user.id) != str(OWNER_ID):
        await message.reply_text("You are not allowed to use this command (OWNER_ID must be set).")
        return

    data = None
    replied = message.reply_to_message

    if replied is not None:
        # Case 1: replying to a photo / video / GIF / text message
        media = media_of(replied)
        if media:
            data = {
                "type": media[0],
                "file_id": media[1],
                "text": replied.caption or "",
                "entities": entities_to_list(replied.caption_entities),
            }
        elif replied.text:
            data = {
                "type": "text",
                "text": replied.text,
                "entities": entities_to_list(replied.entities),
            }
    elif media_of(message):
        # Case 2: a photo / video / GIF sent with the caption "/setstart ..."
        media = media_of(message)
        caption = (message.caption or "")
        text = caption.split(None, 1)[1] if len(caption.split(None, 1)) > 1 else ""
        data = {"type": media[0], "file_id": media[1], "text": text, "entities": []}
    else:
        # Case 3: "/setstart some text"
        parts = (message.text or "").split(None, 1)
        if len(parts) > 1:
            data = {"type": "text", "text": parts[1], "entities": []}

    if data is None:
        await message.reply_text(
            "Reply to a photo, video, GIF or text message with /setstart to set it as the /start message.\n"
            "You can also use: /setstart your text here"
        )
        return

    if save_start_message(data):
        await message.reply_text("✅ Start message saved. It will now be sent on /start.")
    else:
        await message.reply_text("❌ Could not save the start message. Check the server logs.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"✅ Yuta running.\nTime: {datetime.now()}\nThreshold: {CONFIDENCE_THRESHOLD}"
    )


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Set the BOT_TOKEN environment variable (the token from BotFather).")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setstart", setstart, filters=private))
    # Photo/video/GIF sent with the caption "/setstart ..." (CommandHandler only reads text messages)
    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.VIDEO | filters.ANIMATION) & filters.CaptionRegex(r"^/setstart") & private,
            setstart,
        )
    )
    app.add_handler(CommandHandler("status", status))
    app.add_handler(MessageHandler(filters.Sticker.ALL, handle_sticker))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(CommandHandler("abuse", abuse_command))
    # group=1 so a photo *caption* is checked for abuse as well as scanned for NSFW
    app.add_handler(
        MessageHandler(
            ((filters.TEXT & ~filters.COMMAND) | filters.CAPTION) & filters.ChatType.GROUPS,
            handle_abuse,
        ),
        group=1,
    )

    logger.info("Yuta bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
