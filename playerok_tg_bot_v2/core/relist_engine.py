"""
Ядро приложения (v2 — доработанная версия исходного core/relist_engine.py).

Что исправлено и добавлено по сравнению с начальной версией:
1. Безопасный первый запуск: при первом старте все старые проданные лоты (SOLD) и старые
   сделки сохраняются в базу как уже обработанные, чтобы не слить баланс на архивные лоты.
   В список «Мои товары» добавляются ТОЛЬКО активные товары на продаже (ItemStatuses.APPROVED).
2. Подключён EventListener (WebSocket) для мгновенных событий + резервный поллинг сделок
   через acc.get_deals() на случай обрыва WebSocket или отсутствия патча listener.
3. Индивидуальные настройки для каждого товара (через SQLite core/database.py):
   - Настраиваемое автовыполнение заказа (ItemDealStatuses.SENT)
   - Настраиваемое автосообщение после автовыполнения (для товаров с автовыдачей и обычных)
   - Автовыдача уникальных аккаунтов из очереди (FIFO) с защитой от выдачи/релиста при пустом стоке
   - Подсчёт чистой прибыли: Цена продажи − Комиссия (10% + 6%, настраивается) − Себестоимость − Премиум (19–37 ₽)
   - Настраиваемое автовыставление после покупки (ВКЛ/ВЫКЛ) и выбор статуса приоритета
     (без премиума / дешёвый премиум / максимальный премиум) + защита баланса и прибыли.
4. Умный автоответчик по ключевым словам, пересылка сообщений в Telegram с возможностью
   ответить покупателю через Reply, напоминание подтвердить сделку и мониторинг жизни кук.
"""
import threading
import time
import traceback
from typing import Callable

import requests

try:
    from playerokapi.enums import (
        ItemStatuses,
        ItemDealStatuses,
        ItemDealDirections,
        PriorityTypes,
        TransactionProviderIds,
        EventTypes,
        GameCategoryOptionTypes,
        GameCategoryDataFieldTypes,
    )
    from playerokapi.types import GameCategoryOption, GameCategoryDataField
except Exception:
    class ItemStatuses:
        SOLD = "SOLD"
        APPROVED = "APPROVED"
        PENDING_APPROVAL = "PENDING_APPROVAL"
        DRAFT = "DRAFT"

    class ItemDealStatuses:
        PAID = "PAID"
        SENT = "SENT"
        CONFIRMED = "CONFIRMED"
        ROLLED_BACK = "ROLLED_BACK"

    class ItemDealDirections:
        IN = "IN"
        OUT = "OUT"

    class PriorityTypes:
        PREMIUM = "PREMIUM"
        DEFAULT = "DEFAULT"

    class TransactionProviderIds:
        LOCAL = "LOCAL"

    class EventTypes:
        NEW_MESSAGE = "NEW_MESSAGE"
        DEAL_PAID = "DEAL_PAID"
        NEW_DEAL = "NEW_DEAL"
        DEAL_CONFIRMED = "DEAL_CONFIRMED"
        ITEM_SOLD = "ITEM_SOLD"

    class GameCategoryOptionTypes:
        SELECTOR = "SELECTOR"

    class GameCategoryDataFieldTypes:
        ITEM_DATA = "ITEM_DATA"
        OBTAINING_DATA = "OBTAINING_DATA"

    class GameCategoryOption:
        def __init__(self, id="", group="", label="", type=None, field="", value="", value_range_limit=None):
            self.id = id
            self.group = group
            self.label = label
            self.type = type
            self.field = field
            self.value = value
            self.value_range_limit = value_range_limit

    class GameCategoryDataField:
        def __init__(self, id="", label="", type=None, input_type=None, copyable=True, hidden=True, required=False, value=None):
            self.id = id
            self.label = label
            self.type = type
            self.input_type = input_type
            self.copyable = copyable
            self.hidden = hidden
            self.required = required
            self.value = value

from . import config as cfgmod
from .api_client import (
    LISTENER_AVAILABLE,
    EventListener,
    BotCheckDetectedException,
    UnauthorizedError,
    get_account_balance,
    build_account,
)
from .database import Database, calculate_net_profit, normalize_product_key
from .plugin_manager import PluginManager


def format_template(template: str, **kwargs) -> str:
    """Безопасная подстановка переменных {buyer}, {item_name}, {deal_id}, {price}, {account_data}."""
    if not template:
        return ""
    result = template
    for k, v in kwargs.items():
        result = result.replace("{" + str(k) + "}", str(v if v is not None else ""))
    return result


class RelistEngine:
    def __init__(
        self,
        acc,
        cfg: dict,
        db: Database | None = None,
        log_callback: Callable[[str], None] | None = None,
        tg_notify_callback: Callable[[str, dict | None], None] | None = None,
    ):
        self.acc = acc
        self.cfg = cfg
        self.db = db or Database()
        self._log_callback = log_callback or (lambda text: None)
        self._tg_notify_callback = tg_notify_callback or (lambda text, meta=None: None)

        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._listener_thread: threading.Thread | None = None
        self._engine_lock = threading.RLock()

        self.plugins = PluginManager()
        self.plugins.reload(cfg.get("enabled_plugins") or None)

        self.stats = {
            "relisted": 0,
            "deals_completed": 0,
            "accounts_delivered": 0,
            "errors": 0,
            "session_ok": True,
            "last_error": "",
        }

    # ---------- Публичное API ----------

    def log(self, text: str):
        ts = time.strftime("%H:%M:%S")
        msg = f"[{ts}] {text}"
        self._log_callback(msg)

    def notify_tg(self, text: str, meta: dict | None = None):
        """Отправляет уведомление владельцу в Telegram (если подключён бот)."""
        try:
            self._tg_notify_callback(text, meta)
        except Exception as e:
            self.log(f"Ошибка отправки уведомления в Telegram: {e}")

    def start(self):
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self.stats["session_ok"] = True

        self._poll_thread = threading.Thread(target=self._run_poll_loop, daemon=True, name="PlayerokPollLoop")
        self._poll_thread.start()

        if LISTENER_AVAILABLE and EventListener is not None and self.acc is not None:
            self._listener_thread = threading.Thread(
                target=self._run_listener_loop, daemon=True, name="PlayerokEventListener"
            )
            self._listener_thread.start()

        self.plugins.fire_start(self)
        self.log("Движок Playerok запущен.")

    def stop(self):
        self._stop_event.set()
        self.plugins.fire_stop(self)
        self.log("Движок Playerok остановлен.")

    def is_running(self) -> bool:
        return bool(self._poll_thread and self._poll_thread.is_alive() and not self._stop_event.is_set())

    def update_credentials(self, new_cfg: dict) -> tuple[bool, str]:
        """Горячее обновление token / __ddg5_ / cookies без перезапуска сервера."""
        with self._engine_lock:
            self.cfg.update(new_cfg)
            cfgmod.save_config(self.cfg)
            try:
                self.acc = build_account(self.cfg)
                self.stats["session_ok"] = True
                self.stats["last_error"] = ""
                username = getattr(self.acc, "username", "Unknown")
                self.log(f"Сессия Playerok успешно обновлена: {username}")
                if not self.is_running():
                    self.start()
                return True, f"Успешно авторизованы как {username}"
            except Exception as e:
                self.stats["session_ok"] = False
                self.stats["last_error"] = str(e)
                return False, f"Ошибка авторизации: {e}"

    @staticmethod
    def _is_item_strictly_active(it) -> bool:
        """
        Проверяет, что лот действительно активен (APPROVED), а не продан (SOLD).
        Защищает от ситуации, когда API возвращает смешанные статусы.
        """
        st = getattr(it, "status", None)
        if st is None:
            return True
        st_name = getattr(st, "name", None) or str(st)
        st_upper = st_name.upper()
        if "SOLD" in st_upper or "DRAFT" in st_upper or "BLOCKED" in st_upper or "DECLINED" in st_upper:
            return False
        return "APPROVED" in st_upper

    def sync_products_from_account(self, remove_inactive: bool = True) -> list[dict]:
        """
        Выгружает ТОЛЬКО активные товары (ItemStatuses.APPROVED) с аккаунта Playerok,
        создаёт для них карточки в базе и автоматически очищает старые проданные/неактивные
        товары, попавшие в список ранее (если на них не загружен сток аккаунтов).
        """
        if not self.acc:
            return self.db.list_products()
        default_prio = self._normalize_priority_mode(self.cfg.get("priority_preference", "cheapest_premium"))
        try:
            raw_items = self._fetch_items_by_statuses([ItemStatuses.APPROVED], max_pages=10)
            active_items = [it for it in raw_items if self._is_item_strictly_active(it)]
            active_keys = set()

            for it in active_items:
                cat_id = getattr(getattr(it, "category", None), "id", "") or ""
                self.db.get_or_create_product(
                    name=it.name,
                    last_item_id=it.id,
                    category_id=cat_id,
                    last_price=float(getattr(it, "price", 0) or 0),
                    default_priority=default_prio,
                )
                active_keys.add(normalize_product_key(it.name))

            if remove_inactive:
                existing_products = self.db.list_products()
                removed_count = 0
                for prod in existing_products:
                    if prod["product_key"] not in active_keys:
                        # Удаляем проданный/неактивный лот, если на нём нет загруженных в сток аккаунтов
                        if prod.get("stock_available", 0) == 0:
                            self.db.delete_product(prod["id"])
                            removed_count += 1
                if removed_count > 0:
                    self.log(f"Очищено неактивных/проданных товаров из списка: {removed_count} шт.")
        except Exception as e:
            self.log(f"Ошибка синхронизации активных товаров: {e}")
        return self.db.list_products()

    def send_chat_message(self, chat_id: str, text: str) -> bool:
        """Отправляет сообщение покупателю в чат на Playerok (например через Reply из Telegram)."""
        try:
            self.acc.send_message(chat_id=chat_id, text=text)
            self.log(f"Отправлено сообщение в чат {chat_id}: {text[:50]}")
            return True
        except Exception as e:
            self.log(f"Не удалось отправить сообщение в чат {chat_id}: {e}")
            return False

    # ---------- Циклы поллинга и WebSocket ----------

    def _run_listener_loop(self):
        """Фоновый поток прослушивания живых событий через WebSocket EventListener."""
        while not self._stop_event.is_set():
            try:
                listener = EventListener(self.acc)
                self.log("WebSocket EventListener подключён.")
                for event in listener.listen():
                    if self._stop_event.is_set():
                        break
                    self._handle_live_event(event)
            except (BotCheckDetectedException, UnauthorizedError) as e:
                self._handle_auth_error(e)
                self._stop_event.wait(timeout=60)
            except Exception as e:
                self.log(f"Переподключение EventListener после ошибки: {e}")
                self._stop_event.wait(timeout=15)

    def _handle_live_event(self, event):
        ev_type = getattr(event, "type", None)
        if ev_type == getattr(EventTypes, "NEW_MESSAGE", "NEW_MESSAGE"):
            self.plugins.fire_new_message(self, event)
            self._on_incoming_chat_event(event)
        elif ev_type in (
            getattr(EventTypes, "DEAL_PAID", "DEAL_PAID"),
            getattr(EventTypes, "NEW_DEAL", "NEW_DEAL"),
        ):
            deal = getattr(event, "deal", None)
            if deal:
                self.plugins.fire_deal_paid(self, deal)
                self._handle_paid_deal(deal)

    def _run_poll_loop(self):
        try:
            self._ensure_initial_snapshot()
        except (BotCheckDetectedException, UnauthorizedError) as e:
            self._handle_auth_error(e)
        except Exception as e:
            self.log(f"Ошибка при начальной инициализации снимка: {e}")

        while not self._stop_event.is_set():
            try:
                self.poll_once()
                self.stats["session_ok"] = True
            except (BotCheckDetectedException, UnauthorizedError) as e:
                self._handle_auth_error(e)
            except Exception as e:
                self.stats["errors"] += 1
                self.stats["last_error"] = str(e)
                self.log(f"Ошибка в цикле поллинга: {e}\n{traceback.format_exc(limit=2)}")

            self._stop_event.wait(timeout=max(5, int(self.cfg.get("poll_interval_sec", 30))))

    def _handle_auth_error(self, exc: Exception):
        self.stats["errors"] += 1
        self.stats["session_ok"] = False
        self.stats["last_error"] = str(exc)
        if isinstance(exc, BotCheckDetectedException):
            msg = (
                "🚨 <b>Сработала защита DDoS-Guard / Cloudflare на Playerok!</b>\n"
                "Кука <code>__ddg5_</code> устарела. Откройте настройки в этом Telegram-боте "
                "(раздел «⚙️ Настройки и Куки») и отправьте свежий <code>__ddg5_</code> или строку <code>cookies</code>."
            )
        else:
            msg = (
                "🚨 <b>Ошибка авторизации Playerok (Unauthorized)!</b>\n"
                "Токен сессии истёк или невалиден. Обновите <code>token</code> прямо через меню «⚙️ Настройки и Куки»."
            )
        self.log(msg)
        self.notify_tg(msg)

    def _ensure_initial_snapshot(self):
        """
        Защита при первом запуске:
        1) Помечает все текущие архивные SOLD-лоты как уже обработанные (в таблицу processed_sold_items),
           НЕ добавляя их в список активных товаров («Мои товары»).
        2) Подтягивает в «Мои товары» ТОЛЬКО реально активные товары (ItemStatuses.APPROVED).
        """
        if self.db.get_state("initial_snapshot_done") == "1":
            return

        self.log("Первый запуск: сохраняю снимок архивных проданных лотов (без добавления их в активные товары)...")
        sold_items = self._fetch_all_sold_items()
        sold_ids = [it.id for it in sold_items]
        self.db.mark_many_sold_items_processed(sold_ids)

        # Загружаем в «Мои товары» ТОЛЬКО активные лоты (APPROVED)
        self.sync_products_from_account(remove_inactive=True)

        # Фиксируем уже существующие сделки
        if hasattr(self.acc, "get_deals"):
            try:
                deals_resp = self.acc.get_deals(
                    statuses=[ItemDealStatuses.PAID, ItemDealStatuses.SENT, ItemDealStatuses.CONFIRMED],
                    direction=getattr(ItemDealDirections, "OUT", None),
                )
                for d in getattr(deals_resp, "deals", []) or []:
                    st = str(getattr(d, "status", "PAID"))
                    self.db.set_processed_deal_status(d.id, st)
            except Exception as e:
                self.log(f"Предупреждение при снимке текущих сделок: {e}")

        self.db.set_state("initial_snapshot_done", "1")
        self.log(f"Снимок готов: занесено в игнор {len(sold_ids)} старых проданных лотов.")

    def poll_once(self):
        """Один шаг проверки: 1) активные сделки (автовыдача/автовыполнение), 2) проданные лоты (релист), 3) напоминания."""
        with self._engine_lock:
            self._poll_deals()
            self._poll_sold_items()
            self._check_deal_reminders()

    # ---------- 1. Обработка сделок: Автовыдача, Автовыполнение, Автосообщение ----------

    def _poll_deals(self):
        if not hasattr(self.acc, "get_deals"):
            return
        try:
            paid_resp = self.acc.get_deals(
                statuses=[ItemDealStatuses.PAID],
                direction=getattr(ItemDealDirections, "OUT", None),
            )
            for deal in getattr(paid_resp, "deals", []) or []:
                prev_status = self.db.get_processed_deal_status(deal.id)
                if prev_status in ("PAID", "SENT", "CONFIRMED"):
                    continue
                self.plugins.fire_deal_paid(self, deal)
                self._handle_paid_deal(deal)
        except (BotCheckDetectedException, UnauthorizedError):
            raise
        except Exception as e:
            self.log(f"Ошибка при проверке оплаченных сделок: {e}")

        try:
            conf_resp = self.acc.get_deals(
                statuses=[ItemDealStatuses.CONFIRMED],
                direction=getattr(ItemDealDirections, "OUT", None),
            )
            for deal in getattr(conf_resp, "deals", []) or []:
                prev_status = self.db.get_processed_deal_status(deal.id)
                if prev_status != "CONFIRMED":
                    self.db.set_processed_deal_status(deal.id, "CONFIRMED")
                    self.db.update_deal_status(deal.id, "CONFIRMED")
                    item_name = getattr(getattr(deal, "item", None), "name", None) or "Товар"
                    buyer = getattr(getattr(deal, "user", None), "username", None) or "Покупатель"
                    self.notify_tg(
                        f"✅ <b>Покупатель подтвердил сделку!</b>\n"
                        f"📦 Товар: <b>{item_name}</b>\n"
                        f"👤 Покупатель: <code>{buyer}</code>\n"
                        f"🆔 Сделка: <code>{deal.id}</code>"
                    )
        except Exception:
            pass

    def _handle_paid_deal(self, deal):
        deal_id = str(deal.id)
        prev_status = self.db.get_processed_deal_status(deal_id)
        if prev_status in ("PAID", "SENT", "CONFIRMED"):
            return

        item_obj = getattr(deal, "item", None)
        item_id = str(getattr(item_obj, "id", "") or "")
        item_name = getattr(item_obj, "name", None) or "Без названия"
        sale_price = float(getattr(item_obj, "price", None) or getattr(deal, "price", 0) or 0)

        buyer_obj = getattr(deal, "user", None) or getattr(deal, "buyer", None)
        buyer_username = getattr(buyer_obj, "username", None) or "Покупатель"
        chat_obj = getattr(deal, "chat", None)
        chat_id = str(getattr(chat_obj, "id", "") or "")

        default_prio = self._normalize_priority_mode(self.cfg.get("priority_preference", "cheapest_premium"))
        product = self.db.get_or_create_product(
            name=item_name,
            last_item_id=item_id,
            last_price=sale_price,
            default_priority=default_prio,
        )

        self.log(f"Новая оплаченная сделка #{deal_id}: «{item_name}» за {sale_price} ₽ (покупатель: {buyer_username})")

        delivered_account = ""
        final_status = "PAID"

        # --- Пункт 3: Автовыдача уникальных аккаунтов без участия продавца ---
        if product["auto_delivery"]:
            stock_item = self.db.pop_next_stock_item(
                product["id"], deal_id=deal_id, buyer_username=buyer_username
            )
            if not stock_item:
                self.db.set_processed_deal_status(deal_id, "PAID")
                self._record_and_notify_deal(
                    deal_id=deal_id,
                    item_id=item_id,
                    product=product,
                    item_name=item_name,
                    buyer_username=buyer_username,
                    chat_id=chat_id,
                    sale_price=sale_price,
                    delivered_data="",
                    status="PAID",
                    extra_warning=(
                        "⚠️ <b>ВНИМАНИЕ: Уникальные аккаунты для этого товара закончились в базе!</b>\n"
                        "Автовыдача и автовыполнение приостановлены для этой сделки — выдайте данные вручную "
                        "или пополните склад в меню товара."
                    ),
                )
                return

            delivered_account = stock_item["account_data"]
            delivery_text = format_template(
                product["delivery_template"] or "🔑 Ваши данные от товара «{item_name}»:\n\n{account_data}",
                account_data=delivered_account,
                item_name=item_name,
                buyer=buyer_username,
                deal_id=deal_id,
                price=int(sale_price),
            )
            if chat_id:
                self.acc.send_message(chat_id=chat_id, text=delivery_text)
            self.stats["accounts_delivered"] += 1
            self.log(f"  [Автовыдача] Выдан уникальный аккаунт (id={stock_item['id']}) в сделку #{deal_id}")

            rem = self.db.get_stock_count(product["id"])
            threshold = int(self.cfg.get("low_stock_threshold", 3))
            if rem <= threshold:
                self.notify_tg(
                    f"📉 <b>Малый остаток аккаунтов!</b>\n"
                    f"Товар: <b>{item_name}</b>\n"
                    f"Осталось в базе: <b>{rem} шт.</b>"
                )

        # --- Пункт 1: Настраиваемое автовыполнение заказа (для каждого товара) ---
        if product["auto_complete"]:
            try:
                self.acc.update_deal(deal_id=deal_id, new_status=ItemDealStatuses.SENT)
                final_status = "SENT"
                self.stats["deals_completed"] += 1
                self.log(f"  [Автовыполнение] Сделка #{deal_id} переведена в статус SENT (Выполнено).")
            except Exception as e:
                self.log(f"  [Автовыполнение] Ошибка перевода сделки #{deal_id} в статус SENT: {e}")

            # --- Пункт 2: Автосообщение после автовыполнения ---
            post_msg_tpl = (product.get("post_complete_message") or "").strip()
            if post_msg_tpl and chat_id:
                post_msg = format_template(
                    post_msg_tpl,
                    buyer=buyer_username,
                    item_name=item_name,
                    deal_id=deal_id,
                    price=int(sale_price),
                    account_data=delivered_account,
                )
                try:
                    self.acc.send_message(chat_id=chat_id, text=post_msg)
                    self.log(f"  [Автосообщение] Отправлено сообщение после автовыполнения в сделку #{deal_id}")
                except Exception as e:
                    self.log(f"  [Автосообщение] Ошибка отправки сообщения: {e}")

        self.db.set_processed_deal_status(deal_id, final_status)
        self._record_and_notify_deal(
            deal_id=deal_id,
            item_id=item_id,
            product=product,
            item_name=item_name,
            buyer_username=buyer_username,
            chat_id=chat_id,
            sale_price=sale_price,
            delivered_data=delivered_account,
            status=final_status,
        )

    def _record_and_notify_deal(
        self,
        deal_id: str,
        item_id: str,
        product: dict,
        item_name: str,
        buyer_username: str,
        chat_id: str,
        sale_price: float,
        delivered_data: str,
        status: str,
        extra_warning: str = "",
    ):
        deal_comm = (
            product["custom_deal_commission_pct"]
            if product["custom_deal_commission_pct"] is not None
            else float(self.cfg.get("deal_commission_pct", 10.0))
        )
        with_comm = (
            product["custom_withdraw_commission_pct"]
            if product["custom_withdraw_commission_pct"] is not None
            else float(self.cfg.get("withdraw_commission_pct", 6.0))
        )
        comm_mode = self.cfg.get("commission_mode", "sequential")
        cost_price = float(product.get("cost_price") or 0.0)

        saved_deal = self.db.record_deal(
            deal_id=deal_id,
            item_id=item_id,
            product_id=product["id"],
            item_name=item_name,
            buyer_username=buyer_username,
            chat_id=chat_id,
            sale_price=sale_price,
            cost_price=cost_price,
            premium_cost=0.0,
            deal_commission_pct=deal_comm,
            withdraw_commission_pct=with_comm,
            commission_mode=comm_mode,
            delivered_data=delivered_data,
            status=status,
        )

        lines = [
            f"🛒 <b>Новая покупка на Playerok!</b>",
            f"📦 Товар: <b>{item_name}</b>",
            f"👤 Покупатель: <code>{buyer_username}</code>",
            f"💵 Цена продажи: <b>{saved_deal['sale_price']:.2f} ₽</b>",
            f"📉 Комиссия ({deal_comm:g}% + {with_comm:g}%): <b>-{saved_deal['commission_amount']:.2f} ₽</b> "
            f"(к выводу: {saved_deal['payout_after_commission']:.2f} ₽)",
            f"🏷 Себестоимость: <b>-{saved_deal['cost_price']:.2f} ₽</b>",
            f"💰 Чистая прибыль (до вычета премиума при релисте): <b>{saved_deal['net_profit']:+.2f} ₽</b>",
            f"📌 Статус заказа: <b>{'Выполнен (SENT) ✅' if status == 'SENT' else 'Оплачен (ожидает выполнения)'}</b>",
        ]
        if delivered_data:
            lines.append(f"🔑 Выдан аккаунт: <code>{delivered_data}</code>")
            lines.append(f"📦 Остаток в стоке: <b>{self.db.get_stock_count(product['id'])} шт.</b>")
        if extra_warning:
            lines.append(f"\n{extra_warning}")
        if chat_id:
            lines.append("\n💬 <i>Ответьте (Reply) на это сообщение, чтобы написать покупателю в чат Playerok.</i>")

        self.notify_tg(
            "\n".join(lines),
            meta={"playerok_chat_id": chat_id, "buyer_username": buyer_username, "item_name": item_name}
            if chat_id
            else None,
        )

    # ---------- 2. Обработка проданных лотов: Автовыставление и Премиум ----------

    def _poll_sold_items(self):
        sold_items = self._fetch_all_sold_items()
        new_sold = [it for it in sold_items if not self.db.is_sold_item_processed(it.id)]
        if not new_sold:
            return
        self.log(f"Найдено новых проданных лотов: {len(new_sold)}")
        for profile_item in new_sold:
            try:
                self._handle_sold_item(profile_item.id)
            except (BotCheckDetectedException, UnauthorizedError):
                raise
            except Exception as e:
                self.stats["errors"] += 1
                self.log(f"Не удалось переоформить лот {profile_item.id}: {e}")
                self.notify_tg(f"❌ <b>Ошибка автовыставления лота {profile_item.id}:</b>\n<code>{e}</code>")
            finally:
                self.db.mark_sold_item_processed(profile_item.id)

    def _fetch_items_by_statuses(self, statuses: list, max_pages: int = 10) -> list:
        result = []
        after_cursor = None
        pages = 0
        while pages < max_pages:
            page = self.acc.get_my_items(
                statuses=statuses,
                count=24,
                after_cursor=after_cursor,
            )
            items = getattr(page, "items", []) or []
            result.extend(items)
            pages += 1
            page_info = getattr(page, "page_info", None)
            if not page_info or not getattr(page_info, "has_next_page", False):
                break
            after_cursor = getattr(page_info, "end_cursor", None)
        return result

    def _fetch_all_sold_items(self) -> list:
        raw = self._fetch_items_by_statuses([ItemStatuses.SOLD], max_pages=10)
        return [
            it for it in raw
            if getattr(it, "status", None) is None
            or "SOLD" in str(getattr(it.status, "name", it.status)).upper()
        ]

    def _handle_sold_item(self, item_id: str):
        sold_item = self.acc.get_item(id=item_id)
        self.plugins.fire_item_sold(self, sold_item)

        cat_id = getattr(getattr(sold_item, "category", None), "id", "") or ""
        default_prio = self._normalize_priority_mode(self.cfg.get("priority_preference", "cheapest_premium"))
        product = self.db.get_or_create_product(
            name=sold_item.name,
            last_item_id=sold_item.id,
            category_id=cat_id,
            last_price=float(getattr(sold_item, "price", 0) or 0),
            default_priority=default_prio,
        )

        if not product["auto_relist"]:
            self.log(f"Автовыставление для «{sold_item.name}» выключено в настройках товара — пропускаю.")
            return

        if product["auto_delivery"] or product["fill_item_data_on_relist"]:
            stock_cnt = self.db.get_stock_count(product["id"])
            if stock_cnt <= 0:
                msg = (
                    f"⛔ <b>Автовыставление товара «{sold_item.name}» остановлено!</b>\n"
                    f"В базе уникальных аккаунтов осталось <b>0 шт.</b>\n"
                    f"Пополните сток в карточке товара, чтобы бот снова выставил лот."
                )
                self.log(f"Стоп релиста «{sold_item.name}»: пустой сток аккаунтов.")
                self.notify_tg(msg)
                return

        self.log(f"Переоформляю: «{sold_item.name}» (было продано за {sold_item.price} ₽)")

        options = self._reconstruct_item_options(sold_item)

        data_fields = []
        next_stock_used = None
        for df in (getattr(sold_item, "data_fields", None) or []):
            if getattr(df, "value", None) is None:
                continue
            df_type = getattr(df, "type", None)
            if df_type is not None and str(df_type).endswith("OBTAINING_DATA"):
                continue

            val = df.value
            if product["fill_item_data_on_relist"] and next_stock_used is None:
                popped = self.db.pop_next_stock_item(
                    product["id"], deal_id=f"relist_of_{sold_item.id}", buyer_username="ITEM_DATA_AUTO"
                )
                if popped:
                    val = popped["account_data"]
                    next_stock_used = popped

            data_fields.append(
                GameCategoryDataField(
                    id=df.id,
                    label=df.label,
                    type=df.type,
                    input_type=df.input_type,
                    copyable=df.copyable,
                    hidden=df.hidden,
                    required=df.required,
                    value=val,
                )
            )

        attachments = []
        for att in (getattr(sold_item, "attachments", None) or []):
            att_url = getattr(att, "url", None)
            if not att_url:
                continue
            try:
                resp = requests.get(att_url, timeout=20)
                resp.raise_for_status()
                attachments.append(resp.content)
            except Exception as e:
                self.log(f"  Не удалось скачать вложение {att_url}: {e}")

        if product.get("price_override") and float(product["price_override"]) > 0:
            new_price = int(round(float(product["price_override"])))
        else:
            new_price = int(round(sold_item.price * float(self.cfg.get("price_multiplier", 1.0))))

        obt_type_id = getattr(getattr(sold_item, "obtaining_type", None), "id", None)
        new_item = self.acc.create_item(
            game_category_id=cat_id,
            obtaining_type_id=obt_type_id,
            name=sold_item.name,
            price=new_price,
            description=sold_item.description,
            options=options,
            data_fields=data_fields,
            attachments=attachments,
        )

        priority_id, priority_price, priority_label, fallback_reason = self._choose_priority_status_for_product(
            new_item.id, new_price, product
        )

        published = self.acc.publish_item(
            item_id=new_item.id,
            priority_status_id=priority_id,
            transaction_provider_id=TransactionProviderIds.LOCAL,
        )

        self.db.update_product_field(product["id"], "last_item_id", str(published.id))
        self.db.update_product_field(product["id"], "last_price", float(published.price))

        deal_comm = (
            product["custom_deal_commission_pct"]
            if product["custom_deal_commission_pct"] is not None
            else float(self.cfg.get("deal_commission_pct", 10.0))
        )
        with_comm = (
            product["custom_withdraw_commission_pct"]
            if product["custom_withdraw_commission_pct"] is not None
            else float(self.cfg.get("withdraw_commission_pct", 6.0))
        )
        updated_deal = self.db.attach_relist_premium_cost(
            old_item_id=sold_item.id,
            product_id=product["id"],
            item_name=sold_item.name,
            sale_price=float(sold_item.price),
            cost_price=float(product.get("cost_price") or 0.0),
            premium_cost=float(priority_price),
            new_item_id=str(published.id),
            deal_commission_pct=deal_comm,
            withdraw_commission_pct=with_comm,
            commission_mode=self.cfg.get("commission_mode", "sequential"),
        )

        self.stats["relisted"] += 1
        self.log(
            f"  Готово -> новый лот id={published.id}, цена={published.price} ₽, "
            f"приоритет={priority_label} ({priority_price} ₽), чистая прибыль={updated_deal['net_profit']:+.2f} ₽"
        )
        self.plugins.fire_item_relisted(self, sold_item, published)

        msg_lines = [
            f"♻️ <b>Товар автоматически выставлен заново!</b>",
            f"📦 Товар: <b>{sold_item.name}</b>",
            f"🆔 Новый ID: <code>{published.id}</code> (цена: <b>{published.price} ₽</b>)",
            f"💎 Статус приоритета: <b>{priority_label}</b> (списано: <b>{priority_price:.2f} ₽</b>)",
        ]
        if fallback_reason:
            msg_lines.append(f"⚠️ <i>{fallback_reason}</i>")
        msg_lines.extend(
            [
                "",
                f"📊 <b>Итоговый расчёт по продаже:</b>",
                f"• Продажа: <b>{updated_deal['sale_price']:.2f} ₽</b>",
                f"• Комиссия ({deal_comm:g}% + {with_comm:g}%): <b>-{updated_deal['commission_amount']:.2f} ₽</b>",
                f"• Себестоимость: <b>-{updated_deal['cost_price']:.2f} ₽</b>",
                f"• Премиум при выставлении: <b>-{updated_deal['premium_cost']:.2f} ₽</b>",
                f"💰 <b>Чистая прибыль: {updated_deal['net_profit']:+.2f} ₽</b>",
            ]
        )
        self.notify_tg("\n".join(msg_lines))

    def _reconstruct_item_options(self, sold_item) -> list:
        options = []
        attributes = getattr(sold_item, "attributes", None) or {}
        if not attributes:
            return options

        cat_options_map = {}
        cat_id = getattr(getattr(sold_item, "category", None), "id", None)
        if cat_id and hasattr(self.acc, "get_game_category"):
            try:
                cat_info = self.acc.get_game_category(id=cat_id)
                for opt in getattr(cat_info, "options", []) or []:
                    if getattr(opt, "field", None) and str(getattr(opt, "value", "")) == str(
                        attributes.get(opt.field, "")
                    ):
                        cat_options_map[opt.field] = opt
            except Exception:
                pass

        for field_name, value in attributes.items():
            matched = cat_options_map.get(field_name)
            if matched:
                options.append(matched)
            else:
                options.append(
                    GameCategoryOption(
                        id="",
                        group="",
                        label="",
                        type=GameCategoryOptionTypes.SELECTOR,
                        field=field_name,
                        value=value,
                        value_range_limit=None,
                    )
                )
        return options

    @staticmethod
    def _normalize_priority_mode(mode: str) -> str:
        if mode in ("default_free", "free", "none"):
            return "free"
        if mode == "most_expensive":
            return "most_expensive"
        return "cheapest_premium"

    def _choose_priority_status_for_product(
        self, item_id: str, price: int, product: dict
    ) -> tuple[str, float, str, str]:
        statuses = self.acc.get_item_priority_statuses(item_id=item_id, item_price=price)
        premium = [s for s in statuses if getattr(s, "type", None) == PriorityTypes.PREMIUM or getattr(s, "price", 0) > 0]
        default = [s for s in statuses if getattr(s, "type", None) == PriorityTypes.DEFAULT or getattr(s, "price", 0) == 0]

        mode = self._normalize_priority_mode(product.get("priority_mode") or "cheapest_premium")
        fallback_reason = ""

        free_choice = min(default or statuses, key=lambda s: float(getattr(s, "price", 0) or 0))

        if mode == "free":
            chosen = free_choice
            return chosen.id, float(getattr(chosen, "price", 0) or 0), "Без премиума (Бесплатный)", ""

        if mode == "most_expensive":
            pool = premium or statuses
            chosen = max(pool, key=lambda s: float(getattr(s, "price", 0) or 0))
            label = "Максимальный премиум"
        else:
            pool = premium or statuses
            chosen = min(pool, key=lambda s: float(getattr(s, "price", 0) or 0))
            label = "Премиум (дешёвый)"

        chosen_price = float(getattr(chosen, "price", 0) or 0)

        min_bal = float(self.cfg.get("min_balance_for_premium", 0.0) or 0.0)
        if chosen_price > 0 and min_bal > 0:
            cur_bal = get_account_balance(self.acc)
            if cur_bal is not None and (cur_bal - chosen_price) < min_bal:
                fallback_reason = (
                    f"Премиум ({chosen_price:.0f} ₽) отменён: баланс ({cur_bal:.0f} ₽) "
                    f"ниже защитного порога ({min_bal:.0f} ₽). Выставлено бесплатно."
                )
                return free_choice.id, float(getattr(free_choice, "price", 0) or 0), "Без премиума (защита баланса)", fallback_reason

        if chosen_price > 0 and self.cfg.get("protect_negative_profit", True):
            deal_comm = (
                product["custom_deal_commission_pct"]
                if product["custom_deal_commission_pct"] is not None
                else float(self.cfg.get("deal_commission_pct", 10.0))
            )
            with_comm = (
                product["custom_withdraw_commission_pct"]
                if product["custom_withdraw_commission_pct"] is not None
                else float(self.cfg.get("withdraw_commission_pct", 6.0))
            )
            sim = calculate_net_profit(
                sale_price=float(price),
                cost_price=float(product.get("cost_price") or 0.0),
                premium_cost=chosen_price,
                deal_commission_pct=deal_comm,
                withdraw_commission_pct=with_comm,
                commission_mode=self.cfg.get("commission_mode", "sequential"),
            )
            if sim["net_profit"] < 0:
                fallback_reason = (
                    f"Премиум ({chosen_price:.0f} ₽) увёл бы сделку в минус ({sim['net_profit']:+.2f} ₽). "
                    f"Лот выставлен бесплатно."
                )
                return free_choice.id, float(getattr(free_choice, "price", 0) or 0), "Без премиума (защита прибыли)", fallback_reason

        return chosen.id, chosen_price, label, fallback_reason

    # ---------- 3. Автоответчик, Чаты и Напоминания подтвердить заказ ----------

    def _on_incoming_chat_event(self, event):
        msg = getattr(event, "message", None)
        chat = getattr(event, "chat", None)
        if not msg or not chat:
            return
        sender = getattr(msg, "user", None)
        if sender and getattr(sender, "id", None) == getattr(self.acc, "id", None):
            return

        sender_name = getattr(sender, "username", "Покупатель") if sender else "Покупатель"
        text = getattr(msg, "text", "") or ""
        chat_id = str(getattr(chat, "id", ""))
        if not text or not chat_id:
            return

        auto_reply = self.db.find_matching_auto_reply(text)
        auto_replied_note = ""
        if auto_reply:
            try:
                self.acc.send_message(chat_id=chat_id, text=auto_reply)
                auto_replied_note = f"\n🤖 <i>Автоответчик отправил: «{auto_reply}»</i>"
            except Exception as e:
                self.log(f"Ошибка отправки автоответа в чат {chat_id}: {e}")

        tg_text = (
            f"💬 <b>Новое сообщение на Playerok</b>\n"
            f"👤 От: <code>{sender_name}</code>\n"
            f"📝 Текст: {text}"
            f"{auto_replied_note}\n\n"
            f"<i>Сделайте Reply на это сообщение, чтобы ответить покупателю.</i>"
        )
        self.notify_tg(
            tg_text,
            meta={"playerok_chat_id": chat_id, "buyer_username": sender_name, "item_name": ""},
        )

    def _check_deal_reminders(self):
        reminder_hours = float(self.cfg.get("reminder_hours", 12) or 0)
        if reminder_hours <= 0:
            return
        reminder_tpl = (self.cfg.get("reminder_text") or "").strip()
        if not reminder_tpl:
            return

        deals_to_remind = self.db.get_deals_needing_reminder(int(reminder_hours * 3600))
        for d in deals_to_remind:
            chat_id = d.get("chat_id")
            if not chat_id:
                self.db.mark_deal_reminder_sent(d["deal_id"])
                continue
            text = format_template(
                reminder_tpl,
                buyer=d.get("buyer_username") or "Покупатель",
                item_name=d.get("item_name") or "",
                deal_id=d.get("deal_id") or "",
                price=int(float(d.get("sale_price") or 0)),
            )
            try:
                self.acc.send_message(chat_id=chat_id, text=text)
                self.db.mark_deal_reminder_sent(d["deal_id"])
                self.log(f"Отправлено напоминание подтвердить заказ по сделке #{d['deal_id']}")
            except Exception as e:
                self.log(f"Не удалось отправить напоминание по сделке #{d['deal_id']}: {e}")
