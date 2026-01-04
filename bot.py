import os
import re
import sqlite3
from datetime import datetime, time
from zoneinfo import ZoneInfo

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)


DB_PATH = os.getenv("BOT_DB_PATH", "bot.sqlite3")
DEFAULT_TZ = ZoneInfo(os.getenv("BOT_TIMEZONE", "Asia/Tashkent"))

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["Kaloriya hisoblash", "Profilim"],
        ["Mashqlar rejasi", "Eslatma sozlash"],
    ],
    resize_keyboard=True,
)


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_profile (
                user_id INTEGER PRIMARY KEY,
                gender TEXT NOT NULL,
                age INTEGER NOT NULL,
                height_cm REAL NOT NULL,
                weight_kg REAL NOT NULL,
                activity TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                user_id INTEGER PRIMARY KEY,
                hour INTEGER NOT NULL,
                minute INTEGER NOT NULL,
                enabled INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


ACTIVITY_FACTORS = {
    "Sedentar": 1.2,
    "Yengil": 1.375,
    "O'rtacha": 1.55,
    "Faol": 1.725,
    "Juda faol": 1.9,
}

GENDER_LABELS = {"Erkak", "Ayol"}


def calculate_tdee(gender: str, age: int, height_cm: float, weight_kg: float, activity: str) -> int:
    if gender not in GENDER_LABELS:
        raise ValueError("gender")
    if activity not in ACTIVITY_FACTORS:
        raise ValueError("activity")
    if age <= 0 or height_cm <= 0 or weight_kg <= 0:
        raise ValueError("inputs")
    bmr = 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if gender == "Erkak" else -161)
    tdee = bmr * ACTIVITY_FACTORS[activity]
    return int(round(tdee))


def get_profile(user_id: int) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM user_profile WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def upsert_profile(user_id: int, gender: str, age: int, height_cm: float, weight_kg: float, activity: str) -> None:
    with _db() as conn:
        conn.execute(
            """
            INSERT INTO user_profile (user_id, gender, age, height_cm, weight_kg, activity, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                gender = excluded.gender,
                age = excluded.age,
                height_cm = excluded.height_cm,
                weight_kg = excluded.weight_kg,
                activity = excluded.activity,
                updated_at = excluded.updated_at
            """,
            (user_id, gender, age, height_cm, weight_kg, activity, datetime.now(tz=DEFAULT_TZ).isoformat()),
        )


def get_reminder(user_id: int) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM reminders WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def upsert_reminder(user_id: int, hour: int, minute: int, enabled: bool) -> None:
    with _db() as conn:
        conn.execute(
            """
            INSERT INTO reminders (user_id, hour, minute, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                hour = excluded.hour,
                minute = excluded.minute,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (user_id, hour, minute, 1 if enabled else 0, datetime.now(tz=DEFAULT_TZ).isoformat()),
        )


def day_key_from_weekday(weekday: int) -> str:
    mapping = {
        0: "Dushanba",
        1: "Seshanba",
        2: "Chorshanba",
        3: "Payshanba",
        4: "Juma",
        5: "Shanba",
        6: "Yakshanba",
    }
    return mapping[weekday]


WORKOUT_PLAN: dict[str, list[str]] = {
    "Dushanba": [
        "Isinish: 5–7 daqiqa (yengil yurish yoki sakrash)",
        "Otirib-turish (squat): 3×12",
        "Otjimaniya (push-up): 3×8–12",
        "Planka: 3×30–45 soniya",
        "Sovush: 5 daqiqa cho‘zilish",
    ],
    "Seshanba": [
        "Isinish: 5 daqiqa",
        "Yurish: 30–45 daqiqa (o‘rtacha tezlikda)",
        "Qorin: bicycle crunch 3×15",
        "Bel: superman 3×12",
        "Sovush: 5 daqiqa cho‘zilish",
    ],
    "Chorshanba": [
        "Isinish: 5–7 daqiqa",
        "Lunges: 3×10 (har oyoq)",
        "Dumbbell row (yoki suv idishi bilan): 3×12",
        "Yelka: lateral raise (yengil): 3×12",
        "Planka yon: 2×30 soniya (har tomonga)",
    ],
    "Payshanba": [
        "Isinish: 5 daqiqa",
        "Interval: 1 daqiqa tez + 2 daqiqa sekin yurish × 8",
        "Qorin: leg raise 3×10–12",
        "Cho‘zilish: 10 daqiqa",
    ],
    "Juma": [
        "Isinish: 5–7 daqiqa",
        "Glute bridge: 3×15",
        "Otjimaniya: 3×8–12",
        "Squat: 3×12",
        "Planka: 3×30–60 soniya",
    ],
    "Shanba": [
        "Faol tiklanish: 45–60 daqiqa yurish",
        "Yengil mobilizatsiya: 10 daqiqa",
        "Cho‘zilish: 10 daqiqa",
    ],
    "Yakshanba": [
        "Dam olish",
        "Istasangiz: 20–30 daqiqa yengil yurish",
        "Cho‘zilish: 10 daqiqa",
    ],
}


def plan_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("Dushanba", callback_data="plan:Dushanba"),
            InlineKeyboardButton("Seshanba", callback_data="plan:Seshanba"),
        ],
        [
            InlineKeyboardButton("Chorshanba", callback_data="plan:Chorshanba"),
            InlineKeyboardButton("Payshanba", callback_data="plan:Payshanba"),
        ],
        [
            InlineKeyboardButton("Juma", callback_data="plan:Juma"),
            InlineKeyboardButton("Shanba", callback_data="plan:Shanba"),
        ],
        [InlineKeyboardButton("Yakshanba", callback_data="plan:Yakshanba")],
        [InlineKeyboardButton("Bugungi", callback_data="plan:today")],
    ]
    return InlineKeyboardMarkup(rows)


def format_plan(day: str) -> str:
    items = WORKOUT_PLAN.get(day, ["Reja topilmadi."])
    lines = [f"*{day} reja*"] + [f"- {x}" for x in items]
    return "\n".join(lines)


PROFILE_GENDER, PROFILE_AGE, PROFILE_HEIGHT, PROFILE_WEIGHT, PROFILE_ACTIVITY = range(5)
REMINDER_TIME = 100


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Salom! Men kaloriya hisoblab beraman va 1 haftalik mashqlar rejasini ko‘rsataman.",
        reply_markup=MAIN_MENU,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "\n".join(
            [
                "Buyruqlar:",
                "/start — menyu",
                "/kaloriya — kaloriya hisoblash",
                "/plan — 1 haftalik reja",
                "/profil — profilim",
                "/eslatma — kunlik reja eslatmasi (HH:MM)",
                "/stop_eslatma — eslatmani o‘chirish",
            ]
        ),
        reply_markup=MAIN_MENU,
    )


async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    profile = get_profile(user.id)
    if not profile:
        await update.message.reply_text(
            "Profil topilmadi. Kaloriya hisoblashdan boshlab profil yaratishingiz mumkin.",
            reply_markup=MAIN_MENU,
        )
        return
    tdee = calculate_tdee(
        profile["gender"],
        int(profile["age"]),
        float(profile["height_cm"]),
        float(profile["weight_kg"]),
        profile["activity"],
    )
    text = "\n".join(
        [
            "*Profilingiz*",
            f"- Jins: {profile['gender']}",
            f"- Yosh: {profile['age']}",
            f"- Bo‘y: {profile['height_cm']} sm",
            f"- Vazn: {profile['weight_kg']} kg",
            f"- Faollik: {profile['activity']}",
            "",
            f"*Kunlik kaloriya (taxminan):* {tdee} kcal",
        ]
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=MAIN_MENU)


async def enter_calorie(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    keyboard = ReplyKeyboardMarkup([["Erkak", "Ayol"]], resize_keyboard=True, one_time_keyboard=True)
    await update.message.reply_text("Jinsingizni tanlang:", reply_markup=keyboard)
    return PROFILE_GENDER


async def set_gender(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    gender = (update.message.text or "").strip()
    if gender not in GENDER_LABELS:
        await update.message.reply_text("Iltimos, 'Erkak' yoki 'Ayol' ni tanlang.")
        return PROFILE_GENDER
    context.user_data["gender"] = gender
    await update.message.reply_text("Yoshingiz nechida? (masalan: 28)", reply_markup=ReplyKeyboardRemove())
    return PROFILE_AGE


_INT_RE = re.compile(r"^\d{1,3}$")
_FLOAT_RE = re.compile(r"^\d{1,3}([.,]\d{1,2})?$")


async def set_age(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or "").strip()
    if not _INT_RE.match(raw):
        await update.message.reply_text("Yoshni son bilan kiriting. (masalan: 28)")
        return PROFILE_AGE
    age = int(raw)
    if age < 10 or age > 100:
        await update.message.reply_text("Yosh diapazoni 10–100 oralig‘ida bo‘lsin.")
        return PROFILE_AGE
    context.user_data["age"] = age
    await update.message.reply_text("Bo‘yingiz (sm)? (masalan: 175)")
    return PROFILE_HEIGHT


async def set_height(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or "").strip().replace(",", ".")
    if not _FLOAT_RE.match(raw):
        await update.message.reply_text("Bo‘yni son bilan kiriting. (masalan: 175 yoki 175.5)")
        return PROFILE_HEIGHT
    height_cm = float(raw)
    if height_cm < 120 or height_cm > 230:
        await update.message.reply_text("Bo‘y diapazoni 120–230 sm oralig‘ida bo‘lsin.")
        return PROFILE_HEIGHT
    context.user_data["height_cm"] = height_cm
    await update.message.reply_text("Vazningiz (kg)? (masalan: 75)")
    return PROFILE_WEIGHT


async def set_weight(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or "").strip().replace(",", ".")
    if not _FLOAT_RE.match(raw):
        await update.message.reply_text("Vaznni son bilan kiriting. (masalan: 75 yoki 75.5)")
        return PROFILE_WEIGHT
    weight_kg = float(raw)
    if weight_kg < 30 or weight_kg > 250:
        await update.message.reply_text("Vazn diapazoni 30–250 kg oralig‘ida bo‘lsin.")
        return PROFILE_WEIGHT
    context.user_data["weight_kg"] = weight_kg

    keyboard = ReplyKeyboardMarkup(
        [
            ["Sedentar", "Yengil"],
            ["O'rtacha", "Faol"],
            ["Juda faol"],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await update.message.reply_text("Faollik darajasini tanlang:", reply_markup=keyboard)
    return PROFILE_ACTIVITY


async def set_activity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    activity = (update.message.text or "").strip()
    if activity not in ACTIVITY_FACTORS:
        await update.message.reply_text("Faollikni tugmalar orqali tanlang.")
        return PROFILE_ACTIVITY

    user = update.effective_user
    if not user:
        await update.message.reply_text("Xatolik: foydalanuvchi topilmadi.", reply_markup=MAIN_MENU)
        return ConversationHandler.END

    gender = context.user_data["gender"]
    age = int(context.user_data["age"])
    height_cm = float(context.user_data["height_cm"])
    weight_kg = float(context.user_data["weight_kg"])

    upsert_profile(user.id, gender, age, height_cm, weight_kg, activity)

    tdee = calculate_tdee(gender, age, height_cm, weight_kg, activity)
    lose = max(1200, tdee - 500)
    gain = tdee + 300
    text = "\n".join(
        [
            "*Natija*",
            f"- Saqlash (maintain): *{tdee}* kcal/kun",
            f"- Ozish (−500): *{lose}* kcal/kun",
            f"- Vazn olish (+300): *{gain}* kcal/kun",
            "",
            "Eslatma: bu taxminiy hisob. Sog‘liq bo‘yicha mutaxassis tavsiyasi ustun.",
        ]
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def cancel_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Bekor qilindi.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Kun tanlang:", reply_markup=plan_keyboard())


async def plan_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("plan:"):
        return
    key = data.split(":", 1)[1]
    if key == "today":
        day = day_key_from_weekday(datetime.now(tz=DEFAULT_TZ).weekday())
    else:
        day = key
    await query.edit_message_text(format_plan(day), parse_mode=ParseMode.MARKDOWN, reply_markup=plan_keyboard())


async def enter_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Kunlik reja eslatmasi vaqtini kiriting (HH:MM). Masalan: 08:30",
        reply_markup=ReplyKeyboardRemove(),
    )
    return REMINDER_TIME


def _parse_hhmm(text: str) -> tuple[int, int] | None:
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", text.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


async def set_reminder_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not user:
        return ConversationHandler.END
    raw = update.message.text or ""
    parsed = _parse_hhmm(raw)
    if not parsed:
        await update.message.reply_text("Format noto‘g‘ri. HH:MM ko‘rinishida kiriting. Masalan: 08:30")
        return REMINDER_TIME
    hour, minute = parsed
    upsert_reminder(user.id, hour, minute, True)
    await schedule_user_reminder(context.application, user.id)
    await update.message.reply_text(f"Eslatma yoqildi: har kuni {hour:02d}:{minute:02d}", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def stop_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    existing = get_reminder(user.id)
    if not existing or int(existing["enabled"]) == 0:
        await update.message.reply_text("Eslatma allaqachon o‘chirilgan.", reply_markup=MAIN_MENU)
        return
    upsert_reminder(user.id, int(existing["hour"]), int(existing["minute"]), False)
    for job in context.job_queue.get_jobs_by_name(reminder_job_name(user.id)):
        job.schedule_removal()
    await update.message.reply_text("Eslatma o‘chirildi.", reply_markup=MAIN_MENU)


def reminder_job_name(user_id: int) -> str:
    return f"daily_plan:{user_id}"


async def send_daily_plan(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    if not job:
        return
    user_id = int(job.data["user_id"])
    day = day_key_from_weekday(datetime.now(tz=DEFAULT_TZ).weekday())
    await context.bot.send_message(chat_id=user_id, text=format_plan(day), parse_mode=ParseMode.MARKDOWN)


async def schedule_user_reminder(app: Application, user_id: int) -> None:
    reminder = get_reminder(user_id)
    if not reminder or int(reminder["enabled"]) == 0:
        return
    hour = int(reminder["hour"])
    minute = int(reminder["minute"])
    for job in app.job_queue.get_jobs_by_name(reminder_job_name(user_id)):
        job.schedule_removal()
    app.job_queue.run_daily(
        send_daily_plan,
        time=time(hour=hour, minute=minute, tzinfo=DEFAULT_TZ),
        name=reminder_job_name(user_id),
        data={"user_id": user_id},
    )


async def schedule_all_reminders(app: Application) -> None:
    with _db() as conn:
        rows = conn.execute("SELECT user_id FROM reminders WHERE enabled = 1").fetchall()
    for row in rows:
        await schedule_user_reminder(app, int(row["user_id"]))


async def menu_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if text == "Mashqlar rejasi":
        await plan_cmd(update, context)
        return
    if text == "Profilim":
        await show_profile(update, context)
        return
    await help_cmd(update, context)


async def post_init(app: Application) -> None:
    init_db()
    await schedule_all_reminders(app)


def build_app() -> Application:
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("BOT_TOKEN")
        or os.getenv("TG_BOT_TOKEN")
        or os.getenv("TOKEN")
    )
    if not token:
        raise RuntimeError(
            "\n".join(
                [
                    "Bot token topilmadi.",
                    "PowerShell:  $env:TELEGRAM_BOT_TOKEN=\"<token>\"; python bot.py",
                    "CMD:         set TELEGRAM_BOT_TOKEN=<token> && python bot.py",
                ]
            )
        )

    profile_conv = ConversationHandler(
        entry_points=[
            CommandHandler("kaloriya", enter_calorie),
            MessageHandler(filters.Regex(r"^Kaloriya hisoblash$"), enter_calorie),
        ],
        states={
            PROFILE_GENDER: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_gender)],
            PROFILE_AGE: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_age)],
            PROFILE_HEIGHT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_height)],
            PROFILE_WEIGHT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_weight)],
            PROFILE_ACTIVITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_activity)],
        },
        fallbacks=[CommandHandler("cancel", cancel_profile)],
        name="profile_conv",
        persistent=False,
    )

    reminder_conv = ConversationHandler(
        entry_points=[
            CommandHandler("eslatma", enter_reminder),
            MessageHandler(filters.Regex(r"^Eslatma sozlash$"), enter_reminder),
        ],
        states={REMINDER_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_reminder_time)]},
        fallbacks=[CommandHandler("cancel", cancel_profile)],
        name="reminder_conv",
        persistent=False,
    )

    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("profil", show_profile))
    app.add_handler(CommandHandler("plan", plan_cmd))
    app.add_handler(profile_conv)
    app.add_handler(reminder_conv)
    app.add_handler(CommandHandler("stop_eslatma", stop_reminder))
    app.add_handler(CallbackQueryHandler(plan_callback, pattern=r"^plan:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_router))
    return app


def main() -> None:
    try:
        app = build_app()
    except RuntimeError as e:
        print(str(e))
        return
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

