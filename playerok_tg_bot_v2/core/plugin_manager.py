"""
Менеджер плагинов.

Чтобы добавить новую функцию (например автовыдачу) — создай файл в папке plugins/,
например plugins/my_feature.py, и определи в нём класс-наследник Plugin.
Он будет подхвачен автоматически при следующем запуске (или через reload_plugins()).

Доступные хуки (переопредели нужные методы в своём плагине):
    on_start(engine)                      -- движок запущен
    on_stop(engine)                        -- движок остановлен
    on_item_sold(engine, sold_item)        -- предмет продан (до пересоздания)
    on_item_relisted(engine, old_item, new_item)  -- предмет успешно выставлен заново
    on_deal_paid(engine, deal)             -- новая сделка оплачена покупателем (если доступен listener)
    on_new_message(engine, event)          -- новое сообщение в чате (если доступен listener)

engine — это экземпляр RelistEngine (core/relist_engine.py), через него доступны:
    engine.acc      -- объект Account (все методы API)
    engine.log(text) -- вывести строку в лог GUI
    engine.cfg       -- текущий конфиг (dict)
"""
import importlib.util
import inspect
import os

PLUGINS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugins")


class Plugin:
    """Базовый класс плагина. Наследуйся от него в своих плагинах."""
    name = "unnamed_plugin"
    description = ""

    def on_start(self, engine):
        pass

    def on_stop(self, engine):
        pass

    def on_item_sold(self, engine, sold_item):
        pass

    def on_item_relisted(self, engine, old_item, new_item):
        pass

    def on_deal_paid(self, engine, deal):
        pass

    def on_new_message(self, engine, event):
        pass


def discover_plugins() -> list[Plugin]:
    """Сканирует папку plugins/ и возвращает список экземпляров найденных плагинов."""
    plugins = []
    if not os.path.isdir(PLUGINS_DIR):
        return plugins

    for filename in sorted(os.listdir(PLUGINS_DIR)):
        if not filename.endswith(".py") or filename.startswith("_"):
            continue
        filepath = os.path.join(PLUGINS_DIR, filename)
        module_name = f"playerok_relister_plugin_{filename[:-3]}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, filepath)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as e:
            print(f"[plugin_manager] Не удалось загрузить плагин {filename}: {e}")
            continue

        for _, obj in inspect.getmembers(module, inspect.isclass):
            if issubclass(obj, Plugin) and obj is not Plugin:
                try:
                    plugins.append(obj())
                except Exception as e:
                    print(f"[plugin_manager] Не удалось создать экземпляр плагина {obj}: {e}")
    return plugins


class PluginManager:
    def __init__(self):
        self.plugins: list[Plugin] = []

    def reload(self, enabled_names: list[str] | None = None):
        all_plugins = discover_plugins()
        if enabled_names is None:
            self.plugins = all_plugins
        else:
            self.plugins = [p for p in all_plugins if p.name in enabled_names]

    def available_plugin_names(self) -> list[str]:
        return [p.name for p in discover_plugins()]

    def _dispatch(self, hook_name: str, engine, *args):
        for plugin in self.plugins:
            try:
                getattr(plugin, hook_name)(engine, *args)
            except Exception as e:
                engine.log(f"[plugin:{plugin.name}] ошибка в {hook_name}: {e}")

    def fire_start(self, engine):
        self._dispatch("on_start", engine)

    def fire_stop(self, engine):
        self._dispatch("on_stop", engine)

    def fire_item_sold(self, engine, sold_item):
        self._dispatch("on_item_sold", engine, sold_item)

    def fire_item_relisted(self, engine, old_item, new_item):
        self._dispatch("on_item_relisted", engine, old_item, new_item)

    def fire_deal_paid(self, engine, deal):
        self._dispatch("on_deal_paid", engine, deal)

    def fire_new_message(self, engine, event):
        self._dispatch("on_new_message", engine, event)
