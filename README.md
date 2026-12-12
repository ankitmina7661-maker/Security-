# Yuta Bot — Telegram 18+ Content Auto-Remover

Scans stickers/photos sent in a group and instantly deletes 18+ (NSFW)
content. Also scans all text/captions for abusive words (Hinglish + English +
Hindi) and deletes them, then notifies the admins. Detection runs fully on a local model (NudeNet) — no paid API and
no daily/monthly limits.

## Setup

1. **Get a token from BotFather**
   Message @BotFather, create a bot with `/newbot`, and copy the token.

2. **Install dependencies**
   ```
   pip install -r requirements.txt
   ```
   (On first run NudeNet downloads its model file — internet is needed for
   the first run only. ffmpeg for video stickers is bundled via
   `imageio-ffmpeg`, so no system install is needed.)

3. **Set environment variables**
   ```
   export BOT_TOKEN="123456:ABC-your-token"
   export OWNER_ID="your_telegram_user_id"   # required for /setstart (it is disabled without it)
export ANTHROPIC_API_KEY="sk-ant-..."     # optional, turns on the AI meaning check (see below)
   export DATA_DIR="/data"                   # optional, where the /start message is saved
   ```

4. **Run the bot**
   ```
   python bot.py
   ```

5. **Group setup**
   - Add the bot to your group
   - Make the bot an **Admin**
   - Enable only the **"Delete Messages"** permission (others optional)

The bot will now scan every sticker/photo 24/7 and delete NSFW content.

## Abuse filter (/abuse)

Works automatically in every group the bot is admin in (needs "Delete
Messages"). Catches words like `mc`, `m,c`, `m.c`, `randi`, `r a n d i`,
`r@ndi`, `randiii`, Devanagari words, captions and edited messages.
Admins are never deleted. After a delete the bot posts a notice tagging the
admins (max once per minute per user, flagged words are shown censored).

Group admins can control it per group:

- `/abuse` - status and help
- `/abuse on` / `/abuse off`
- `/abuse ai on` / `/abuse ai off` - AI meaning check for this group
- `/abuse add <word>` - add a custom word (your command is auto-deleted)
- `/abuse remove <word>` - stop flagging a word (e.g. `mc` if it causes false hits)
- `/abuse list` - show active words (censored)

### AI meaning check (whole sentence + replies)

If `ANTHROPIC_API_KEY` is set, messages that contain no listed word are also
judged **by meaning** by a small Claude model (`claude-haiku-5-5` by default).
It reads the full sentence and, for a reply, the message it replies to, so
disguised, indirect or Hinglish abuse is caught even without a known word.
Without the key the bot uses only the word list. It is a paid API, but one
short call per message is cheap. Safeguards: URL/very short messages are
skipped, there is a cap of 40 calls/minute (`SEMANTIC_MAX_PER_MIN`), and on any
error the message is kept (fails open). Optional vars: `SEMANTIC_MODEL`,
`SEMANTIC_THRESHOLD` (default 0.75; higher = fewer false deletes),
`SEMANTIC_BACKEND=off`.

Default word list lives in `abuse.py` (`DEFAULT_WORDS`). Settings are saved in
`DATA_DIR/abuse_config.json`.

## Custom /start message

In the bot's DM:

- Reply to a photo, **video**, GIF or text message with `/setstart`, or
- Send a photo / **video** / GIF with the caption `/setstart`, or
- Send `/setstart your text here`

From then on, `/start` sends exactly that photo/text. If nothing is set,
`/start` sends nothing.

On Railway the filesystem resets on every redeploy. To keep the saved
message, add a **Volume** mounted at `/data` and set `DATA_DIR=/data`.

## Settings (top of bot.py)

- `NSFW_LABELS` — which labels count as "18+"
- `CONFIDENCE_THRESHOLD` — how confident the model must be (higher = fewer
  false positives, lower = stricter detection)

## Notes

- **Video stickers (.webm)** are scanned by extracting the first frame with
  ffmpeg (bundled through `imageio-ffmpeg`).
- **Animated (.tgs / Lottie) stickers** are still skipped — different format,
  needs a different frame extraction method.
- Without the "Delete Messages" permission, deleting will fail (an error is
  shown in the logs).
