import asyncio
import html
import io
import os
import random
import ssl
import time
import urllib.parse
from datetime import datetime, timezone

import asyncpg
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from PIL import Image, ImageDraw, ImageFont


def log(msg: str):
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def parse_env_int(name: str, default: int, min_val: int | None = None) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        val = default
    else:
        try:
            val = int(raw)
        except ValueError:
            try:
                val = int(float(raw))
            except ValueError:
                val = default
    if min_val is not None and val < min_val:
        return min_val
    return val


BOT_TOKEN = (os.getenv("8384962138:AAECpjCMY3sxG9JVThMo8Px_Ge3jMFcuuUU") or "").strip()
DATABASE_URL = (os.getenv("postgresql://neondb_owner:npg_U7CBew3HXQoi@ep-blue-wildflower-bb3m8gdc-pooler.c-15.us-east-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require") or "").strip()
AD_SHORTLINK = (
    os.getenv("AD_SHORTLINK") or "https://asiafilm.org/4/39c5c4ceb09893fc453f45f4f0f14bb1"
).strip()
NETLIFY_PORTAL_URL = (
    os.getenv("NETLIFY_PORTAL_URL") or "https://steady-semifreddo-ca89e8.netlify.app/"
).strip()

ADMIN_ID = parse_env_int("ADMIN_ID", 0, min_val=0)
CAPTCHA_REWARD = parse_env_int("CAPTCHA_REWARD", 20, min_val=1)
AD_REWARD = parse_env_int("AD_REWARD", 40, min_val=1)
AD_DAILY_LIMIT = parse_env_int("AD_DAILY_LIMIT", 10, min_val=1)
REFERRAL_BONUS = parse_env_int("REFERRAL_BONUS", 100, min_val=0)
PTS_PER_PESO = parse_env_int("PTS_PER_PESO", 200, min_val=1)
MIN_WITHDRAW_PTS = parse_env_int("MIN_WITHDRAW_PTS", 5000, min_val=1)
MIN_WITHDRAW_REFERRALS = parse_env_int("MIN_WITHDRAW_REFERRALS", 3, min_val=0)

if not BOT_TOKEN or not DATABASE_URL:
    log("FATAL: BOT_TOKEN and DATABASE_URL must be set in Environment Variables!")
    raise ValueError("BOT_TOKEN and DATABASE_URL must be set in Environment Variables!")

dp = Dispatcher(storage=MemoryStorage())
db_pool: asyncpg.Pool | None = None

active_captchas: dict[int, dict] = {}
pending_ad_sessions: dict[int, float] = {}
user_cooldowns: dict[int, float] = {}


class WithdrawStates(StatesGroup):
    choosing_method = State()
    choosing_tier = State()
    entering_details = State()


class RedeemStates(StatesGroup):
    waiting_code = State()


async def init_db(retries: int = 5):
    global db_pool
    log("Connecting to PostgreSQL database...")
    ssl_ctx = ssl.create_default_context()

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            db_pool = await asyncpg.create_pool(
                DATABASE_URL,
                min_size=1,
                max_size=5,
                statement_cache_size=0,
                ssl=ssl_ctx,
                command_timeout=15,
            )
            break
        except Exception as exc:
            last_err = exc
            log(f"DB connection attempt {attempt}/{retries} failed: {exc}")
            if attempt < retries:
                await asyncio.sleep(2 * attempt)
    else:
        raise RuntimeError(f"Unable to connect to PostgreSQL after {retries} attempts: {last_err}")

    log("PostgreSQL pool created. Running schema migrations...")
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance BIGINT DEFAULT 0,
                solved_count INT DEFAULT 0,
                referrals INT DEFAULT 0,
                referred_by BIGINT,
                last_daily BIGINT DEFAULT 0,
                daily_streak INT DEFAULT 0,
                last_spin BIGINT DEFAULT 0,
                ads_today INT DEFAULT 0,
                ads_date TEXT DEFAULT '',
                is_banned BOOLEAN DEFAULT FALSE
            )
        """)
        migrations = [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_streak INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_spin BIGINT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS ads_today INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS ads_date TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ALTER COLUMN user_id TYPE BIGINT",
            "ALTER TABLE users ALTER COLUMN balance TYPE BIGINT",
            "ALTER TABLE users ALTER COLUMN referred_by TYPE BIGINT",
        ]
        for stmt in migrations:
            try:
                await conn.execute(stmt)
            except Exception as exc:
                log(f"Migration notice ({stmt}): {exc}")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                method TEXT DEFAULT 'GCash',
                amount BIGINT,
                wallet TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        for stmt in [
            "ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS method TEXT DEFAULT 'GCash'",
            "ALTER TABLE withdrawals ALTER COLUMN user_id TYPE BIGINT",
            "ALTER TABLE withdrawals ALTER COLUMN amount TYPE BIGINT",
        ]:
            try:
                await conn.execute(stmt)
            except Exception as exc:
                log(f"Withdrawals migration notice ({stmt}): {exc}")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                points BIGINT,
                max_uses INT,
                used_count INT DEFAULT 0
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_claims (
                user_id BIGINT,
                code TEXT,
                PRIMARY KEY (user_id, code)
            )
        """)
    log("Database initialization complete.")


def pts_to_php(pts: int) -> str:
    return f"₱{(pts / PTS_PER_PESO):,.2f}"


def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎯 Solve Captcha"), KeyboardButton(text="📺 Watch Ads")],
            [KeyboardButton(text="🎁 Daily Bonus"), KeyboardButton(text="🎰 Lucky Spin")],
            [KeyboardButton(text="💰 My Wallet"), KeyboardButton(text="👥 Invite Friends")],
            [KeyboardButton(text="🎟️ Redeem Code"), KeyboardButton(text="💸 Withdraw")],
            [KeyboardButton(text="🏆 Leaderboard")],
        ],
        resize_keyboard=True,
    )


def build_share_url(ref_link: str, share_text: str) -> str:
    q = urllib.parse.urlencode({"url": ref_link, "text": share_text})
    return f"https://t.me/share/url?{q}"


def generate_captcha_image() -> tuple[str, BufferedInputFile]:
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(random.choices(chars, k=4))
    width, height = 220, 72
    img = Image.new("RGB", (width, height), color=(18, 22, 33))
    draw = ImageDraw.Draw(img)

    for _ in range(7):
        x1, y1 = random.randint(0, width), random.randint(0, height)
        x2, y2 = random.randint(0, width), random.randint(0, height)
        color = (random.randint(60, 140), random.randint(60, 140), random.randint(80, 180))
        draw.line([(x1, y1), (x2, y2)], fill=color, width=2)

    font = None
    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    for path in font_candidates:
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, 36)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()

    colors = [
        (255, 200, 87),
        (86, 204, 242),
        (111, 207, 151),
        (242, 153, 74),
        (235, 87, 87),
    ]
    for i, ch in enumerate(code):
        x = 26 + i * 44 + random.randint(-4, 4)
        y = 14 + random.randint(-5, 5)
        draw.text((x, y), ch, fill=random.choice(colors), font=font)

    for _ in range(90):
        dx, dy = random.randint(0, width - 1), random.randint(0, height - 1)
        draw.point((dx, dy), fill=(150, 160, 180))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False)
    buf.seek(0)
    return code, BufferedInputFile(buf.read(), filename="captcha.png")


async def get_or_create_user(user: types.User, ref_id: int | None = None):
    raw_name = user.username or user.full_name or f"User_{user.id}"
    username = raw_name[:64]
    async with db_pool.acquire() as conn:
        existing = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user.id)
        if existing:
            await conn.execute("UPDATE users SET username = $1 WHERE user_id = $2", username, user.id)
            return existing, False

        valid_ref = None
        if ref_id and ref_id != user.id:
            ref_row = await conn.fetchrow("SELECT user_id, is_banned FROM users WHERE user_id = $1", ref_id)
            if ref_row and not ref_row["is_banned"]:
                valid_ref = ref_id

        await conn.execute(
            "INSERT INTO users (user_id, username, referred_by) VALUES ($1, $2, $3) ON CONFLICT (user_id) DO NOTHING",
            user.id,
            username,
            valid_ref,
        )
        if valid_ref:
            await conn.execute(
                "UPDATE users SET balance = balance + $1, referrals = referrals + 1 WHERE user_id = $2",
                REFERRAL_BONUS,
                valid_ref,
            )
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user.id)
        return row, bool(valid_ref)


async def is_banned(user_id: int) -> bool:
    async with db_pool.acquire() as conn:
        return bool(await conn.fetchval("SELECT is_banned FROM users WHERE user_id = $1", user_id))


@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext, bot: Bot):
    log(f"/start received from user_id={message.from_user.id}")
    await state.clear()
    args = (message.text or "").split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""

    if payload == "adverify":
        user_id = message.from_user.id
        if await is_banned(user_id):
            await message.answer("🚫 Your account has been suspended.")
            return

        started_at = pending_ad_sessions.pop(user_id, None)
        if not started_at:
            await message.answer(
                "⚠️ <b>No active ad session found.</b>\n\nTap <b>📺 Watch Ads</b> first and complete the sponsor timer before claiming.",
                reply_markup=main_menu_keyboard(),
            )
            return

        elapsed = time.time() - started_at
        if elapsed < 12:
            await message.answer(
                f"⏳ <b>Too fast!</b> Please stay on the sponsor page for the full 15 seconds ({int(elapsed)}s elapsed).",
                reply_markup=main_menu_keyboard(),
            )
            return

        today = today_str()
        async with db_pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT balance, ads_today, ads_date, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                if not row or row["is_banned"]:
                    await message.answer("🚫 Your account has been suspended.")
                    return
                ads_count = row["ads_today"] if row["ads_date"] == today else 0
                if ads_count >= AD_DAILY_LIMIT:
                    await message.answer("🛑 You have reached your daily ad limit. Come back tomorrow!")
                    return

                new_bal = await conn.fetchval(
                    "UPDATE users SET balance = balance + $1, ads_today = $2, ads_date = $3 WHERE user_id = $4 RETURNING balance",
                    AD_REWARD,
                    ads_count + 1,
                    today,
                    user_id,
                )

        await message.answer(
            f"✅ Ad Verified! +{AD_REWARD} pts added!\n\n"
            f"💰 New Balance: {new_bal:,} pts ({pts_to_php(new_bal)})\n"
            f"📺 Ads Today: {ads_count + 1}/{AD_DAILY_LIMIT}",
            reply_markup=main_menu_keyboard(),
        )
        return

    ref_id = int(payload) if payload.isdigit() else None
    user_row, credited_ref = await get_or_create_user(message.from_user, ref_id)
    if user_row and user_row["is_banned"]:
        await message.answer("🚫 Your account has been suspended.")
        return

    if credited_ref and ref_id:
        try:
            await bot.send_message(
                ref_id,
                f"🎉 New Referral! Someone joined using your link.\n💰 You earned +{REFERRAL_BONUS} pts!",
            )
        except Exception:
            pass

    bal = user_row["balance"] if user_row else 0
    portal_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🌍 Open Web Portal", url=NETLIFY_PORTAL_URL)],
            [InlineKeyboardButton(text="🌐 Sponsor Smartlink", url=AD_SHORTLINK)],
        ]
    )
    await message.answer(
        f"👋 Welcome to Guess2Earn, {html.escape(message.from_user.first_name)}!\n\n"
        f"Solve captchas, watch sponsored ads, and spin daily to earn points convertible to GCash, Maya, or Bank Transfer!\n\n"
        f"💰 Balance: {bal:,} pts ({pts_to_php(bal)})\n"
        f"💱 Rate: 1,000 pts = {pts_to_php(1000)}\n\n"
        f"Choose an option below to start earning:",
        reply_markup=main_menu_keyboard(),
    )
    await message.answer("🔗 Quick Links:", reply_markup=portal_kb)


@dp.message(F.text == "🎯 Solve Captcha")
async def start_captcha(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    if await is_banned(user_id):
        await message.answer("🚫 Your account has been suspended.")
        return

    await get_or_create_user(message.from_user)
    code, photo = generate_captcha_image()
    sent = await message.answer_photo(
        photo=photo,
        caption=f"🎯 Type the 4-character code shown above\n🎁 Reward: +{CAPTCHA_REWARD} pts per correct code",
    )
    active_captchas[user_id] = {"code": code, "msg_id": sent.message_id, "chat_id": sent.chat.id}


@dp.message(F.text == "📺 Watch Ads")
async def watch_ads(message: types.Message, state: FSMContext, bot: Bot):
    await state.clear()
    user_id = message.from_user.id
    if await is_banned(user_id):
        await message.answer("🚫 Your account has been suspended.")
        return

    if not AD_SHORTLINK:
        await message.answer("⚠️ Sponsored ads are currently being configured by the admin.")
        return

    today = today_str()
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT ads_today, ads_date FROM users WHERE user_id = $1", user_id)
        ads_count = row["ads_today"] if row and row["ads_date"] == today else 0
        if ads_count >= AD_DAILY_LIMIT:
            await message.answer(f"🛑 Daily Ad Limit Reached ({AD_DAILY_LIMIT}/{AD_DAILY_LIMIT})\n\nCome back tomorrow!")
            return

    pending_ad_sessions[user_id] = time.time()
    me = await bot.get_me()
    claim_link = f"https://t.me/{me.username}?start=adverify"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🌐 Watch Ad & Earn +{AD_REWARD} pts", url=AD_SHORTLINK)],
            [InlineKeyboardButton(text="🌍 Open Web Portal", url=NETLIFY_PORTAL_URL)],
            [InlineKeyboardButton(text="✅ Claim Reward (After 15s)", url=claim_link)],
        ]
    )
    await message.answer(
        f"📺 Sponsored Ad Task ({ads_count}/{AD_DAILY_LIMIT} today)\n\n"
        f"1. Tap <b>Watch Ad</b> or <b>Open Web Portal</b> below.\n"
        f"2. Wait out at least a 12–15 second timer.\n"
        f"3. Tap <b>Claim Reward</b> to receive +{AD_REWARD} pts automatically!",
        reply_markup=kb,
    )


@dp.message(F.text == "🎁 Daily Bonus")
async def daily_bonus(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    if await is_banned(user_id):
        return

    now = int(time.time())
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT last_daily, daily_streak, balance, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                user_id,
            )
            if not row:
                await get_or_create_user(message.from_user)
                row = await conn.fetchrow(
                    "SELECT last_daily, daily_streak, balance, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
            if not row or row["is_banned"]:
                return

            elapsed = now - (row["last_daily"] or 0)
            if elapsed < 86400:
                rem = 86400 - elapsed
                hrs, mins = divmod(rem // 60, 60)
                await message.answer(
                    f"⏳ Daily Bonus Already Claimed!\n\n"
                    f"🔥 Current Streak: Day {row['daily_streak']}\n"
                    f"🕒 Next claim available in {hrs}h {mins}m."
                )
                return

            streak = min(7, (row["daily_streak"] + 1) if elapsed < 172800 else 1)
            reward = 50 + (streak - 1) * 25
            new_bal = await conn.fetchval(
                "UPDATE users SET balance = balance + $1, last_daily = $2, daily_streak = $3 WHERE user_id = $4 RETURNING balance",
                reward,
                now,
                streak,
                user_id,
            )

    await message.answer(
        f"🎁 Daily Streak Bonus Claimed!\n\n"
        f"🔥 Streak: Day {streak} / 7\n"
        f"✨ Reward: +{reward} pts\n"
        f"💰 New Balance: {new_bal:,} pts ({pts_to_php(new_bal)})"
    )


@dp.message(F.text == "🎰 Lucky Spin")
async def lucky_spin(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    if await is_banned(user_id):
        return

    now = int(time.time())
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT last_spin, balance, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                user_id,
            )
            if not row:
                await get_or_create_user(message.from_user)
                row = await conn.fetchrow(
                    "SELECT last_spin, balance, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
            if not row or row["is_banned"]:
                return

            elapsed = now - (row["last_spin"] or 0)
            if elapsed < 86400:
                rem = 86400 - elapsed
                hrs, mins = divmod(rem // 60, 60)
                await message.answer(f"🎰 No Spins Left Today!\n\nCome back in {hrs}h {mins}m for your next spin.")
                return

            prizes = [10, 25, 50, 100, 250]
            won = random.choice(prizes)
            new_bal = await conn.fetchval(
                "UPDATE users SET balance = balance + $1, last_spin = $2 WHERE user_id = $3 RETURNING balance",
                won,
                now,
                user_id,
            )

    jackpot_tag = " 🎉 JACKPOT!" if won == 250 else ""
    await message.answer(
        f"🎰 Lucky Spin Result:{jackpot_tag}\n\n"
        f"🏆 You won: +{won} pts!\n"
        f"💰 New Balance: {new_bal:,} pts ({pts_to_php(new_bal)})"
    )


@dp.message(F.text == "💰 My Wallet")
async def my_wallet(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    row, _ = await get_or_create_user(message.from_user)
    bal = row["balance"]
    await message.answer(
        f"💰 Your Wallet\n\n"
        f"👤 User ID: {user_id}\n"
        f"🪙 Points Balance: {bal:,} pts\n"
        f"💵 Estimated Value: {pts_to_php(bal)}\n"
        f"🎯 Captchas Solved: {row['solved_count']:,}\n"
        f"👥 Total Invites: {row['referrals']}\n\n"
        f"💱 Conversion Rate: 1,000 pts = {pts_to_php(1000)}\n"
        f"🏦 Minimum Cashout: {MIN_WITHDRAW_PTS:,} pts ({pts_to_php(MIN_WITHDRAW_PTS)})"
    )


@dp.message(F.text == "👥 Invite Friends")
async def invite_friends(message: types.Message, state: FSMContext, bot: Bot):
    await state.clear()
    user_id = message.from_user.id
    row, _ = await get_or_create_user(message.from_user)
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start={user_id}"

    share_text = f"Earn GCash & Maya rewards by solving easy captchas! Join here: {ref_link}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Share Invite Link", url=build_share_url(ref_link, share_text))],
            [InlineKeyboardButton(text="🌍 Open Web Portal", url=NETLIFY_PORTAL_URL)],
        ]
    )
    await message.answer(
        f"👥 <b>Invite Friends & Earn +{REFERRAL_BONUS} pts!</b>\n\n"
        f"Share your personal referral link below. You get <b>+{REFERRAL_BONUS} pts</b> for every friend who starts the bot!\n\n"
        f"🔗 <b>Your Link:</b>\n<code>{ref_link}</code>\n\n"
        f"📊 <b>Total Invited:</b> {row['referrals']} friends",
        reply_markup=kb,
    )


@dp.message(F.text == "🎟️ Redeem Code")
async def prompt_redeem(message: types.Message, state: FSMContext):
    if await is_banned(message.from_user.id):
        return
    await state.set_state(RedeemStates.waiting_code)
    await message.answer("🎟️ <b>Enter your Promo / Gift Code below:</b>")


@dp.message(Command("redeem"))
async def cmd_redeem(message: types.Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await state.set_state(RedeemStates.waiting_code)
        await message.answer("🎟️ <b>Enter your Promo / Gift Code below:</b>")
        return
    await process_promo_code(message, parts[1].strip().upper())


@dp.message(RedeemStates.waiting_code)
async def state_redeem_input(message: types.Message, state: FSMContext):
    await state.clear()
    if not message.text:
        return
    await process_promo_code(message, message.text.strip().upper())


async def process_promo_code(message: types.Message, code: str):
    user_id = message.from_user.id
    if await is_banned(user_id):
        await message.answer("🚫 Your account has been suspended.")
        return

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            promo = await conn.fetchrow("SELECT * FROM promo_codes WHERE code = $1 FOR UPDATE", code)
            if not promo:
                await message.answer("❌ <b>Invalid promo code.</b>")
                return
            if promo["used_count"] >= promo["max_uses"]:
                await message.answer("⚠️ <b>This promo code has reached its maximum claims.</b>")
                return

            already = await conn.fetchval(
                "SELECT 1 FROM promo_claims WHERE user_id = $1 AND code = $2",
                user_id,
                code,
            )
            if already:
                await message.answer("⚠️ <b>You have already claimed this promo code!</b>")
                return

            await conn.execute(
                "INSERT INTO promo_claims (user_id, code) VALUES ($1, $2)",
                user_id,
                code,
            )
            await conn.execute(
                "UPDATE promo_codes SET used_count = used_count + 1 WHERE code = $1",
                code,
            )
            new_bal = await conn.fetchval(
                "UPDATE users SET balance = balance + $1 WHERE user_id = $2 RETURNING balance",
                promo["points"],
                user_id,
            )

    await message.answer(
        f"🎉 <b>Promo Code Redeemed!</b>\n\n"
        f"➕ Bonus: <b>+{promo['points']:,} pts</b>\n"
        f"💰 New Balance: <b>{new_bal:,} pts</b> ({pts_to_php(new_bal)})"
    )


@dp.message(F.text == "💸 Withdraw")
async def start_withdraw(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    if await is_banned(user_id):
        await message.answer("🚫 Your account has been suspended.")
        return

    row, _ = await get_or_create_user(message.from_user)
    bal = row["balance"]

    if bal < MIN_WITHDRAW_PTS:
        await message.answer(
            f"⚠️ <b>Insufficient Balance for Cashout</b>\n\n"
            f"💰 Your Balance: <b>{bal:,} pts</b> ({pts_to_php(bal)})\n"
            f"🏦 Minimum Cashout: <b>{MIN_WITHDRAW_PTS:,} pts</b> ({pts_to_php(MIN_WITHDRAW_PTS)})\n\n"
            f"Keep solving captchas or watching ads to reach the minimum!"
        )
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💙 GCash", callback_data="wd_method:GCash"),
                InlineKeyboardButton(text="💚 Maya", callback_data="wd_method:Maya"),
            ],
            [InlineKeyboardButton(text="🏦 Bank Transfer", callback_data="wd_method:Bank Transfer")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data="wd_cancel")],
        ]
    )
    await state.set_state(WithdrawStates.choosing_method)
    await message.answer(
        f"💸 <b>Cashout Request</b>\n\n"
        f"💰 Available Balance: <b>{bal:,} pts</b> (<b>{pts_to_php(bal)}</b>)\n\n"
        f"Step 1 of 3 — Select your preferred <b>Payout Method</b>:",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "wd_cancel")
async def wd_cancel(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Withdrawal cancelled.")
    await callback.answer()


@dp.callback_query(WithdrawStates.choosing_method, F.data.startswith("wd_method:"))
async def wd_choose_method(callback: types.CallbackQuery, state: FSMContext):
    method = callback.data.split(":", 1)[1]
    await state.update_data(method=method)

    user_id = callback.from_user.id
    async with db_pool.acquire() as conn:
        bal = await conn.fetchval("SELECT balance FROM users WHERE user_id = $1", user_id) or 0

    tiers = [
        ("₱25.00 (5,000 pts)", 5000),
        ("₱50.00 (10,000 pts)", 10000),
        ("₱100.00 (20,000 pts)", 20000),
    ]
    buttons = []
    for label, pts in tiers:
        if bal >= pts:
            buttons.append([InlineKeyboardButton(text=f"💵 {label}", callback_data=f"wd_amt:{pts}")])

    if bal >= MIN_WITHDRAW_PTS:
        buttons.append([InlineKeyboardButton(text=f"💰 Withdraw All ({pts_to_php(bal)})", callback_data=f"wd_amt:{bal}")])
    buttons.append([InlineKeyboardButton(text="❌ Cancel", callback_data="wd_cancel")])

    await state.set_state(WithdrawStates.choosing_tier)
    await callback.message.edit_text(
        f"💸 <b>Cashout via {html.escape(method)}</b>\n\n"
        f"💰 Available: <b>{bal:,} pts</b> ({pts_to_php(bal)})\n\n"
        f"Step 2 of 3 — Select the <b>Amount</b> to withdraw:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


@dp.callback_query(WithdrawStates.choosing_tier, F.data.startswith("wd_amt:"))
async def wd_choose_amount(callback: types.CallbackQuery, state: FSMContext):
    pts = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    method = data.get("method", "GCash")

    if pts < MIN_WITHDRAW_PTS:
        await callback.answer(f"Minimum cashout is {MIN_WITHDRAW_PTS:,} pts.", show_alert=True)
        return

    await state.update_data(amount_pts=pts)
    await state.set_state(WithdrawStates.entering_details)

    if method == "Bank Transfer":
        example = "<code>BDO | 001234567890 | Juan Dela Cruz</code>"
        prompt = "Bank Name, Account Number, and Account Name"
    else:
        example = "<code>09171234567 | Juan Dela Cruz</code>"
        prompt = f"{html.escape(method)} Number and Account Name"

    await callback.message.edit_text(
        f"💸 <b>Cashout Details ({html.escape(method)})</b>\n"
        f"💵 Amount: <b>{pts:,} pts ({pts_to_php(pts)})</b>\n\n"
        f"Step 3 of 3 — Reply in this chat with your <b>{prompt}</b>:\n\n"
        f"📝 <b>Format Example:</b>\n{example}"
    )
    await callback.answer()


@dp.message(WithdrawStates.entering_details)
async def wd_submit_details(message: types.Message, state: FSMContext, bot: Bot):
    if not message.text:
        return

    details = message.text.strip()
    if len(details) > 160:
        await message.answer("⚠️ Account details too long (max 160 characters). Please try again.")
        return

    data = await state.get_data()
    method = data.get("method", "GCash")
    pts = int(data.get("amount_pts", MIN_WITHDRAW_PTS))
    await state.clear()

    user_id = message.from_user.id
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance, referrals, username, is_banned FROM users WHERE user_id = $1 FOR UPDATE",
                user_id,
            )
            if not row or row["is_banned"]:
                await message.answer("🚫 Your account has been suspended.")
                return

            if row["balance"] < pts:
                await message.answer("⚠️ Insufficient balance. Please try again.")
                return

            referrals = row["referrals"] or 0
            if referrals < MIN_WITHDRAW_REFERRALS:
                me = await bot.get_me()
                ref_link = f"https://t.me/{me.username}?start={user_id}"
                needed = MIN_WITHDRAW_REFERRALS - referrals
                share_text = f"Earn GCash & Maya rewards by solving easy captchas! Join here: {ref_link}"
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="📤 Share Invite Link",
                                url=build_share_url(ref_link, share_text),
                            )
                        ]
                    ]
                )
                await message.answer(
                    f"⚠️ <b>Payout Security Verification Required</b>\n\n"
                    f"To unlock your <b>{pts_to_php(pts)} ({html.escape(method)})</b> cashout and prevent automated bot abuse, "
                    f"you must invite at least <b>{MIN_WITHDRAW_REFERRALS} friends</b> first.\n\n"
                    f"👥 <b>Your Invites:</b> {referrals} / {MIN_WITHDRAW_REFERRALS} (<b>{needed} more needed</b>)\n"
                    f"💰 <i>Your {pts:,} pts balance is safe and was not deducted.</i>\n\n"
                    f"🔗 <b>Share your invite link now:</b>\n<code>{ref_link}</code>",
                    reply_markup=kb,
                )
                return

            new_bal = await conn.fetchval(
                "UPDATE users SET balance = balance - $1 WHERE user_id = $2 RETURNING balance",
                pts,
                user_id,
            )
            req_id = await conn.fetchval(
                "INSERT INTO withdrawals (user_id, method, amount, wallet) VALUES ($1, $2, $3, $4) RETURNING id",
                user_id,
                method,
                pts,
                details,
            )

    await message.answer(
        f"✅ Withdrawal Request Submitted!\n\n"
        f"🆔 Request ID: #{req_id}\n"
        f"💳 Method: {html.escape(method)}\n"
        f"💵 Amount: {pts:,} pts ({pts_to_php(pts)})\n"
        f"📋 Account: {html.escape(details)}\n"
        f"💰 Remaining Balance: {new_bal:,} pts\n\n"
        f"⏳ Your payout is now pending review and will be sent shortly."
    )
    if ADMIN_ID:
        try:
            uname = f"@{row['username']}" if row["username"] else str(user_id)
            await bot.send_message(
                ADMIN_ID,
                f"🚨 New Withdrawal Request #{req_id}\n\n"
                f"👤 User: {html.escape(uname)} ({user_id})\n"
                f"👥 Referrals: {referrals}\n"
                f"💳 Method: {html.escape(method)}\n"
                f"💵 Amount: {pts:,} pts ({pts_to_php(pts)})\n"
                f"📋 Details: {html.escape(details)}\n\n"
                f"✅ Approve: /approve {req_id}\n"
                f"❌ Reject: /reject {req_id} Invalid details",
            )
        except Exception:
            pass


@dp.message(F.text == "🏆 Leaderboard")
async def leaderboard(message: types.Message, state: FSMContext):
    await state.clear()
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT username, balance, referrals FROM users WHERE is_banned = FALSE ORDER BY balance DESC LIMIT 10"
        )
    if not rows:
        await message.answer("🏆 No earners on the leaderboard yet!")
        return
    lines = ["🏆 Top 10 Earners Leaderboard\n"]
    medals = ["🥇", "🥈", "🥉"]
    for idx, r in enumerate(rows):
        prefix = medals[idx] if idx < 3 else f"{idx + 1}."
        name = html.escape(r["username"] or "Earner")
        lines.append(f"{prefix} {name} — {r['balance']:,} pts ({pts_to_php(r['balance'])})")
    await message.answer("\n".join(lines))


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


@dp.message(Command("admin"))
async def cmd_admin(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "🛠️ Admin Control Panel\n\n"
        "💸 Payouts:\n"
        "• /pending — View pending cashouts\n"
        "• /approve <id> — Mark payout as paid\n"
        "• /reject <id> <reason> — Cancel & refund points\n\n"
        "👤 Users & Balance:\n"
        "• /addbal <user_id> <pts>\n"
        "• /subbal <user_id> <pts>\n"
        "• /userinfo <user_id>\n"
        "• /ban <user_id> | /unban <user_id>\n\n"
        "📣 Growth & Messaging:\n"
        "• /newcode <CODE> <pts> <uses>\n"
        "• /msg <user_id> <text> — DM a user\n"
        "• Reply to any message with /broadcast\n"
        "• /stats — View live bot metrics"
    )


@dp.message(Command("pending"))
async def cmd_pending(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM withdrawals WHERE status = 'pending' ORDER BY id ASC LIMIT 20")
    if not rows:
        await message.answer("✅ No pending withdrawal requests.")
        return
    lines = ["⏳ Pending Withdrawals:\n"]
    for r in rows:
        lines.append(
            f"🆔 #{r['id']} | User: {r['user_id']}\n"
            f"💳 {html.escape(r['method'] or 'GCash')} — {r['amount']:,} pts ({pts_to_php(r['amount'])})\n"
            f"📋 {html.escape(r['wallet'] or '')}\n"
            f"👉 /approve {r['id']} | /reject {r['id']} reason\n"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("approve"))
async def cmd_approve(message: types.Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Usage: /approve <request_id> (e.g., /approve 1)")
        return
    req_id = int(parts[1])
    if req_id > 2_000_000_000:
        await message.answer("⚠️ Enter the short Request #ID (from /pending), not the User ID.")
        return
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM withdrawals WHERE id = $1", req_id)
        if not row:
            await message.answer(f"❌ Withdrawal #{req_id} not found.")
            return
        if row["status"] != "pending":
            await message.answer(f"⚠️ Withdrawal #{req_id} is already {row['status']}.")
            return
        await conn.execute("UPDATE withdrawals SET status = 'approved' WHERE id = $1", req_id)

    await message.answer(f"✅ Withdrawal #{req_id} marked as APPROVED!")
    try:
        await bot.send_message(
            row["user_id"],
            f"🎉 Payout Completed!\n\n"
            f"Your withdrawal request #{req_id} for {pts_to_php(row['amount'])} ({html.escape(row['method'] or 'GCash')}) "
            f"has been sent to:\n{html.escape(row['wallet'] or '')}",
        )
    except Exception:
        pass


@dp.message(Command("reject"))
async def cmd_reject(message: types.Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Usage: /reject <request_id> <reason>")
        return
    req_id = int(parts[1])
    reason = parts[2] if len(parts) > 2 else "Invalid payout details"
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM withdrawals WHERE id = $1 FOR UPDATE", req_id)
            if not row or row["status"] != "pending":
                await message.answer("❌ Pending withdrawal not found.")
                return
            await conn.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = $1", req_id)
            await conn.execute(
                "UPDATE users SET balance = balance + $1 WHERE user_id = $2",
                row["amount"],
                row["user_id"],
            )

    await message.answer(f"❌ Withdrawal #{req_id} rejected and {row['amount']:,} pts refunded.")
    try:
        await bot.send_message(
            row["user_id"],
            f"❌ Withdrawal Request #{req_id} Rejected\n\n"
            f"📝 Reason: {html.escape(reason)}\n"
            f"💰 Your {row['amount']:,} pts have been refunded to your wallet.",
        )
    except Exception:
        pass


@dp.message(Command("addbal"))
async def cmd_addbal(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Usage: /addbal <user_id> <points>")
        return
    uid, amt = int(parts[1]), int(parts[2])
    async with db_pool.acquire() as conn:
        new_bal = await conn.fetchval(
            "UPDATE users SET balance = balance + $1 WHERE user_id = $2 RETURNING balance",
            amt,
            uid,
        )
    if new_bal is None:
        await message.answer("❌ User ID not found.")
        return
    await message.answer(f"✅ Added +{amt:,} pts to {uid}. New balance: {new_bal:,} pts.")


@dp.message(Command("subbal"))
async def cmd_subbal(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Usage: /subbal <user_id> <points>")
        return
    uid, amt = int(parts[1]), int(parts[2])
    async with db_pool.acquire() as conn:
        new_bal = await conn.fetchval(
            "UPDATE users SET balance = GREATEST(0, balance - $1) WHERE user_id = $2 RETURNING balance",
            amt,
            uid,
        )
    if new_bal is None:
        await message.answer("❌ User ID not found.")
        return
    await message.answer(f"✅ Deducted -{amt:,} pts from {uid}. New balance: {new_bal:,} pts.")


@dp.message(Command("userinfo"))
async def cmd_userinfo(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Usage: /userinfo <user_id>")
        return
    uid = int(parts[1])
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", uid)
    if not row:
        await message.answer("❌ User not found.")
        return
    await message.answer(
        f"👤 User Info: {uid}\n"
        f"• Username: @{html.escape(row['username'] or 'none')}\n"
        f"• Balance: {row['balance']:,} pts ({pts_to_php(row['balance'])})\n"
        f"• Solved: {row['solved_count']} | Invites: {row['referrals']}\n"
        f"• Streak: Day {row['daily_streak']} | Banned: {row['is_banned']}"
    )


@dp.message(Command("ban"))
async def cmd_ban(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Usage: /ban <user_id>")
        return
    uid = int(parts[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_banned = TRUE WHERE user_id = $1", uid)
    await message.answer(f"🚫 User {uid} has been banned.")


@dp.message(Command("unban"))
async def cmd_unban(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Usage: /unban <user_id>")
        return
    uid = int(parts[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_banned = FALSE WHERE user_id = $1", uid)
    await message.answer(f"✅ User {uid} has been unbanned.")


@dp.message(Command("newcode"))
async def cmd_newcode(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await message.answer("Usage: /newcode <CODE> <points> <max_uses>")
        return
    code, pts, uses = parts[1].upper(), int(parts[2]), int(parts[3])
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO promo_codes (code, points, max_uses, used_count)
            VALUES ($1, $2, $3, 0)
            ON CONFLICT (code) DO UPDATE SET points = $2, max_uses = $3, used_count = 0
            """,
            code,
            pts,
            uses,
        )
    await message.answer(f"🎟️ Promo code {code} created for {pts:,} pts ({uses} uses).")


@dp.message(Command("msg"))
async def cmd_msg(message: types.Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Usage: /msg <user_id> <message>")
        return
    uid, text = int(parts[1]), parts[2]
    try:
        await bot.send_message(uid, f"📩 Message from Admin:\n\n{html.escape(text)}")
        await message.answer(f"✅ Message sent to {uid}.")
    except Exception as e:
        await message.answer(f"❌ Failed to send message: {html.escape(str(e))}")


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        total_users = await conn.fetchval("SELECT COUNT(*) FROM users")
        total_pts = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
        pending_wd = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'")
        pending_pts = await conn.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM withdrawals WHERE status = 'pending'"
        )
    await message.answer(
        f"📊 Live Bot Statistics\n\n"
        f"👥 Total Users: {total_users:,}\n"
        f"🪙 Total Points Held: {total_pts:,} pts ({pts_to_php(total_pts)})\n"
        f"⏳ Pending Payouts: {pending_wd} ({pending_pts:,} pts / {pts_to_php(pending_pts)})"
    )


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    if not message.reply_to_message:
        await message.answer("⚠️ Reply to the message you want to broadcast with /broadcast.")
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE is_banned = FALSE")
    status_msg = await message.answer(f"📣 Broadcasting to {len(rows)} users...")
    sent_count = 0
    for r in rows:
        try:
            await message.reply_to_message.copy_to(r["user_id"])
            sent_count += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await status_msg.edit_text(f"✅ Broadcast complete! Delivered to {sent_count}/{len(rows)} users.")


@dp.message(F.text)
async def handle_captcha_guess(message: types.Message, bot: Bot):
    user_id = message.from_user.id
    session = active_captchas.get(user_id)
    if not session:
        return

    try:
        await message.delete()
    except Exception:
        pass

    now = time.time()
    if now - user_cooldowns.get(user_id, 0) < 1.2:
        return
    user_cooldowns[user_id] = now

    guess = (message.text or "").strip().upper()[:16]
    is_correct = guess == session["code"]
    async with db_pool.acquire() as conn:
        if is_correct:
            new_bal = await conn.fetchval(
                "UPDATE users SET balance = balance + $1, solved_count = solved_count + 1 WHERE user_id = $2 AND is_banned = FALSE RETURNING balance",
                CAPTCHA_REWARD,
                user_id,
            )
            if new_bal is None:
                await message.answer("🚫 Your account has been suspended.")
                return
            header = f"✅ Correct! +{CAPTCHA_REWARD} pts"
        else:
            row = await conn.fetchrow("SELECT balance, is_banned FROM users WHERE user_id = $1", user_id)
            if not row or row["is_banned"]:
                await message.answer("🚫 Your account has been suspended.")
                return
            new_bal = row["balance"]
            header = f"❌ Wrong ({html.escape(guess)})! Code was {session['code']}"

    new_code, new_photo = generate_captcha_image()
    active_captchas[user_id]["code"] = new_code
    caption = (
        f"{header}\n"
        f"💰 Balance: {new_bal:,} pts ({pts_to_php(new_bal)})\n\n"
        f"🎯 Type the new 4-character code above:"
    )
    try:
        await bot.edit_message_media(
            chat_id=session["chat_id"],
            message_id=session["msg_id"],
            media=InputMediaPhoto(media=new_photo, caption=caption),
        )
    except Exception:
        sent = await message.answer_photo(photo=new_photo, caption=caption)
        active_captchas[user_id] = {"code": new_code, "msg_id": sent.message_id, "chat_id": sent.chat.id}


async def main():
    log("Starting Guess2Earn bot main()...")
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.get_me()
    log(f"Authorized as @{me.username} (id={me.id}). Starting polling...")
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        log(f"CRITICAL ERROR in main(): {exc}")
        raise
