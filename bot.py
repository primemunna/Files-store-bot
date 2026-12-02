import os
import io
import html
import time
import uuid
import sqlite3
import logging
import threading
from datetime import datetime
from urllib.parse import urlparse
from http.server import BaseHTTPRequestHandler, HTTPServer

import qrcode
import requests
import telebot
from telebot import types

# ==========================================
# CONFIGURATION
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9002681569:AAFkCgHg0sLcOS5ApDyFZVo98ELMYzJV6wk")
BOT_NAME = "Files Store BoT"

# Force Join Channel/Group (Make sure the bot is an Admin in @jcodeslab)
FORCE_JOIN_CHAT = os.getenv("FORCE_JOIN_CHAT", "@jcodeslab")
FORCE_JOIN_LINK = os.getenv("FORCE_JOIN_LINK", "https://t.me/jcodeslab")

# Admin & Payment Settings
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "98971")
ADMIN_UPI_ID = os.getenv("ADMIN_UPI_ID", "molla786@freecharge")
MIN_ADD_RS = 10
MAX_ADD_RS = 999
REFERRAL_REWARD_COINS = 1
MAX_FAKE_REFERRALS = 2
ADS_PER_COIN = 4

# Developer, Support & Ban Contact
DEVELOPER_USERNAME = "@ai_brain_box_v"
SUPPORT_USERNAME = "@ai_brain_box_2"
BAN_CONTACT_USERNAME = "@ai_brain_box_v"

# Firebase Realtime Database & Mini App URL
# Host miniapp.html on Firebase/Vercel/Render (USA Server) or use your bot's public HTTPS URL + /watch
FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "https://bot-rocket-default-rtdb.firebaseio.com").rstrip("/")
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://bot-rocket.web.app")

# Database & Hosting Port
DB_PATH = os.getenv("DB_PATH", "degit_store.db")
PORT = int(os.getenv("PORT", "8080"))

# ==========================================
# LOGGING & BOT INIT
# ==========================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True)
BOT_INFO = None

db_lock = threading.Lock()
state_lock = threading.Lock()
user_states = {}  # {user_id: {"step": str, "data": dict}}


# ==========================================
# KEEP-ALIVE & MINI APP WEB SERVER (USA Host Ready)
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/watch", "/miniapp", "/miniapp.html"):
            miniapp_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniapp.html")
            if os.path.exists(miniapp_path):
                with open(miniapp_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.send_header("Accept-Language", "en-US,en;q=0.9")
                self.send_header("X-Server-Region", "US")
                self.end_headers()
                self.wfile.write(content)
                return

        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Files Store BoT is running!")

    def log_message(self, format, *args):
        return


def start_health_server():
    try:
        server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
        logger.info(f"Health & Mini App server started on port {PORT}")
        server.serve_forever()
    except OSError as e:
        logger.warning(f"Health server skipped (port {PORT} unavailable): {e}")


# ==========================================
# FIREBASE REALTIME DATABASE HELPERS
# ==========================================
def fb_get_watch_data(user_id):
    try:
        resp = requests.get(f"{FIREBASE_DB_URL}/users/{user_id}/watch_earn.json", timeout=6)
        if resp.status_code == 200 and resp.json():
            return resp.json()
    except Exception as e:
        logger.warning(f"Firebase read error for user {user_id}: {e}")
    return None


def fb_patch_watch_data(user_id, payload):
    try:
        requests.patch(
            f"{FIREBASE_DB_URL}/users/{user_id}/watch_earn.json",
            json=payload,
            timeout=6
        )
    except Exception as e:
        logger.warning(f"Firebase write error for user {user_id}: {e}")


def sync_watch_data_from_firebase(user_id):
    fb_data = fb_get_watch_data(user_id)
    user = get_user(user_id)
    if not user:
        return 0, 0, 0

    local_prog = int(user["ads_progress"] or 0)
    local_total = int(user["total_ads_watched"] or 0)
    local_earned = int(user["ad_coins_earned"] or 0)

    if fb_data and isinstance(fb_data, dict):
        fb_prog = int(fb_data.get("ads_progress", 0) or 0)
        fb_total = int(fb_data.get("total_ads_watched", 0) or 0)

        new_prog = max(local_prog, fb_prog)
        new_total = max(local_total, fb_total)

        if new_prog != local_prog or new_total != local_total:
            with db_lock:
                conn = get_conn()
                conn.execute(
                    "UPDATE users SET ads_progress = ?, total_ads_watched = ? WHERE user_id = ?",
                    (new_prog, new_total, user_id)
                )
                conn.commit()
                conn.close()
            local_prog, local_total = new_prog, new_total

    # Keep Firebase updated with authoritative balance/earned stats
    fb_patch_watch_data(user_id, {
        "ads_progress": local_prog,
        "total_ads_watched": local_total,
        "total_coins_earned": local_earned,
        "coin_balance": int(user["coin_balance"] or 0),
        "username": user["username"] or ""
    })
    return local_prog, local_total, local_earned


# ==========================================
# DATABASE SETUP & HELPERS
# ==========================================
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                rs_balance REAL DEFAULT 0,
                coin_balance INTEGER DEFAULT 0,
                bonus_rs REAL DEFAULT 0,
                bonus_coins INTEGER DEFAULT 0,
                referred_by INTEGER DEFAULT NULL,
                pending_referrer INTEGER DEFAULT NULL,
                is_verified INTEGER DEFAULT 0,
                total_referrals INTEGER DEFAULT 0,
                fake_referrals INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0,
                ban_reason TEXT DEFAULT '',
                ref_revoked INTEGER DEFAULT 0,
                ads_progress INTEGER DEFAULT 0,
                total_ads_watched INTEGER DEFAULT 0,
                ad_coins_earned INTEGER DEFAULT 0,
                joined_at TEXT NOT NULL
            )
        """)

        # Safe migration for existing databases
        existing_cols = {r["name"] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        migrations = [
            ("fake_referrals", "INTEGER DEFAULT 0"),
            ("is_banned", "INTEGER DEFAULT 0"),
            ("ban_reason", "TEXT DEFAULT ''"),
            ("ref_revoked", "INTEGER DEFAULT 0"),
            ("ads_progress", "INTEGER DEFAULT 0"),
            ("total_ads_watched", "INTEGER DEFAULT 0"),
            ("ad_coins_earned", "INTEGER DEFAULT 0"),
        ]
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prod_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                price REAL NOT NULL,
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS product_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                file_id TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS product_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_size INTEGER DEFAULT 0,
                file_type TEXT DEFAULT 'FILE',
                media_kind TEXT DEFAULT 'document'
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                prod_type TEXT NOT NULL,
                product_title TEXT NOT NULL,
                price REAL NOT NULL,
                purchased_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS payment_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                screenshot_file_id TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT DEFAULT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS coupons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                currency TEXT NOT NULL,
                value REAL NOT NULL,
                max_uses INTEGER NOT NULL,
                used_count INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS coupon_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                coupon_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS bonus_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_type TEXT NOT NULL,
                target_user_id INTEGER DEFAULT NULL,
                currency TEXT NOT NULL,
                amount REAL NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                total_users INTEGER DEFAULT 0,
                success_count INTEGER DEFAULT 0,
                failed_count INTEGER DEFAULT 0,
                failed_users TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)

        conn.commit()
        conn.close()


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def esc(text):
    return html.escape(str(text or ""))


def fmt_rs(amount):
    val = float(amount)
    return f"{int(val)}" if val.is_integer() else f"{val:.2f}"


def fmt_size(num_bytes):
    num = float(num_bytes or 0)
    for unit in ["B", "KB", "MB", "GB"]:
        if num < 1024.0:
            return f"{int(num)} {unit}" if unit == "B" else f"{num:.2f} {unit}"
        num /= 1024.0
    return f"{num:.2f} TB"


def detect_file_type(file_name, mime_type=""):
    if file_name and "." in file_name:
        ext = file_name.rsplit(".", 1)[-1].upper()
        if ext:
            return ext
    if mime_type and "/" in mime_type:
        return mime_type.split("/")[-1].upper()
    return "FILE"


def set_state(user_id, step, data=None):
    with state_lock:
        user_states[user_id] = {"step": step, "data": data or {}}


def get_state(user_id):
    with state_lock:
        return user_states.get(user_id)


def clear_state(user_id):
    with state_lock:
        user_states.pop(user_id, None)


def get_bot_username():
    global BOT_INFO
    if BOT_INFO is None:
        BOT_INFO = bot.get_me()
    return BOT_INFO.username


def upsert_user(tg_user, pending_ref=None):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        uid = tg_user.id
        uname = tg_user.username or ""
        fname = " ".join(filter(None, [tg_user.first_name, tg_user.last_name])).strip() or "User"

        cur.execute("SELECT * FROM users WHERE user_id = ?", (uid,))
        existing = cur.fetchone()
        if existing:
            cur.execute(
                "UPDATE users SET username = ?, full_name = ? WHERE user_id = ?",
                (uname, fname, uid)
            )
            if (
                pending_ref
                and pending_ref != uid
                and existing["referred_by"] is None
                and existing["pending_referrer"] is None
                and existing["is_verified"] == 0
            ):
                cur.execute(
                    "UPDATE users SET pending_referrer = ? WHERE user_id = ?",
                    (pending_ref, uid)
                )
        else:
            ref_to_save = pending_ref if (pending_ref and pending_ref != uid) else None
            cur.execute(
                """
                INSERT INTO users (user_id, username, full_name, pending_referrer, joined_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (uid, uname, fname, ref_to_save, now_str())
            )
        conn.commit()
        cur.execute("SELECT * FROM users WHERE user_id = ?", (uid,))
        row = cur.fetchone()
        conn.close()
        return row


def get_user(user_id):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        return row


def is_admin(user_id):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        return row is not None


def add_admin(user_id):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO admins (user_id, added_at) VALUES (?, ?)",
            (user_id, now_str())
        )
        conn.commit()
        conn.close()


def get_all_admins():
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM admins")
        rows = [r["user_id"] for r in cur.fetchall()]
        conn.close()
        return rows


def is_user_banned(user_id):
    if is_admin(user_id):
        return False
    user = get_user(user_id)
    return bool(user and user["is_banned"] == 1)


def send_ban_notice(chat_id):
    bot.send_message(
        chat_id,
        f"🚫 <b>Your account has been banned!</b>\n\n"
        f"You cannot use this bot anymore.\n"
        f"Please contact {esc(BAN_CONTACT_USERNAME)} for support."
    )


def register_fake_referral(target_uid, reason="Fake referral detected"):
    if is_admin(target_uid):
        return
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        user = cur.execute("SELECT * FROM users WHERE user_id = ?", (target_uid,)).fetchone()
        if not user or user["is_banned"] == 1:
            conn.close()
            return

        new_count = int(user["fake_referrals"] or 0) + 1
        if new_count >= MAX_FAKE_REFERRALS:
            cur.execute(
                "UPDATE users SET fake_referrals = ?, is_banned = 1, ban_reason = ? WHERE user_id = ?",
                (new_count, "5 Fake Referrals Detected", target_uid)
            )
            banned_now = True
        else:
            cur.execute(
                "UPDATE users SET fake_referrals = ? WHERE user_id = ?",
                (new_count, target_uid)
            )
            banned_now = False
        conn.commit()
        conn.close()

    if banned_now:
        try:
            bot.send_message(
                target_uid,
                f"🚫 <b>Account Banned!</b>\n\n"
                f"Your account has been permanently banned for reaching <b>{MAX_FAKE_REFERRALS} fake referrals</b>.\n"
                f"Please contact {esc(BAN_CONTACT_USERNAME)}."
            )
        except Exception:
            pass
        for adm_id in get_all_admins():
            try:
                uname = f"@{user['username']}" if user["username"] else f"ID:{target_uid}"
                bot.send_message(
                    adm_id,
                    f"🔨 <b>Auto-Ban Alert</b>\n\n"
                    f"User <b>{esc(user['full_name'])}</b> ({esc(uname)}) [<code>{target_uid}</code>] "
                    f"was automatically banned for reaching <b>{MAX_FAKE_REFERRALS} fake referrals</b>."
                )
            except Exception:
                pass
    else:
        try:
            bot.send_message(
                target_uid,
                f"⚠️ <b>Fake Referral Warning ({new_count}/{MAX_FAKE_REFERRALS})</b>\n\n"
                f"<b>Reason:</b> {esc(reason)}\n"
                f"Please do not create fake or self-referrals. Reaching <b>{MAX_FAKE_REFERRALS}</b> fake referrals will result in an automatic account ban!"
            )
        except Exception:
            pass


def check_channel_membership(user_id):
    try:
        member = bot.get_chat_member(FORCE_JOIN_CHAT, user_id)
        return member.status in ("member", "administrator", "creator", "restricted")
    except Exception as e:
        logger.error(f"Membership check failed for {user_id} in {FORCE_JOIN_CHAT}: {e}")
        return False


def complete_verification_and_referral(user_id):
    reward_info = None
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        user = cur.fetchone()
        if not user:
            conn.close()
            return None

        cur.execute("UPDATE users SET is_verified = 1, ref_revoked = 0 WHERE user_id = ?", (user_id,))

        ref_id = user["pending_referrer"]
        if ref_id and user["referred_by"] is None and ref_id != user_id:
            cur.execute("SELECT * FROM users WHERE user_id = ?", (ref_id,))
            referrer = cur.fetchone()
            if referrer and referrer["is_banned"] == 0:
                cur.execute(
                    "UPDATE users SET referred_by = ?, pending_referrer = NULL WHERE user_id = ?",
                    (ref_id, user_id)
                )
                cur.execute(
                    """
                    UPDATE users
                    SET coin_balance = coin_balance + ?,
                        total_referrals = total_referrals + 1
                    WHERE user_id = ?
                    """,
                    (REFERRAL_REWARD_COINS, ref_id)
                )
                reward_info = {
                    "referrer_id": ref_id,
                    "new_user_name": user["full_name"],
                    "new_user_username": user["username"],
                    "join_time": now_str()
                }
        conn.commit()
        conn.close()
    return reward_info


def notify_referrer(reward_info):
    if not reward_info:
        return
    uname_display = f"@{reward_info['new_user_username']}" if reward_info["new_user_username"] else "No Username"
    msg = (
        f"🎉 <b>New Referral Joined!</b>\n\n"
        f"🪙 <b>+{REFERRAL_REWARD_COINS} Coin</b> has been added to your balance.\n"
        f"👤 <b>User:</b> {esc(reward_info['new_user_name'])} ({esc(uname_display)})\n"
        f"🕒 <b>Join Time:</b> {esc(reward_info['join_time'])}"
    )
    try:
        bot.send_message(reward_info["referrer_id"], msg)
    except Exception as e:
        logger.warning(f"Failed to notify referrer {reward_info['referrer_id']}: {e}")


def handle_channel_leave_fake_referral(user_id):
    referrer_to_penalize = None
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        user = cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if user and user["is_verified"] == 1 and user["referred_by"] is not None and user["ref_revoked"] == 0:
            referrer_to_penalize = user["referred_by"]
            cur.execute("UPDATE users SET ref_revoked = 1 WHERE user_id = ?", (user_id,))
            cur.execute(
                """
                UPDATE users
                SET coin_balance = MAX(0, coin_balance - ?),
                    total_referrals = MAX(0, total_referrals - 1)
                WHERE user_id = ?
                """,
                (REFERRAL_REWARD_COINS, referrer_to_penalize)
            )
        cur.execute("UPDATE users SET is_verified = 0 WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()

    if referrer_to_penalize:
        register_fake_referral(
            referrer_to_penalize,
            reason="A referred user left the channel (coin deducted)"
        )


# ==========================================
# KEYBOARDS
# ==========================================
MAIN_MENU_BUTTONS = {
    "Free Products",
    "Paid Products",
    "Referral Status",
    "Purchase History",
    "Referral History",
    "Wallet",
    "Developer",
    "Help & Support",
}


def main_menu_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(types.KeyboardButton("Free Products"), types.KeyboardButton("Paid Products"))
    kb.row(types.KeyboardButton("Referral Status"))
    kb.row(types.KeyboardButton("Purchase History"), types.KeyboardButton("Referral History"))
    kb.row(types.KeyboardButton("Wallet"))
    kb.row(types.KeyboardButton("Developer"), types.KeyboardButton("Help & Support"))
    return kb


def join_verify_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("Join Channel / Group", url=FORCE_JOIN_LINK))
    kb.add(types.InlineKeyboardButton("Verify", callback_data="verify_join"))
    return kb


def admin_panel_keyboard():
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Add Products", callback_data="adm:addprod"),
        types.InlineKeyboardButton("Edit Products", callback_data="adm:editprod")
    )
    kb.row(
        types.InlineKeyboardButton("Referral Leaderboard", callback_data="adm:reflb")
    )
    kb.row(
        types.InlineKeyboardButton("Dashboard", callback_data="adm:dash"),
        types.InlineKeyboardButton("Add Money History", callback_data="adm:payhist:0")
    )
    kb.row(
        types.InlineKeyboardButton("Send Bonus", callback_data="adm:bonus")
    )
    kb.row(
        types.InlineKeyboardButton("Send Notification", callback_data="adm:notif"),
        types.InlineKeyboardButton("Payment Requests", callback_data="adm:payreq:0")
    )
    kb.row(
        types.InlineKeyboardButton("Add Coupon Code", callback_data="adm:addcup")
    )
    kb.row(
        types.InlineKeyboardButton("Manage Codes", callback_data="adm:mngcup:0"),
        types.InlineKeyboardButton("Balance Leaderboard", callback_data="adm:ballb")
    )
    kb.row(
        types.InlineKeyboardButton("Users", callback_data="adm:users:0"),
        types.InlineKeyboardButton("🚫 Ban / Unban Account", callback_data="adm:banmenu")
    )
    return kb


# ==========================================
# GATEKEEPER HELPER
# ==========================================
def ensure_verified(message_or_call):
    if isinstance(message_or_call, types.CallbackQuery):
        tg_user = message_or_call.from_user
        chat_id = message_or_call.message.chat.id
    else:
        tg_user = message_or_call.from_user
        chat_id = message_or_call.chat.id

    user = upsert_user(tg_user)

    if is_user_banned(tg_user.id):
        send_ban_notice(chat_id)
        return False

    if check_channel_membership(tg_user.id):
        if user["is_verified"] == 0:
            reward_info = complete_verification_and_referral(tg_user.id)
            notify_referrer(reward_info)
        return True

    handle_channel_leave_fake_referral(tg_user.id)

    if is_user_banned(tg_user.id):
        send_ban_notice(chat_id)
        return False

    bot.send_message(
        chat_id,
        f"👋 <b>Welcome to {esc(BOT_NAME)}!</b>\n\n"
        f"To use this bot, please join our official channel/group first and then click <b>Verify</b>.",
        reply_markup=join_verify_keyboard()
    )
    return False


# ==========================================
# /START & VERIFY
# ==========================================
@bot.message_handler(commands=["start"])
def handle_start(message):
    uid = message.from_user.id
    clear_state(uid)

    parts = message.text.split(maxsplit=1)
    pending_ref = None
    if len(parts) > 1 and parts[1].strip().isdigit():
        pending_ref = int(parts[1].strip())

    existing_before = get_user(uid)
    upsert_user(message.from_user, pending_ref=pending_ref)

    if is_user_banned(uid):
        send_ban_notice(message.chat.id)
        return

    # Fake referral detection on /start
    if pending_ref is not None:
        if pending_ref == uid:
            register_fake_referral(uid, reason="Self-referral attempt using your own referral link")
            if is_user_banned(uid):
                return
        elif existing_before and (
            existing_before["is_verified"] == 1
            or (existing_before["referred_by"] is not None and existing_before["referred_by"] != pending_ref)
        ):
            register_fake_referral(uid, reason="Existing user attempted to reuse a referral link")
            if is_user_banned(uid):
                return

    if check_channel_membership(uid):
        reward_info = complete_verification_and_referral(uid)
        notify_referrer(reward_info)
        bot.send_message(
            message.chat.id,
            f"🎉 <b>Welcome to {esc(BOT_NAME)}!</b>\n\n"
            f"You are verified. Use the menu below to browse products, watch ads for coins, or earn via referrals.",
            reply_markup=main_menu_keyboard()
        )
    else:
        bot.send_message(
            message.chat.id,
            f"👋 <b>Welcome to {esc(BOT_NAME)}!</b>\n\n"
            f"Please join our channel/group below and click <b>Verify</b> to continue.",
            reply_markup=join_verify_keyboard()
        )


@bot.callback_query_handler(func=lambda c: c.data == "verify_join")
def handle_verify_join(call):
    uid = call.from_user.id
    upsert_user(call.from_user)

    if is_user_banned(uid):
        bot.answer_callback_query(call.id, "Account banned!", show_alert=True)
        send_ban_notice(call.message.chat.id)
        return

    if check_channel_membership(uid):
        reward_info = complete_verification_and_referral(uid)
        notify_referrer(reward_info)
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "Verified successfully!")
        bot.send_message(
            call.message.chat.id,
            f"✅ <b>Verification Successful!</b>\n\n"
            f"Welcome to <b>{esc(BOT_NAME)}</b>. Choose an option from the menu below:",
            reply_markup=main_menu_keyboard()
        )
    else:
        bot.answer_callback_query(
            call.id,
            "You have not joined yet! Please join first and then click Verify.",
            show_alert=True
        )


# ==========================================
# /ADMIN AUTHENTICATION
# ==========================================
@bot.message_handler(commands=["admin"])
def handle_admin_cmd(message):
    clear_state(message.from_user.id)
    upsert_user(message.from_user)
    set_state(message.from_user.id, "admin_password")
    bot.send_message(message.chat.id, "🔐 <b>Admin Access</b>\n\nPlease enter the admin password:")


def show_admin_panel(chat_id, message_id=None):
    text = (
        f"🛠 <b>{esc(BOT_NAME)} — Admin Panel</b>\n\n"
        f"Select an option below to manage products, users, bans, payments, coupons, and broadcasts:"
    )
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=admin_panel_keyboard())
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=admin_panel_keyboard())


# ==========================================
# WATCH & EARN UI HELPERS
# ==========================================
def build_progress_bar(ads_progress):
    filled = min(ads_progress, ADS_PER_COIN)
    empty = ADS_PER_COIN - filled
    bar = "🟩" * filled + "⬜" * empty
    extra = f" (+{ads_progress - ADS_PER_COIN} queued)" if ads_progress > ADS_PER_COIN else ""
    return f"{bar} ({filled}/{ADS_PER_COIN} Ads){extra}"


def build_watch_earn_payload(user_id):
    ads_prog, total_ads, total_earned = sync_watch_data_from_firebase(user_id)
    user = get_user(user_id)
    uname = user["username"] if user else ""

    sep = "&" if "?" in MINI_APP_URL else "?"
    webapp_url = f"{MINI_APP_URL}{sep}uid={user_id}&uname={uname}&ts={int(time.time())}"

    bar_text = build_progress_bar(ads_prog)
    ready_note = "✅ <b>Ready! Click Claim to receive 1 Coin.</b>" if ads_prog >= ADS_PER_COIN else f"📺 Watch <b>{ADS_PER_COIN - ads_prog}</b> more ad(s) to claim <b>1 Coin</b>."

    text = (
        f"🎬 <b>Watch & Earn Coins</b>\n\n"
        f"📺 <b>Total Ads Watched:</b> {total_ads}\n"
        f"🪙 <b>Total Earned from Ads:</b> {total_earned} Coins\n"
        f"🎁 <b>Reward Rate:</b> {ADS_PER_COIN} Ads = 1 Coin\n\n"
        f"📊 <b>Progress Bar:</b>\n"
        f"<code>{bar_text}</code>\n\n"
        f"{ready_note}\n"
        f"⏱ <i>Note: You must watch each ad for at least 15 seconds. Going back early will not count.</i>"
    )

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("▶️ Watch Ad", web_app=types.WebAppInfo(url=webapp_url)),
        types.InlineKeyboardButton("🔄 Refresh", callback_data="we:refresh")
    )
    kb.add(types.InlineKeyboardButton("🎁 Claim 1 Coin", callback_data="we:claim"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Wallet", callback_data="we:back_wallet"))
    return text, kb


def show_watch_and_earn(chat_id, user_id, message_id=None):
    text, kb = build_watch_earn_payload(user_id)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=kb)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=kb)


# ==========================================
# USER MENU HANDLERS
# ==========================================
def show_products_list(chat_id, prod_type):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM products WHERE prod_type = ? AND is_active = 1 ORDER BY id DESC",
            (prod_type,)
        )
        products = cur.fetchall()
        conn.close()

    if not products:
        label = "Free Products" if prod_type == "free" else "Paid Products"
        bot.send_message(chat_id, f"📭 No <b>{label}</b> are available right now.")
        return

    kb = types.InlineKeyboardMarkup(row_width=1)
    for p in products:
        if prod_type == "free":
            btn_text = f"🎁 {p['title']} — 🪙 {int(p['price'])} Coins"
            cb = f"fprod:{p['id']}"
        else:
            btn_text = f"💎 {p['title']} — ₹{fmt_rs(p['price'])}"
            cb = f"pprod:{p['id']}"
        kb.add(types.InlineKeyboardButton(btn_text, callback_data=cb))

    header = (
        "🎁 <b>Free Products</b>\nSelect a product to view details:"
        if prod_type == "free"
        else "💎 <b>Paid Products</b>\nSelect a product to view details:"
    )
    bot.send_message(chat_id, header, reply_markup=kb)


def send_product_details(chat_id, prod_id, expected_type):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (prod_id,))
        prod = cur.fetchone()
        if not prod:
            conn.close()
            bot.send_message(chat_id, "❌ Product not found or no longer available.")
            return
        cur.execute("SELECT file_id FROM product_images WHERE product_id = ?", (prod_id,))
        images = [r["file_id"] for r in cur.fetchall()]
        conn.close()

    if expected_type == "free":
        price_str = f"🪙 {int(prod['price'])} Coins"
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("🛒 Buy", callback_data=f"fbuy:{prod_id}"),
            types.InlineKeyboardButton("🪙 Earn Coins", callback_data="earn_ref")
        )
    else:
        price_str = f"₹{fmt_rs(prod['price'])}"
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("🛒 Buy", callback_data=f"pbuy:{prod_id}"),
            types.InlineKeyboardButton("➕ Add Rs", callback_data="wallet_add_rs")
        )

    caption = (
        f"📦 <b>{esc(prod['title'])}</b>\n\n"
        f"📝 <b>Description:</b>\n{esc(prod['description'])}\n\n"
        f"💰 <b>Price:</b> {price_str}"
    )

    if len(images) == 1:
        try:
            bot.send_photo(chat_id, images[0], caption=caption, reply_markup=kb)
            return
        except Exception:
            pass
    elif len(images) > 1:
        try:
            media = [types.InputMediaPhoto(img) for img in images[:10]]
            bot.send_media_group(chat_id, media)
        except Exception:
            pass

    bot.send_message(chat_id, caption, reply_markup=kb)


def show_referral_status(chat_id, user_id):
    user = get_user(user_id)
    bot_uname = get_bot_username()
    ref_link = f"https://t.me/{bot_uname}?start={user_id}"
    total_refs = user["total_referrals"] if user else 0
    total_earned = total_refs * REFERRAL_REWARD_COINS

    kb = types.InlineKeyboardMarkup()
    kb.add(
        types.InlineKeyboardButton(
            "📤 Share Referral Link",
            url=f"https://t.me/share/url?url={ref_link}&text=Join%20{BOT_NAME.replace(' ', '%20')}%20and%20get%20amazing%20digital%20products!"
        )
    )

    text = (
        f"👥 <b>Referral Status</b>\n\n"
        f"👤 <b>Total Referrals:</b> {total_refs}\n"
        f"🪙 <b>Total Coins Earned:</b> {total_earned} Coins\n"
        f"🎁 <b>Per Referral Reward:</b> {REFERRAL_REWARD_COINS} Coin\n\n"
        f"🔗 <b>Your Referral Link:</b>\n<code>{esc(ref_link)}</code>"
    )
    bot.send_message(chat_id, text, reply_markup=kb)


def show_referral_history(chat_id, user_id):
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT full_name, username, user_id, joined_at
            FROM users
            WHERE referred_by = ?
            ORDER BY joined_at DESC
            LIMIT 50
            """,
            (user_id,)
        )
        rows = cur.fetchall()
        conn.close()

    if not rows:
        bot.send_message(chat_id, "📜 <b>Referral History</b>\n\nNo users have joined using your referral link yet.")
        return

    lines = [f"📜 <b>Referral History</b> (Total: {len(rows)})\n"]
    for idx, r in enumerate(rows, 1):
        uname = f"@{r['username']}" if r["username"] else f"ID:{r['user_id']}"
        lines.append(
            f"{idx}. <b>{esc(r['full_name'])}</b> ({esc(uname)})\n"
            f"   🕒 Joined: {esc(r['joined_at'])} | 🪙 +{REFERRAL_REWARD_COINS} Coin"
        )
    send_long_message(chat_id, "\n".join(lines))


def show_wallet(chat_id, user_id):
    user = get_user(user_id)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("➕ Add Rs", callback_data="wallet_add_rs"),
        types.InlineKeyboardButton("🎟 Add Coupon Code", callback_data="wallet_add_coupon")
    )
    kb.add(types.InlineKeyboardButton("🎬 Watch & Earn", callback_data="wallet_watch_earn"))
    text = (
        f"👛 <b>Your Wallet</b>\n\n"
        f"💵 <b>Total Rs Balance:</b> ₹{fmt_rs(user['rs_balance'])}\n"
        f"🪙 <b>Total Coin Balance:</b> {user['coin_balance']} Coins\n\n"
        f"🎁 <b>Bonus Rs Received:</b> ₹{fmt_rs(user['bonus_rs'])}\n"
        f"🎁 <b>Bonus Coins Received:</b> {user['bonus_coins']} Coins"
    )
    bot.send_message(chat_id, text, reply_markup=kb)


def start_add_rs_flow(chat_id, user_id):
    set_state(user_id, "user_add_rs_amount")
    bot.send_message(
        chat_id,
        f"💵 <b>Add Rs to Wallet</b>\n\n"
        f"Please enter the amount in ₹ you want to add\n"
        f"(Minimum: <b>₹{MIN_ADD_RS}</b> | Maximum: <b>₹{MAX_ADD_RS}</b>):"
    )


def start_add_coupon_flow(chat_id, user_id):
    set_state(user_id, "user_enter_coupon")
    bot.send_message(
        chat_id,
        "🎟 <b>Redeem Coupon Code</b>\n\nPlease enter your coupon code:"
    )


def send_long_message(chat_id, text, reply_markup=None):
    if len(text) <= 3900:
        bot.send_message(chat_id, text, reply_markup=reply_markup)
        return
    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > 3900:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    for i, ch in enumerate(chunks):
        bot.send_message(chat_id, ch, reply_markup=reply_markup if i == len(chunks) - 1 else None)


@bot.message_handler(func=lambda m: m.text in MAIN_MENU_BUTTONS)
def handle_main_menu(message):
    clear_state(message.from_user.id)
    if not ensure_verified(message):
        return

    txt = message.text
    uid = message.from_user.id
    cid = message.chat.id

    if txt == "Free Products":
        show_products_list(cid, "free")
    elif txt == "Paid Products":
        show_products_list(cid, "paid")
    elif txt == "Referral Status":
        show_referral_status(cid, uid)
    elif txt == "Purchase History":
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("🎁 Free Products", callback_data="phist:free:0"),
            types.InlineKeyboardButton("💎 Paid Products", callback_data="phist:paid:0")
        )
        bot.send_message(cid, "🛍 <b>Purchase History</b>\n\nSelect a category to view your purchased files:", reply_markup=kb)
    elif txt == "Referral History":
        show_referral_history(cid, uid)
    elif txt == "Wallet":
        show_wallet(cid, uid)
    elif txt == "Developer":
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("Contact Developer", url=f"https://t.me/{DEVELOPER_USERNAME.lstrip('@')}"))
        bot.send_message(
            cid,
            f"👨‍💻 <b>Developer Information</b>\n\n"
            f"Bot Name: <b>{esc(BOT_NAME)}</b>\n"
            f"Developer: {esc(DEVELOPER_USERNAME)}",
            reply_markup=kb
        )
    elif txt == "Help & Support":
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("Contact Support", url=f"https://t.me/{SUPPORT_USERNAME.lstrip('@')}"))
        bot.send_message(
            cid,
            f"🆘 <b>Help & Support</b>\n\n"
            f"Need help with payments, orders, or files?\n"
            f"Contact Support: {esc(SUPPORT_USERNAME)}",
            reply_markup=kb
        )


# ==========================================
# USER INLINE CALLBACKS
# ==========================================
@bot.callback_query_handler(func=lambda c: c.data.startswith(("fprod:", "pprod:", "fbuy:", "pbuy:", "fconf:", "pconf:", "earn_ref", "wallet_", "phist:", "pdl:", "we:")))
def handle_user_callbacks(call):
    if not ensure_verified(call):
        bot.answer_callback_query(call.id)
        return

    data = call.data
    uid = call.from_user.id
    cid = call.message.chat.id

    if data.startswith("fprod:"):
        bot.answer_callback_query(call.id)
        prod_id = int(data.split(":")[1])
        send_product_details(cid, prod_id, "free")

    elif data.startswith("pprod:"):
        bot.answer_callback_query(call.id)
        prod_id = int(data.split(":")[1])
        send_product_details(cid, prod_id, "paid")

    elif data == "earn_ref":
        bot.answer_callback_query(call.id)
        show_referral_status(cid, uid)

    elif data == "wallet_add_rs":
        bot.answer_callback_query(call.id)
        start_add_rs_flow(cid, uid)

    elif data == "wallet_add_coupon":
        bot.answer_callback_query(call.id)
        start_add_coupon_flow(cid, uid)

    elif data == "wallet_watch_earn":
        bot.answer_callback_query(call.id)
        show_watch_and_earn(cid, uid)

    elif data == "we:refresh":
        bot.answer_callback_query(call.id, "Syncing progress...")
        show_watch_and_earn(cid, uid, call.message.message_id)

    elif data == "we:back_wallet":
        bot.answer_callback_query(call.id)
        try:
            bot.delete_message(cid, call.message.message_id)
        except Exception:
            pass
        show_wallet(cid, uid)

    elif data == "we:claim":
        ads_prog, total_ads, total_earned = sync_watch_data_from_firebase(uid)
        if ads_prog < ADS_PER_COIN:
            bot.answer_callback_query(
                call.id,
                f"Watch {ADS_PER_COIN - ads_prog} more ad(s) to claim 1 Coin! ({ads_prog}/{ADS_PER_COIN})",
                show_alert=True
            )
            return

        bot.answer_callback_query(call.id, "Processing claim...")

        # Loading animation
        loading_frames = [
            "⏳ <b>Claiming Reward...</b>\n<code>[🟩⬜⬜⬜⬜] 20%</code>",
            "⏳ <b>Verifying Ad Views...</b>\n<code>[🟩🟩🟩⬜⬜] 60%</code>",
            "⏳ <b>Adding 1 Coin to Balance...</b>\n<code>[🟩🟩🟩🟩🟩] 100%</code>",
        ]
        for frame in loading_frames:
            try:
                bot.edit_message_text(frame, cid, call.message.message_id)
                time.sleep(0.55)
            except Exception:
                pass

        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            u = cur.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
            cur_prog = int(u["ads_progress"] or 0)
            if cur_prog < ADS_PER_COIN:
                conn.close()
                bot.send_message(cid, "❌ Insufficient ad views to claim.")
                return
            new_prog = cur_prog - ADS_PER_COIN
            new_earned = int(u["ad_coins_earned"] or 0) + 1
            new_bal = int(u["coin_balance"] or 0) + 1
            cur.execute(
                """
                UPDATE users
                SET ads_progress = ?, coin_balance = ?, ad_coins_earned = ?
                WHERE user_id = ?
                """,
                (new_prog, new_bal, new_earned, uid)
            )
            conn.commit()
            conn.close()

        fb_patch_watch_data(uid, {
            "ads_progress": new_prog,
            "total_ads_watched": total_ads,
            "total_coins_earned": new_earned,
            "coin_balance": new_bal
        })

        try:
            bot.edit_message_text(
                f"✅ <b>+1 Coin Added to Your Balance!</b>\n\n"
                f"🪙 <b>New Coin Balance:</b> {new_bal} Coins\n"
                f"📺 <b>Total Ads Watched:</b> {total_ads}\n"
                f"📊 <b>Remaining Progress:</b> <code>{build_progress_bar(new_prog)}</code>",
                cid,
                call.message.message_id
            )
        except Exception:
            bot.send_message(
                cid,
                f"✅ <b>+1 Coin Added to Your Balance!</b>\n🪙 <b>New Coin Balance:</b> {new_bal} Coins"
            )
        show_watch_and_earn(cid, uid)

    elif data.startswith("fbuy:"):
        prod_id = int(data.split(":")[1])
        user = get_user(uid)
        with db_lock:
            conn = get_conn()
            prod = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (prod_id,)).fetchone()
            conn.close()
        if not prod:
            bot.answer_callback_query(call.id, "Product not found!", show_alert=True)
            return

        price = int(prod["price"])
        bal = int(user["coin_balance"])
        after = bal - price

        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        if after >= 0:
            kb.add(
                types.InlineKeyboardButton("✅ Confirm", callback_data=f"fconf:{prod_id}"),
                types.InlineKeyboardButton("🪙 Earn Coins", callback_data="earn_ref")
            )
            status_note = "Click <b>Confirm</b> to complete your purchase."
        else:
            kb.add(types.InlineKeyboardButton("🪙 Earn Coins", callback_data="earn_ref"))
            status_note = "❌ <b>Insufficient Coins!</b> Earn more coins via referrals or Watch & Earn."

        bot.send_message(
            cid,
            f"🛒 <b>Purchase Confirmation</b>\n\n"
            f"📦 <b>Product:</b> {esc(prod['title'])}\n"
            f"🪙 <b>Price:</b> {price} Coins\n"
            f"💳 <b>Your Coin Balance:</b> {bal} Coins\n"
            f"📉 <b>Balance After Purchase:</b> {after} Coins\n\n"
            f"{status_note}",
            reply_markup=kb
        )

    elif data.startswith("fconf:"):
        prod_id = int(data.split(":")[1])
        process_product_purchase(call, prod_id, "free")

    elif data.startswith("pbuy:"):
        prod_id = int(data.split(":")[1])
        user = get_user(uid)
        with db_lock:
            conn = get_conn()
            prod = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (prod_id,)).fetchone()
            conn.close()
        if not prod:
            bot.answer_callback_query(call.id, "Product not found!", show_alert=True)
            return

        price = float(prod["price"])
        bal = float(user["rs_balance"])
        after = bal - price

        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        if after >= 0:
            kb.add(
                types.InlineKeyboardButton("✅ Confirm", callback_data=f"pconf:{prod_id}"),
                types.InlineKeyboardButton("➕ Add Rs", callback_data="wallet_add_rs")
            )
            status_note = "Click <b>Confirm</b> to complete your purchase."
        else:
            kb.add(types.InlineKeyboardButton("➕ Add Rs", callback_data="wallet_add_rs"))
            status_note = "❌ <b>Insufficient Balance!</b> Please add Rs to your wallet."

        bot.send_message(
            cid,
            f"🛒 <b>Purchase Confirmation</b>\n\n"
            f"📦 <b>Product:</b> {esc(prod['title'])}\n"
            f"💵 <b>Price:</b> ₹{fmt_rs(price)}\n"
            f"💳 <b>Your Rs Balance:</b> ₹{fmt_rs(bal)}\n"
            f"📉 <b>Balance After Purchase:</b> ₹{fmt_rs(after)}\n\n"
            f"{status_note}",
            reply_markup=kb
        )

    elif data.startswith("pconf:"):
        prod_id = int(data.split(":")[1])
        process_product_purchase(call, prod_id, "paid")

    elif data.startswith("phist:"):
        _, ptype, page_str = data.split(":")
        page = int(page_str)
        bot.answer_callback_query(call.id)
        show_purchase_history_page(cid, uid, ptype, page)

    elif data.startswith("pdl:"):
        purchase_id = int(data.split(":")[1])
        bot.answer_callback_query(call.id, "Sending your file(s)...")
        with db_lock:
            conn = get_conn()
            pur = conn.execute(
                "SELECT * FROM purchases WHERE id = ? AND user_id = ?",
                (purchase_id, uid)
            ).fetchone()
            if not pur:
                conn.close()
                bot.send_message(cid, "❌ Purchase record not found.")
                return
            files = conn.execute(
                "SELECT * FROM product_files WHERE product_id = ?",
                (pur["product_id"],)
            ).fetchall()
            conn.close()
        deliver_product_files(cid, pur["product_title"], pur["prod_type"], files)


def process_product_purchase(call, prod_id, expected_type):
    uid = call.from_user.id
    cid = call.message.chat.id

    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        prod = cur.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (prod_id,)).fetchone()
        if not prod or prod["prod_type"] != expected_type:
            conn.close()
            bot.answer_callback_query(call.id, "Product unavailable!", show_alert=True)
            return

        user = cur.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
        if expected_type == "free":
            price = int(prod["price"])
            if user["coin_balance"] < price:
                conn.close()
                bot.answer_callback_query(call.id, "Insufficient coins!", show_alert=True)
                return
            cur.execute("UPDATE users SET coin_balance = coin_balance - ? WHERE user_id = ?", (price, uid))
        else:
            price = float(prod["price"])
            if user["rs_balance"] < price:
                conn.close()
                bot.answer_callback_query(call.id, "Insufficient Rs balance!", show_alert=True)
                return
            cur.execute("UPDATE users SET rs_balance = rs_balance - ? WHERE user_id = ?", (price, uid))

        cur.execute(
            """
            INSERT INTO purchases (user_id, product_id, prod_type, product_title, price, purchased_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, prod_id, expected_type, prod["title"], prod["price"], now_str())
        )
        files = cur.execute("SELECT * FROM product_files WHERE product_id = ?", (prod_id,)).fetchall()
        conn.commit()
        conn.close()

    bot.answer_callback_query(call.id, "Purchase successful!")
    try:
        bot.edit_message_reply_markup(cid, call.message.message_id, reply_markup=None)
    except Exception:
        pass

    deliver_product_files(cid, prod["title"], expected_type, files)


def deliver_product_files(chat_id, title, prod_type, files):
    if not files:
        bot.send_message(
            chat_id,
            f"✅ <b>Purchase Completed!</b>\n\n📦 <b>Title:</b> {esc(title)}\n\n⚠️ No files attached to this product."
        )
        return

    bot.send_message(
        chat_id,
        f"✅ <b>Purchase Successful!</b>\n📦 <b>Product Title:</b> {esc(title)}\n📁 <b>Total Files:</b> {len(files)}"
    )

    for f in files:
        size_str = fmt_size(f["file_size"])
        ftype = f["file_type"]
        if prod_type == "free":
            caption = (
                f"📦 <b>Title:</b> {esc(title)}\n"
                f"📄 <b>File Name:</b> {esc(f['file_name'])}\n"
                f"💾 <b>File Size:</b> {size_str}"
            )
        else:
            caption = (
                f"📦 <b>Title:</b> {esc(title)}\n"
                f"📄 <b>File Name:</b> {esc(f['file_name'])}\n"
                f"💾 <b>File Size:</b> {size_str}\n"
                f"🗂 <b>File Type:</b> {esc(ftype)}"
            )

        try:
            kind = f["media_kind"]
            if kind == "video":
                bot.send_video(chat_id, f["file_id"], caption=caption)
            elif kind == "audio":
                bot.send_audio(chat_id, f["file_id"], caption=caption)
            else:
                bot.send_document(chat_id, f["file_id"], caption=caption)
        except Exception as e:
            logger.error(f"Error delivering file {f['id']}: {e}")
            bot.send_message(chat_id, f"❌ Could not send file <b>{esc(f['file_name'])}</b>.")


def show_purchase_history_page(chat_id, user_id, ptype, page):
    per_page = 8
    offset = page * per_page
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        total = cur.execute(
            "SELECT COUNT(*) FROM purchases WHERE user_id = ? AND prod_type = ?",
            (user_id, ptype)
        ).fetchone()[0]
        rows = cur.execute(
            """
            SELECT * FROM purchases
            WHERE user_id = ? AND prod_type = ?
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (user_id, ptype, per_page, offset)
        ).fetchall()

        detailed_rows = []
        for r in rows:
            pfiles = cur.execute(
                "SELECT file_name, file_size FROM product_files WHERE product_id = ?",
                (r["product_id"],)
            ).fetchall()
            detailed_rows.append((r, pfiles))
        conn.close()

    label = "Free" if ptype == "free" else "Paid"
    if not detailed_rows:
        bot.send_message(chat_id, f"🛍 <b>{label} Purchase History</b>\n\nYou have not purchased any {label.lower()} products yet.")
        return

    lines = [f"🛍 <b>{label} Purchase History</b> (Total: {total})\n"]
    kb = types.InlineKeyboardMarkup(row_width=1)

    for idx, (r, pfiles) in enumerate(detailed_rows, start=offset + 1):
        price_str = f"🪙 {int(r['price'])} Coins" if ptype == "free" else f"₹{fmt_rs(r['price'])}"
        if pfiles:
            file_lines = ", ".join(f"{esc(pf['file_name'])} ({fmt_size(pf['file_size'])})" for pf in pfiles)
        else:
            file_lines = "No files"
        lines.append(
            f"{idx}. <b>{esc(r['product_title'])}</b> — {price_str}\n"
            f"   📄 Files: {file_lines}\n"
            f"   🕒 {esc(r['purchased_at'])}"
        )
        kb.add(types.InlineKeyboardButton(f"📥 Download: {r['product_title']}", callback_data=f"pdl:{r['id']}"))

    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"phist:{ptype}:{page - 1}"))
    if offset + per_page < total:
        nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"phist:{ptype}:{page + 1}"))
    if nav:
        kb.row(*nav)

    send_long_message(chat_id, "\n".join(lines), reply_markup=kb)


# ==========================================
# ADMIN CALLBACKS
# ==========================================
@bot.callback_query_handler(func=lambda c: c.data.startswith("adm:"))
def handle_admin_callbacks(call):
    uid = call.from_user.id
    cid = call.message.chat.id
    if not is_admin(uid):
        bot.answer_callback_query(call.id, "Unauthorized! Use /admin first.", show_alert=True)
        return

    data = call.data

    if data == "adm:menu":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        show_admin_panel(cid, call.message.message_id)

    # --- BAN / UNBAN ACCOUNT ---
    elif data == "adm:banmenu":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            banned_cnt = conn.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0]
            conn.close()
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("🔨 Ban Account", callback_data="adm:ban_start"),
            types.InlineKeyboardButton(f"🔓 Unban Account ({banned_cnt})", callback_data="adm:unban_list:0")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(
            cid,
            f"🚫 <b>Ban / Unban Account Management</b>\n\n"
            f"Currently Banned Users: <b>{banned_cnt}</b>\n\n"
            f"Choose an action below:",
            reply_markup=kb
        )

    elif data == "adm:ban_start":
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ban_username")
        bot.send_message(
            cid,
            "🔨 <b>Ban Account</b>\n\nEnter the <b>@username</b> (or numeric User ID) of the user to ban:"
        )

    elif data.startswith("adm:unban_list:"):
        page = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        per_page = 8
        offset = page * per_page
        with db_lock:
            conn = get_conn()
            total = conn.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0]
            rows = conn.execute(
                "SELECT user_id, username, full_name, ban_reason, fake_referrals FROM users WHERE is_banned = 1 ORDER BY user_id DESC LIMIT ? OFFSET ?",
                (per_page, offset)
            ).fetchall()
            conn.close()

        kb = types.InlineKeyboardMarkup(row_width=1)
        if not rows:
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:banmenu"))
            bot.send_message(cid, "✅ <b>No banned users found.</b>", reply_markup=kb)
            return

        lines = [f"🔓 <b>Banned Users List</b> (Total: {total})\nClick a user's Unban button to unban them:\n"]
        for r in rows:
            uname = f"@{r['username']}" if r["username"] else f"ID:{r['user_id']}"
            lines.append(
                f"• <b>{esc(r['full_name'])}</b> ({esc(uname)}) [<code>{r['user_id']}</code>]\n"
                f"  Reason: {esc(r['ban_reason'] or 'Banned')} | Fake Refs: {r['fake_referrals']}"
            )
            kb.add(types.InlineKeyboardButton(f"🔓 Unban {uname}", callback_data=f"adm:unban_uid:{r['user_id']}"))

        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:unban_list:{page - 1}"))
        if offset + per_page < total:
            nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"adm:unban_list:{page + 1}"))
        if nav:
            kb.row(*nav)
        kb.add(types.InlineKeyboardButton("⌨️ Enter Username to Unban", callback_data="adm:unban_enter"))
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:banmenu"))
        send_long_message(cid, "\n".join(lines), reply_markup=kb)

    elif data == "adm:unban_enter":
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_unban_username")
        bot.send_message(cid, "🔓 <b>Unban Account</b>\n\nEnter the <b>@username</b> (or numeric User ID) to unban:")

    elif data.startswith("adm:unban_uid:"):
        target_uid = int(data.split(":")[2])
        with db_lock:
            conn = get_conn()
            user = conn.execute("SELECT * FROM users WHERE user_id = ?", (target_uid,)).fetchone()
            conn.execute(
                "UPDATE users SET is_banned = 0, ban_reason = '', fake_referrals = 0 WHERE user_id = ?",
                (target_uid,)
            )
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "User unbanned!")
        uname = f"@{user['username']}" if user and user["username"] else f"ID:{target_uid}"
        bot.send_message(cid, f"✅ User <b>{esc(uname)}</b> [<code>{target_uid}</code>] has been <b>unbanned</b>!")
        try:
            bot.send_message(
                target_uid,
                "✅ <b>Account Unbanned!</b>\n\nYour account has been unbanned by Admin. Send /start to continue using the bot."
            )
        except Exception:
            pass

    # --- ADD PRODUCT ---
    elif data == "adm:addprod":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("💎 Paid Product", callback_data="adm:ap_type:paid"),
            types.InlineKeyboardButton("🎁 Free Product", callback_data="adm:ap_type:free")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(cid, "➕ <b>Add New Product</b>\n\nSelect product type:", reply_markup=kb)

    elif data.startswith("adm:ap_type:"):
        ptype = data.split(":")[2]
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ap_title", {"prod_type": ptype, "images": [], "files": []})
        bot.send_message(cid, f"📝 Selected: <b>{ptype.upper()}</b>\n\nEnter the <b>Product Title</b>:")

    elif data == "adm:ap_img_done":
        st = get_state(uid)
        if not st or st["step"] != "adm_ap_images":
            bot.answer_callback_query(call.id, "Session expired.", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ap_files", st["data"])
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("✅ OK (Finish Product)", callback_data="adm:ap_file_done"))
        bot.send_message(
            cid,
            f"🖼 Images saved: <b>{len(st['data']['images'])}</b>\n\n"
            f"📁 Now upload the <b>Product File(s)</b> (you can upload multiple files). When finished, click <b>OK</b>:",
            reply_markup=kb
        )

    elif data == "adm:ap_file_done":
        st = get_state(uid)
        if not st or st["step"] != "adm_ap_files":
            bot.answer_callback_query(call.id, "Session expired.", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        pdata = st["data"]
        clear_state(uid)

        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO products (prod_type, title, description, price, is_active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (pdata["prod_type"], pdata["title"], pdata["description"], pdata["price"], now_str())
            )
            prod_id = cur.lastrowid
            for img_id in pdata["images"]:
                cur.execute(
                    "INSERT INTO product_images (product_id, file_id) VALUES (?, ?)",
                    (prod_id, img_id)
                )
            for f in pdata["files"]:
                cur.execute(
                    """
                    INSERT INTO product_files (product_id, file_id, file_name, file_size, file_type, media_kind)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (prod_id, f["file_id"], f["file_name"], f["file_size"], f["file_type"], f["media_kind"])
                )
            users = [r["user_id"] for r in cur.execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()]
            conn.commit()
            conn.close()

        price_str = f"🪙 {int(pdata['price'])} Coins" if pdata["prod_type"] == "free" else f"₹{fmt_rs(pdata['price'])}"
        bot.send_message(
            cid,
            f"✅ <b>Product Added Successfully!</b>\n\n"
            f"📦 <b>Title:</b> {esc(pdata['title'])}\n"
            f"🏷 <b>Type:</b> {pdata['prod_type'].upper()}\n"
            f"💰 <b>Price:</b> {price_str}\n"
            f"🖼 <b>Images:</b> {len(pdata['images'])}\n"
            f"📁 <b>Files:</b> {len(pdata['files'])}\n\n"
            f"📢 Broadcasting new product alert to {len(users)} users..."
        )
        show_admin_panel(cid)

        def notify_new_product():
            alert_text = (
                f"🆕 <b>New {pdata['prod_type'].title()} Product Added!</b>\n\n"
                f"📦 <b>{esc(pdata['title'])}</b>\n"
                f"💰 <b>Price:</b> {price_str}\n\n"
                f"Open <b>{'Free Products' if pdata['prod_type'] == 'free' else 'Paid Products'}</b> in the menu to check it out!"
            )
            for target_uid in users:
                try:
                    bot.send_message(target_uid, alert_text)
                    time.sleep(0.05)
                except Exception:
                    pass

        threading.Thread(target=notify_new_product, daemon=True).start()

    # --- EDIT PRODUCTS ---
    elif data == "adm:editprod":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            prods = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
            conn.close()
        if not prods:
            bot.send_message(cid, "📭 No products found.")
            return
        kb = types.InlineKeyboardMarkup(row_width=1)
        for p in prods:
            badge = "🎁" if p["prod_type"] == "free" else "💎"
            price = f"{int(p['price'])} Coins" if p["prod_type"] == "free" else f"₹{fmt_rs(p['price'])}"
            status = "" if p["is_active"] else " [Hidden]"
            kb.add(types.InlineKeyboardButton(f"{badge} {p['title']} ({price}){status}", callback_data=f"adm:ep_sel:{p['id']}"))
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(cid, "✏️ <b>Edit Products</b>\nSelect a product to edit or delete:", reply_markup=kb)

    elif data.startswith("adm:ep_sel:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        show_admin_product_edit(cid, prod_id)

    elif data.startswith("adm:ep_title:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ep_title", {"prod_id": prod_id})
        bot.send_message(cid, "📝 Enter the new <b>Title</b>:")

    elif data.startswith("adm:ep_desc:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ep_desc", {"prod_id": prod_id})
        bot.send_message(cid, "📄 Enter the new <b>Description</b>:")

    elif data.startswith("adm:ep_price:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ep_price", {"prod_id": prod_id})
        bot.send_message(cid, "💰 Enter the new <b>Price</b> (number):")

    elif data.startswith("adm:ep_imgs:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ep_imgs", {"prod_id": prod_id, "images": []})
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("✅ Save Images", callback_data="adm:ep_imgs_done"))
        bot.send_message(cid, "🖼 Upload new image(s) (this will replace old images). Click <b>Save Images</b> when done:", reply_markup=kb)

    elif data == "adm:ep_imgs_done":
        st = get_state(uid)
        if not st or st["step"] != "adm_ep_imgs":
            bot.answer_callback_query(call.id, "Session expired.", show_alert=True)
            return
        prod_id = st["data"]["prod_id"]
        imgs = st["data"]["images"]
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute("DELETE FROM product_images WHERE product_id = ?", (prod_id,))
            for img_id in imgs:
                conn.execute("INSERT INTO product_images (product_id, file_id) VALUES (?, ?)", (prod_id, img_id))
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "Images updated!")
        show_admin_product_edit(cid, prod_id)

    elif data.startswith("adm:ep_files:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_ep_files", {"prod_id": prod_id, "files": []})
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("✅ Save Files", callback_data="adm:ep_files_done"))
        bot.send_message(cid, "📁 Upload new file(s) (this will replace old files). Click <b>Save Files</b> when done:", reply_markup=kb)

    elif data == "adm:ep_files_done":
        st = get_state(uid)
        if not st or st["step"] != "adm_ep_files":
            bot.answer_callback_query(call.id, "Session expired.", show_alert=True)
            return
        prod_id = st["data"]["prod_id"]
        files = st["data"]["files"]
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute("DELETE FROM product_files WHERE product_id = ?", (prod_id,))
            for f in files:
                conn.execute(
                    """
                    INSERT INTO product_files (product_id, file_id, file_name, file_size, file_type, media_kind)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (prod_id, f["file_id"], f["file_name"], f["file_size"], f["file_type"], f["media_kind"])
                )
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "Files updated!")
        show_admin_product_edit(cid, prod_id)

    elif data.startswith("adm:ep_del:"):
        prod_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("🗑 Yes, Delete", callback_data=f"adm:ep_delc:{prod_id}"),
            types.InlineKeyboardButton("❌ Cancel", callback_data=f"adm:ep_sel:{prod_id}")
        )
        bot.send_message(cid, "⚠️ Are you sure you want to delete this product?", reply_markup=kb)

    elif data.startswith("adm:ep_delc:"):
        prod_id = int(data.split(":")[2])
        with db_lock:
            conn = get_conn()
            conn.execute("DELETE FROM product_images WHERE product_id = ?", (prod_id,))
            conn.execute("DELETE FROM product_files WHERE product_id = ?", (prod_id,))
            conn.execute("DELETE FROM products WHERE id = ?", (prod_id,))
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "Product deleted!")
        show_admin_panel(cid)

    # --- REFERRAL LEADERBOARD ---
    elif data == "adm:reflb":
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            rows = conn.execute(
                """
                SELECT user_id, username, full_name, total_referrals, coin_balance
                FROM users
                ORDER BY total_referrals DESC, coin_balance DESC
                LIMIT 30
                """
            ).fetchall()
            conn.close()

        if not rows:
            bot.send_message(cid, "🏆 <b>Referral Leaderboard</b>\n\nNo users found.")
            return

        lines = ["🏆 <b>Referral Leaderboard</b>\n"]
        for idx, r in enumerate(rows, 1):
            uname = f"@{r['username']}" if r["username"] else f"ID:{r['user_id']}"
            lines.append(
                f"{idx}. {esc(uname)}   |   "
                f"👥 Refs: <b>{r['total_referrals']}</b>   |   "
                f"🪙 Coins: <b>{r['coin_balance']}</b>"
            )
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        send_long_message(cid, "\n\n".join(lines), reply_markup=kb)

    # --- DASHBOARD ---
    elif data == "adm:dash":
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            total_users = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            banned_users = cur.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0]
            total_bought = cur.execute("SELECT COUNT(*) FROM purchases").fetchone()[0]
            free_bought = cur.execute("SELECT COUNT(*) FROM purchases WHERE prod_type = 'free'").fetchone()[0]
            paid_bought = cur.execute("SELECT COUNT(*) FROM purchases WHERE prod_type = 'paid'").fetchone()[0]

            app_row = cur.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM payment_requests WHERE status = 'approved'").fetchone()
            rej_row = cur.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM payment_requests WHERE status = 'rejected'").fetchone()

            total_refs = cur.execute("SELECT COALESCE(SUM(total_referrals), 0) FROM users").fetchone()[0]
            ref_joined_users = cur.execute("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL").fetchone()[0]

            bal_row = cur.execute("SELECT COALESCE(SUM(coin_balance), 0), COALESCE(SUM(rs_balance), 0) FROM users").fetchone()
            bonus_rs_total = cur.execute("SELECT COALESCE(SUM(bonus_rs), 0) FROM users").fetchone()[0]
            bonus_coins_total = cur.execute("SELECT COALESCE(SUM(bonus_coins), 0) FROM users").fetchone()[0]
            total_ads = cur.execute("SELECT COALESCE(SUM(total_ads_watched), 0) FROM users").fetchone()[0]
            total_coupons = cur.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
            conn.close()

        text = (
            f"📊 <b>{esc(BOT_NAME)} — Dashboard</b>\n\n"
            f"👥 <b>Total Users:</b> {total_users}\n"
            f"🚫 <b>Banned Users:</b> {banned_users}\n"
            f"🛒 <b>Total Products Bought:</b> {total_bought}\n"
            f"🎁 <b>Free Products Bought:</b> {free_bought}\n"
            f"💎 <b>Paid Products Bought:</b> {paid_bought}\n\n"
            f"✅ <b>Approved Payments:</b> {app_row[0]} (₹{fmt_rs(app_row[1])})\n"
            f"❌ <b>Rejected Payments:</b> {rej_row[0]} (₹{fmt_rs(rej_row[1])})\n\n"
            f"🔗 <b>Total Referrals:</b> {total_refs}\n"
            f"🙋 <b>Total Referral Joined Users:</b> {ref_joined_users}\n"
            f"📺 <b>Total Ads Watched:</b> {total_ads}\n\n"
            f"🪙 <b>Total Coin Balance (All Users):</b> {bal_row[0]} Coins\n"
            f"💵 <b>Total Rs Balance (All Users):</b> ₹{fmt_rs(bal_row[1])}\n"
            f"🎉 <b>Total Bonus Sent:</b> ₹{fmt_rs(bonus_rs_total)} | {bonus_coins_total} Coins\n"
            f"🎟 <b>Total Coupon Codes Created:</b> {total_coupons}"
        )
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(cid, text, reply_markup=kb)

    # --- ADD MONEY HISTORY ---
    elif data.startswith("adm:payhist:"):
        page = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        per_page = 10
        offset = page * per_page
        with db_lock:
            conn = get_conn()
            total = conn.execute("SELECT COUNT(*) FROM payment_requests").fetchone()[0]
            rows = conn.execute(
                """
                SELECT pr.*, u.username, u.full_name
                FROM payment_requests pr
                LEFT JOIN users u ON pr.user_id = u.user_id
                ORDER BY pr.id DESC
                LIMIT ? OFFSET ?
                """,
                (per_page, offset)
            ).fetchall()
            conn.close()

        if not rows:
            bot.send_message(cid, "💵 <b>Add Money History</b>\n\nNo payment history found.")
            return

        lines = [f"💵 <b>Add Money History</b> (Total: {total})\n"]
        for r in rows:
            uname = f"@{r['username']}" if r["username"] else f"ID:{r['user_id']}"
            status_icon = {"approved": "✅", "rejected": "❌", "pending": "⏳"}.get(r["status"], "⏳")
            lines.append(
                f"{status_icon} <b>{esc(r['order_id'])}</b> | ₹{fmt_rs(r['amount'])}\n"
                f"   👤 {esc(r['full_name'] or 'User')} ({esc(uname)}) | Status: <b>{r['status'].upper()}</b>\n"
                f"   🕒 {esc(r['created_at'])}"
            )

        kb = types.InlineKeyboardMarkup()
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:payhist:{page - 1}"))
        if offset + per_page < total:
            nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"adm:payhist:{page + 1}"))
        if nav:
            kb.row(*nav)
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        send_long_message(cid, "\n".join(lines), reply_markup=kb)

    # --- SEND BONUS ---
    elif data == "adm:bonus":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("💵 Rs (₹)", callback_data="adm:b_cur:rs"),
            types.InlineKeyboardButton("🪙 Coins", callback_data="adm:b_cur:coin")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(cid, "🎁 <b>Send Bonus</b>\n\nSelect bonus currency:", reply_markup=kb)

    elif data.startswith("adm:b_cur:"):
        cur_type = data.split(":")[2]
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_b_target", {"currency": cur_type})
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("👥 All Users", callback_data="adm:b_tgt:all"),
            types.InlineKeyboardButton("👤 Single User", callback_data="adm:b_tgt:single")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:bonus"))
        bot.send_message(cid, f"🎁 Selected: <b>{cur_type.upper()}</b>\n\nSelect target users:", reply_markup=kb)

    elif data.startswith("adm:b_tgt:"):
        tgt = data.split(":")[2]
        st = get_state(uid)
        cur_type = st["data"]["currency"] if st else "rs"
        bot.answer_callback_query(call.id)
        if tgt == "all":
            set_state(uid, "adm_b_amount", {"currency": cur_type, "target": "all", "target_uid": None})
            bot.send_message(cid, f"💰 Enter the <b>{cur_type.upper()}</b> bonus amount to send to <b>All Users</b>:")
        else:
            set_state(uid, "adm_b_uid", {"currency": cur_type, "target": "single"})
            bot.send_message(cid, "🆔 Enter the <b>User ID</b> of the user:")

    # --- SEND NOTIFICATION ---
    elif data == "adm:notif":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_notif_msg")
        bot.send_message(cid, "📢 <b>Send Notification</b>\n\nSend the message (text or photo with caption) to broadcast to all users:")

    elif data.startswith("adm:n_fail:"):
        notif_id = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            row = conn.execute("SELECT failed_users FROM notifications WHERE id = ?", (notif_id,)).fetchone()
            conn.close()
        if not row or not row["failed_users"]:
            bot.send_message(cid, "✅ No failed users for this broadcast!")
            return
        send_long_message(cid, f"❌ <b>Failed Users List</b>\n\n{row['failed_users']}")

    # --- PAYMENT REQUESTS ---
    elif data.startswith("adm:payreq:"):
        page = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            total = conn.execute("SELECT COUNT(*) FROM payment_requests WHERE status = 'pending'").fetchone()[0]
            rows = conn.execute(
                """
                SELECT pr.*, u.username, u.full_name
                FROM payment_requests pr
                LEFT JOIN users u ON pr.user_id = u.user_id
                WHERE pr.status = 'pending'
                ORDER BY pr.id ASC
                LIMIT 1 OFFSET ?
                """,
                (page,)
            ).fetchall()
            conn.close()

        if total == 0 or not rows:
            bot.send_message(cid, "💳 <b>Payment Requests</b>\n\n✅ No pending payment requests.")
            return

        r = rows[0]
        uname = f"@{r['username']}" if r["username"] else "No Username"
        caption = (
            f"💳 <b>Pending Payment Request ({page + 1}/{total})</b>\n\n"
            f"🆔 <b>Order ID:</b> <code>{esc(r['order_id'])}</code>\n"
            f"👤 <b>User:</b> {esc(r['full_name'] or 'User')} ({esc(uname)})\n"
            f"🔢 <b>User ID:</b> <code>{r['user_id']}</code>\n"
            f"💵 <b>Amount:</b> ₹{fmt_rs(r['amount'])}\n"
            f"🕒 <b>Time:</b> {esc(r['created_at'])}"
        )
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("✅ Approve", callback_data=f"adm:pay_ok:{r['id']}"),
            types.InlineKeyboardButton("❌ Reject", callback_data=f"adm:pay_no:{r['id']}")
        )
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:payreq:{page - 1}"))
        if page + 1 < total:
            nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"adm:payreq:{page + 1}"))
        if nav:
            kb.row(*nav)
        kb.add(types.InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:menu"))

        try:
            bot.send_photo(cid, r["screenshot_file_id"], caption=caption, reply_markup=kb)
        except Exception:
            bot.send_message(cid, caption, reply_markup=kb)

    elif data.startswith("adm:pay_ok:") or data.startswith("adm:pay_no:"):
        action, req_id_str = data.split(":")[1], data.split(":")[2]
        req_id = int(req_id_str)
        approve = action == "pay_ok"

        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            pr = cur.execute("SELECT * FROM payment_requests WHERE id = ?", (req_id,)).fetchone()
            if not pr:
                conn.close()
                bot.answer_callback_query(call.id, "Request not found!", show_alert=True)
                return
            if pr["status"] != "pending":
                conn.close()
                bot.answer_callback_query(call.id, f"Already {pr['status']}!", show_alert=True)
                return

            new_status = "approved" if approve else "rejected"
            cur.execute(
                "UPDATE payment_requests SET status = ?, reviewed_at = ? WHERE id = ?",
                (new_status, now_str(), req_id)
            )
            if approve:
                cur.execute(
                    "UPDATE users SET rs_balance = rs_balance + ? WHERE user_id = ?",
                    (pr["amount"], pr["user_id"])
                )
            conn.commit()
            conn.close()

        bot.answer_callback_query(call.id, f"Payment {new_status}!")
        try:
            bot.edit_message_reply_markup(cid, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(cid, f"{'✅ Approved' if approve else '❌ Rejected'} Order <code>{esc(pr['order_id'])}</code> (₹{fmt_rs(pr['amount'])}).")

        try:
            if approve:
                bot.send_message(
                    pr["user_id"],
                    f"✅ <b>Payment Approved!</b>\n\n"
                    f"🆔 <b>Order ID:</b> <code>{esc(pr['order_id'])}</code>\n"
                    f"💵 <b>Amount Added:</b> ₹{fmt_rs(pr['amount'])} has been credited to your wallet."
                )
            else:
                bot.send_message(
                    pr["user_id"],
                    f"❌ <b>Payment Rejected</b>\n\n"
                    f"🆔 <b>Order ID:</b> <code>{esc(pr['order_id'])}</code>\n"
                    f"💵 <b>Amount:</b> ₹{fmt_rs(pr['amount'])}\n"
                    f"Please contact support {esc(SUPPORT_USERNAME)} if you think this is a mistake."
                )
        except Exception:
            pass

    # --- ADD COUPON CODE ---
    elif data == "adm:addcup":
        clear_state(uid)
        bot.answer_callback_query(call.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("💵 Rs (₹)", callback_data="adm:c_cur:rs"),
            types.InlineKeyboardButton("🪙 Coins", callback_data="adm:c_cur:coin")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        bot.send_message(cid, "🎟 <b>Add Coupon Code</b>\n\nSelect reward currency:", reply_markup=kb)

    elif data.startswith("adm:c_cur:"):
        cur_type = data.split(":")[2]
        bot.answer_callback_query(call.id)
        set_state(uid, "adm_c_code", {"currency": cur_type})
        bot.send_message(cid, f"🎟 Selected: <b>{cur_type.upper()}</b>\n\nEnter the <b>Coupon Code</b> (e.g., <code>SAVE50</code>):")

    # --- MANAGE CODES ---
    elif data.startswith("adm:mngcup:"):
        page = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        show_manage_coupons(cid, page)

    elif data.startswith("adm:c_tog:"):
        cid_num = int(data.split(":")[2])
        with db_lock:
            conn = get_conn()
            conn.execute("UPDATE coupons SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id = ?", (cid_num,))
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "Status updated!")
        show_manage_coupons(cid, 0)

    elif data.startswith("adm:c_del:"):
        cid_num = int(data.split(":")[2])
        with db_lock:
            conn = get_conn()
            conn.execute("DELETE FROM coupon_logs WHERE coupon_id = ?", (cid_num,))
            conn.execute("DELETE FROM coupons WHERE id = ?", (cid_num,))
            conn.commit()
            conn.close()
        bot.answer_callback_query(call.id, "Coupon deleted!")
        show_manage_coupons(cid, 0)

    # --- BALANCE LEADERBOARD ---
    elif data == "adm:ballb":
        bot.answer_callback_query(call.id)
        with db_lock:
            conn = get_conn()
            rows = conn.execute(
                """
                SELECT user_id, username, full_name, coin_balance, rs_balance, total_referrals
                FROM users
                ORDER BY rs_balance DESC, coin_balance DESC
                LIMIT 30
                """
            ).fetchall()
            conn.close()

        if not rows:
            bot.send_message(cid, "💰 <b>Balance Leaderboard</b>\n\nNo users found.")
            return

        lines = ["💰 <b>Balance Leaderboard</b>\n"]
        for idx, r in enumerate(rows, 1):
            uname = f"@{r['username']}" if r["username"] else f"ID:{r['user_id']}"
            lines.append(
                f"{idx}. <b>{esc(uname)}</b>\n"
                f"   🪙 Coins: <b>{r['coin_balance']}</b> | 💵 Rs: <b>₹{fmt_rs(r['rs_balance'])}</b> | 👥 Refs: <b>{r['total_referrals']}</b>"
            )
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        send_long_message(cid, "\n\n".join(lines), reply_markup=kb)

    # --- USERS LIST (10 PER PAGE) ---
    elif data.startswith("adm:users:"):
        page = int(data.split(":")[2])
        bot.answer_callback_query(call.id)
        per_page = 10
        offset = page * per_page
        with db_lock:
            conn = get_conn()
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            rows = conn.execute(
                """
                SELECT user_id, username, full_name, total_referrals, coin_balance, rs_balance, is_banned
                FROM users
                ORDER BY joined_at DESC
                LIMIT ? OFFSET ?
                """,
                (per_page, offset)
            ).fetchall()
            conn.close()

        lines = [f"👥 <b>All Users</b> — Total Users: <b>{total}</b> (Page {page + 1})\n"]
        for idx, r in enumerate(rows, start=offset + 1):
            uname = f"@{r['username']}" if r["username"] else "No Username"
            ban_tag = " 🚫[BANNED]" if r["is_banned"] == 1 else ""
            lines.append(
                f"{idx}. <b>{esc(r['full_name'])}</b> ({esc(uname)}) [<code>{r['user_id']}</code>]{ban_tag}\n"
                f"   👥 Refs: {r['total_referrals']} | 🪙 Coins: {r['coin_balance']} | 💵 Rs: ₹{fmt_rs(r['rs_balance'])}"
            )

        kb = types.InlineKeyboardMarkup()
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:users:{page - 1}"))
        if offset + per_page < total:
            nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"adm:users:{page + 1}"))
        if nav:
            kb.row(*nav)
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
        send_long_message(cid, "\n".join(lines), reply_markup=kb)


def show_admin_product_edit(chat_id, prod_id):
    with db_lock:
        conn = get_conn()
        p = conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone()
        img_cnt = conn.execute("SELECT COUNT(*) FROM product_images WHERE product_id = ?", (prod_id,)).fetchone()[0]
        file_cnt = conn.execute("SELECT COUNT(*) FROM product_files WHERE product_id = ?", (prod_id,)).fetchone()[0]
        conn.close()

    if not p:
        bot.send_message(chat_id, "❌ Product not found.")
        return

    price_str = f"🪙 {int(p['price'])} Coins" if p["prod_type"] == "free" else f"₹{fmt_rs(p['price'])}"
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("📝 Edit Title", callback_data=f"adm:ep_title:{prod_id}"),
        types.InlineKeyboardButton("📄 Edit Desc", callback_data=f"adm:ep_desc:{prod_id}")
    )
    kb.add(
        types.InlineKeyboardButton("💰 Edit Price", callback_data=f"adm:ep_price:{prod_id}"),
        types.InlineKeyboardButton("🖼 Replace Images", callback_data=f"adm:ep_imgs:{prod_id}")
    )
    kb.add(
        types.InlineKeyboardButton("📁 Replace Files", callback_data=f"adm:ep_files:{prod_id}"),
        types.InlineKeyboardButton("🗑 Delete Product", callback_data=f"adm:ep_del:{prod_id}")
    )
    kb.add(types.InlineKeyboardButton("⬅️ Back to Products", callback_data="adm:editprod"))

    bot.send_message(
        chat_id,
        f"✏️ <b>Edit Product #{prod_id}</b>\n\n"
        f"📦 <b>Title:</b> {esc(p['title'])}\n"
        f"🏷 <b>Type:</b> {p['prod_type'].upper()}\n"
        f"💰 <b>Price:</b> {price_str}\n"
        f"📝 <b>Description:</b> {esc(p['description'])}\n"
        f"🖼 <b>Images:</b> {img_cnt} | 📁 <b>Files:</b> {file_cnt}",
        reply_markup=kb
    )


def show_manage_coupons(chat_id, page=0):
    per_page = 5
    offset = page * per_page
    with db_lock:
        conn = get_conn()
        total = conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
        coupons = conn.execute("SELECT * FROM coupons ORDER BY id DESC LIMIT ? OFFSET ?", (per_page, offset)).fetchall()
        stats = {}
        for c in coupons:
            claimed_users = conn.execute(
                "SELECT COUNT(DISTINCT user_id) FROM coupon_logs WHERE coupon_id = ? AND status = 'claimed'",
                (c["id"],)
            ).fetchone()[0]
            tried_users = conn.execute(
                "SELECT COUNT(DISTINCT user_id) FROM coupon_logs WHERE coupon_id = ?",
                (c["id"],)
            ).fetchone()[0]
            stats[c["id"]] = (claimed_users, tried_users)
        conn.close()

    if total == 0:
        bot.send_message(chat_id, "⚙️ <b>Manage Codes</b>\n\nNo coupon codes created yet.")
        return

    lines = [f"⚙️ <b>Manage Coupon Codes</b> (Total: {total})\n"]
    kb = types.InlineKeyboardMarkup(row_width=2)
    for c in coupons:
        claimed_users, tried_users = stats[c["id"]]
        val_str = f"₹{fmt_rs(c['value'])}" if c["currency"] == "rs" else f"{int(c['value'])} Coins"
        status_str = "✅ Active" if c["is_active"] else "⛔ Disabled"
        lines.append(
            f"🎟 <code>{esc(c['code'])}</code> — <b>{val_str}</b> ({status_str})\n"
            f"   👥 Max Allowed: <b>{c['max_uses']}</b>\n"
            f"   ✅ Total Users Claimed: <b>{claimed_users}</b>\n"
            f"   🔎 Total Users Tried to Claim: <b>{tried_users}</b>"
        )
        kb.add(
            types.InlineKeyboardButton(f"Toggle {c['code']}", callback_data=f"adm:c_tog:{c['id']}"),
            types.InlineKeyboardButton(f"🗑 Delete {c['code']}", callback_data=f"adm:c_del:{c['id']}")
        )

    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:mngcup:{page - 1}"))
    if offset + per_page < total:
        nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"adm:mngcup:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="adm:menu"))
    send_long_message(chat_id, "\n\n".join(lines), reply_markup=kb)


def find_user_by_identifier(identifier):
    clean = identifier.strip().lstrip("@")
    with db_lock:
        conn = get_conn()
        if clean.isdigit():
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (int(clean),)).fetchone()
        else:
            row = conn.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (clean,)).fetchone()
        conn.close()
        return row


# ==========================================
# STATEFUL INPUT HANDLERS (TEXT / PHOTO / FILE)
# ==========================================
@bot.message_handler(content_types=["photo"])
def handle_photos(message):
    uid = message.from_user.id
    cid = message.chat.id

    if is_user_banned(uid):
        clear_state(uid)
        send_ban_notice(cid)
        return

    st = get_state(uid)
    if not st:
        return

    step = st["step"]
    file_id = message.photo[-1].file_id

    if step == "user_add_rs_screenshot":
        amount = st["data"]["amount"]
        order_id = st["data"]["order_id"]
        clear_state(uid)

        with db_lock:
            conn = get_conn()
            conn.execute(
                """
                INSERT INTO payment_requests (order_id, user_id, amount, screenshot_file_id, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (order_id, uid, amount, file_id, now_str())
            )
            req_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            conn.close()

        bot.send_message(
            cid,
            f"✅ <b>Payment Request Submitted!</b>\n\n"
            f"🆔 <b>Order ID:</b> <code>{esc(order_id)}</code>\n"
            f"💵 <b>Amount:</b> ₹{fmt_rs(amount)}\n"
            f"⏳ Status: <b>Pending Approval</b>\n\n"
            f"You will be notified once an admin reviews your payment."
        )

        user = get_user(uid)
        uname = f"@{user['username']}" if user and user["username"] else "No Username"
        fname = user["full_name"] if user else "User"
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("✅ Approve", callback_data=f"adm:pay_ok:{req_id}"),
            types.InlineKeyboardButton("❌ Reject", callback_data=f"adm:pay_no:{req_id}")
        )
        for adm_id in get_all_admins():
            try:
                bot.send_photo(
                    adm_id,
                    file_id,
                    caption=(
                        f"🔔 <b>New Payment Request!</b>\n\n"
                        f"🆔 <b>Order ID:</b> <code>{esc(order_id)}</code>\n"
                        f"👤 <b>User:</b> {esc(fname)} ({esc(uname)})\n"
                        f"🔢 <b>User ID:</b> <code>{uid}</code>\n"
                        f"💵 <b>Amount:</b> ₹{fmt_rs(amount)}"
                    ),
                    reply_markup=kb
                )
            except Exception:
                pass

    elif step == "adm_ap_images" and is_admin(uid):
        with state_lock:
            user_states[uid]["data"]["images"].append(file_id)
            count = len(user_states[uid]["data"]["images"])
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton(f"✅ Done Images ({count})", callback_data="adm:ap_img_done"))
        bot.send_message(cid, f"🖼 Image #{count} added! Upload more images or click <b>Done Images</b>.", reply_markup=kb)

    elif step == "adm_ep_imgs" and is_admin(uid):
        with state_lock:
            user_states[uid]["data"]["images"].append(file_id)
            count = len(user_states[uid]["data"]["images"])
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton(f"✅ Save Images ({count})", callback_data="adm:ep_imgs_done"))
        bot.send_message(cid, f"🖼 Image #{count} added! Upload more or click <b>Save Images</b>.", reply_markup=kb)

    elif step == "adm_notif_msg" and is_admin(uid):
        clear_state(uid)
        run_broadcast(cid, photo_id=file_id, caption=message.caption or "")


@bot.message_handler(content_types=["document", "video", "audio"])
def handle_files(message):
    uid = message.from_user.id
    cid = message.chat.id

    if is_user_banned(uid):
        clear_state(uid)
        send_ban_notice(cid)
        return

    st = get_state(uid)
    if not st or not is_admin(uid):
        return

    step = st["step"]
    if step not in ("adm_ap_files", "adm_ep_files"):
        return

    if message.document:
        doc = message.document
        finfo = {
            "file_id": doc.file_id,
            "file_name": doc.file_name or "file",
            "file_size": doc.file_size or 0,
            "file_type": detect_file_type(doc.file_name, doc.mime_type),
            "media_kind": "document"
        }
    elif message.video:
        vid = message.video
        fname = vid.file_name or "video.mp4"
        finfo = {
            "file_id": vid.file_id,
            "file_name": fname,
            "file_size": vid.file_size or 0,
            "file_type": detect_file_type(fname, vid.mime_type),
            "media_kind": "video"
        }
    else:
        aud = message.audio
        fname = aud.file_name or "audio.mp3"
        finfo = {
            "file_id": aud.file_id,
            "file_name": fname,
            "file_size": aud.file_size or 0,
            "file_type": detect_file_type(fname, aud.mime_type),
            "media_kind": "audio"
        }

    with state_lock:
        user_states[uid]["data"]["files"].append(finfo)
        count = len(user_states[uid]["data"]["files"])

    kb = types.InlineKeyboardMarkup()
    if step == "adm_ap_files":
        kb.add(types.InlineKeyboardButton(f"✅ OK (Finish Product) [{count}]", callback_data="adm:ap_file_done"))
    else:
        kb.add(types.InlineKeyboardButton(f"✅ Save Files [{count}]", callback_data="adm:ep_files_done"))

    bot.send_message(
        cid,
        f"📁 Added file #{count}: <b>{esc(finfo['file_name'])}</b> ({fmt_size(finfo['file_size'])})\n"
        f"Upload more files or click the button below.",
        reply_markup=kb
    )


@bot.message_handler(content_types=["text"])
def handle_text_states(message):
    uid = message.from_user.id
    cid = message.chat.id
    text = (message.text or "").strip()
    st = get_state(uid)

    if st and st["step"] == "admin_password":
        try:
            bot.delete_message(cid, message.message_id)
        except Exception:
            pass
        if text == ADMIN_PASSWORD:
            clear_state(uid)
            add_admin(uid)
            bot.send_message(cid, "✅ <b>Admin login successful!</b>")
            show_admin_panel(cid)
        else:
            clear_state(uid)
            bot.send_message(cid, "❌ <b>Wrong password!</b> Access denied.")
        return

    if is_user_banned(uid):
        clear_state(uid)
        send_ban_notice(cid)
        return

    if not st:
        if ensure_verified(message):
            bot.send_message(cid, "Please use the menu buttons below:", reply_markup=main_menu_keyboard())
        return

    step = st["step"]

    # --- USER ADD RS AMOUNT (MIN 10, MAX 999) ---
    if step == "user_add_rs_amount":
        try:
            amount = float(text)
        except ValueError:
            bot.send_message(
                cid,
                f"❌ Invalid amount! Please enter a valid number between <b>₹{MIN_ADD_RS}</b> and <b>₹{MAX_ADD_RS}</b>:"
            )
            return

        if amount < MIN_ADD_RS or amount > MAX_ADD_RS:
            bot.send_message(
                cid,
                f"❌ Amount must be between <b>₹{MIN_ADD_RS}</b> and <b>₹{MAX_ADD_RS}</b>!\n"
                f"Please enter a valid amount:"
            )
            return

        order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
        set_state(uid, "user_add_rs_screenshot", {"amount": amount, "order_id": order_id})

        upi_uri = f"upi://pay?pa={ADMIN_UPI_ID}&pn=FilesStore&am={fmt_rs(amount)}&cu=INR&tn={order_id}"
        qr = qrcode.QRCode(box_size=8, border=2)
        qr.add_data(upi_uri)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        bio = io.BytesIO()
        bio.name = f"{order_id}.png"
        img.save(bio, "PNG")
        bio.seek(0)

        caption = (
            f"💳 <b>Scan & Pay</b>\n\n"
            f"💵 <b>Amount:</b> ₹{fmt_rs(amount)}\n"
            f"🏦 <b>Admin UPI ID:</b> <code>{esc(ADMIN_UPI_ID)}</code>\n"
            f"🆔 <b>Order ID:</b> <code>{esc(order_id)}</code>\n\n"
            f"📸 <b>Please pay the amount and send the payment screenshot (image) here to complete your request.</b>"
        )
        bot.send_photo(cid, bio, caption=caption)
        return

    if step == "user_add_rs_screenshot":
        bot.send_message(cid, "📸 Please send a <b>payment screenshot image</b> (photo), not text.")
        return

    # --- USER REDEEM COUPON ---
    if step == "user_enter_coupon":
        clear_state(uid)
        code = text.upper()
        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            cup = cur.execute("SELECT * FROM coupons WHERE UPPER(code) = ?", (code,)).fetchone()
            if not cup:
                conn.close()
                bot.send_message(cid, "❌ Invalid coupon code!")
                return

            if cup["is_active"] == 0:
                cur.execute(
                    "INSERT INTO coupon_logs (coupon_id, user_id, status, note, created_at) VALUES (?, ?, 'failed', 'disabled', ?)",
                    (cup["id"], uid, now_str())
                )
                conn.commit()
                conn.close()
                bot.send_message(cid, "❌ This coupon code is currently disabled.")
                return

            already = cur.execute(
                "SELECT 1 FROM coupon_logs WHERE coupon_id = ? AND user_id = ? AND status = 'claimed'",
                (cup["id"], uid)
            ).fetchone()
            if already:
                cur.execute(
                    "INSERT INTO coupon_logs (coupon_id, user_id, status, note, created_at) VALUES (?, ?, 'failed', 'already_claimed', ?)",
                    (cup["id"], uid, now_str())
                )
                conn.commit()
                conn.close()
                bot.send_message(cid, "⚠️ You have already claimed this coupon code!")
                return

            if cup["used_count"] >= cup["max_uses"]:
                cur.execute(
                    "INSERT INTO coupon_logs (coupon_id, user_id, status, note, created_at) VALUES (?, ?, 'failed', 'limit_reached', ?)",
                    (cup["id"], uid, now_str())
                )
                conn.commit()
                conn.close()
                bot.send_message(cid, "❌ This coupon code has reached its maximum usage limit!")
                return

            cur.execute("UPDATE coupons SET used_count = used_count + 1 WHERE id = ?", (cup["id"],))
            cur.execute(
                "INSERT INTO coupon_logs (coupon_id, user_id, status, note, created_at) VALUES (?, ?, 'claimed', 'success', ?)",
                (cup["id"], uid, now_str())
            )
            if cup["currency"] == "rs":
                cur.execute(
                    "UPDATE users SET rs_balance = rs_balance + ?, bonus_rs = bonus_rs + ? WHERE user_id = ?",
                    (cup["value"], cup["value"], uid)
                )
                amt_text = f"₹{fmt_rs(cup['value'])}"
            else:
                val_int = int(cup["value"])
                cur.execute(
                    "UPDATE users SET coin_balance = coin_balance + ?, bonus_coins = bonus_coins + ? WHERE user_id = ?",
                    (val_int, val_int, uid)
                )
                amt_text = f"🪙 {val_int} Coins"
            conn.commit()
            conn.close()

        bot.send_message(
            cid,
            f"🎉 <b>Coupon Redeemed Successfully!</b>\n\n"
            f"🎟 <b>Code:</b> <code>{esc(cup['code'])}</code>\n"
            f"💰 <b>Added to Balance:</b> {amt_text} has been added to your wallet!"
        )
        return

    # --- ADMIN FLOWS ---
    if not is_admin(uid):
        clear_state(uid)
        return

    if step == "adm_ban_username":
        clear_state(uid)
        target = find_user_by_identifier(text)
        if not target:
            bot.send_message(cid, "❌ User not found in database! Check the @username or User ID.")
            return
        if is_admin(target["user_id"]):
            bot.send_message(cid, "❌ You cannot ban an Admin account!")
            return
        with db_lock:
            conn = get_conn()
            conn.execute(
                "UPDATE users SET is_banned = 1, ban_reason = 'Banned by Admin' WHERE user_id = ?",
                (target["user_id"],)
            )
            conn.commit()
            conn.close()
        uname = f"@{target['username']}" if target["username"] else f"ID:{target['user_id']}"
        bot.send_message(cid, f"🔨 User <b>{esc(target['full_name'])}</b> ({esc(uname)}) [<code>{target['user_id']}</code>] has been <b>banned</b>!")
        try:
            send_ban_notice(target["user_id"])
        except Exception:
            pass
        show_admin_panel(cid)

    elif step == "adm_unban_username":
        clear_state(uid)
        target = find_user_by_identifier(text)
        if not target:
            bot.send_message(cid, "❌ User not found in database! Check the @username or User ID.")
            return
        with db_lock:
            conn = get_conn()
            conn.execute(
                "UPDATE users SET is_banned = 0, ban_reason = '', fake_referrals = 0 WHERE user_id = ?",
                (target["user_id"],)
            )
            conn.commit()
            conn.close()
        uname = f"@{target['username']}" if target["username"] else f"ID:{target['user_id']}"
        bot.send_message(cid, f"✅ User <b>{esc(target['full_name'])}</b> ({esc(uname)}) [<code>{target['user_id']}</code>] has been <b>unbanned</b>!")
        try:
            bot.send_message(
                target["user_id"],
                "✅ <b>Account Unbanned!</b>\n\nYour account has been unbanned by Admin. Send /start to continue using the bot."
            )
        except Exception:
            pass
        show_admin_panel(cid)

    elif step == "adm_ap_title":
        st["data"]["title"] = text
        set_state(uid, "adm_ap_desc", st["data"])
        bot.send_message(cid, "📄 Enter the <b>Product Description</b>:")

    elif step == "adm_ap_desc":
        st["data"]["description"] = text
        set_state(uid, "adm_ap_price", st["data"])
        unit = "Coins" if st["data"]["prod_type"] == "free" else "Rs (₹)"
        bot.send_message(cid, f"💰 Enter the <b>Product Price</b> in <b>{unit}</b>:")

    elif step == "adm_ap_price":
        try:
            price = float(text)
            if price < 0:
                raise ValueError
            if st["data"]["prod_type"] == "free":
                price = int(price)
        except ValueError:
            bot.send_message(cid, "❌ Invalid price! Enter a valid number:")
            return
        st["data"]["price"] = price
        set_state(uid, "adm_ap_images", st["data"])
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("⏭ Skip / Done Images", callback_data="adm:ap_img_done"))
        bot.send_message(
            cid,
            "🖼 Upload <b>Product Image(s)</b> (you can upload multiple images) or click <b>Skip / Done Images</b>:",
            reply_markup=kb
        )

    elif step == "adm_ep_title":
        prod_id = st["data"]["prod_id"]
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute("UPDATE products SET title = ? WHERE id = ?", (text, prod_id))
            conn.commit()
            conn.close()
        bot.send_message(cid, "✅ Title updated!")
        show_admin_product_edit(cid, prod_id)

    elif step == "adm_ep_desc":
        prod_id = st["data"]["prod_id"]
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute("UPDATE products SET description = ? WHERE id = ?", (text, prod_id))
            conn.commit()
            conn.close()
        bot.send_message(cid, "✅ Description updated!")
        show_admin_product_edit(cid, prod_id)

    elif step == "adm_ep_price":
        prod_id = st["data"]["prod_id"]
        try:
            price = float(text)
            if price < 0:
                raise ValueError
        except ValueError:
            bot.send_message(cid, "❌ Invalid price! Enter a valid number:")
            return
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute("UPDATE products SET price = ? WHERE id = ?", (price, prod_id))
            conn.commit()
            conn.close()
        bot.send_message(cid, "✅ Price updated!")
        show_admin_product_edit(cid, prod_id)

    elif step == "adm_b_uid":
        if not text.isdigit():
            bot.send_message(cid, "❌ Invalid User ID! Enter a numeric User ID:")
            return
        target_uid = int(text)
        target_user = get_user(target_uid)
        if not target_user:
            bot.send_message(cid, "❌ User ID not found in database! Enter a valid User ID:")
            return
        st["data"]["target_uid"] = target_uid
        set_state(uid, "adm_b_amount", st["data"])
        bot.send_message(
            cid,
            f"👤 Found: <b>{esc(target_user['full_name'])}</b>\n\nEnter the <b>{st['data']['currency'].upper()}</b> bonus amount:"
        )

    elif step == "adm_b_amount":
        try:
            amt = float(text)
            if amt <= 0:
                raise ValueError
            if st["data"]["currency"] == "coin":
                amt = int(amt)
        except ValueError:
            bot.send_message(cid, "❌ Invalid amount! Enter a positive number:")
            return

        cur_type = st["data"]["currency"]
        target = st["data"]["target"]
        target_uid = st["data"].get("target_uid")
        clear_state(uid)

        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            if target == "all":
                if cur_type == "rs":
                    cur.execute("UPDATE users SET rs_balance = rs_balance + ?, bonus_rs = bonus_rs + ?", (amt, amt))
                else:
                    cur.execute("UPDATE users SET coin_balance = coin_balance + ?, bonus_coins = bonus_coins + ?", (amt, amt))
                recipients = [r["user_id"] for r in cur.execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()]
            else:
                if cur_type == "rs":
                    cur.execute("UPDATE users SET rs_balance = rs_balance + ?, bonus_rs = bonus_rs + ? WHERE user_id = ?", (amt, amt, target_uid))
                else:
                    cur.execute("UPDATE users SET coin_balance = coin_balance + ?, bonus_coins = bonus_coins + ? WHERE user_id = ?", (amt, amt, target_uid))
                recipients = [target_uid]

            cur.execute(
                "INSERT INTO bonus_history (target_type, target_user_id, currency, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                (target, target_uid, cur_type, amt, now_str())
            )
            conn.commit()
            conn.close()

        amt_str = f"₹{fmt_rs(amt)}" if cur_type == "rs" else f"🪙 {int(amt)} Coins"
        bot.send_message(cid, f"✅ Bonus of <b>{amt_str}</b> sent to <b>{len(recipients)}</b> user(s)!")

        def notify_bonus():
            bmsg = f"🎁 <b>Congratulations!</b>\n\nYou received a bonus of <b>{amt_str}</b> from Admin!"
            for r_uid in recipients:
                try:
                    bot.send_message(r_uid, bmsg)
                    time.sleep(0.05)
                except Exception:
                    pass

        threading.Thread(target=notify_bonus, daemon=True).start()

    elif step == "adm_notif_msg":
        clear_state(uid)
        run_broadcast(cid, text_msg=message.text)

    elif step == "adm_c_code":
        code = text.upper().replace(" ", "")
        if not code:
            bot.send_message(cid, "❌ Enter a valid coupon code:")
            return
        with db_lock:
            conn = get_conn()
            exists = conn.execute("SELECT 1 FROM coupons WHERE UPPER(code) = ?", (code,)).fetchone()
            conn.close()
        if exists:
            bot.send_message(cid, "❌ This coupon code already exists! Enter a different code:")
            return
        st["data"]["code"] = code
        set_state(uid, "adm_c_val", st["data"])
        unit = "Rs (₹)" if st["data"]["currency"] == "rs" else "Coins"
        bot.send_message(cid, f"💰 Enter the reward value in <b>{unit}</b>:")

    elif step == "adm_c_val":
        try:
            val = float(text)
            if val <= 0:
                raise ValueError
            if st["data"]["currency"] == "coin":
                val = int(val)
        except ValueError:
            bot.send_message(cid, "❌ Invalid value! Enter a positive number:")
            return
        st["data"]["value"] = val
        set_state(uid, "adm_c_max", st["data"])
        bot.send_message(cid, "👥 Enter how many users can claim this coupon code (e.g., <code>10</code>):")

    elif step == "adm_c_max":
        try:
            max_uses = int(text)
            if max_uses <= 0:
                raise ValueError
        except ValueError:
            bot.send_message(cid, "❌ Invalid number! Enter a positive integer:")
            return

        cdata = st["data"]
        clear_state(uid)
        with db_lock:
            conn = get_conn()
            conn.execute(
                """
                INSERT INTO coupons (code, currency, value, max_uses, used_count, is_active, created_at)
                VALUES (?, ?, ?, ?, 0, 1, ?)
                """,
                (cdata["code"], cdata["currency"], cdata["value"], max_uses, now_str())
            )
            conn.commit()
            conn.close()

        val_str = f"₹{fmt_rs(cdata['value'])}" if cdata["currency"] == "rs" else f"🪙 {int(cdata['value'])} Coins"
        bot.send_message(
            cid,
            f"✅ <b>Coupon Code Created!</b>\n\n"
            f"🎟 <b>Code:</b> <code>{esc(cdata['code'])}</code>\n"
            f"💰 <b>Value:</b> {val_str}\n"
            f"👥 <b>Max Users:</b> {max_uses}"
        )
        show_admin_panel(cid)


def run_broadcast(admin_chat_id, text_msg=None, photo_id=None, caption=None):
    with db_lock:
        conn = get_conn()
        users = conn.execute("SELECT user_id, username, full_name FROM users WHERE is_banned = 0").fetchall()
        conn.close()

    total_users = len(users)
    bot.send_message(admin_chat_id, f"📢 Broadcasting notification to <b>{total_users}</b> users... Please wait.")

    def worker():
        success = 0
        failed_list = []
        for u in users:
            t_uid = u["user_id"]
            try:
                if photo_id:
                    bot.send_photo(t_uid, photo_id, caption=caption or "")
                else:
                    bot.send_message(t_uid, text_msg or "")
                success += 1
            except Exception:
                uname = f"@{u['username']}" if u["username"] else f"ID:{t_uid}"
                failed_list.append(f"• {esc(u['full_name'])} ({esc(uname)})")
            time.sleep(0.05)

        failed_count = len(failed_list)
        failed_str = "\n".join(failed_list)

        with db_lock:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO notifications (total_users, success_count, failed_count, failed_users, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (total_users, success, failed_count, failed_str, now_str())
            )
            notif_id = cur.lastrowid
            conn.commit()
            conn.close()

        kb = types.InlineKeyboardMarkup()
        if failed_count > 0:
            kb.add(types.InlineKeyboardButton("👁 View Failed Users", callback_data=f"adm:n_fail:{notif_id}"))
        kb.add(types.InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:menu"))

        bot.send_message(
            admin_chat_id,
            f"📢 <b>Notification Broadcast Completed!</b>\n\n"
            f"👥 <b>Total Users:</b> {total_users}\n"
            f"✅ <b>Total Successful:</b> {success}\n"
            f"❌ <b>Total Failed:</b> {failed_count}",
            reply_markup=kb
        )

    threading.Thread(target=worker, daemon=True).start()


# ==========================================
# ENTRY POINT
# ==========================================
if __name__ == "__main__":
    init_db()
    threading.Thread(target=start_health_server, daemon=True).start()

    try:
        BOT_INFO = bot.get_me()
        logger.info(f"Starting {BOT_NAME} (@{BOT_INFO.username})...")
    except Exception as e:
        logger.error(f"Could not fetch bot info (check BOT_TOKEN): {e}")

    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)
        except Exception as e:
            logger.error(f"Polling error: {e}")
            time.sleep(5)
