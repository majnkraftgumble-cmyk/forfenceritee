"""
Точка входа Playerok Bot v2.
По умолчанию запускает Telegram-бота (core/tg_bot.py).
Для запуска старого оконного интерфейса Tkinter используйте: python main.py --gui
"""
import sys

from core import config as cfgmod


def main():
    if "--gui" in sys.argv:
        from gui import run as run_gui
        run_gui()
        return

    cfg = cfgmod.load_config()
    if not (cfg.get("tg_bot_token") or "").strip():
        print("=" * 60)
        print("Первый запуск Telegram-бота для Playerok")
        print("=" * 60)
        try:
            tg_token = input("Введите токен вашего Telegram-бота (от @BotFather): ").strip()
            admin_id_raw = input("Введите ваш Telegram ID (или нажмите Enter для автоопределения при /start): ").strip()
        except EOFError:
            tg_token = ""
            admin_id_raw = ""

        if not tg_token:
            print("Ошибка: укажите 'tg_bot_token' в файле data/config.json и перезапустите main.py")
            sys.exit(1)

        cfg["tg_bot_token"] = tg_token
        if admin_id_raw.isdigit():
            cfg["tg_admin_ids"] = [int(admin_id_raw)]
        cfgmod.save_config(cfg)
        print("Настройки сохранены в data/config.json!\n")

    from core.tg_bot import run_telegram_bot
    run_telegram_bot()


if __name__ == "__main__":
    main()
