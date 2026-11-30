"""
Telegram-бот для полного управления продажами на Playerok (aiogram 3.x).

Возможности:
1. Управление движком (Старт / Стоп / Принудительная проверка / Баланс / Статус кук).
2. Индивидуальная настройка каждого товара («📦 Мои товары»):
   - Автовыполнение заказа (ВКЛ/ВЫКЛ)
   - Автосообщение после автовыполнения (с переменными {buyer}, {item_name}, {deal_id}, {price})
   - Автовыдача уникальных аккаунтов без участия продавца (ВКЛ/ВЫКЛ)
   - Пополнение базы уникальных аккаунтов текстом (по 1 на строку) или .txt-файлом
   - Подстановка аккаунта в ITEM_DATA при пересоздании лота (ВКЛ/ВЫКЛ)
   - Ввод себестоимости каждого товара и предпросмотр чистой прибыли
   - Автовыставление после покупки (ВКЛ/ВЫКЛ) и выбор режима премиума:
     Без премиума (0 ₽) | Дешёвый премиум (19–37 ₽) | Максимальный премиум
3. Подсчёт чистой прибыли («💰 Чистая прибыль и Комиссии»):
   - Настраиваемый процент комиссии продажи (по умолчанию 10%) и комиссии вывода (по умолчанию 6%)
   - Учёт себестоимости и реальной цены купленного премиума (19–37 ₽)
   - Отчёты за Сегодня / 7 дней / 30 дней / Всё время + разбивка по каждому товару
4. Автоответчик по ключевым словам, напоминания подтвердить сделку, обновление кук из чата
   и ответ покупателю на Playerok прямо через Reply на уведомление в Telegram.
"""
import asyncio
import html
import io
import time
from collections import deque

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from . import config as cfgmod
from .api_client import LISTENER_AVAILABLE, build_account, get_account_balance, normalize_proxy
from aiogram.client.session.aiohttp import AiohttpSession
from .database import Database, calculate_net_profit
from .relist_engine import RelistEngine


class BotStates(StatesGroup):
    waiting_new_product_name = State()
    waiting_cost_price = State()
    waiting_price_override = State()
    waiting_custom_commission = State()
    waiting_post_complete_msg = State()
    waiting_delivery_template = State()
    waiting_stock_upload = State()
    waiting_deal_commission = State()
    waiting_withdraw_commission = State()
    waiting_min_balance = State()
    waiting_low_stock_threshold = State()
    waiting_reminder_hours = State()
    waiting_token = State()
    waiting_ddg5 = State()
    waiting_cookies_str = State()
    waiting_proxy = State()
    waiting_autoreply_keyword = State()
    waiting_autoreply_text = State()


PRIORITY_LABELS = {
    "free": "🆓 Без премиума (0 ₽)",
    "cheapest_premium": "💎 Дешёвый премиум (19–37 ₽)",
    "most_expensive": "👑 Максимальный премиум",
}

PRIORITY_CYCLE = ["free", "cheapest_premium", "most_expensive"]


class PlayerokTelegramApp:
    def __init__(self, cfg: dict, db: Database | None = None):
        self.cfg = cfg
        self.db = db or Database()
        self.logs: deque[str] = deque(maxlen=150)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.bot: Bot | None = None
        self.engine: RelistEngine | None = None

        self.router = Router()
        self._register_handlers()

    # -------------------- Логирование и отправка уведомлений из потоков движка --------------------

    def append_log(self, text: str):
        self.logs.append(text)
        print(text)

    def notify_from_thread(self, text: str, meta: dict | None = None):
        if not self.loop or not self.bot:
            return
        admin_ids = self.cfg.get("tg_admin_ids") or []
        for admin_id in admin_ids:
            asyncio.run_coroutine_threadsafe(
                self._send_notification_async(int(admin_id), text, meta),
                self.loop,
            )

    async def _send_notification_async(self, chat_id: int, text: str, meta: dict | None = None):
        try:
            sent = await self.bot.send_message(chat_id=chat_id, text=text)
            if meta and meta.get("playerok_chat_id"):
                self.db.save_chat_link(
                    tg_message_id=sent.message_id,
                    playerok_chat_id=str(meta["playerok_chat_id"]),
                    buyer_username=meta.get("buyer_username", ""),
                    item_name=meta.get("item_name", ""),
                )
        except Exception as e:
            self.append_log(f"[TG] Ошибка отправки сообщения админу {chat_id}: {e}")

    # -------------------- Проверка прав доступа --------------------

    def _is_admin(self, user_id: int) -> bool:
        admins = self.cfg.get("tg_admin_ids") or []
        if not admins:
            # При первом обращении автоматически назначаем первого пользователя владельцем
            self.cfg["tg_admin_ids"] = [int(user_id)]
            cfgmod.save_config(self.cfg)
            return True
        return int(user_id) in [int(x) for x in admins]

    # -------------------- Инициализация и управление движком --------------------

    def ensure_engine(self) -> tuple[bool, str]:
        if self.engine and self.engine.is_running():
            return True, "Движок уже запущен."
        if not (self.cfg.get("token") or self.cfg.get("cookies_str")):
            return False, "Не указан token или cookies от Playerok. Задайте их в меню «⚙️ Настройки и Куки»."
        try:
            acc = build_account(self.cfg)
            self.engine = RelistEngine(
                acc=acc,
                cfg=self.cfg,
                db=self.db,
                log_callback=self.append_log,
                tg_notify_callback=self.notify_from_thread,
            )
            self.engine.start()
            return True, f"Движок запущен! Аккаунт: {getattr(acc, 'username', 'OK')}"
        except Exception as e:
            return False, f"Ошибка подключения к Playerok: {e}"

    # -------------------- Клавиатуры и тексты меню --------------------

    def _build_main_menu_text(self) -> str:
        running = bool(self.engine and self.engine.is_running())
        status_str = "🟢 <b>Работает</b>" if running else "🔴 <b>Остановлен</b>"
        acc_name = getattr(getattr(self.engine, "acc", None), "username", None) or "Не подключён"
        bal = get_account_balance(getattr(self.engine, "acc", None))
        bal_str = f"{bal:.2f} ₽" if bal is not None else "—"
        ws_str = "🟢 Активен" if LISTENER_AVAILABLE else "🟡 Поллинг (запустите fix_playerokapi.py для WebSocket)"

        # Сводка за сегодня
        now = time.localtime()
        start_of_day = int(time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1)))
        today = self.db.get_profit_summary(since_ts=start_of_day)

        deal_comm = float(self.cfg.get("deal_commission_pct", 10.0))
        with_comm = float(self.cfg.get("withdraw_commission_pct", 6.0))

        return (
            f"🤖 <b>Панель управления Playerok Bot</b>\n\n"
            f"📡 Статус движка: {status_str}\n"
            f"👤 Аккаунт Playerok: <code>{html.escape(str(acc_name))}</code>\n"
            f"💳 Баланс на сайте: <b>{bal_str}</b>\n"
            f"⚡ Режим событий: {ws_str}\n"
            f"📐 Комиссия в расчётах: <b>{deal_comm:g}% продажа + {with_comm:g}% вывод</b>\n\n"
            f"📊 <b>Сегодня ({today['deals_count']} прод.):</b>\n"
            f"• Оборот: <b>{today['gross_revenue']:.2f} ₽</b>\n"
            f"• Потрачено на премиум: <b>-{today['total_premium']:.2f} ₽</b>\n"
            f"• Чистая прибыль: <b>{today['total_net_profit']:+.2f} ₽</b>"
        )

    def _build_main_menu_kb(self) -> InlineKeyboardMarkup:
        running = bool(self.engine and self.engine.is_running())
        toggle_btn = (
            InlineKeyboardButton(text="⏹ Остановить движок", callback_data="eng:stop")
            if running
            else InlineKeyboardButton(text="▶️ Запустить движок", callback_data="eng:start")
        )
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [toggle_btn, InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data="eng:poll")],
                [InlineKeyboardButton(text="📦 Мои товары (настройки и автовыдача)", callback_data="prod:list:0")],
                [InlineKeyboardButton(text="💰 Чистая прибыль и Комиссии", callback_data="fin:summary:today")],
                [
                    InlineKeyboardButton(text="🤖 Автоответчик", callback_data="ar:list"),
                    InlineKeyboardButton(text="⚙️ Настройки и Куки", callback_data="cfg:menu"),
                ],
                [
                    InlineKeyboardButton(text="📜 Логи работы", callback_data="eng:logs"),
                    InlineKeyboardButton(text="🔄 Обновить панель", callback_data="menu:main"),
                ],
            ]
        )

    def _build_product_card_text(self, prod: dict) -> str:
        deal_comm = (
            prod["custom_deal_commission_pct"]
            if prod["custom_deal_commission_pct"] is not None
            else float(self.cfg.get("deal_commission_pct", 10.0))
        )
        with_comm = (
            prod["custom_withdraw_commission_pct"]
            if prod["custom_withdraw_commission_pct"] is not None
            else float(self.cfg.get("withdraw_commission_pct", 6.0))
        )
        comm_mode = self.cfg.get("commission_mode", "sequential")
        effective_price = float(prod.get("price_override") or prod.get("last_price") or 0.0)
        cost_price = float(prod.get("cost_price") or 0.0)

        # Предпросмотр чистой прибыли без премиума и с премиумом (19 ₽ и 37 ₽)
        sim_free = calculate_net_profit(effective_price, cost_price, 0.0, deal_comm, with_comm, comm_mode)
        sim_prem_19 = calculate_net_profit(effective_price, cost_price, 19.0, deal_comm, with_comm, comm_mode)
        sim_prem_37 = calculate_net_profit(effective_price, cost_price, 37.0, deal_comm, with_comm, comm_mode)

        prio_label = PRIORITY_LABELS.get(prod.get("priority_mode") or "cheapest_premium", "💎 Премиум")
        post_msg = (prod.get("post_complete_message") or "").strip()
        post_msg_preview = html.escape(post_msg[:80] + ("..." if len(post_msg) > 80 else "")) if post_msg else "<i>не задано</i>"

        return (
            f"📦 <b>Товар #{prod['id']}: {html.escape(prod['name'])}</b>\n"
            f"🆔 Последний ID на Playerok: <code>{prod.get('last_item_id') or '—'}</code>\n\n"
            f"💵 <b>Экономика товара:</b>\n"
            f"• Цена продажи: <b>{effective_price:.2f} ₽</b>"
            f"{' (фикс. при релисте)' if prod.get('price_override') else ''}\n"
            f"• Себестоимость: <b>{cost_price:.2f} ₽</b>\n"
            f"• Комиссия: <b>{deal_comm:g}% продажа + {with_comm:g}% вывод</b> "
            f"(к выводу: <b>{sim_free['payout_after_commission']:.2f} ₽</b>)\n"
            f"• Чистая прибыль (без премиума): <b>{sim_free['net_profit']:+.2f} ₽</b>\n"
            f"• Чистая прибыль (с премиумом 19–37 ₽): <b>от {sim_prem_37['net_profit']:+.2f} ₽ до {sim_prem_19['net_profit']:+.2f} ₽</b>\n\n"
            f"⚙️ <b>Настройки автоматизации (5 пунктов):</b>\n"
            f"1️⃣ Автовыполнение заказа: <b>{'✅ ВКЛ' if prod['auto_complete'] else '❌ ВЫКЛ'}</b>\n"
            f"2️⃣ Автосообщение после выполнения: {post_msg_preview}\n"
            f"3️⃣ Автовыдача уникальных аккаунтов: <b>{'✅ ВКЛ' if prod['auto_delivery'] else '❌ ВЫКЛ'}</b>\n"
            f"   └ В стоке доступно: <b>{prod['stock_available']} шт.</b> (выдано: {prod['stock_used']} шт.)\n"
            f"   └ Подстановка в ITEM_DATA при релисте: <b>{'✅ ВКЛ' if prod['fill_item_data_on_relist'] else '❌ ВЫКЛ'}</b>\n"
            f"5️⃣ Автовыставление после покупки: <b>{'✅ ВКЛ' if prod['auto_relist'] else '❌ ВЫКЛ'}</b>\n"
            f"   └ Приоритет при выставлении: <b>{prio_label}</b>"
        )

    def _build_product_card_kb(self, prod: dict) -> InlineKeyboardMarkup:
        pid = prod["id"]
        ac_icon = "✅ ВКЛ" if prod["auto_complete"] else "❌ ВЫКЛ"
        ad_icon = "✅ ВКЛ" if prod["auto_delivery"] else "❌ ВЫКЛ"
        ar_icon = "✅ ВКЛ" if prod["auto_relist"] else "❌ ВЫКЛ"
        id_icon = "✅ ВКЛ" if prod["fill_item_data_on_relist"] else "❌ ВЫКЛ"
        prio_short = {
            "free": "🆓 Без премиума",
            "cheapest_premium": "💎 Дешёвый премиум",
            "most_expensive": "👑 Макс. премиум",
        }.get(prod.get("priority_mode") or "cheapest_premium", "💎 Премиум")

        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"1️⃣ Автовыполнение: {ac_icon}",
                        callback_data=f"prod:toggle:{pid}:auto_complete",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="2️⃣ Текст автосообщения после выполнения",
                        callback_data=f"prod:edit_postmsg:{pid}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"3️⃣ Автовыдача аккаунтов: {ad_icon}",
                        callback_data=f"prod:toggle:{pid}:auto_delivery",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"📥 Пополнить аккаунты ({prod['stock_available']} шт.)",
                        callback_data=f"prod:stock_add:{pid}",
                    ),
                    InlineKeyboardButton(
                        text="📋 Сток / Шаблон",
                        callback_data=f"prod:stock_view:{pid}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=f"🔧 Подстановка в ITEM_DATA: {id_icon}",
                        callback_data=f"prod:toggle:{pid}:fill_item_data_on_relist",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"4️⃣ Себестоимость ({prod['cost_price']:g} ₽)",
                        callback_data=f"prod:edit_cost:{pid}",
                    ),
                    InlineKeyboardButton(
                        text="📐 Комиссия / Цена",
                        callback_data=f"prod:edit_econ:{pid}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=f"5️⃣ Автовыставление: {ar_icon}",
                        callback_data=f"prod:toggle:{pid}:auto_relist",
                    ),
                    InlineKeyboardButton(
                        text=f"Приоритет: {prio_short}",
                        callback_data=f"prod:cycle_prio:{pid}",
                    ),
                ],
                [
                    InlineKeyboardButton(text="🗑 Удалить карточку", callback_data=f"prod:del:{pid}"),
                    InlineKeyboardButton(text="⬅️ К списку товаров", callback_data="prod:list:0"),
                ],
            ]
        )

    # -------------------- Регистрация обработчиков --------------------

    def _register_handlers(self):
        r = self.router

        @r.message(CommandStart())
        @r.message(Command("menu"))
        async def cmd_start(message: Message, state: FSMContext):
            if not self._is_admin(message.from_user.id):
                await message.answer("⛔ Доступ запрещён.")
                return
            await state.clear()
            await message.answer(
                self._build_main_menu_text(),
                reply_markup=self._build_main_menu_kb(),
            )

        @r.callback_query(F.data == "menu:main")
        async def cb_main_menu(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            await call.message.edit_text(
                self._build_main_menu_text(),
                reply_markup=self._build_main_menu_kb(),
            )
            await call.answer()

        # ---------- Управление движком ----------

        @r.callback_query(F.data == "eng:start")
        async def cb_eng_start(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            ok, msg = await asyncio.to_thread(self.ensure_engine)
            await call.answer(msg[:190], show_alert=not ok)
            await call.message.edit_text(
                self._build_main_menu_text(),
                reply_markup=self._build_main_menu_kb(),
            )

        @r.callback_query(F.data == "eng:stop")
        async def cb_eng_stop(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            if self.engine:
                self.engine.stop()
            await call.answer("Движок остановлен.")
            await call.message.edit_text(
                self._build_main_menu_text(),
                reply_markup=self._build_main_menu_kb(),
            )

        @r.callback_query(F.data == "eng:poll")
        async def cb_eng_poll(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            if not self.engine:
                ok, msg = await asyncio.to_thread(self.ensure_engine)
                if not ok:
                    await call.answer(msg[:190], show_alert=True)
                    return
            await call.answer("Запущена внеочередная проверка сделок и лотов...")
            try:
                await asyncio.to_thread(self.engine.poll_once)
            except Exception as e:
                await call.message.answer(f"❌ Ошибка при проверке: <code>{html.escape(str(e))}</code>")
            await call.message.edit_text(
                self._build_main_menu_text(),
                reply_markup=self._build_main_menu_kb(),
            )

        @r.callback_query(F.data == "eng:logs")
        async def cb_eng_logs(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            recent = list(self.logs)[-30:]
            body = "\n".join(html.escape(x) for x in recent) if recent else "Логи пока пусты."
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🔄 Обновить", callback_data="eng:logs"),
                        InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main"),
                    ]
                ]
            )
            await call.message.edit_text(f"📜 <b>Последние логи движка:</b>\n\n<pre>{body[-3500:]}</pre>", reply_markup=kb)
            await call.answer()

        # ---------- Список товаров и синхронизация ----------

        @r.callback_query(F.data.startswith("prod:list:"))
        async def cb_prod_list(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            page = int(call.data.split(":")[2])
            await self._render_product_list(call.message, page=page, edit=True)
            await call.answer()

        @r.callback_query(F.data == "prod:sync")
        async def cb_prod_sync(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            if not self.engine:
                ok, msg = await asyncio.to_thread(self.ensure_engine)
                if not ok:
                    await call.answer(msg[:190], show_alert=True)
                    return
            await call.answer("Синхронизирую товары с аккаунтом Playerok...")
            prods = await asyncio.to_thread(self.engine.sync_products_from_account)
            await self._render_product_list(call.message, page=0, edit=True)
            await call.message.answer(f"✅ Синхронизация завершена. Всего карточек товаров в базе: <b>{len(prods)}</b>.")

        @r.callback_query(F.data == "prod:add")
        async def cb_prod_add(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.set_state(BotStates.waiting_new_product_name)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="prod:list:0")]]
            )
            await call.message.edit_text(
                "➕ <b>Добавление карточки товара</b>\n\n"
                "Отправьте точное название товара (как оно называется на Playerok):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_new_product_name)
        async def msg_new_product_name(message: Message, state: FSMContext):
            if not self._is_admin(message.from_user.id):
                return
            name = (message.text or "").strip()
            if not name:
                await message.answer("Введите непустое название товара.")
                return
            prod = self.db.get_or_create_product(name=name)
            await state.clear()
            await message.answer(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        # ---------- Карточка товара и переключатели ----------

        @r.callback_query(F.data.startswith("prod:view:"))
        async def cb_prod_view(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                await call.answer("Товар не найден.", show_alert=True)
                return
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )
            await call.answer()

        @r.callback_query(F.data.startswith("prod:toggle:"))
        async def cb_prod_toggle(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            _, _, pid_str, field = call.data.split(":")
            pid = int(pid_str)
            prod = self.db.get_product_by_id(pid)
            if not prod:
                await call.answer("Товар не найден.", show_alert=True)
                return
            new_val = 0 if prod.get(field) else 1
            prod = self.db.update_product_field(pid, field, new_val)
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )
            await call.answer("Настройка обновлена!")

        @r.callback_query(F.data.startswith("prod:cycle_prio:"))
        async def cb_prod_cycle_prio(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            cur = prod.get("priority_mode") or "cheapest_premium"
            idx = PRIORITY_CYCLE.index(cur) if cur in PRIORITY_CYCLE else 0
            next_mode = PRIORITY_CYCLE[(idx + 1) % len(PRIORITY_CYCLE)]
            prod = self.db.update_product_field(pid, "priority_mode", next_mode)
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )
            await call.answer(f"Режим: {PRIORITY_LABELS[next_mode]}")

        @r.callback_query(F.data.startswith("prod:del:"))
        async def cb_prod_del(call: CallbackQuery):
            if not self._is_admin(call.from_user.id):
                return
            pid = int(call.data.split(":")[2])
            self.db.delete_product(pid)
            await call.answer("Карточка товара удалена.")
            await self._render_product_list(call.message, page=0, edit=True)

        # ---------- Редактирование себестоимости, цены и комиссии товара ----------

        @r.callback_query(F.data.startswith("prod:edit_cost:"))
        async def cb_prod_edit_cost(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            await state.set_state(BotStates.waiting_cost_price)
            await state.update_data(product_id=pid)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к товару", callback_data=f"prod:view:{pid}")]]
            )
            await call.message.edit_text(
                f"💵 <b>Себестоимость товара «{html.escape(prod['name'])}»</b>\n\n"
                f"Текущая себестоимость: <b>{prod['cost_price']:.2f} ₽</b>\n"
                f"Введите новую себестоимость в рублях (например, <code>150</code> или <code>0</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_cost_price)
        async def msg_cost_price(message: Message, state: FSMContext):
            if not self._is_admin(message.from_user.id):
                return
            data = await state.get_data()
            pid = data["product_id"]
            try:
                val = float((message.text or "").replace(",", ".").strip())
                if val < 0:
                    raise ValueError
            except ValueError:
                await message.answer("Введите корректное неотрицательное число (например: 120.5).")
                return
            prod = self.db.update_product_field(pid, "cost_price", round(val, 2))
            await state.clear()
            await message.answer(
                f"✅ Себестоимость обновлена: <b>{val:.2f} ₽</b>\n\n" + self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.callback_query(F.data.startswith("prod:edit_econ:"))
        async def cb_prod_edit_econ(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🏷 Задать цену при релисте", callback_data=f"prod:set_price:{pid}")],
                    [InlineKeyboardButton(text="📐 Задать индивидуальную комиссию (%)", callback_data=f"prod:set_comm:{pid}")],
                    [InlineKeyboardButton(text="🔄 Сбросить на общие настройки", callback_data=f"prod:reset_econ:{pid}")],
                    [InlineKeyboardButton(text="⬅️ Назад к товару", callback_data=f"prod:view:{pid}")],
                ]
            )
            await call.message.edit_text(
                f"📐 <b>Дополнительные финансовые параметры «{html.escape(prod['name'])}»</b>\n\n"
                f"• Фиксированная цена при релисте: <b>{prod.get('price_override') or 'По цене проданного лота'}</b>\n"
                f"• Индивидуальная комиссия продажи: <b>{prod.get('custom_deal_commission_pct') if prod.get('custom_deal_commission_pct') is not None else 'Общая (' + str(self.cfg.get('deal_commission_pct', 10)) + '%)'}</b>\n"
                f"• Индивидуальная комиссия вывода: <b>{prod.get('custom_withdraw_commission_pct') if prod.get('custom_withdraw_commission_pct') is not None else 'Общая (' + str(self.cfg.get('withdraw_commission_pct', 6)) + '%)'}</b>",
                reply_markup=kb,
            )
            await call.answer()

        @r.callback_query(F.data.startswith("prod:reset_econ:"))
        async def cb_prod_reset_econ(call: CallbackQuery):
            pid = int(call.data.split(":")[2])
            self.db.update_product_field(pid, "price_override", None)
            self.db.update_product_field(pid, "custom_deal_commission_pct", None)
            prod = self.db.update_product_field(pid, "custom_withdraw_commission_pct", None)
            await call.answer("Сброшено на глобальные значения.")
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.callback_query(F.data.startswith("prod:set_price:"))
        async def cb_prod_set_price(call: CallbackQuery, state: FSMContext):
            pid = int(call.data.split(":")[2])
            await state.set_state(BotStates.waiting_price_override)
            await state.update_data(product_id=pid)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"prod:view:{pid}")]]
            )
            await call.message.edit_text(
                "🏷 Введите фиксированную цену (в ₽), по которой бот должен выставлять этот товар после продажи "
                "(или <code>0</code>, чтобы оставлять прежнюю цену лота):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_price_override)
        async def msg_price_override(message: Message, state: FSMContext):
            data = await state.get_data()
            pid = data["product_id"]
            try:
                val = float((message.text or "").replace(",", ".").strip())
            except ValueError:
                await message.answer("Введите число.")
                return
            prod = self.db.update_product_field(pid, "price_override", val if val > 0 else None)
            await state.clear()
            await message.answer(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.callback_query(F.data.startswith("prod:set_comm:"))
        async def cb_prod_set_comm(call: CallbackQuery, state: FSMContext):
            pid = int(call.data.split(":")[2])
            await state.set_state(BotStates.waiting_custom_commission)
            await state.update_data(product_id=pid)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"prod:view:{pid}")]]
            )
            await call.message.edit_text(
                "📐 Введите индивидуальный процент комиссии для этого товара через пробел:\n"
                "<code>%продажи %вывода</code> (например: <code>10 6</code> или <code>12 0</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_custom_commission)
        async def msg_custom_commission(message: Message, state: FSMContext):
            data = await state.get_data()
            pid = data["product_id"]
            parts = (message.text or "").replace(",", ".").split()
            try:
                deal_p = float(parts[0])
                with_p = float(parts[1]) if len(parts) > 1 else float(self.cfg.get("withdraw_commission_pct", 6.0))
            except Exception:
                await message.answer("Введите два числа через пробел, например: <code>10 6</code>")
                return
            self.db.update_product_field(pid, "custom_deal_commission_pct", deal_p)
            prod = self.db.update_product_field(pid, "custom_withdraw_commission_pct", with_p)
            await state.clear()
            await message.answer(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        # ---------- Редактирование автосообщения после автовыполнения (Пункт 2) ----------

        @r.callback_query(F.data.startswith("prod:edit_postmsg:"))
        async def cb_prod_edit_postmsg(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            await state.set_state(BotStates.waiting_post_complete_msg)
            await state.update_data(product_id=pid)
            cur_msg = prod.get("post_complete_message") or "Не задано"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🗑 Очистить автосообщение", callback_data=f"prod:clear_postmsg:{pid}")],
                    [InlineKeyboardButton(text="⬅️ Назад к товару", callback_data=f"prod:view:{pid}")],
                ]
            )
            await call.message.edit_text(
                f"💬 <b>Автосообщение после автовыполнения для «{html.escape(prod['name'])}»</b>\n\n"
                f"Это сообщение отправляется покупателю сразу после того, как заказ переведён в статус «Выполнено» "
                f"(подходит как для ваших товаров со встроенной автовыдачей Playerok, так и для товаров с автовыдачей ботом).\n\n"
                f"<b>Текущий текст:</b>\n<code>{html.escape(cur_msg)}</code>\n\n"
                f"Доступные переменные: <code>{{buyer}}</code>, <code>{{item_name}}</code>, <code>{{deal_id}}</code>, <code>{{price}}</code>.\n"
                f"Отправьте новый текст сообщения в чат:",
                reply_markup=kb,
            )
            await call.answer()

        @r.callback_query(F.data.startswith("prod:clear_postmsg:"))
        async def cb_prod_clear_postmsg(call: CallbackQuery, state: FSMContext):
            pid = int(call.data.split(":")[2])
            await state.clear()
            prod = self.db.update_product_field(pid, "post_complete_message", "")
            await call.answer("Автосообщение очищено.")
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.message(BotStates.waiting_post_complete_msg)
        async def msg_post_complete_msg(message: Message, state: FSMContext):
            data = await state.get_data()
            pid = data["product_id"]
            text = (message.text or "").strip()
            prod = self.db.update_product_field(pid, "post_complete_message", text)
            await state.clear()
            await message.answer(
                "✅ Автосообщение после выполнения сохранено!\n\n" + self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        # ---------- Управление складом уникальных аккаунтов (Пункт 3) ----------

        @r.callback_query(F.data.startswith("prod:stock_add:"))
        async def cb_prod_stock_add(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            await state.set_state(BotStates.waiting_stock_upload)
            await state.update_data(product_id=pid)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к товару", callback_data=f"prod:view:{pid}")]]
            )
            await call.message.edit_text(
                f"📥 <b>Пополнение уникальных аккаунтов для «{html.escape(prod['name'])}»</b>\n\n"
                f"Сейчас в наличии: <b>{prod['stock_available']} шт.</b>\n\n"
                f"Отправьте список уникальных аккаунтов <b>обычным сообщением</b> (каждый аккаунт с новой строки, "
                f"например <code>login:password</code> или <code>почта | пароль | код</code>) "
                f"или прикрепите <b>.txt файл</b>:",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_stock_upload)
        async def msg_stock_upload(message: Message, state: FSMContext):
            if not self._is_admin(message.from_user.id):
                return
            data = await state.get_data()
            pid = data["product_id"]
            raw_text = ""

            if message.document:
                buf = io.BytesIO()
                await self.bot.download(message.document, destination=buf)
                raw_text = buf.getvalue().decode("utf-8", errors="replace")
            elif message.text:
                raw_text = message.text
            else:
                await message.answer("Отправьте текстовое сообщение со списком аккаунтов или .txt файл.")
                return

            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            added = self.db.add_stock_items(pid, lines, deduplicate=True)
            prod = self.db.get_product_by_id(pid)
            await state.clear()
            await message.answer(
                f"✅ Добавлено уникальных аккаунтов: <b>{added} шт.</b> (всего доступно: <b>{prod['stock_available']} шт.</b>)\n\n"
                + self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.callback_query(F.data.startswith("prod:stock_view:"))
        async def cb_prod_stock_view(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            pid = int(call.data.split(":")[2])
            prod = self.db.get_product_by_id(pid)
            if not prod:
                return
            items = self.db.list_available_stock(pid, limit=30)
            stock_lines = [f"{idx+1}. <code>{html.escape(it['account_data'])}</code>" for idx, it in enumerate(items)]
            stock_preview = "\n".join(stock_lines) if stock_lines else "<i>Склад пуст (0 шт.)</i>"

            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="📥 Пополнить сток", callback_data=f"prod:stock_add:{pid}")],
                    [InlineKeyboardButton(text="📝 Изменить шаблон сообщения выдачи", callback_data=f"prod:edit_delivtpl:{pid}")],
                    [InlineKeyboardButton(text="🗑 Очистить все неиспользованные аккаунты", callback_data=f"prod:stock_clear:{pid}")],
                    [InlineKeyboardButton(text="⬅️ Назад к товару", callback_data=f"prod:view:{pid}")],
                ]
            )
            await call.message.edit_text(
                f"📋 <b>Склад аккаунтов: «{html.escape(prod['name'])}»</b>\n"
                f"Доступно: <b>{prod['stock_available']} шт.</b> | Выдано покупателям: <b>{prod['stock_used']} шт.</b>\n\n"
                f"<b>Шаблон сообщения при автовыдаче:</b>\n"
                f"<code>{html.escape(prod.get('delivery_template') or '')}</code>\n\n"
                f"<b>Очередь на выдачу (первые 30):</b>\n{stock_preview}",
                reply_markup=kb,
            )
            await call.answer()

        @r.callback_query(F.data.startswith("prod:stock_clear:"))
        async def cb_prod_stock_clear(call: CallbackQuery):
            pid = int(call.data.split(":")[2])
            deleted = self.db.clear_available_stock(pid)
            prod = self.db.get_product_by_id(pid)
            await call.answer(f"Удалено {deleted} аккаунтов из очереди.")
            await call.message.edit_text(
                self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        @r.callback_query(F.data.startswith("prod:edit_delivtpl:"))
        async def cb_prod_edit_delivtpl(call: CallbackQuery, state: FSMContext):
            pid = int(call.data.split(":")[2])
            await state.set_state(BotStates.waiting_delivery_template)
            await state.update_data(product_id=pid)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"prod:stock_view:{pid}")]]
            )
            await call.message.edit_text(
                "📝 Отправьте новый шаблон сообщения, которым бот будет выдавать уникальный аккаунт покупателю.\n"
                "Обязательно используйте переменную <code>{account_data}</code> (туда подставится строка аккаунта).\n"
                "Также доступны: <code>{item_name}</code>, <code>{buyer}</code>, <code>{deal_id}</code>.",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_delivery_template)
        async def msg_delivery_template(message: Message, state: FSMContext):
            data = await state.get_data()
            pid = data["product_id"]
            tpl = (message.text or "").strip()
            if "{account_data}" not in tpl:
                tpl = tpl + "\n\n{account_data}"
            prod = self.db.update_product_field(pid, "delivery_template", tpl)
            await state.clear()
            await message.answer(
                "✅ Шаблон автовыдачи обновлён!\n\n" + self._build_product_card_text(prod),
                reply_markup=self._build_product_card_kb(prod),
            )

        # ---------- Финансы, Чистая прибыль и Настройка Комиссий (Пункт 4) ----------

        @r.callback_query(F.data.startswith("fin:summary:"))
        async def cb_fin_summary(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            period = call.data.split(":")[2]
            await self._render_finance_summary(call.message, period=period, edit=True)
            await call.answer()

        @r.callback_query(F.data == "fin:edit_deal_comm")
        async def cb_fin_edit_deal_comm(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_deal_commission)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="fin:summary:today")]]
            )
            await call.message.edit_text(
                f"📐 Текущая комиссия с продажи товара: <b>{self.cfg.get('deal_commission_pct', 10.0):g}%</b>\n"
                f"Введите новый процент комиссии продажи (например <code>10</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_deal_commission)
        async def msg_deal_commission(message: Message, state: FSMContext):
            try:
                val = float((message.text or "").replace(",", ".").strip())
                if not (0 <= val < 100):
                    raise ValueError
            except ValueError:
                await message.answer("Введите процент от 0 до 99.9.")
                return
            self.cfg["deal_commission_pct"] = round(val, 2)
            cfgmod.save_config(self.cfg)
            await state.clear()
            await self._render_finance_summary(message, period="today", edit=False)

        @r.callback_query(F.data == "fin:edit_with_comm")
        async def cb_fin_edit_with_comm(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_withdraw_commission)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="fin:summary:today")]]
            )
            await call.message.edit_text(
                f"📐 Текущая комиссия при выводе средств: <b>{self.cfg.get('withdraw_commission_pct', 6.0):g}%</b>\n"
                f"Введите новый процент комиссии вывода (например <code>6</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_withdraw_commission)
        async def msg_withdraw_commission(message: Message, state: FSMContext):
            try:
                val = float((message.text or "").replace(",", ".").strip())
                if not (0 <= val < 100):
                    raise ValueError
            except ValueError:
                await message.answer("Введите процент от 0 до 99.9.")
                return
            self.cfg["withdraw_commission_pct"] = round(val, 2)
            cfgmod.save_config(self.cfg)
            await state.clear()
            await self._render_finance_summary(message, period="today", edit=False)

        @r.callback_query(F.data == "fin:toggle_mode")
        async def cb_fin_toggle_mode(call: CallbackQuery):
            cur = self.cfg.get("commission_mode", "sequential")
            self.cfg["commission_mode"] = "additive" if cur == "sequential" else "sequential"
            cfgmod.save_config(self.cfg)
            await call.answer("Режим расчёта комиссии изменён!")
            await self._render_finance_summary(call.message, period="today", edit=True)

        @r.callback_query(F.data == "fin:recent_deals")
        async def cb_fin_recent_deals(call: CallbackQuery):
            deals = self.db.list_recent_deals(limit=10)
            if not deals:
                text = "📜 <b>История сделок пока пуста.</b>"
            else:
                lines = ["📜 <b>Последние 10 сделок:</b>\n"]
                for d in deals:
                    ts = time.strftime("%d.%m %H:%M", time.localtime(d["created_at"]))
                    lines.append(
                        f"• <code>{ts}</code> | <b>{html.escape(d['item_name'])}</b>\n"
                        f"  Продажа: {d['sale_price']:.0f} ₽ | Себест.: -{d['cost_price']:.0f} ₽ | "
                        f"Премиум: -{d['premium_cost']:.0f} ₽ | <b>Чистыми: {d['net_profit']:+.2f} ₽</b> ({d['status']})"
                    )
                text = "\n".join(lines)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к финансам", callback_data="fin:summary:today")]]
            )
            await call.message.edit_text(text, reply_markup=kb)
            await call.answer()

        # ---------- Автоответчик и Напоминания ----------

        @r.callback_query(F.data == "ar:list")
        async def cb_ar_list(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            await self._render_autoreplies(call.message, edit=True)
            await call.answer()

        @r.callback_query(F.data == "ar:add")
        async def cb_ar_add(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_autoreply_keyword)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="ar:list")]]
            )
            await call.message.edit_text(
                "🤖 Введите ключевое слово или фразу покупателя (например: <code>тут</code> или <code>когда выдашь</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_autoreply_keyword)
        async def msg_ar_keyword(message: Message, state: FSMContext):
            kw = (message.text or "").strip()
            if not kw:
                return
            await state.update_data(ar_keyword=kw)
            await state.set_state(BotStates.waiting_autoreply_text)
            await message.answer(
                f"Ключевое слово: <code>{html.escape(kw)}</code>\nТеперь отправьте текст ответа бота:"
            )

        @r.message(BotStates.waiting_autoreply_text)
        async def msg_ar_text(message: Message, state: FSMContext):
            data = await state.get_data()
            kw = data["ar_keyword"]
            reply_text = (message.text or "").strip()
            self.db.add_auto_reply(kw, reply_text)
            await state.clear()
            await self._render_autoreplies(message, edit=False)

        @r.callback_query(F.data.startswith("ar:del:"))
        async def cb_ar_del(call: CallbackQuery):
            rid = int(call.data.split(":")[2])
            self.db.delete_auto_reply(rid)
            await call.answer("Правило удалено.")
            await self._render_autoreplies(call.message, edit=True)

        @r.callback_query(F.data == "ar:edit_reminder")
        async def cb_ar_edit_reminder(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_reminder_hours)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="ar:list")]]
            )
            await call.message.edit_text(
                f"⏰ Сейчас напоминание подтвердить сделку отправляется через: "
                f"<b>{self.cfg.get('reminder_hours', 12)} ч.</b> после выполнения.\n"
                f"Введите количество часов (или <code>0</code> для отключения):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_reminder_hours)
        async def msg_reminder_hours(message: Message, state: FSMContext):
            try:
                val = float((message.text or "").replace(",", ".").strip())
            except ValueError:
                await message.answer("Введите число часов.")
                return
            self.cfg["reminder_hours"] = max(0, val)
            cfgmod.save_config(self.cfg)
            await state.clear()
            await self._render_autoreplies(message, edit=False)

        # ---------- Настройки, Защита Баланса и Обновление Кук ----------

        @r.callback_query(F.data == "cfg:menu")
        async def cb_cfg_menu(call: CallbackQuery, state: FSMContext):
            if not self._is_admin(call.from_user.id):
                return
            await state.clear()
            await self._render_settings_menu(call.message, edit=True)
            await call.answer()

        @r.callback_query(F.data == "cfg:toggle_neg_protect")
        async def cb_cfg_toggle_neg_protect(call: CallbackQuery):
            self.cfg["protect_negative_profit"] = not bool(self.cfg.get("protect_negative_profit", True))
            cfgmod.save_config(self.cfg)
            await call.answer("Настройка защиты прибыли обновлена.")
            await self._render_settings_menu(call.message, edit=True)

        @r.callback_query(F.data == "cfg:set_min_bal")
        async def cb_cfg_set_min_bal(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_min_balance)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "💰 Введите минимальный баланс на Playerok (в ₽), ниже которого бот не будет покупать платный премиум, "
                "а выставит товар бесплатно (например <code>100</code> или <code>0</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_min_balance)
        async def msg_min_balance(message: Message, state: FSMContext):
            try:
                val = float((message.text or "").replace(",", ".").strip())
            except ValueError:
                await message.answer("Введите число.")
                return
            self.cfg["min_balance_for_premium"] = max(0.0, val)
            cfgmod.save_config(self.cfg)
            await state.clear()
            await self._render_settings_menu(message, edit=False)

        @r.callback_query(F.data == "cfg:set_low_stock")
        async def cb_cfg_set_low_stock(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_low_stock_threshold)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "📉 Введите порог малого остатка уникальных аккаунтов (в шт.), при котором бот пришлёт предупреждение:",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_low_stock_threshold)
        async def msg_low_stock(message: Message, state: FSMContext):
            try:
                val = int((message.text or "").strip())
            except ValueError:
                await message.answer("Введите целое число.")
                return
            self.cfg["low_stock_threshold"] = max(0, val)
            cfgmod.save_config(self.cfg)
            await state.clear()
            await self._render_settings_menu(message, edit=False)

        @r.callback_query(F.data == "cfg:set_token")
        async def cb_cfg_set_token(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_token)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "🔑 Отправьте новый <code>token</code> сессии Playerok (из cookies браузера):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_token)
        async def msg_set_token(message: Message, state: FSMContext):
            token = (message.text or "").strip()
            await state.clear()
            if self.engine:
                ok, status_msg = await asyncio.to_thread(self.engine.update_credentials, {"token": token})
            else:
                self.cfg["token"] = token
                cfgmod.save_config(self.cfg)
                ok, status_msg = await asyncio.to_thread(self.ensure_engine)
            await message.answer(f"{'✅' if ok else '⚠️'} {html.escape(status_msg)}")
            await self._render_settings_menu(message, edit=False)

        @r.callback_query(F.data == "cfg:set_ddg5")
        async def cb_cfg_set_ddg5(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_ddg5)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "🛡 Отправьте новое значение куки <code>__ddg5_</code> (для обхода защиты DDoS-Guard):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_ddg5)
        async def msg_set_ddg5(message: Message, state: FSMContext):
            ddg5 = (message.text or "").strip()
            await state.clear()
            if self.engine:
                ok, status_msg = await asyncio.to_thread(self.engine.update_credentials, {"ddg5": ddg5})
            else:
                self.cfg["ddg5"] = ddg5
                cfgmod.save_config(self.cfg)
                ok, status_msg = True, "Кука __ddg5_ сохранена."
            await message.answer(f"{'✅' if ok else '⚠️'} {html.escape(status_msg)}")
            await self._render_settings_menu(message, edit=False)

        @r.callback_query(F.data == "cfg:set_cookies")
        async def cb_cfg_set_cookies(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_cookies_str)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "🍪 Отправьте полную строку <code>cookies</code> из браузера (например <code>token=...; __ddg5_=...</code>):",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_cookies_str)
        async def msg_set_cookies(message: Message, state: FSMContext):
            c_str = (message.text or "").strip()
            await state.clear()
            if self.engine:
                ok, status_msg = await asyncio.to_thread(self.engine.update_credentials, {"cookies_str": c_str})
            else:
                self.cfg["cookies_str"] = c_str
                cfgmod.save_config(self.cfg)
                ok, status_msg = await asyncio.to_thread(self.ensure_engine)
            await message.answer(f"{'✅' if ok else '⚠️'} {html.escape(status_msg)}")
            await self._render_settings_menu(message, edit=False)


        @r.callback_query(F.data == "cfg:set_proxy")
        async def cb_cfg_set_proxy(call: CallbackQuery, state: FSMContext):
            await state.set_state(BotStates.waiting_proxy)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="cfg:menu")]]
            )
            await call.message.edit_text(
                "🌐 <b>Настройка прокси для Playerok</b>\n\n"
                "Отправьте HTTP/HTTPS прокси в любом удобном формате:\n"
                "• <code>user:pass@ip:port</code>\n"
                "• <code>ip:port:user:pass</code>\n"
                "• <code>ip:port</code>\n\n"
                "Или отправьте <code>0</code> (или <code>off</code>), чтобы отключить прокси:",
                reply_markup=kb,
            )
            await call.answer()

        @r.message(BotStates.waiting_proxy)
        async def msg_set_proxy(message: Message, state: FSMContext):
            raw = (message.text or "").strip()
            await state.clear()
            new_proxy = "" if raw.lower() in ("0", "off", "none", "нет", "выкл") else (normalize_proxy(raw) or "")
            if self.engine:
                ok, status_msg = await asyncio.to_thread(self.engine.update_credentials, {"proxy": new_proxy})
            else:
                self.cfg["proxy"] = new_proxy
                cfgmod.save_config(self.cfg)
                ok, status_msg = True, f"Прокси сохранён: {new_proxy or "отключён"}"
            await message.answer(f"{"✅" if ok else "⚠️"} {html.escape(status_msg)}")
            await self._render_settings_menu(message, edit=False)

        # ---------- Ответ покупателю в чат Playerok через Reply в Telegram ----------

        @r.message(F.reply_to_message)
        async def msg_reply_to_buyer(message: Message):
            if not self._is_admin(message.from_user.id):
                return
            reply_id = message.reply_to_message.message_id
            link = self.db.get_chat_link(reply_id)
            if not link:
                return
            text = (message.text or "").strip()
            if not text:
                await message.reply("Отправьте текстовое сообщение для покупателя.")
                return
            if not self.engine or not self.engine.acc:
                await message.reply("⚠️ Движок Playerok не подключён.")
                return
            ok = await asyncio.to_thread(self.engine.send_chat_message, link["playerok_chat_id"], text)
            if ok:
                await message.reply(
                    f"✅ Ответ отправлен покупателю <code>{html.escape(link['buyer_username'] or 'в чат')}</code>!"
                )
            else:
                await message.reply("❌ Не удалось отправить сообщение в чат Playerok.")

    # -------------------- Вспомогательные методы отрисовки экранов --------------------

    async def _render_product_list(self, message: Message, page: int = 0, edit: bool = True):
        prods = self.db.list_products()
        per_page = 8
        total_pages = max(1, (len(prods) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = prods[page * per_page : (page + 1) * per_page]

        rows = []
        for p in chunk:
            prio_icon = {"free": "🆓", "cheapest_premium": "💎", "most_expensive": "👑"}.get(
                p.get("priority_mode") or "cheapest_premium", "💎"
            )
            ac_icon = "⚡" if p["auto_complete"] else ""
            ad_icon = f"🔑{p['stock_available']}" if p["auto_delivery"] else ""
            ar_icon = "♻️" if p["auto_relist"] else "⏸"
            btn_text = f"{ar_icon}{prio_icon}{ac_icon}{ad_icon} {p['name'][:28]} ({p['last_price']:g}₽)"
            rows.append([InlineKeyboardButton(text=btn_text, callback_data=f"prod:view:{p['id']}")])

        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"prod:list:{page-1}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text="След. ➡️", callback_data=f"prod:list:{page+1}"))
        if nav:
            rows.append(nav)

        rows.append(
            [
                InlineKeyboardButton(text="🔄 Синхронизировать с Playerok", callback_data="prod:sync"),
                InlineKeyboardButton(text="➕ Добавить товар", callback_data="prod:add"),
            ]
        )
        rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:main")])

        text = (
            f"📦 <b>Мои товары ({len(prods)} шт., стр. {page+1}/{total_pages})</b>\n\n"
            f"Обозначения на кнопках:\n"
            f"• ♻️ / ⏸ — автовыставление ВКЛ / ВЫКЛ\n"
            f"• 💎 / 👑 / 🆓 — с премиумом или без премиума\n"
            f"• ⚡ — автовыполнение заказа ВКЛ\n"
            f"• 🔑N — автовыдача уникальных аккаунтов (остаток N шт.)\n\n"
            f"Выберите товар для настройки:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)

    async def _render_finance_summary(self, message: Message, period: str = "today", edit: bool = True):
        now_ts = int(time.time())
        lt = time.localtime(now_ts)
        if period == "today":
            since_ts = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
            title = "За сегодня"
        elif period == "7d":
            since_ts = now_ts - 7 * 86400
            title = "За последние 7 дней"
        elif period == "30d":
            since_ts = now_ts - 30 * 86400
            title = "За последние 30 дней"
        else:
            since_ts = 0
            title = "За всё время"

        summary = self.db.get_profit_summary(since_ts=since_ts)
        deal_comm = float(self.cfg.get("deal_commission_pct", 10.0))
        with_comm = float(self.cfg.get("withdraw_commission_pct", 6.0))
        mode = self.cfg.get("commission_mode", "sequential")
        mode_str = "Последовательный (сначала продажа, затем вывод)" if mode == "sequential" else "Суммарный (% + %)"

        by_prod_lines = []
        for bp in summary["by_product"][:10]:
            by_prod_lines.append(
                f"• <b>{html.escape(bp['item_name'][:30])}</b> ({bp['count']} шт.): "
                f"выручка {bp['gross']:.0f} ₽ | себест. -{bp['cost']:.0f} ₽ | "
                f"премиум -{bp['premium']:.0f} ₽ -> <b>{bp['net_profit']:+.2f} ₽</b>"
            )
        by_prod_block = "\n".join(by_prod_lines) if by_prod_lines else "<i>За выбранный период продаж ещё не было.</i>"

        text = (
            f"💰 <b>Финансовый отчёт и Чистая прибыль — {title}</b>\n\n"
            f"📐 <b>Текущая формула комиссий:</b>\n"
            f"• Комиссия продажи: <b>{deal_comm:g}%</b>\n"
            f"• Комиссия вывода: <b>{with_comm:g}%</b>\n"
            f"• Режим: <i>{mode_str}</i>\n\n"
            f"📊 <b>Итоги периода ({title}):</b>\n"
            f"• Продано товаров: <b>{summary['deals_count']} шт.</b>\n"
            f"• Общая сумма продаж (оборот): <b>{summary['gross_revenue']:.2f} ₽</b>\n"
            f"• Удержано комиссий ({deal_comm:g}% + {with_comm:g}%): <b>-{summary['total_commission']:.2f} ₽</b>\n"
            f"• Сумма после комиссий: <b>{summary['total_payout']:.2f} ₽</b>\n"
            f"• Себестоимость товаров: <b>-{summary['total_cost']:.2f} ₽</b>\n"
            f"• Потрачено на покупку премиума: <b>-{summary['total_premium']:.2f} ₽</b>\n"
            f"💎 <b>ЧИСТАЯ ПРИБЫЛЬ: {summary['total_net_profit']:+.2f} ₽</b>\n\n"
            f"📦 <b>По товарам:</b>\n{by_prod_block}"
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Сегодня", callback_data="fin:summary:today"),
                    InlineKeyboardButton(text="7 дней", callback_data="fin:summary:7d"),
                    InlineKeyboardButton(text="30 дней", callback_data="fin:summary:30d"),
                    InlineKeyboardButton(text="Всё время", callback_data="fin:summary:all"),
                ],
                [
                    InlineKeyboardButton(text=f"✏️ Комиссия продажи ({deal_comm:g}%)", callback_data="fin:edit_deal_comm"),
                    InlineKeyboardButton(text=f"✏️ Комиссия вывода ({with_comm:g}%)", callback_data="fin:edit_with_comm"),
                ],
                [
                    InlineKeyboardButton(text="🔄 Режим расчёта %", callback_data="fin:toggle_mode"),
                    InlineKeyboardButton(text="📜 Последние 10 сделок", callback_data="fin:recent_deals"),
                ],
                [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:main")],
            ]
        )
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)

    async def _render_autoreplies(self, message: Message, edit: bool = True):
        rules = self.db.list_auto_replies()
        rows = []
        lines = []
        for r in rules:
            lines.append(f"• <code>{html.escape(r['keyword'])}</code> ➡️ {html.escape(r['reply_text'][:60])}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🗑 Удалить «{r['keyword'][:20]}»", callback_data=f"ar:del:{r['id']}"
                    )
                ]
            )
        rules_block = "\n".join(lines) if lines else "<i>Правила автоответчика ещё не добавлены.</i>"
        rem_h = self.cfg.get("reminder_hours", 12)

        rows.append([InlineKeyboardButton(text="➕ Добавить правило автоответа", callback_data="ar:add")])
        rows.append(
            [InlineKeyboardButton(text=f"⏰ Напоминание об отзыве ({rem_h:g} ч.)", callback_data="ar:edit_reminder")]
        )
        rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:main")])

        text = (
            f"🤖 <b>Умный автоответчик и Напоминания</b>\n\n"
            f"⏰ Напоминание подтвердить заказ: <b>{'через ' + str(rem_h) + ' ч.' if rem_h > 0 else 'Выключено'}</b>\n\n"
            f"<b>Правила автоответа по ключевым словам в чатах:</b>\n{rules_block}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)

    async def _render_settings_menu(self, message: Message, edit: bool = True):
        has_token = "✅ Задан" if self.cfg.get("token") else "❌ Не задан"
        has_ddg5 = "✅ Задана" if self.cfg.get("ddg5") else "➖ Не задана"
        has_cookies = "✅ Задана" if self.cfg.get("cookies_str") else "➖ Не задана"
        cur_proxy = self.cfg.get("proxy") or "Не задан (напрямую)"
        neg_prot = "✅ ВКЛ" if self.cfg.get("protect_negative_profit", True) else "❌ ВЫКЛ"
        min_bal = float(self.cfg.get("min_balance_for_premium", 0.0) or 0.0)
        low_stock = int(self.cfg.get("low_stock_threshold", 3))

        text = (
            f"⚙️ <b>Настройки сессии Playerok, Прокси и Защиты</b>\n\n"
            f"🔑 Токен (token): <b>{has_token}</b>\n"
            f"🛡 Кука __ddg5_: <b>{has_ddg5}</b>\n"
            f"🍪 Строка cookies: <b>{has_cookies}</b>\n"
            f"🌐 Прокси: <code>{html.escape(str(cur_proxy))}</code>\n\n"
            f"🛡 <b>Защита прибыли и склада:</b>\n"
            f"• Не покупать премиум, если он уводит сделку в минус: <b>{neg_prot}</b>\n"
            f"• Мин. баланс для покупки премиума: <b>{min_bal:.0f} ₽</b>\n"
            f"• Уведомлять при остатке аккаунтов ≤ <b>{low_stock} шт.</b>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔑 Обновить token", callback_data="cfg:set_token"),
                    InlineKeyboardButton(text="🛡 Обновить __ddg5_", callback_data="cfg:set_ddg5"),
                ],
                [
                    InlineKeyboardButton(text="🍪 Обновить cookies", callback_data="cfg:set_cookies"),
                    InlineKeyboardButton(text="🌐 Настроить Прокси", callback_data="cfg:set_proxy"),
                ],
                [
                    InlineKeyboardButton(
                        text=f"🛡 Защита от минуса: {neg_prot}", callback_data="cfg:toggle_neg_protect"
                    )
                ],
                [
                    InlineKeyboardButton(text=f"💰 Мин. баланс ({min_bal:.0f} ₽)", callback_data="cfg:set_min_bal"),
                    InlineKeyboardButton(text=f"📉 Порог стока ({low_stock} шт.)", callback_data="cfg:set_low_stock"),
                ],
                [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:main")],
            ]
        )
        if edit:
            await message.edit_text(text, reply_markup=kb)
        else:
            await message.answer(text, reply_markup=kb)

    # -------------------- Запуск Telegram-бота --------------------

    async def run_async(self):
        tg_token = (self.cfg.get("tg_bot_token") or "").strip()
        if not tg_token:
            raise RuntimeError(
                "Не указан tg_bot_token в data/config.json (или переменной окружения TG_BOT_TOKEN)."
            )
        self.loop = asyncio.get_running_loop()
        tg_proxy_raw = (self.cfg.get("tg_proxy") or self.cfg.get("proxy") or "").strip()
        if tg_proxy_raw:
            norm_tg_proxy = normalize_proxy(tg_proxy_raw)
            tg_proxy_url = tg_proxy_raw if "://" in tg_proxy_raw else f"http://{norm_tg_proxy}"
            session = AiohttpSession(proxy=tg_proxy_url)
            self.bot = Bot(token=tg_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        else:
            self.bot = Bot(token=tg_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        dp = Dispatcher(storage=MemoryStorage())
        dp.include_router(self.router)

        if self.cfg.get("auto_start_engine", True) and (self.cfg.get("token") or self.cfg.get("cookies_str")):
            ok, msg = await asyncio.to_thread(self.ensure_engine)
            self.append_log(f"[Автозапуск] {msg}")

        self.append_log("Telegram-бот запущен и ожидает команд...")
        await dp.start_polling(self.bot)


def run_telegram_bot():
    cfg = cfgmod.load_config()
    app = PlayerokTelegramApp(cfg)
    asyncio.run(app.run_async())