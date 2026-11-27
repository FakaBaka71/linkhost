import os
import io
import hmac
import json
import time
import uuid
import shutil
import zipfile
import threading
import functools

import telebot
from flask import Flask, jsonify, request, send_from_directory, abort
from telebot import types
from werkzeug.utils import secure_filename

# =========================================================
# CONFIGURATION - Set these in Render > Environment
# =========================================================
TOKEN = os.getenv("BOT_TOKEN", "9060874988:AAGjea25zE9O3bXVFbGss7AIXJ7WH_9E9jk").strip()
API_KEY = os.getenv("HOSTING_API_KEY", "").strip()

OWNER_ID = int(os.getenv("OWNER_ID", "8614383351"))
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "@Bangladeshi")

# Render automatically provides RENDER_EXTERNAL_URL for Web Services.
PUBLIC_BASE_URL = (
    os.getenv("PUBLIC_BASE_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or ""
).strip().rstrip("/")

PORT = int(os.getenv("PORT", "10000"))

COIN_SYSTEM = True
DEFAULT_FREE_COINS = 2
COST_PER_UPLOAD = 1 if COIN_SYSTEM else 0

MAX_UPLOAD_MB = 20
MAX_ZIP_UNCOMPRESSED_MB = 60
MAX_ZIP_FILES = 300
TG_MSG_LIMIT = 5000

ALLOWED_EXT = {
    "html", "htm", "css", "js", "json", "txt", "ico", "svg",
    "png", "jpg", "jpeg", "gif", "webp", "mp3", "wav", "ogg",
    "mp4", "webm", "woff", "woff2", "ttf", "zip"
}

if not TOKEN:
    raise SystemExit("ERROR: Set BOT_TOKEN in Render Environment Variables.")
if not API_KEY:
    raise SystemExit("ERROR: Set HOSTING_API_KEY in Render Environment Variables.")
if not PUBLIC_BASE_URL.startswith("https://"):
    raise SystemExit(
        "ERROR: Render public URL is missing. Deploy as a Render Web Service "
        "and check RENDER_EXTERNAL_URL or set PUBLIC_BASE_URL."
    )

# =========================================================
# STORAGE: RAM for users/coins/states; local disk for sites
# Each site has a small .site_owner metadata file.
# No central database is used.
# =========================================================
SITES_DIR = os.path.abspath("hosted_sites")
os.makedirs(SITES_DIR, exist_ok=True)

USERS = {}
HOSTED_FILES = []
USER_STATES = {}
DATA_LOCK = threading.RLock()

def get_user(user_id):
    uid = str(user_id)
    with DATA_LOCK:
        if uid not in USERS:
            USERS[uid] = {
                "coins": DEFAULT_FREE_COINS,
                "banned": 0,
                "username": "VIP User"
            }
        return USERS[uid]

def get_user_coins(user_id):
    return int(get_user(user_id).get("coins", 0))

def update_user_coins(user_id, amount):
    with DATA_LOCK:
        user = get_user(user_id)
        user["coins"] = max(0, int(user.get("coins", 0)) + int(amount))
        return user["coins"]

def is_banned(user_id):
    return int(get_user(user_id).get("banned", 0)) == 1

def load_hosted_files():
    with DATA_LOCK:
        HOSTED_FILES.clear()
        for site_id in os.listdir(SITES_DIR):
            if len(site_id) != 10 or any(c not in "0123456789abcdef" for c in site_id):
                continue
            site_dir = os.path.join(SITES_DIR, site_id)
            meta_path = os.path.join(site_dir, ".site_owner")
            if not os.path.isdir(site_dir) or not os.path.isfile(meta_path):
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if meta.get("id") == site_id:
                    HOSTED_FILES.append(meta)
            except Exception:
                continue

load_hosted_files()

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = (MAX_UPLOAD_MB + 1) * 1024 * 1024

# =========================================================
# HELPERS
# =========================================================
def safe_send(chat_id, text, **kwargs):
    text = str(text or "")
    if len(text) > TG_MSG_LIMIT:
        text = text[:TG_MSG_LIMIT - 3] + "..."
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception as exc:
        print("Telegram send error:", exc)
        return None

def safe_edit(text, chat_id, message_id, **kwargs):
    text = str(text or "")
    if len(text) > TG_MSG_LIMIT:
        text = text[:TG_MSG_LIMIT - 3] + "..."
    try:
        return bot.edit_message_text(text, chat_id, message_id, **kwargs)
    except Exception:
        return safe_send(chat_id, text, **kwargs)

def ext_of(filename):
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

def clean_filename(filename, fallback="file"):
    name = secure_filename(os.path.basename(filename or ""))
    return (name[:100] or fallback)

def owner_only(func):
    @functools.wraps(func)
    def wrapper(message):
        if message.from_user.id != OWNER_ID:
            safe_send(message.chat.id, "❌ আপনি অ্যাডমিন নন।")
            return
        return func(message)
    return wrapper

# =========================================================
# KEYBOARDS
# =========================================================
def main_keyboard():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("📁 Host File"),
        types.KeyboardButton("📂 My File")
    )
    markup.add(
        types.KeyboardButton("💰 My Coin"),
        types.KeyboardButton("📊 Statics")
    )
    return markup

def admin_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("👥 Total Users", callback_data="admin_users"),
        types.InlineKeyboardButton("📁 Total Files", callback_data="admin_files")
    )
    markup.add(
        types.InlineKeyboardButton("💰 Total Coins", callback_data="admin_coins"),
        types.InlineKeyboardButton("📊 Statistics", callback_data="admin_stats")
    )
    markup.add(
        types.InlineKeyboardButton("📢 Broadcast Help", callback_data="admin_broadcast"),
        types.InlineKeyboardButton("🗂 All Websites", callback_data="admin_sites")
    )
    return markup

# =========================================================
# ZIP EXTRACTION - reject traversal, hidden files and symlinks
# =========================================================
def safe_extract_zip(data, destination):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_FILES:
                return f"ZIP এ সর্বোচ্চ {MAX_ZIP_FILES} টি ফাইল থাকতে পারবে।"
            if sum(item.file_size for item in infos) > MAX_ZIP_UNCOMPRESSED_MB * 1024 * 1024:
                return f"ZIP unzip করলে {MAX_ZIP_UNCOMPRESSED_MB}MB এর বেশি হচ্ছে।"

            root = os.path.realpath(destination)
            for item in infos:
                if item.is_dir():
                    continue
                name = item.filename.replace("\\", "/")
                if name.startswith("/") or "\x00" in name:
                    return "ZIP এ অবৈধ path পাওয়া গেছে।"
                parts = name.split("/")
                if any(part in ("", ".", "..") for part in parts):
                    return "ZIP এ অবৈধ path পাওয়া গেছে।"
                if any(part.startswith(".") for part in parts):
                    continue

                # Unix symlink entries are not extracted.
                unix_mode = (item.external_attr >> 16) & 0xFFFF
                if (unix_mode & 0o170000) == 0o120000:
                    continue

                if ext_of(name) not in ALLOWED_EXT - {"zip"}:
                    continue

                target = os.path.realpath(os.path.join(root, *parts))
                if not target.startswith(root + os.sep):
                    return "ZIP এ অবৈধ path পাওয়া গেছে।"

                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(item) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        return None
    except zipfile.BadZipFile:
        return "ZIP ফাইলটি নষ্ট বা অবৈধ।"
    except Exception as exc:
        return str(exc)[:150]

# =========================================================
# HOSTING CORE
# =========================================================
def host_file(user_id, filename, data):
    filename = clean_filename(filename, "index.html")
    ext = ext_of(filename)

    if ext not in ALLOWED_EXT:
        return False, "এই ফাইল টাইপ সাপোর্টেড নয়।", None
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        return False, f"ফাইল {MAX_UPLOAD_MB}MB এর বেশি।", None

    site_id = uuid.uuid4().hex[:10]
    site_dir = os.path.join(SITES_DIR, site_id)
    os.makedirs(site_dir, exist_ok=False)

    try:
        if ext == "zip":
            error = safe_extract_zip(data, site_dir)
            if error:
                raise ValueError(error)

            index_path = os.path.join(site_dir, "index.html")
            if not os.path.isfile(index_path):
                subdirs = [
                    name for name in os.listdir(site_dir)
                    if os.path.isdir(os.path.join(site_dir, name))
                ]
                if len(subdirs) == 1:
                    inner = os.path.join(site_dir, subdirs[0])
                    if os.path.isfile(os.path.join(inner, "index.html")):
                        for item in os.listdir(inner):
                            shutil.move(os.path.join(inner, item), site_dir)
                        shutil.rmtree(inner, ignore_errors=True)

            if not os.path.isfile(index_path):
                raise ValueError("ZIP এর ভেতরে index.html পাওয়া যায়নি।")
            file_url = f"{PUBLIC_BASE_URL}/s/{site_id}/"

        elif ext in ("html", "htm"):
            with open(os.path.join(site_dir, "index.html"), "wb") as f:
                f.write(data)
            file_url = f"{PUBLIC_BASE_URL}/s/{site_id}/"

        else:
            with open(os.path.join(site_dir, filename), "wb") as f:
                f.write(data)
            file_url = f"{PUBLIC_BASE_URL}/s/{site_id}/{filename}"

        metadata = {
            "id": site_id,
            "user_id": str(user_id),
            "file_name": filename,
            "url": file_url,
            "created_at": int(time.time())
        }
        with open(os.path.join(site_dir, ".site_owner"), "w", encoding="utf-8") as f:
            json.dump(metadata, f)

        with DATA_LOCK:
            HOSTED_FILES.append(metadata)

        return True, site_id, file_url
    except Exception as exc:
        shutil.rmtree(site_dir, ignore_errors=True)
        return False, str(exc)[:200], None

def delete_site(site_id):
    if len(site_id) != 10 or any(c not in "0123456789abcdef" for c in site_id):
        return False
    site_dir = os.path.join(SITES_DIR, site_id)
    if not os.path.isdir(site_dir):
        return False
    shutil.rmtree(site_dir, ignore_errors=True)
    with DATA_LOCK:
        HOSTED_FILES[:] = [item for item in HOSTED_FILES if item["id"] != site_id]
    return True

# =========================================================
# FLASK API + STATIC HOSTING
# =========================================================
def api_authorized():
    supplied = request.headers.get("X-API-KEY", "")
    return hmac.compare_digest(supplied, API_KEY)

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

@app.route("/")
def home():
    return """
    <!doctype html><html><head><title>VIP HTML Hosting</title></head>
    <body style="background:#080b12;color:#00ffcc;font-family:Arial;text-align:center;padding-top:18vh">
    <h1>🚀 VIP HTML HOSTING</h1><h3>Hosting Server is Online</h3></body></html>
    """

@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify(ok=True, status="ONLINE", time=int(time.time()))

@app.route("/api/upload", methods=["POST"])
def api_upload():
    if not api_authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify(ok=False, error="No file supplied"), 400
    user_id = request.form.get("user_id", "api")
    data = uploaded.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    ok, result, url = host_file(user_id, uploaded.filename, data)
    if not ok:
        return jsonify(ok=False, error=result), 400
    return jsonify(ok=True, site_id=result, url=url)

@app.route("/api/delete/<site_id>", methods=["DELETE"])
def api_delete(site_id):
    if not api_authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    return jsonify(ok=delete_site(site_id))

@app.route("/s/<site_id>/", methods=["GET"])
def serve_index(site_id):
    return serve_site(site_id, "index.html")

@app.route("/s/<site_id>/<path:filename>", methods=["GET"])
def serve_site(site_id, filename):
    if len(site_id) != 10 or any(c not in "0123456789abcdef" for c in site_id):
        abort(404)
    if any(part.startswith(".") for part in filename.split("/")):
        abort(404)
    root = os.path.join(SITES_DIR, site_id)
    if not os.path.isdir(root):
        abort(404)
    return send_from_directory(root, filename, conditional=True)

def run_flask():
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)

# =========================================================
# USER PANELS
# =========================================================
def show_user_files(chat_id, user_id):
    with DATA_LOCK:
        files = [item.copy() for item in HOSTED_FILES if str(item["user_id"]) == str(user_id)]
    if not files:
        safe_send(chat_id, "❌ আপনার কোনো হোস্টেড ফাইল নেই। '📁 Host File' থেকে আপলোড করুন।")
        return

    safe_send(chat_id, f"📂 YOUR HOSTED WEBSITES\n💰 Balance: {get_user_coins(user_id)} Coins")
    for item in reversed(files[-30:]):
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("🌐 Open", url=item["url"]),
            types.InlineKeyboardButton("🗑️ Delete", callback_data=f"delete_{item['id']}")
        )
        safe_send(
            chat_id,
            f"📄 Name: {item['file_name']}\n🔗 Link: {item['url']}",
            reply_markup=markup
        )

def show_coin_menu(chat_id, user_id):
    coins = get_user_coins(user_id)
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        "🛒 Buy Coin",
        url=f"https://t.me/{OWNER_USERNAME.lstrip('@')}"
    ))
    safe_send(
        chat_id,
        "==============================\n"
        "        💰 MY COIN WALLET      \n"
        "==============================\n\n"
        f"💎 Current Balance: {coins} Coins\n"
        f"📉 Upload Cost: {COST_PER_UPLOAD} Coin / File\n\n"
        f"👉 Contact Owner: {OWNER_USERNAME}",
        reply_markup=markup
    )

def show_statistics(chat_id):
    with DATA_LOCK:
        users = len(USERS)
        files = len(HOSTED_FILES)
        coins = sum(int(user.get("coins", 0)) for user in USERS.values())
    safe_send(
        chat_id,
        "==============================\n"
        "       📊 BOT STATICS        \n"
        "==============================\n\n"
        f"👥 Total Members: {users}\n"
        f"🌐 Total Hosted Websites: {files}\n"
        f"💰 Total Coins in Circulation: {coins}\n"
        "⚡ Server Status: ONLINE\n\n"
        f"🛒 Buy Coin: {OWNER_USERNAME}"
    )

# =========================================================
# FILE UPLOAD FROM TELEGRAM
# =========================================================
def extract_incoming(message):
    if message.content_type == "document":
        doc = message.document
        return clean_filename(doc.file_name, "index.html"), doc.file_id, doc.file_size or 0
    if message.content_type == "photo":
        photo = message.photo[-1]
        return f"photo_{uuid.uuid4().hex[:6]}.jpg", photo.file_id, photo.file_size or 0
    if message.content_type == "video":
        video = message.video
        return clean_filename(video.file_name, f"video_{uuid.uuid4().hex[:6]}.mp4"), video.file_id, video.file_size or 0
    if message.content_type == "audio":
        audio = message.audio
        return clean_filename(audio.file_name, f"audio_{uuid.uuid4().hex[:6]}.mp3"), audio.file_id, audio.file_size or 0
    return "index.html", None, 0

def process_and_upload(message):
    user_id = message.from_user.id
    chat_id = message.chat.id

    if is_banned(user_id):
        safe_send(chat_id, "🚫 আপনি ban করা আছেন।")
        return

    USER_STATES.pop(user_id, None)
    if get_user_coins(user_id) < COST_PER_UPLOAD:
        safe_send(chat_id, f"❌ পর্যাপ্ত Coin নেই। {OWNER_USERNAME} থেকে Coin কিনুন।")
        return

    loading = None
    try:
        filename, file_id, size = extract_incoming(message)
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            safe_send(chat_id, f"❌ ফাইল {MAX_UPLOAD_MB}MB এর বেশি।")
            return
        if ext_of(filename) not in ALLOWED_EXT:
            safe_send(chat_id, "❌ এই ফাইল টাইপ সাপোর্টেড নয়।")
            return

        loading = safe_send(chat_id, "⚡ DEPLOYING CODE...\n\n🔄 [▒▒▒▒▒▒▒▒▒▒] 1%")
        if file_id:
            file_info = bot.get_file(file_id)
            data = bot.download_file(file_info.file_path)
        else:
            data = (message.text or "").encode("utf-8")

        ok, result, url = host_file(user_id, filename, data)
        if not ok:
            safe_edit(f"❌ আপলোড ব্যর্থ: {result}\n(কোনো Coin কাটা হয়নি)", chat_id, loading.message_id) if loading else safe_send(chat_id, result)
            return

        remaining = update_user_coins(user_id, -COST_PER_UPLOAD) if COST_PER_UPLOAD else get_user_coins(user_id)
        coin_line = (
            f"💰 Coin Deducted: {COST_PER_UPLOAD}\n"
            f"💎 Remaining Balance: {remaining} Coins\n\n"
        ) if COST_PER_UPLOAD else "\n"
        success = (
            "==============================\n"
            "    🎉 HOSTING SUCCESSFUL 🎉   \n"
            "==============================\n\n"
            f"📂 File: {filename}\n"
            f"🔗 Live Link:\n{url}\n\n"
            f"{coin_line}"
            "✨ আপনার ওয়েবসাইট এখন লাইভ!"
        )
        if loading:
            safe_edit(success, chat_id, loading.message_id)
        else:
            safe_send(chat_id, success)
    except Exception as exc:
        safe_send(chat_id, f"❌ কিছু সমস্যা হয়েছে: {str(exc)[:150]}")

# =========================================================
# TELEGRAM COMMANDS + MESSAGE ROUTER
# =========================================================
@bot.message_handler(commands=["start"])
def send_welcome(message):
    user_id = message.from_user.id
    USER_STATES.pop(user_id, None)
    if is_banned(user_id):
        safe_send(message.chat.id, "🚫 আপনি ban করা আছেন।")
        return

    user = get_user(user_id)
    user["username"] = message.from_user.username or "VIP User"
    safe_send(
        message.chat.id,
        "==============================\n"
        "     🚀 VIP HTML HOSTING BOT 🚀    \n"
        "==============================\n\n"
        "🌟 Welcome To Our Html Hosting Bot 🌟\n\n"
        "💎 Features Included:\n"
        "  • 🌐 html, zip, image, audio, video, css, js\n"
        f"  • ⚡ Hosting Cost: {COST_PER_UPLOAD} Coin / File\n"
        "  • 📂 Instant Live Link Generation\n\n"
        f"💰 Your Coin Balance: {user['coins']} Coins\n"
        f"🛒 Buy Coin: {OWNER_USERNAME}\n\n"
        "👇 নিচের কিবোর্ড থেকে আপনার বিকল্প বেছে নিন:",
        reply_markup=main_keyboard()
    )

@bot.message_handler(commands=["admin", "panel"])
def admin_panel(message):
    if message.from_user.id != OWNER_ID:
        safe_send(message.chat.id, "❌ আপনি অ্যাডমিন নন।")
        return
    safe_send(
        message.chat.id,
        "🛡️ ADMIN CONTROL PANEL\n\nWelcome Owner!\n\n👇 নিচের বাটনগুলো থেকে বেছে নিন:",
        reply_markup=admin_keyboard()
    )

@bot.message_handler(commands=["addcoin"])
def owner_add_coin(message):
    if message.from_user.id != OWNER_ID:
        return
    try:
        _, target, amount = message.text.split()
        amount = int(amount)
        if amount <= 0:
            raise ValueError
        balance = update_user_coins(target, amount)
        safe_send(message.chat.id, f"✅ {amount} Coins added to {target}.\n💰 Balance: {balance}")
    except Exception:
        safe_send(message.chat.id, "ব্যবহার: /addcoin <user_id> <amount>")

@bot.message_handler(commands=["removecoin"])
def owner_remove_coin(message):
    if message.from_user.id != OWNER_ID:
        return
    try:
        _, target, amount = message.text.split()
        amount = int(amount)
        if amount <= 0:
            raise ValueError
        balance = update_user_coins(target, -amount)
        safe_send(message.chat.id, f"✅ {amount} Coins removed from {target}.\n💰 Balance: {balance}")
    except Exception:
        safe_send(message.chat.id, "ব্যবহার: /removecoin <user_id> <amount>")

@bot.message_handler(commands=["ban", "unban"])
def owner_ban(message):
    if message.from_user.id != OWNER_ID:
        return
    try:
        command, target = message.text.split()[:2]
        get_user(target)["banned"] = 1 if command.startswith("/ban") else 0
        safe_send(message.chat.id, f"✅ User {target} {'banned' if command.startswith('/ban') else 'unbanned'}.")
    except Exception:
        safe_send(message.chat.id, "ব্যবহার: /ban <user_id> অথবা /unban <user_id>")

@bot.message_handler(commands=["delsite"])
def owner_delsite(message):
    if message.from_user.id != OWNER_ID:
        return
    try:
        site_id = message.text.split()[1]
        ok = delete_site(site_id)
        safe_send(message.chat.id, "✅ Site deleted." if ok else "❌ Site পাওয়া যায়নি।")
    except Exception:
        safe_send(message.chat.id, "ব্যবহার: /delsite <site_id>")

@bot.message_handler(commands=["broadcast"])
def owner_broadcast(message):
    if message.from_user.id != OWNER_ID:
        return
    text = message.text.partition(" ")[2].strip()
    if not text:
        safe_send(message.chat.id, "ব্যবহার: /broadcast <message>")
        return
    with DATA_LOCK:
        user_ids = list(USERS.keys())
    sent = 0
    for uid in user_ids:
        try:
            bot.send_message(int(uid), text)
            sent += 1
            time.sleep(0.05)
        except Exception:
            pass
    safe_send(message.chat.id, f"✅ {sent}/{len(user_ids)} জনকে পাঠানো হয়েছে।")

@bot.message_handler(commands=["balance"])
def check_balance(message):
    if is_banned(message.from_user.id):
        return
    safe_send(message.chat.id, f"💰 Your Balance: {get_user_coins(message.from_user.id)} Coins\n🛒 Buy Coin: {OWNER_USERNAME}")

@bot.message_handler(commands=["myid"])
def show_my_id(message):
    safe_send(message.chat.id, f"🆔 Your Telegram ID: {message.from_user.id}")

@bot.message_handler(content_types=["text", "document", "photo", "video", "audio"])
def handle_messages(message):
    user_id = message.from_user.id
    text = message.text or ""

    if is_banned(user_id):
        safe_send(message.chat.id, "🚫 আপনি ban করা আছেন।")
        return

    get_user(user_id)

    if text == "📁 Host File":
        if get_user_coins(user_id) < COST_PER_UPLOAD:
            safe_send(message.chat.id, f"❌ পর্যাপ্ত Coin নেই।\n💰 Balance: {get_user_coins(user_id)}\n🛒 Buy Coin: {OWNER_USERNAME}")
            return
        USER_STATES[user_id] = "waiting_for_file"
        safe_send(
            message.chat.id,
            "==============================\n"
            "       📤 UPLOAD YOUR FILE      \n"
            "==============================\n\n"
            f"💰 Balance: {get_user_coins(user_id)} Coins (Cost: {COST_PER_UPLOAD})\n\n"
            "📂 .html / .zip / image / css / js / audio / video ফাইল পাঠান,\n"
            "অথবা সরাসরি HTML Code পেস্ট করুন।\n"
            "💡 ZIP এর ভেতরে index.html থাকতে হবে।"
        )
    elif text == "📂 My File":
        show_user_files(message.chat.id, user_id)
    elif text == "💰 My Coin":
        show_coin_menu(message.chat.id, user_id)
    elif text == "📊 Statics":
        show_statistics(message.chat.id)
    elif USER_STATES.get(user_id) == "waiting_for_file":
        if message.content_type == "text" and (not text or "<" not in text or ">" not in text):
            safe_send(message.chat.id, "❌ সঠিক HTML Code অথবা ফাইল পাঠান।")
            return
        process_and_upload(message)
    elif message.content_type in ("document", "photo", "video", "audio"):
        process_and_upload(message)
    elif "<" in text and ">" in text and len(text) > 20 and not text.startswith("/"):
        process_and_upload(message)
    else:
        safe_send(
            message.chat.id,
            "👇 নিচের মেনু থেকে '📁 Host File' চাপুন, অথবা আগে Host File চাপুন।",
            reply_markup=main_keyboard()
        )

# =========================================================
# CALLBACKS
# =========================================================
@bot.callback_query_handler(func=lambda call: True)
def callback_manager(call):
    data = call.data or ""
    user_id = call.from_user.id

    if data.startswith("admin_"):
        if user_id != OWNER_ID:
            bot.answer_callback_query(call.id, "❌ আপনি অ্যাডমিন নন!", show_alert=True)
            return

        with DATA_LOCK:
            total_users = len(USERS)
            total_files = len(HOSTED_FILES)
            total_coins = sum(int(u.get("coins", 0)) for u in USERS.values())

        if data == "admin_users":
            bot.answer_callback_query(call.id, f"👥 Total Users: {total_users}", show_alert=True)
        elif data == "admin_files":
            bot.answer_callback_query(call.id, f"📁 Total Files: {total_files}", show_alert=True)
        elif data == "admin_coins":
            bot.answer_callback_query(call.id, f"💰 Total Coins: {total_coins}", show_alert=True)
        elif data == "admin_stats":
            bot.answer_callback_query(call.id)
            safe_send(call.message.chat.id, f"📊 ADMIN STATISTICS\n\n👥 Users: {total_users}\n📁 Hosted Files: {total_files}\n💰 Coins: {total_coins}\n⚡ Server: ONLINE")
        elif data == "admin_broadcast":
            bot.answer_callback_query(call.id, "ব্যবহার: /broadcast আপনার মেসেজ", show_alert=True)
        elif data == "admin_sites":
            bot.answer_callback_query(call.id)
            with DATA_LOCK:
                files = [item.copy() for item in HOSTED_FILES[-20:]]
            if not files:
                safe_send(call.message.chat.id, "❌ কোনো Website নেই।")
                return
            for item in reversed(files):
                markup = types.InlineKeyboardMarkup()
                markup.add(types.InlineKeyboardButton("🗑️ Delete Site", callback_data=f"admindel_{item['id']}"))
                safe_send(call.message.chat.id, f"📄 {item['file_name']}\n👤 User: {item['user_id']}\n🔗 {item['url']}\n🆔 {item['id']}", reply_markup=markup)
        return

    if data.startswith("delete_"):
        site_id = data.split("_", 1)[1]
        with DATA_LOCK:
            target = next((item for item in HOSTED_FILES if item["id"] == site_id), None)
        if not target or str(target["user_id"]) != str(user_id):
            bot.answer_callback_query(call.id, "❌ ফাইল পাওয়া যায়নি বা আপনার নয়!", show_alert=True)
            return
        ok = delete_site(site_id)
        bot.answer_callback_query(call.id, "✅ Deleted!" if ok else "❌ Delete Failed")
        if ok:
            try:
                bot.edit_message_text("🗑️ ওয়েবসাইটটি ডিলিট হয়েছে।", call.message.chat.id, call.message.message_id)
            except Exception:
                pass
        return

    if data.startswith("admindel_"):
        if user_id != OWNER_ID:
            bot.answer_callback_query(call.id, "❌ আপনি অ্যাডমিন নন!", show_alert=True)
            return
        site_id = data.split("_", 1)[1]
        ok = delete_site(site_id)
        bot.answer_callback_query(call.id, "✅ Site Deleted" if ok else "❌ Not Found")
        if ok:
            try:
                bot.edit_message_text("🗑️ Admin successfully deleted this website.", call.message.chat.id, call.message.message_id)
            except Exception:
                pass
        return

    bot.answer_callback_query(call.id)

# =========================================================
# START
# =========================================================
if __name__ == "__main__":
    print("=" * 55)
    print("🚀 VIP HTML HOSTING BOT")
    print("🌐 Hosting Server Port:", PORT)
    print("🔗 Public URL:", PUBLIC_BASE_URL)
    print("👑 Admin ID:", OWNER_ID)
    print("💾 Storage: RAM + local site files")
    print("🗄️ Central database: DISABLED")
    print("=" * 55)

    threading.Thread(target=run_flask, daemon=True).start()
    time.sleep(2)

    while True:
        try:
            bot.infinity_polling(
                timeout=30,
                long_polling_timeout=25,
                skip_pending=True
            )
        except Exception as exc:
            print("⚠️ Bot polling error:", str(exc)[:200])
            time.sleep(5)
