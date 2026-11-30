"""
База данных SQLite для хранения:
1. Индивидуальных настроек каждого товара (products):
   - автовыполнение заказа (auto_complete)
   - автосообщение после автовыполнения (post_complete_message)
   - автовыдача уникальных аккаунтов (auto_delivery, delivery_template, fill_item_data_on_relist)
   - себестоимость товара и индивидуальные комиссии (cost_price, custom_deal_commission_pct, custom_withdraw_commission_pct)
   - автовыставление после покупки и настройка премиума (auto_relist, priority_mode, price_override)
2. Базы (очереди) уникальных аккаунтов для автовыдачи (stock_items)
3. Истории сделок и расчёта чистой прибыли за вычетом комиссий и стоимости премиума (deals)
4. Шаблонов автоответчика (auto_replies) и связок чатов для ответа через Reply в Telegram (chat_links)
"""
import os
import sqlite3
import threading
import time
from typing import Any

from . import config as cfgmod

DEFAULT_DB_PATH = os.path.join(cfgmod.DATA_DIR, "bot_database.db")


def normalize_product_key(name: str) -> str:
    """Нормализует название товара для надёжной привязки настроек при пересоздании лота."""
    return " ".join((name or "").strip().lower().split())


def calculate_net_profit(
    sale_price: float,
    cost_price: float = 0.0,
    premium_cost: float = 0.0,
    deal_commission_pct: float = 10.0,
    withdraw_commission_pct: float = 6.0,
    commission_mode: str = "sequential",
) -> dict[str, float]:
    """
    Рассчитывает чистую прибыль по формуле:
    - В режиме 'sequential' (по умолчанию на Playerok):
        1) Площадка берёт deal_commission_pct (например 10%) с цены продажи:
           after_deal = sale_price * (1 - deal_commission_pct / 100)
        2) При выводе берётся withdraw_commission_pct (например 6%) от суммы на балансе:
           payout = after_deal * (1 - withdraw_commission_pct / 100)
    - В режиме 'additive' (суммарный процент):
        payout = sale_price * (1 - (deal_commission_pct + withdraw_commission_pct) / 100)
    - Чистая прибыль:
        net_profit = payout - cost_price - premium_cost
    """
    sale_price = float(sale_price or 0.0)
    cost_price = float(cost_price or 0.0)
    premium_cost = float(premium_cost or 0.0)
    deal_pct = max(0.0, float(deal_commission_pct or 0.0))
    withdraw_pct = max(0.0, float(withdraw_commission_pct or 0.0))

    if commission_mode == "additive":
        total_pct = min(100.0, deal_pct + withdraw_pct)
        after_deal = round(sale_price * (1.0 - deal_pct / 100.0), 2)
        payout = round(sale_price * (1.0 - total_pct / 100.0), 2)
    else:
        after_deal = sale_price * (1.0 - deal_pct / 100.0)
        payout = round(after_deal * (1.0 - withdraw_pct / 100.0), 2)
        after_deal = round(after_deal, 2)

    commission_amount = round(sale_price - payout, 2)
    net_profit = round(payout - cost_price - premium_cost, 2)

    return {
        "sale_price": round(sale_price, 2),
        "deal_commission_pct": deal_pct,
        "withdraw_commission_pct": withdraw_pct,
        "after_deal_commission": after_deal,
        "commission_amount": commission_amount,
        "payout_after_commission": payout,
        "cost_price": round(cost_price, 2),
        "premium_cost": round(premium_cost, 2),
        "net_profit": net_profit,
    }


class Database:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        cfgmod.ensure_data_dir()
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()
        self._migrate_legacy_processed_ids()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_key TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    last_item_id TEXT DEFAULT '',
                    category_id TEXT DEFAULT '',
                    last_price REAL DEFAULT 0,
                    cost_price REAL DEFAULT 0,
                    custom_deal_commission_pct REAL DEFAULT NULL,
                    custom_withdraw_commission_pct REAL DEFAULT NULL,
                    auto_complete INTEGER DEFAULT 1,
                    post_complete_message TEXT DEFAULT '',
                    auto_delivery INTEGER DEFAULT 0,
                    delivery_template TEXT DEFAULT '🔑 Ваши данные от аккаунта «{item_name}»:\n\n{account_data}',
                    fill_item_data_on_relist INTEGER DEFAULT 0,
                    auto_relist INTEGER DEFAULT 1,
                    priority_mode TEXT DEFAULT 'cheapest_premium',
                    price_override REAL DEFAULT NULL,
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS stock_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    account_data TEXT NOT NULL,
                    status TEXT DEFAULT 'available',
                    deal_id TEXT DEFAULT NULL,
                    buyer_username TEXT DEFAULT NULL,
                    added_at INTEGER DEFAULT 0,
                    used_at INTEGER DEFAULT NULL,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_stock_product_status
                ON stock_items(product_id, status, id);

                CREATE TABLE IF NOT EXISTS deals (
                    deal_id TEXT PRIMARY KEY,
                    item_id TEXT DEFAULT '',
                    product_id INTEGER DEFAULT NULL,
                    item_name TEXT NOT NULL,
                    buyer_username TEXT DEFAULT '',
                    chat_id TEXT DEFAULT '',
                    sale_price REAL DEFAULT 0,
                    deal_commission_pct REAL DEFAULT 10.0,
                    withdraw_commission_pct REAL DEFAULT 6.0,
                    commission_amount REAL DEFAULT 0,
                    payout_after_commission REAL DEFAULT 0,
                    cost_price REAL DEFAULT 0,
                    premium_cost REAL DEFAULT 0,
                    net_profit REAL DEFAULT 0,
                    delivered_data TEXT DEFAULT '',
                    status TEXT DEFAULT 'PAID',
                    relisted_new_item_id TEXT DEFAULT '',
                    reminder_sent INTEGER DEFAULT 0,
                    created_at INTEGER DEFAULT 0,
                    sent_at INTEGER DEFAULT NULL,
                    confirmed_at INTEGER DEFAULT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_deals_created_at ON deals(created_at);
                CREATE INDEX IF NOT EXISTS idx_deals_product_id ON deals(product_id);

                CREATE TABLE IF NOT EXISTS auto_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT NOT NULL,
                    reply_text TEXT NOT NULL,
                    match_mode TEXT DEFAULT 'contains',
                    enabled INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS processed_sold_items (
                    item_id TEXT PRIMARY KEY,
                    processed_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS processed_deals (
                    deal_id TEXT PRIMARY KEY,
                    last_status TEXT DEFAULT '',
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_links (
                    tg_message_id INTEGER PRIMARY KEY,
                    playerok_chat_id TEXT NOT NULL,
                    buyer_username TEXT DEFAULT '',
                    item_name TEXT DEFAULT '',
                    created_at INTEGER DEFAULT 0
                );
                """
            )
            conn.commit()

    def _migrate_legacy_processed_ids(self):
        legacy_ids = cfgmod.load_processed_ids()
        if not legacy_ids:
            return
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO processed_sold_items(item_id, processed_at) VALUES (?, ?)",
                [(str(item_id), now) for item_id in legacy_ids],
            )
            conn.commit()

    # -------------------- KV State & Processed IDs --------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            conn.commit()

    def is_sold_item_processed(self, item_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_sold_items WHERE item_id = ?", (str(item_id),)
            ).fetchone()
            return bool(row)

    def mark_sold_item_processed(self, item_id: str):
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO processed_sold_items(item_id, processed_at) VALUES (?, ?)",
                (str(item_id), now),
            )
            conn.commit()

    def mark_many_sold_items_processed(self, item_ids: list[str]):
        if not item_ids:
            return
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO processed_sold_items(item_id, processed_at) VALUES (?, ?)",
                [(str(i), now) for i in item_ids],
            )
            conn.commit()

    def get_processed_deal_status(self, deal_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT last_status FROM processed_deals WHERE deal_id = ?", (str(deal_id),)
            ).fetchone()
            return row["last_status"] if row else None

    def set_processed_deal_status(self, deal_id: str, status: str):
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO processed_deals(deal_id, last_status, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(deal_id) DO UPDATE SET last_status = excluded.last_status, updated_at = excluded.updated_at",
                (str(deal_id), str(status), now),
            )
            conn.commit()

    # -------------------- Товары (Products) --------------------

    def get_or_create_product(
        self,
        name: str,
        last_item_id: str = "",
        category_id: str = "",
        last_price: float = 0.0,
        default_priority: str = "cheapest_premium",
    ) -> dict[str, Any]:
        pkey = normalize_product_key(name)
        if not pkey:
            pkey = f"item_{last_item_id or int(time.time())}"
        now = int(time.time())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE product_key = ?", (pkey,)
            ).fetchone()
            if row:
                updates = []
                params = []
                if last_item_id:
                    updates.append("last_item_id = ?")
                    params.append(str(last_item_id))
                if category_id:
                    updates.append("category_id = ?")
                    params.append(str(category_id))
                if last_price and last_price > 0:
                    updates.append("last_price = ?")
                    params.append(float(last_price))
                if updates:
                    updates.append("updated_at = ?")
                    params.append(now)
                    params.append(row["id"])
                    conn.execute(
                        f"UPDATE products SET {', '.join(updates)} WHERE id = ?",
                        params,
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM products WHERE id = ?", (row["id"],)).fetchone()
                return self._enrich_product_dict(conn, dict(row))

            cursor = conn.execute(
                """
                INSERT INTO products(
                    product_key, name, last_item_id, category_id, last_price,
                    priority_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pkey,
                    name.strip() or pkey,
                    str(last_item_id or ""),
                    str(category_id or ""),
                    float(last_price or 0.0),
                    default_priority if default_priority in ("free", "cheapest_premium", "most_expensive") else "cheapest_premium",
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM products WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return self._enrich_product_dict(conn, dict(row))

    def _enrich_product_dict(self, conn: sqlite3.Connection, prod: dict[str, Any]) -> dict[str, Any]:
        stock_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM stock_items WHERE product_id = ? AND status = 'available'",
            (prod["id"],),
        ).fetchone()
        used_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM stock_items WHERE product_id = ? AND status = 'used'",
            (prod["id"],),
        ).fetchone()
        prod["stock_available"] = stock_row["cnt"] if stock_row else 0
        prod["stock_used"] = used_row["cnt"] if used_row else 0
        return prod

    def get_product_by_id(self, product_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE id = ?", (int(product_id),)).fetchone()
            if not row:
                return None
            return self._enrich_product_dict(conn, dict(row))

    def get_product_by_name(self, name: str) -> dict[str, Any] | None:
        pkey = normalize_product_key(name)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE product_key = ?", (pkey,)).fetchone()
            if not row:
                return None
            return self._enrich_product_dict(conn, dict(row))

    def list_products(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
            return [self._enrich_product_dict(conn, dict(r)) for r in rows]

    def update_product_field(self, product_id: int, field: str, value: Any) -> dict[str, Any] | None:
        allowed_fields = {
            "name",
            "last_item_id",
            "category_id",
            "last_price",
            "cost_price",
            "custom_deal_commission_pct",
            "custom_withdraw_commission_pct",
            "auto_complete",
            "post_complete_message",
            "auto_delivery",
            "delivery_template",
            "fill_item_data_on_relist",
            "auto_relist",
            "priority_mode",
            "price_override",
        }
        if field not in allowed_fields:
            raise ValueError(f"Недопустимое поле товара: {field}")
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE products SET {field} = ?, updated_at = ? WHERE id = ?",
                (value, now, int(product_id)),
            )
            conn.commit()
        return self.get_product_by_id(product_id)

    def delete_product(self, product_id: int):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM stock_items WHERE product_id = ?", (int(product_id),))
            conn.execute("DELETE FROM products WHERE id = ?", (int(product_id),))
            conn.commit()

    # -------------------- Склад уникальных аккаунтов (Stock) --------------------

    def add_stock_items(self, product_id: int, accounts: list[str], deduplicate: bool = True) -> int:
        cleaned = [line.strip() for line in accounts if line and line.strip()]
        if not cleaned:
            return 0
        now = int(time.time())
        added = 0
        with self._lock, self._connect() as conn:
            existing = set()
            if deduplicate:
                rows = conn.execute(
                    "SELECT account_data FROM stock_items WHERE product_id = ? AND status = 'available'",
                    (int(product_id),),
                ).fetchall()
                existing = {r["account_data"] for r in rows}

            for acc_str in cleaned:
                if deduplicate and acc_str in existing:
                    continue
                conn.execute(
                    "INSERT INTO stock_items(product_id, account_data, status, added_at) VALUES (?, ?, 'available', ?)",
                    (int(product_id), acc_str, now),
                )
                existing.add(acc_str)
                added += 1
            conn.commit()
        return added

    def get_stock_count(self, product_id: int) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stock_items WHERE product_id = ? AND status = 'available'",
                (int(product_id),),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_available_stock(self, product_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM stock_items WHERE product_id = ? AND status = 'available' ORDER BY id ASC LIMIT ?",
                (int(product_id), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def peek_next_stock_item(self, product_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stock_items WHERE product_id = ? AND status = 'available' ORDER BY id ASC LIMIT 1",
                (int(product_id),),
            ).fetchone()
            return dict(row) if row else None

    def pop_next_stock_item(
        self, product_id: int, deal_id: str = "", buyer_username: str = ""
    ) -> dict[str, Any] | None:
        """
        Атомарно забирает первый доступный уникальный аккаунт из очереди (FIFO)
        и помечает его как использованный ('used').
        """
        now = int(time.time())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stock_items WHERE product_id = ? AND status = 'available' ORDER BY id ASC LIMIT 1",
                (int(product_id),),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE stock_items SET status = 'used', deal_id = ?, buyer_username = ?, used_at = ? WHERE id = ?",
                (str(deal_id or ""), str(buyer_username or ""), now, row["id"]),
            )
            conn.commit()
            result = dict(row)
            result["status"] = "used"
            result["deal_id"] = str(deal_id or "")
            result["buyer_username"] = str(buyer_username or "")
            result["used_at"] = now
            return result

    def clear_available_stock(self, product_id: int) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM stock_items WHERE product_id = ? AND status = 'available'",
                (int(product_id),),
            )
            conn.commit()
            return cur.rowcount

    # -------------------- Финансы и Сделки (Deals & Net Profit) --------------------

    def record_deal(
        self,
        deal_id: str,
        item_id: str,
        product_id: int | None,
        item_name: str,
        buyer_username: str,
        chat_id: str,
        sale_price: float,
        cost_price: float,
        premium_cost: float,
        deal_commission_pct: float,
        withdraw_commission_pct: float,
        commission_mode: str = "sequential",
        delivered_data: str = "",
        status: str = "PAID",
    ) -> dict[str, Any]:
        calc = calculate_net_profit(
            sale_price=sale_price,
            cost_price=cost_price,
            premium_cost=premium_cost,
            deal_commission_pct=deal_commission_pct,
            withdraw_commission_pct=withdraw_commission_pct,
            commission_mode=commission_mode,
        )
        now = int(time.time())
        sent_at = now if status in ("SENT", "CONFIRMED") else None
        confirmed_at = now if status == "CONFIRMED" else None

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM deals WHERE deal_id = ?", (str(deal_id),)
            ).fetchone()
            if existing:
                # Сохраняем уже выданные данные или стоимость премиума, если они были записаны ранее
                delivered_data = delivered_data or existing["delivered_data"]
                if premium_cost <= 0 and existing["premium_cost"] > 0:
                    premium_cost = existing["premium_cost"]
                    calc = calculate_net_profit(
                        sale_price=sale_price,
                        cost_price=cost_price,
                        premium_cost=premium_cost,
                        deal_commission_pct=deal_commission_pct,
                        withdraw_commission_pct=withdraw_commission_pct,
                        commission_mode=commission_mode,
                    )
                conn.execute(
                    """
                    UPDATE deals SET
                        item_id = ?, product_id = ?, item_name = ?, buyer_username = ?, chat_id = ?,
                        sale_price = ?, deal_commission_pct = ?, withdraw_commission_pct = ?,
                        commission_amount = ?, payout_after_commission = ?, cost_price = ?,
                        premium_cost = ?, net_profit = ?, delivered_data = ?, status = ?,
                        sent_at = COALESCE(sent_at, ?), confirmed_at = COALESCE(confirmed_at, ?)
                    WHERE deal_id = ?
                    """,
                    (
                        str(item_id or existing["item_id"]),
                        product_id if product_id is not None else existing["product_id"],
                        item_name or existing["item_name"],
                        buyer_username or existing["buyer_username"],
                        str(chat_id or existing["chat_id"]),
                        calc["sale_price"],
                        calc["deal_commission_pct"],
                        calc["withdraw_commission_pct"],
                        calc["commission_amount"],
                        calc["payout_after_commission"],
                        calc["cost_price"],
                        calc["premium_cost"],
                        calc["net_profit"],
                        delivered_data,
                        status,
                        sent_at,
                        confirmed_at,
                        str(deal_id),
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO deals(
                        deal_id, item_id, product_id, item_name, buyer_username, chat_id,
                        sale_price, deal_commission_pct, withdraw_commission_pct,
                        commission_amount, payout_after_commission, cost_price,
                        premium_cost, net_profit, delivered_data, status,
                        created_at, sent_at, confirmed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(deal_id),
                        str(item_id or ""),
                        product_id,
                        item_name,
                        buyer_username or "",
                        str(chat_id or ""),
                        calc["sale_price"],
                        calc["deal_commission_pct"],
                        calc["withdraw_commission_pct"],
                        calc["commission_amount"],
                        calc["payout_after_commission"],
                        calc["cost_price"],
                        calc["premium_cost"],
                        calc["net_profit"],
                        delivered_data,
                        status,
                        now,
                        sent_at,
                        confirmed_at,
                    ),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM deals WHERE deal_id = ?", (str(deal_id),)).fetchone()
            return dict(row)

    def attach_relist_premium_cost(
        self,
        old_item_id: str,
        product_id: int | None,
        item_name: str,
        sale_price: float,
        cost_price: float,
        premium_cost: float,
        new_item_id: str,
        deal_commission_pct: float,
        withdraw_commission_pct: float,
        commission_mode: str = "sequential",
    ) -> dict[str, Any]:
        """
        Привязывает стоимость купленного премиума при автовыставлении к соответствующей сделке
        (по item_id или последней сделке этого товара без записанного премиума) и пересчитывает чистую прибыль.
        Если сделка ещё не была создана (например, сработал только поллинг SOLD-лотов), создаёт запись.
        """
        with self._lock, self._connect() as conn:
            row = None
            if old_item_id:
                row = conn.execute(
                    "SELECT * FROM deals WHERE item_id = ? ORDER BY created_at DESC LIMIT 1",
                    (str(old_item_id),),
                ).fetchone()
            if not row and product_id is not None:
                row = conn.execute(
                    "SELECT * FROM deals WHERE product_id = ? AND relisted_new_item_id = '' ORDER BY created_at DESC LIMIT 1",
                    (int(product_id),),
                ).fetchone()

            if row:
                calc = calculate_net_profit(
                    sale_price=row["sale_price"] or sale_price,
                    cost_price=row["cost_price"] if row["cost_price"] > 0 else cost_price,
                    premium_cost=premium_cost,
                    deal_commission_pct=row["deal_commission_pct"],
                    withdraw_commission_pct=row["withdraw_commission_pct"],
                    commission_mode=commission_mode,
                )
                conn.execute(
                    """
                    UPDATE deals SET
                        cost_price = ?, premium_cost = ?, net_profit = ?, relisted_new_item_id = ?
                    WHERE deal_id = ?
                    """,
                    (
                        calc["cost_price"],
                        calc["premium_cost"],
                        calc["net_profit"],
                        str(new_item_id or ""),
                        row["deal_id"],
                    ),
                )
                conn.commit()
                updated = conn.execute(
                    "SELECT * FROM deals WHERE deal_id = ?", (row["deal_id"],)
                ).fetchone()
                return dict(updated)

        synthetic_deal_id = f"sold_{old_item_id or int(time.time())}"
        deal = self.record_deal(
            deal_id=synthetic_deal_id,
            item_id=old_item_id,
            product_id=product_id,
            item_name=item_name,
            buyer_username="",
            chat_id="",
            sale_price=sale_price,
            cost_price=cost_price,
            premium_cost=premium_cost,
            deal_commission_pct=deal_commission_pct,
            withdraw_commission_pct=withdraw_commission_pct,
            commission_mode=commission_mode,
            status="RELISTED",
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE deals SET relisted_new_item_id = ? WHERE deal_id = ?",
                (str(new_item_id or ""), synthetic_deal_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM deals WHERE deal_id = ?", (synthetic_deal_id,)).fetchone()
            return dict(row)

    def get_profit_summary(self, since_ts: int = 0) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS deals_count,
                    COALESCE(SUM(sale_price), 0) AS gross_revenue,
                    COALESCE(SUM(commission_amount), 0) AS total_commission,
                    COALESCE(SUM(payout_after_commission), 0) AS total_payout,
                    COALESCE(SUM(cost_price), 0) AS total_cost,
                    COALESCE(SUM(premium_cost), 0) AS total_premium,
                    COALESCE(SUM(net_profit), 0) AS total_net_profit
                FROM deals
                WHERE created_at >= ?
                """,
                (int(since_ts),),
            ).fetchone()
            by_product_rows = conn.execute(
                """
                SELECT
                    item_name,
                    COUNT(*) AS count,
                    COALESCE(SUM(sale_price), 0) AS gross,
                    COALESCE(SUM(cost_price), 0) AS cost,
                    COALESCE(SUM(premium_cost), 0) AS premium,
                    COALESCE(SUM(net_profit), 0) AS net_profit
                FROM deals
                WHERE created_at >= ?
                GROUP BY item_name
                ORDER BY net_profit DESC
                """,
                (int(since_ts),),
            ).fetchall()

            return {
                "deals_count": int(row["deals_count"] or 0),
                "gross_revenue": round(float(row["gross_revenue"] or 0.0), 2),
                "total_commission": round(float(row["total_commission"] or 0.0), 2),
                "total_payout": round(float(row["total_payout"] or 0.0), 2),
                "total_cost": round(float(row["total_cost"] or 0.0), 2),
                "total_premium": round(float(row["total_premium"] or 0.0), 2),
                "total_net_profit": round(float(row["total_net_profit"] or 0.0), 2),
                "by_product": [dict(r) for r in by_product_rows],
            }

    def list_recent_deals(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM deals ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_deals_needing_reminder(self, older_than_sec: int) -> list[dict[str, Any]]:
        cutoff = int(time.time()) - int(older_than_sec)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM deals
                WHERE status = 'SENT'
                  AND reminder_sent = 0
                  AND chat_id != ''
                  AND sent_at IS NOT NULL
                  AND sent_at <= ?
                """,
                (cutoff,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_deal_reminder_sent(self, deal_id: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE deals SET reminder_sent = 1 WHERE deal_id = ?", (str(deal_id),)
            )
            conn.commit()

    def update_deal_status(self, deal_id: str, new_status: str):
        now = int(time.time())
        with self._lock, self._connect() as conn:
            if new_status == "CONFIRMED":
                conn.execute(
                    "UPDATE deals SET status = ?, confirmed_at = ? WHERE deal_id = ?",
                    (new_status, now, str(deal_id)),
                )
            elif new_status == "SENT":
                conn.execute(
                    "UPDATE deals SET status = ?, sent_at = COALESCE(sent_at, ?) WHERE deal_id = ?",
                    (new_status, now, str(deal_id)),
                )
            else:
                conn.execute(
                    "UPDATE deals SET status = ? WHERE deal_id = ?",
                    (new_status, str(deal_id)),
                )
            conn.commit()

    # -------------------- Автоответчик (Auto-Replies) --------------------

    def list_auto_replies(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if only_enabled:
                rows = conn.execute(
                    "SELECT * FROM auto_replies WHERE enabled = 1 ORDER BY id ASC"
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM auto_replies ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def add_auto_reply(self, keyword: str, reply_text: str, match_mode: str = "contains") -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO auto_replies(keyword, reply_text, match_mode, enabled) VALUES (?, ?, ?, 1)",
                (keyword.strip().lower(), reply_text.strip(), match_mode),
            )
            conn.commit()
            return cur.lastrowid

    def toggle_auto_reply(self, reply_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT enabled FROM auto_replies WHERE id = ?", (int(reply_id),)).fetchone()
            if not row:
                return False
            new_val = 0 if row["enabled"] else 1
            conn.execute("UPDATE auto_replies SET enabled = ? WHERE id = ?", (new_val, int(reply_id)))
            conn.commit()
            return bool(new_val)

    def delete_auto_reply(self, reply_id: int):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM auto_replies WHERE id = ?", (int(reply_id),))
            conn.commit()

    def find_matching_auto_reply(self, incoming_text: str) -> str | None:
        text_norm = (incoming_text or "").strip().lower()
        if not text_norm:
            return None
        rules = self.list_auto_replies(only_enabled=True)
        for rule in rules:
            kw = (rule["keyword"] or "").strip().lower()
            if not kw:
                continue
            if rule["match_mode"] == "exact" and text_norm == kw:
                return rule["reply_text"]
            if rule["match_mode"] != "exact" and kw in text_norm:
                return rule["reply_text"]
        return None

    # -------------------- Связка чатов Playerok <-> Telegram Reply --------------------

    def save_chat_link(
        self, tg_message_id: int, playerok_chat_id: str, buyer_username: str = "", item_name: str = ""
    ):
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO chat_links(
                    tg_message_id, playerok_chat_id, buyer_username, item_name, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (int(tg_message_id), str(playerok_chat_id), buyer_username or "", item_name or "", now),
            )
            conn.commit()

    def get_chat_link(self, tg_message_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_links WHERE tg_message_id = ?", (int(tg_message_id),)
            ).fetchone()
            return dict(row) if row else None
