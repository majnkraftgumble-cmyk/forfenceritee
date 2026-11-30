"""
ПРИМЕР ПЛАГИНА: кастомный хук для доп. логики.

Основная автовыдача уникальных аккаунтов, автовыполнение и автосообщения теперь
встроены прямо в ядро (core/relist_engine.py + core/database.py) и настраиваются
через Telegram-бота (core/tg_bot.py) индивидуально для каждого товара.

Этот файл оставлен как пример расширения через PluginManager, если вы захотите
добавить собственные вебхуки или кастомные действия.
"""
from core.plugin_manager import Plugin
from core.relist_engine import ItemDealStatuses


class AutoDeliveryPlugin(Plugin):
    name = "example_autodelivery"
    description = "Демо-пример пользовательского плагина (основная автовыдача уже встроена в ТГ-бота)."

    def on_item_sold(self, engine, sold_item):
        engine.log(f"[plugin:example_autodelivery] Лот продан: {sold_item.name} (id={sold_item.id})")

    def on_item_relisted(self, engine, old_item, new_item):
        engine.log(f"[plugin:example_autodelivery] Лот {old_item.id} перевыставлен как {new_item.id}")

    def on_deal_paid(self, engine, deal):
        pass
