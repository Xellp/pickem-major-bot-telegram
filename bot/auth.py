"""Проверка подписи initData из Telegram Mini App.

https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode


# One bounded clock-skew allowance shared by the verifier and the group-launch
# freshness check (v1.3.1; the group check previously allowed no skew at all).
FUTURE_SKEW = 60


class AuthError(Exception):
    """Authentication failure with a stable, non-secret reason code (v1.3.1)."""
    def __init__(self, message: str, code: str = "auth_invalid"):
        super().__init__(message)
        self.code = code


def _secret(bot_token: str) -> bytes:
    return hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()


def validate_init_data(init_data: str, bot_token: str, max_age: int = 86400,
                       now: float | None = None) -> dict[str, Any]:
    """Проверяет initData и возвращает поля (user — уже словарь)."""
    if not bot_token or not init_data or len(init_data) > 16384:
        raise AuthError("Откройте Pick'em через кнопку в Telegram-боте", "auth_missing")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
    except ValueError as exc:
        raise AuthError("Повреждённые данные авторизации", "auth_malformed") from exc
    data = dict(pairs)
    if len(data) != len(pairs):
        raise AuthError("Повторяющиеся поля авторизации", "auth_malformed")
    received = data.pop("hash", None)
    if not received or len(received) != 64 or any(c not in "0123456789abcdef" for c in received):
        raise AuthError("Нет подписи данных авторизации", "auth_malformed")
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    calculated = hmac.new(_secret(bot_token), check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received):
        raise AuthError("Неверная подпись — переоткройте приложение", "auth_invalid")
    try:
        raw_date=data.get("auth_date","")
        if not re.fullmatch(r"[0-9]{1,12}",raw_date):raise ValueError()
        auth_date = int(raw_date)
    except ValueError:
        auth_date = 0
    now = time.time() if now is None else now
    if auth_date <= 0:
        raise AuthError("Повреждённые данные авторизации", "auth_malformed")
    if auth_date > now + FUTURE_SKEW:
        raise AuthError("Время устройства или сервера расходится — откройте приложение заново", "auth_future")
    if max_age and now - auth_date > max_age:
        raise AuthError("Сессия устарела — закройте и снова откройте приложение", "auth_expired")
    def unique(pairs):
        obj={}
        for key,value in pairs:
            if key in obj:raise ValueError("duplicate")
            obj[key]=value
        return obj
    try:
        user = json.loads(data.get("user") or "null",object_pairs_hook=unique)
    except ValueError:
        user = None
    if not isinstance(user, dict) or type(user.get("id")) is not int or not 0 < user["id"] < 2**63:
        raise AuthError("В данных авторизации нет пользователя", "auth_malformed")
    result: dict[str, Any] = dict(data)
    result["user"] = user
    return result


def sign_init_data(fields: dict[str, Any], bot_token: str) -> str:
    """Собирает подписанную строку initData (для тестов и локальной отладки)."""
    data = {k: (json.dumps(v, ensure_ascii=False, separators=(",", ":")) if isinstance(v, dict) else str(v))
            for k, v in fields.items()}
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    data["hash"] = hmac.new(_secret(bot_token), check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)
