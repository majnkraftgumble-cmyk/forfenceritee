"""
Хранение и загрузка настроек приложения.
Все данные хранятся локально в data/config.json и data/bot_database.db.
Создано на базе исходного core/config.py с расширением под Telegram-бота и финансовый учёт.
"""
import json
import os
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

_config_lock = threading.RLock()

DEFAULT_CONFIG = {
    # Настройки сессии Playerok (из исходного бота)
    "token": "",
    "ddg5": "",
    "cookies_str": "",
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "proxy": "",                                # прокси для Playerok: user:pass@ip:port или ip:port
    "tg_proxy": "",                             # прокси для самого Telegram-бота (если ТГ заблокирован без ВПН)
    "poll_interval_sec": 30,                    # интервал поллинга продаж и сделок (сек)
    "priority_preference": "cheapest_premium",  # глобальный дефолт: cheapest_premium | most_expensive | free
    "price_multiplier": 1.0,                    # множитель цены по умолчанию (1.0 = без изменений)
    "enabled_plugins": [],

    # Настройки Telegram-бота
    "tg_bot_token": "",                         # токен бота от @BotFather
    "tg_admin_ids": [],                         # список Telegram ID владельцев (например [123456789])
    "auto_start_engine": True,                  # автозапуск движка при старте ТГ-бота

    # Настройки комиссий и защиты прибыли
    "deal_commission_pct": 10.0,                # комиссия Playerok с продажи товара (%)
    "withdraw_commission_pct": 6.0,             # комиссия при выводе средств (%)
    "commission_mode": "sequential",            # sequential (сначала 10%, затем 6% от остатка) | additive (10%+6%=16%)
    "min_balance_for_premium": 0.0,             # минимальный баланс аккаунта для покупки премиума (₽)
    "protect_negative_profit": True,            # не покупать премиум, если чистая прибыль с ним уходит в минус

    # Уведомления, склад и напоминания
    "low_stock_threshold": 3,                   # уведомлять, когда уникальных аккаунтов <= N шт.
    "reminder_hours": 12,                       # через сколько часов напомнить покупателю подтвердить заказ (0 = выкл)
    "reminder_text": (
        "Здравствуйте, {buyer}! Если с товаром «{item_name}» всё отлично, "
        "подтвердите, пожалуйста, выполнение заказа на странице сделки и при желании оставьте отзыв. Спасибо!"
    ),
}


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def load_config() -> dict:
    with _config_lock:
        ensure_data_dir()
        if not os.path.exists(CONFIG_PATH):
            save_config(DEFAULT_CONFIG)
            return dict(DEFAULT_CONFIG)
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        if os.environ.get("TG_BOT_TOKEN"):
            merged["tg_bot_token"] = os.environ["TG_BOT_TOKEN"].strip()
        if os.environ.get("PLAYEROK_TOKEN"):
            merged["token"] = os.environ["PLAYEROK_TOKEN"].strip()
        if os.environ.get("TG_ADMIN_IDS"):
            raw_ids = os.environ["TG_ADMIN_IDS"].split(",")
            merged["tg_admin_ids"] = [int(x.strip()) for x in raw_ids if x.strip().isdigit()]
        return merged


def save_config(cfg: dict):
    with _config_lock:
        ensure_data_dir()
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)


def get_processed_store_path() -> str:
    ensure_data_dir()
    return os.path.join(DATA_DIR, "processed_sold_items.json")


def load_processed_ids() -> set:
    path = get_processed_store_path()
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as f:
        try:
            return set(json.load(f))
        except Exception:
            return set()


def save_processed_ids(ids: set):
    path = get_processed_store_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(list(ids), f, ensure_ascii=False, indent=2)
