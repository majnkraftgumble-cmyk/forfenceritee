"""
В опубликованном pip-пакете PlayerokAPI (1.1) папка playerokapi/listener/
не содержит __init__.py, из-за чего она не попадает в сборку пакета и
`from playerokapi.listener.listener import EventListener` падает с ImportError.

Этот скрипт докачивает listener.py и events.py из репозитория на GitHub и
кладёт их в установленный пакет вместе с __init__.py, чтобы EventListener заработал.

Запусти один раз после `pip install`:
    python fix_playerokapi.py

Без этого шага приложение всё равно работает (движок использует поллинг),
просто плагины, завязанные на живые события (on_deal_paid, on_new_message),
не будут вызываться.
"""
import os
import urllib.request
import playerokapi

RAW_BASE = "https://raw.githubusercontent.com/alleexxeeyy/PlayerokAPI/main/playerokapi/listener"


def main():
    pkg_dir = os.path.dirname(playerokapi.__file__)
    listener_dir = os.path.join(pkg_dir, "listener")
    os.makedirs(listener_dir, exist_ok=True)

    files = ["listener.py", "events.py"]
    for fname in files:
        url = f"{RAW_BASE}/{fname}"
        dest = os.path.join(listener_dir, fname)
        print(f"Скачиваю {url} -> {dest}")
        urllib.request.urlretrieve(url, dest)

    init_path = os.path.join(listener_dir, "__init__.py")
    if not os.path.exists(init_path):
        with open(init_path, "w", encoding="utf-8") as f:
            f.write("")
        print(f"Создан {init_path}")

    print("Готово. Проверяю импорт...")
    try:
        from playerokapi.listener.listener import EventListener  # noqa
        print("EventListener успешно импортирован — всё ок.")
    except Exception as e:
        print(f"Импорт всё ещё не работает: {e}")


if __name__ == "__main__":
    main()
