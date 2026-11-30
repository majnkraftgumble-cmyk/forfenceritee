"""
Обёртка над playerokapi.account.Account и EventListener.
Сохраняет обратную совместимость с исходным репозиторием и добавляет:
- авто-починку отсутствующего cacert.pem в пакете playerokapi (баг упаковки pip-версии PlayerokAPI)
- авто-нормализацию любого формата прокси (user:pass@ip:port, ip:port:user:pass, http://...)
- поддержку авторизации как через token + ddg5, так и через полную строку cookies
- безопасный импорт исключений и типов (с фоллбэком для оффлайн-тестов)
- горячее переподключение при обновлении кук или прокси через Telegram
"""
import os
import shutil

try:
    import playerokapi
    from playerokapi.account import Account
    PLAYEROKAPI_INSTALLED = True
except Exception:
    playerokapi = None
    Account = None
    PLAYEROKAPI_INSTALLED = False


def ensure_playerokapi_cacert():
    """
    В pip-пакете PlayerokAPI забыли включить файл cacert.pem в сборку (setup.py без package_data),
    из-за чего Account.__init__ падает с FileNotFoundError: '.../playerokapi/cacert.pem'.
    Эта функция автоматически копирует cacert.pem из пакета certifi в папку playerokapi.
    """
    if playerokapi is None:
        return
    try:
        pkg_dir = os.path.dirname(playerokapi.__file__)
        target_cert = os.path.join(pkg_dir, "cacert.pem")
        if os.path.exists(target_cert) and os.path.getsize(target_cert) > 0:
            return
        try:
            import certifi
            shutil.copyfile(certifi.where(), target_cert)
            return
        except Exception:
            pass
        import urllib.request
        urllib.request.urlretrieve("https://curl.se/ca/cacert.pem", target_cert)
    except Exception as e:
        print(f"[api_client] Предупреждение при проверке cacert.pem: {e}")


ensure_playerokapi_cacert()

try:
    from playerokapi.listener.listener import EventListener  # noqa: F401
    LISTENER_AVAILABLE = True
except Exception:
    EventListener = None
    LISTENER_AVAILABLE = False

try:
    from playerokapi.exceptions import (
        BotCheckDetectedException,
        UnauthorizedError,
        RequestPlayerokError,
        RequestSendingError,
    )
except Exception:
    class BotCheckDetectedException(Exception):
        pass

    class UnauthorizedError(Exception):
        pass

    class RequestPlayerokError(Exception):
        pass

    class RequestSendingError(Exception):
        pass


def normalize_proxy(raw_proxy: str | None) -> str | None:
    """
    Приводит прокси к формату `user:pass@ip:port` или `ip:port`, который требует PlayerokAPI.
    Поддерживает входные форматы:
    - user:pass@ip:port
    - http://user:pass@ip:port или https://user:pass@ip:port
    - ip:port:user:pass
    - ip:port
    """
    if not raw_proxy:
        return None
    p = raw_proxy.strip()
    if not p:
        return None
    for prefix in ("http://", "https://", "socks5://", "socks4://"):
        if p.lower().startswith(prefix):
            p = p[len(prefix):]
            break
    # Если прокси дали в формате ip:port:user:pass (4 части через двоеточие без @)
    if "@" not in p and p.count(":") == 3:
        ip, port, user, pw = p.split(":", 3)
        p = f"{user}:{pw}@{ip}:{port}"
    return p


def get_requests_proxies(raw_proxy: str | None) -> dict[str, str] | None:
    """Возвращает словарь proxies для стандартной библиотеки requests (скачивание картинок)."""
    norm = normalize_proxy(raw_proxy)
    if not norm:
        return None
    url = f"http://{norm}"
    return {"http": url, "https": url}


def build_account(cfg: dict):
    """Создаёт и инициализирует экземпляр Account из словаря конфигурации."""
    if Account is None:
        raise RuntimeError(
            "Библиотека playerokapi не установлена. Выполните: python -m pip install -r requirements.txt"
        )
    ensure_playerokapi_cacert()
    proxy = normalize_proxy(cfg.get("proxy"))
    user_agent = (cfg.get("user_agent") or "").strip() or None
    cookies_str = (cfg.get("cookies_str") or "").strip()
    token = (cfg.get("token") or "").strip() or None
    ddg5 = (cfg.get("ddg5") or "").strip() or None

    if cookies_str:
        acc = Account(
            cookies=cookies_str,
            user_agent=user_agent,
            proxy=proxy,
        ).get()
    else:
        acc = Account(
            token=token,
            ddg5=ddg5,
            user_agent=user_agent,
            proxy=proxy,
        ).get()
    return acc


def get_account_balance(acc) -> float | None:
    """Безопасно извлекает текущий баланс аккаунта Playerok (если доступен в профиле)."""
    try:
        profile = getattr(acc, "profile", None)
        if profile and getattr(profile, "balance", None) is not None:
            val = getattr(profile.balance, "value", None)
            if val is not None:
                return float(val)
    except Exception:
        pass
    return None
