import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from core import config as cfgmod
from core.api_client import build_account, LISTENER_AVAILABLE
from core.relist_engine import RelistEngine
from core.plugin_manager import discover_plugins


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Playerok Relister")
        self.geometry("820x600")

        self.cfg = cfgmod.load_config()
        self.acc = None
        self.engine: RelistEngine | None = None
        self._log_queue: "queue.Queue[str]" = queue.Queue()

        self._build_ui()
        self._poll_log_queue()

    # ---------------- UI ----------------

    def _build_ui(self):
        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True)

        self.tab_dashboard = ttk.Frame(notebook)
        self.tab_settings = ttk.Frame(notebook)
        self.tab_plugins = ttk.Frame(notebook)

        notebook.add(self.tab_dashboard, text="Панель управления")
        notebook.add(self.tab_settings, text="Настройки аккаунта")
        notebook.add(self.tab_plugins, text="Плагины")

        self._build_dashboard_tab()
        self._build_settings_tab()
        self._build_plugins_tab()

    def _build_dashboard_tab(self):
        frame = self.tab_dashboard

        top = ttk.Frame(frame)
        top.pack(fill="x", padx=10, pady=10)

        self.btn_start = ttk.Button(top, text="▶ Запустить", command=self._on_start)
        self.btn_start.pack(side="left", padx=5)
        self.btn_stop = ttk.Button(top, text="■ Остановить", command=self._on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=5)

        self.status_label = ttk.Label(top, text="Статус: остановлен", foreground="red")
        self.status_label.pack(side="left", padx=20)

        listener_text = "listener: доступен" if LISTENER_AVAILABLE else "listener: недоступен (см. README, работает поллинг)"
        ttk.Label(top, text=listener_text, foreground=("green" if LISTENER_AVAILABLE else "orange")).pack(side="right", padx=5)

        self.log_text = tk.Text(frame, height=30, state="disabled", bg="#111", fg="#0f0", font=("Consolas", 10))
        self.log_text.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def _build_settings_tab(self):
        frame = self.tab_settings
        pad = {"padx": 10, "pady": 6}

        ttk.Label(frame, text="Токен аккаунта (token):").grid(row=0, column=0, sticky="w", **pad)
        self.entry_token = ttk.Entry(frame, width=70, show="*")
        self.entry_token.grid(row=0, column=1, **pad)
        self.entry_token.insert(0, self.cfg.get("token", ""))

        ttk.Label(frame, text="__ddg5_ (обход DDoS-Guard):").grid(row=1, column=0, sticky="w", **pad)
        self.entry_ddg5 = ttk.Entry(frame, width=70, show="*")
        self.entry_ddg5.grid(row=1, column=1, **pad)
        self.entry_ddg5.insert(0, self.cfg.get("ddg5", ""))

        ttk.Label(frame, text="User-Agent:").grid(row=2, column=0, sticky="w", **pad)
        self.entry_ua = ttk.Entry(frame, width=70)
        self.entry_ua.grid(row=2, column=1, **pad)
        self.entry_ua.insert(0, self.cfg.get("user_agent", ""))

        ttk.Label(frame, text="Прокси (user:pass@ip:port, необязательно):").grid(row=3, column=0, sticky="w", **pad)
        self.entry_proxy = ttk.Entry(frame, width=70)
        self.entry_proxy.grid(row=3, column=1, **pad)
        self.entry_proxy.insert(0, self.cfg.get("proxy", ""))

        ttk.Label(frame, text="Интервал проверки продаж (сек):").grid(row=4, column=0, sticky="w", **pad)
        self.entry_interval = ttk.Entry(frame, width=15)
        self.entry_interval.grid(row=4, column=1, sticky="w", **pad)
        self.entry_interval.insert(0, str(self.cfg.get("poll_interval_sec", 30)))

        ttk.Label(frame, text="Множитель цены при переоформлении (1.0 = как было):").grid(row=5, column=0, sticky="w", **pad)
        self.entry_multiplier = ttk.Entry(frame, width=15)
        self.entry_multiplier.grid(row=5, column=1, sticky="w", **pad)
        self.entry_multiplier.insert(0, str(self.cfg.get("price_multiplier", 1.0)))

        ttk.Label(frame, text="Какой статус приоритета покупать:").grid(row=6, column=0, sticky="w", **pad)
        self.combo_priority = ttk.Combobox(frame, state="readonly", width=30, values=[
            "cheapest_premium", "most_expensive", "default_free",
        ])
        self.combo_priority.set(self.cfg.get("priority_preference", "cheapest_premium"))
        self.combo_priority.grid(row=6, column=1, sticky="w", **pad)

        ttk.Button(frame, text="💾 Сохранить настройки", command=self._on_save_settings).grid(
            row=7, column=1, sticky="w", padx=10, pady=15
        )

    def _build_plugins_tab(self):
        frame = self.tab_plugins
        ttk.Label(frame, text="Доступные плагины (папка plugins/):").pack(anchor="w", padx=10, pady=10)

        self.plugin_vars: dict[str, tk.BooleanVar] = {}
        plugins_container = ttk.Frame(frame)
        plugins_container.pack(fill="x", padx=10)

        enabled = set(self.cfg.get("enabled_plugins") or [])
        for plugin in discover_plugins():
            var = tk.BooleanVar(value=(plugin.name in enabled))
            self.plugin_vars[plugin.name] = var
            cb = ttk.Checkbutton(plugins_container, text=f"{plugin.name} — {plugin.description}", variable=var)
            cb.pack(anchor="w", pady=2)

        ttk.Button(frame, text="💾 Сохранить и перезагрузить плагины", command=self._on_save_plugins).pack(
            anchor="w", padx=10, pady=15
        )

    # ---------------- обработчики ----------------

    def _log(self, text: str):
        self._log_queue.put(text)

    def _poll_log_queue(self):
        try:
            while True:
                text = self._log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", text + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(200, self._poll_log_queue)

    def _on_save_settings(self):
        self.cfg["token"] = self.entry_token.get().strip()
        self.cfg["ddg5"] = self.entry_ddg5.get().strip()
        self.cfg["user_agent"] = self.entry_ua.get().strip()
        self.cfg["proxy"] = self.entry_proxy.get().strip()
        try:
            self.cfg["poll_interval_sec"] = int(self.entry_interval.get().strip())
        except ValueError:
            self.cfg["poll_interval_sec"] = 30
        try:
            self.cfg["price_multiplier"] = float(self.entry_multiplier.get().strip())
        except ValueError:
            self.cfg["price_multiplier"] = 1.0
        self.cfg["priority_preference"] = self.combo_priority.get()
        cfgmod.save_config(self.cfg)
        messagebox.showinfo("Готово", "Настройки сохранены.")

    def _on_save_plugins(self):
        enabled = [name for name, var in self.plugin_vars.items() if var.get()]
        self.cfg["enabled_plugins"] = enabled
        cfgmod.save_config(self.cfg)
        if self.engine:
            self.engine.plugins.reload(enabled)
        messagebox.showinfo("Готово", "Список плагинов сохранён.")

    def _on_start(self):
        self._on_save_settings()
        if not self.cfg.get("token"):
            messagebox.showerror("Ошибка", "Укажи токен аккаунта на вкладке «Настройки аккаунта».")
            return

        def worker():
            try:
                self._log("Авторизация в Playerok...")
                self.acc = build_account(self.cfg)
                self._log(f"Успешно вошли как: {self.acc.username} (id={self.acc.id})")
                self.engine = RelistEngine(self.acc, self.cfg, log_callback=self._log)
                self.engine.start()
                self.btn_start.configure(state="disabled")
                self.btn_stop.configure(state="normal")
                self.status_label.configure(text="Статус: работает", foreground="green")
            except Exception as e:
                self._log(f"Ошибка запуска: {e}")
                messagebox.showerror("Ошибка запуска", str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_stop(self):
        if self.engine:
            self.engine.stop()
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.status_label.configure(text="Статус: остановлен", foreground="red")


def run():
    app = App()
    app.mainloop()
