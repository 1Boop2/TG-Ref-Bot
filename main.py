"""
pip install aiogram==3.* SQLAlchemy==2.* python-dotenv
"""

import asyncio
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, List, Tuple

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton,
                           ReplyKeyboardMarkup, KeyboardButton)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

from sqlalchemy import (create_engine, Column, Integer, BigInteger, String, Boolean, DateTime, ForeignKey, Text,
                        func, select, desc)
from sqlalchemy.orm import declarative_base, sessionmaker, Session, relationship
from sqlalchemy.exc import IntegrityError

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# Конфиг
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_ID = os.getenv("CHANNEL_ID", "")   # '@channel' ИЛИ -100..
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]
REF_BONUS = int(os.getenv("REF_BONUS", "5"))
WITHDRAW_MIN = int(os.getenv("WITHDRAW_MIN", "50"))
DB_URL = os.getenv("DB_URL", "sqlite:///bot.db")

assert BOT_TOKEN, "Не указан BOT_TOKEN"
assert CHANNEL_ID, "Не указан CHANNEL_ID (@username или -100...)"

# База данных
Base = declarative_base()
engine = create_engine(DB_URL, echo=False, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tg_id = Column(BigInteger, unique=True, index=True, nullable=False)
    username = Column(String(64))
    first_name = Column(String(128))
    balance = Column(Integer, default=0, nullable=False)
    referred_by = Column(BigInteger)  # tg_id реферера
    reward_locked = Column(Boolean, default=False)  # чтобы не выдать награду дважды
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Referral(Base):
    __tablename__ = "referrals"
    id = Column(Integer, primary_key=True)
    referrer_tg_id = Column(BigInteger, index=True, nullable=False)
    referred_tg_id = Column(BigInteger, index=True, nullable=False)
    qualified_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Payout(Base):
    __tablename__ = "payouts"
    id = Column(Integer, primary_key=True)
    user_tg_id = Column(BigInteger, index=True, nullable=False)
    amount = Column(Integer, nullable=False)
    details = Column(Text, nullable=False)  # реквизиты
    status = Column(String(16), default="pending")  # pending/approved/rejected
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(engine)

# Утилиты
@dataclass
class SubCheck:
    ok: bool
    reason: str = ""


def get_session() -> Session:
    return SessionLocal()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def is_subscribed(bot: Bot, user_id: int) -> SubCheck:
    try:
        member = await bot.get_chat_member(CHANNEL_ID, user_id)
        status = getattr(member, "status", None)
        ok = status in {"member", "administrator", "creator"}
        return SubCheck(ok=ok, reason=status or "unknown")
    except Exception as e:
        return SubCheck(ok=False, reason=str(e))


def get_channel_link() -> str:
    if CHANNEL_LINK:
        return CHANNEL_LINK
    if isinstance(CHANNEL_ID, str) and CHANNEL_ID.startswith("@"):
        return f"https://t.me/{CHANNEL_ID.lstrip('@')}"
    return "https://t.me/"


# Клавиатуры
def kb_sub_gate() -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    ib.button(text="🔔 Подписаться", url=get_channel_link())
    ib.button(text="✅ Проверить подписку", callback_data="check_sub")
    ib.adjust(1)
    return ib.as_markup()


def kb_main() -> ReplyKeyboardMarkup:
    rb = ReplyKeyboardBuilder()
    rb.button(text="🎯 Реферал")
    rb.button(text="💰 Баланс")
    rb.button(text="💵 Вывести")
    rb.adjust(2, 1)
    return rb.as_markup(resize_keyboard=True)


def kb_admin_root() -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    ib.button(text="📈 Статистика", callback_data="admin:stats")
    ib.button(text="👥 Пользователи", callback_data="admin:users:0")
    ib.button(text="💳 Заявки на вывод", callback_data="admin:payouts:0")
    ib.adjust(1)
    return ib.as_markup()


def kb_users_page(page: int, total_pages: int, users: List[User]) -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    for u in users:
        title = f"{u.first_name or ''} @{u.username or '-'} | {u.tg_id} | {u.balance} ш"
        ib.button(text=title, callback_data=f"admin:user:{u.tg_id}")
    # пагинация
    nav = []
    if page > 0:
        nav.append(("⬅️ Назад", f"admin:users:{page-1}"))
    if page < total_pages - 1:
        nav.append(("Вперед ➡️", f"admin:users:{page+1}"))
    if nav:
        ib.adjust(1)
        for text, data in nav:
            ib.button(text=text, callback_data=data)
    ib.adjust(1)
    # назад в корень
    ib.button(text="🔙 В админку", callback_data="admin:root")
    ib.adjust(1)
    return ib.as_markup()


def kb_user_actions(tg_id: int) -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    ib.button(text="➕ +10 ш", callback_data=f"admin:user:add:{tg_id}:10")
    ib.button(text="➖ -10 ш", callback_data=f"admin:user:sub:{tg_id}:10")
    ib.button(text="🧹 Сбросить баланс", callback_data=f"admin:user:zero:{tg_id}")
    ib.button(text="🔙 Назад", callback_data="admin:users:0")
    ib.adjust(2, 1, 1)
    return ib.as_markup()


def kb_payouts_page(page: int, total_pages: int, payouts: List[Payout]) -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    for p in payouts:
        line = f"#{p.id} | {p.user_tg_id} | {p.amount} ш | {p.status}"
        ib.button(text=line, callback_data=f"admin:payout:{p.id}")
    nav = []
    if page > 0:
        nav.append(("⬅️ Назад", f"admin:payouts:{page-1}"))
    if page < total_pages - 1:
        nav.append(("Вперед ➡️", f"admin:payouts:{page+1}"))
    if nav:
        ib.adjust(1)
        for text, data in nav:
            ib.button(text=text, callback_data=data)
    ib.adjust(1)
    ib.button(text="🔙 В админку", callback_data="admin:root")
    ib.adjust(1)
    return ib.as_markup()


def kb_payout_actions(payout_id: int) -> InlineKeyboardMarkup:
    ib = InlineKeyboardBuilder()
    ib.button(text="✅ Подтвердить", callback_data=f"admin:payout:approve:{payout_id}")
    ib.button(text="❌ Отклонить", callback_data=f"admin:payout:reject:{payout_id}")
    ib.button(text="🔙 Назад", callback_data="admin:payouts:0")
    ib.adjust(2, 1)
    return ib.as_markup()

# FSM для вывода
class WithdrawStates(StatesGroup):
    waiting_details = State()

# Бизнес-логика
async def ensure_award_if_needed(bot: Bot, session: Session, user: User) -> Optional[int]:
    """
    Выдать награду если:
    - имеется referred_by,
    - reward_locked - None,
    - подписался на канал.
    Возвращает выданную сумму или None.
    """
    if not user.referred_by or user.reward_locked:
        return None

    sub = await is_subscribed(bot, user.tg_id)
    if not sub.ok:
        return None

    # Защита от приглашения самого себя
    if user.tg_id == user.referred_by:
        user.reward_locked = True
        session.commit()
        return None

    referrer = session.execute(select(User).where(User.tg_id == user.referred_by)).scalar_one_or_none()
    if not referrer:
        user.reward_locked = True
        session.commit()
        return None

    referrer.balance += REF_BONUS
    user.reward_locked = True
    session.add(Referral(referrer_tg_id=referrer.tg_id, referred_tg_id=user.tg_id))
    session.commit()

    # уведомления
    try:
        await bot.send_message(referrer.tg_id, f"🎉 Вам начислено {REF_BONUS} шекелей за приглашение пользователя {user.first_name or user.tg_id}!")
    except Exception:
        pass
    return REF_BONUS


# Хэндлеры
async def get_bot_username(bot: Bot) -> str:
    me = await bot.get_me()
    return me.username


def build_ref_link(bot_username: str, tg_id: int) -> str:
    return f"https://t.me/{bot_username}?start=ref_{tg_id}"


async def on_start(message: Message, state: FSMContext, bot: Bot):
    with get_session() as session:
        u = session.execute(select(User).where(User.tg_id == message.from_user.id)).scalar_one_or_none()
        if not u:
            u = User(tg_id=message.from_user.id,
                     username=message.from_user.username,
                     first_name=message.from_user.first_name,
                     created_at=now_utc(), updated_at=now_utc())
            session.add(u)
            session.commit()

        # deep-link
        if message.text and len(message.text.split()) > 1:
            arg = message.text.split(maxsplit=1)[1]
            if arg.startswith("ref_") and not u.referred_by:
                try:
                    ref_id = int(arg.split("ref_", 1)[1])
                    if ref_id != u.tg_id:
                        u.referred_by = ref_id
                        session.commit()
                except Exception:
                    pass

        # проверяем подписку и выдаем награду
        await ensure_award_if_needed(bot, session, u)

    sub = await is_subscribed(bot, message.from_user.id)
    if not sub.ok:
        await message.answer(
            "Привет! Чтобы продолжить, подпишись на канал и нажми \"Проверить подписку\".",
            reply_markup=kb_sub_gate(),
        )
        return

    await message.answer(
        "Добро пожаловать! Доступны разделы ниже:",
        reply_markup=kb_main(),
    )


async def check_sub_cb(call: CallbackQuery, bot: Bot):
    sub = await is_subscribed(bot, call.from_user.id)
    if not sub.ok:
        await call.answer("Пока не вижу подписки. Проверь, что подписан(а), и попробуй еще раз.", show_alert=True)
        return

    with get_session() as session:
        u = session.execute(select(User).where(User.tg_id == call.from_user.id)).scalar_one_or_none()
        if u:
            awarded = await ensure_award_if_needed(bot, session, u)
            if awarded:
                try:
                    await call.message.answer(f"Начислено {awarded} шекелей вашему рефереру за вашу подписку.")
                except Exception:
                    pass

    await call.message.answer("Отлично! Подписка найдена.", reply_markup=kb_main())
    await call.answer()


async def ref_menu(message: Message, bot: Bot):
    bot_username = await get_bot_username(bot)
    link = build_ref_link(bot_username, message.from_user.id)

    with get_session() as session:
        total_refs = session.query(Referral).filter(Referral.referrer_tg_id == message.from_user.id).count()
        u = session.execute(select(User).where(User.tg_id == message.from_user.id)).scalar_one_or_none()
        bal = u.balance if u else 0

    text = (
        "🎯 *Реферальная программа*\n\n"
        f"Ваша ссылка: `{link}`\n"
        f"Бонус за 1 друга: {REF_BONUS} шекелей\n"
        f"Приведено друзей: {total_refs}\n"
        f"Текущий баланс: {bal} ш"
    )
    await message.answer(text, parse_mode="Markdown")


async def balance_menu(message: Message):
    with get_session() as session:
        u = session.execute(select(User).where(User.tg_id == message.from_user.id)).scalar_one_or_none()
        bal = u.balance if u else 0
    await message.answer(f"💰 Ваш баланс: {bal} шекелей")


async def withdraw_start(message: Message, state: FSMContext, bot: Bot):
    with get_session() as session:
        u = session.execute(select(User).where(User.tg_id == message.from_user.id)).scalar_one_or_none()
        bal = u.balance if u else 0
    if bal < WITHDRAW_MIN:
        await message.answer(f"Для вывода нужно минимум {WITHDRAW_MIN} шекелей. У вас сейчас {bal} ш.")
        return
    await state.set_state(WithdrawStates.waiting_details)
    await message.answer("Введите реквизиты для вывода (карта/кошелек/логин и т.д.).\n\nБудет списан *весь* текущий баланс.", parse_mode="Markdown")


async def withdraw_details(message: Message, state: FSMContext, bot: Bot):
    details = message.text.strip()
    with get_session() as session:
        u = session.execute(select(User).where(User.tg_id == message.from_user.id)).scalar_one_or_none()
        if not u or u.balance <= 0:
            await message.answer("Баланс пуст. Нечего выводить.")
            await state.clear()
            return
        amount = u.balance
        u.balance = 0
        payout = Payout(user_tg_id=u.tg_id, amount=amount, details=details, status="pending")
        session.add(payout)
        session.commit()
        payout_id = payout.id

    await message.answer(f"Заявка #{payout_id} создана на сумму {amount} шекелей. Ожидайте обработки администратором.")
    await state.clear()

    # уведомить админов
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                (f"🆕 Заявка на вывод #{payout_id}\n"
                 f"Пользователь: {message.from_user.id} (@{message.from_user.username or '-'})\n"
                 f"Сумма: {amount} ш\n"
                 f"Реквизиты: {details}"),
                reply_markup=kb_payout_actions(payout_id)
            )
        except Exception:
            pass


# Админка
def admin_only(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def admin_cmd(message: Message):
    if not admin_only(message.from_user.id):
        return
    await message.answer("Админ-панель:", reply_markup=kb_admin_root())


async def admin_cb_router(call: CallbackQuery, bot: Bot):
    if not admin_only(call.from_user.id):
        await call.answer("Недоступно", show_alert=True)
        return

    data = call.data or ""
    # admin:root
    if data == "admin:root":
        await call.message.edit_text("Админ-панель:", reply_markup=kb_admin_root())
        await call.answer()
        return

    # admin:stats
    if data == "admin:stats":
        with get_session() as session:
            total_users = session.query(func.count(User.id)).scalar() or 0
            total_refs = session.query(func.count(Referral.id)).scalar() or 0
            pending = session.query(func.count(Payout.id)).filter(Payout.status == "pending").scalar() or 0
        text = (f"📈 Статистика\n\n"
                f"Пользователей: {total_users}\n"
                f"Рефералов (зачтено): {total_refs}\n"
                f"Заявок на вывод в ожидании: {pending}")
        await call.message.edit_text(text, reply_markup=kb_admin_root())
        await call.answer()
        return

    # admin:users:<page>
    if data.startswith("admin:users:"):
        try:
            page = int(data.split(":")[2])
        except Exception:
            page = 0
        per_page = 10
        with get_session() as session:
            total = session.query(func.count(User.id)).scalar() or 0
            total_pages = max(1, math.ceil(total / per_page))
            users = session.execute(
                select(User).order_by(desc(User.id)).offset(page * per_page).limit(per_page)
            ).scalars().all()
        await call.message.edit_text("👥 Пользователи:", reply_markup=kb_users_page(page, total_pages, users))
        await call.answer()
        return

    # admin:user:<tg_id>
    if data.startswith("admin:user:") and data.count(":") == 2:
        tg_id = int(data.split(":")[2])
        with get_session() as session:
            u = session.execute(select(User).where(User.tg_id == tg_id)).scalar_one_or_none()
            if not u:
                await call.answer("Пользователь не найден", show_alert=True)
                return
            refs = session.query(func.count(Referral.id)).filter(Referral.referrer_tg_id == tg_id).scalar() or 0
        text = (f"Пользователь {u.first_name or ''} (@{u.username or '-'})\n"
                f"tg_id: {u.tg_id}\n"
                f"Баланс: {u.balance} ш\n"
                f"Приведено друзей: {refs}\n"
                f"Реферер: {u.referred_by or '-'}")
        await call.message.edit_text(text, reply_markup=kb_user_actions(tg_id))
        await call.answer()
        return

    # admin:user:add:<tg_id>:<amt>
    if data.startswith("admin:user:add:"):
        _, _, _, tg_id, amt = data.split(":")
        tg_id, amt = int(tg_id), int(amt)
        with get_session() as session:
            u = session.execute(select(User).where(User.tg_id == tg_id)).scalar_one_or_none()
            if not u:
                await call.answer("Не найден", show_alert=True)
                return
            u.balance += amt
            u.updated_at = now_utc()
            session.commit()
            bal = u.balance
        await call.answer("Готово")
        await call.message.edit_reply_markup(reply_markup=kb_user_actions(tg_id))
        try:
            await bot.send_message(tg_id, f"Ваш баланс пополнен на {amt} ш. Текущий баланс: {bal} ш.")
        except Exception:
            pass
        return

    # admin:user:sub:<tg_id>:<amt>
    if data.startswith("admin:user:sub:"):
        _, _, _, tg_id, amt = data.split(":")
        tg_id, amt = int(tg_id), int(amt)
        with get_session() as session:
            u = session.execute(select(User).where(User.tg_id == tg_id)).scalar_one_or_none()
            if not u:
                await call.answer("Не найден", show_alert=True)
                return
            u.balance = max(0, u.balance - amt)
            u.updated_at = now_utc()
            session.commit()
            bal = u.balance
        await call.answer("Готово")
        await call.message.edit_reply_markup(reply_markup=kb_user_actions(tg_id))
        try:
            await bot.send_message(tg_id, f"С вашего баланса списано {amt} ш. Текущий баланс: {bal} ш.")
        except Exception:
            pass
        return

    # admin:user:zero:<tg_id>
    if data.startswith("admin:user:zero:"):
        tg_id = int(data.split(":")[3])
        with get_session() as session:
            u = session.execute(select(User).where(User.tg_id == tg_id)).scalar_one_or_none()
            if not u:
                await call.answer("Не найден", show_alert=True)
                return
            u.balance = 0
            u.updated_at = now_utc()
            session.commit()
        await call.answer("Баланс обнулен")
        await call.message.edit_reply_markup(reply_markup=kb_user_actions(tg_id))
        try:
            await bot.send_message(tg_id, "Ваш баланс обнулен администратором.")
        except Exception:
            pass
        return

    # admin:payouts:<page>
    if data.startswith("admin:payouts:"):
        try:
            page = int(data.split(":")[2])
        except Exception:
            page = 0
        per_page = 10
        with get_session() as session:
            total = session.query(func.count(Payout.id)).scalar() or 0
            total_pages = max(1, math.ceil(total / per_page))
            payouts = session.execute(
                select(Payout).order_by(desc(Payout.id)).offset(page * per_page).limit(per_page)
            ).scalars().all()
        await call.message.edit_text("💳 Заявки на вывод:", reply_markup=kb_payouts_page(page, total_pages, payouts))
        await call.answer()
        return

    # admin:payout:<id>
    if data.startswith("admin:payout:") and data.count(":") == 2:
        payout_id = int(data.split(":")[2])
        with get_session() as session:
            p = session.execute(select(Payout).where(Payout.id == payout_id)).scalar_one_or_none()
            if not p:
                await call.answer("Заявка не найдена", show_alert=True)
                return
        text = (f"Заявка #{p.id}\n"
                f"Пользователь: {p.user_tg_id}\n"
                f"Сумма: {p.amount} ш\n"
                f"Статус: {p.status}\n\n"
                f"Реквизиты:\n{p.details}")
        await call.message.edit_text(text, reply_markup=kb_payout_actions(p.id))
        await call.answer()
        return

    # admin:payout:approve:<id>
    if data.startswith("admin:payout:approve:"):
        payout_id = int(data.split(":")[3])
        with get_session() as session:
            p = session.execute(select(Payout).where(Payout.id == payout_id)).scalar_one_or_none()
            if not p:
                await call.answer("Не найдено", show_alert=True)
                return
            p.status = "approved"
            p.updated_at = now_utc()
            session.commit()
        await call.answer("Подтверждено")
        await call.message.edit_reply_markup(reply_markup=kb_payout_actions(payout_id))
        try:
            await bot.send_message(p.user_tg_id, f"Ваша заявка #{payout_id} на {p.amount} ш — *подтверждена*.", parse_mode="Markdown")
        except Exception:
            pass
        return

    # admin:payout:reject:<id>
    if data.startswith("admin:payout:reject:"):
        payout_id = int(data.split(":")[3])
        with get_session() as session:
            p = session.execute(select(Payout).where(Payout.id == payout_id)).scalar_one_or_none()
            if not p:
                await call.answer("Не найдено", show_alert=True)
                return
            if p.status == "pending":
                # Возврат средств пользователю при отклонении
                u = session.execute(select(User).where(User.tg_id == p.user_tg_id)).scalar_one_or_none()
                if u:
                    u.balance += p.amount
                p.status = "rejected"
                p.updated_at = now_utc()
                session.commit()
        await call.answer("Отклонено, средства возвращены")
        await call.message.edit_reply_markup(reply_markup=kb_payout_actions(payout_id))
        try:
            await bot.send_message(p.user_tg_id, f"Ваша заявка #{payout_id} на {p.amount} ш — *отклонена*. Средства возвращены на баланс.", parse_mode="Markdown")
        except Exception:
            pass
        return

    await call.answer()


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN, parse_mode="HTML")
    dp = Dispatcher()

    dp.message.register(on_start, CommandStart())
    dp.callback_query.register(check_sub_cb, F.data == "check_sub")

    dp.message.register(ref_menu, F.text == "🎯 Реферал")
    dp.message.register(balance_menu, F.text == "💰 Баланс")
    dp.message.register(withdraw_start, F.text == "💵 Вывести")

    dp.message.register(ref_menu, Command("ref"))
    dp.message.register(balance_menu, Command("balance"))
    dp.message.register(withdraw_start, Command("withdraw"))

    dp.message.register(admin_cmd, Command("admin"))
    dp.callback_query.register(admin_cb_router, F.data.startswith("admin:"))

    dp.message.register(withdraw_details, WithdrawStates.waiting_details)

    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
