"""Performance settings (1.4.0 fix 4), tuned on the load test of v1.4.0 for the free hosting
plan: 0.2 vCPU and 512 MB of memory.

Every setting is read once at start from the environment (.env). Nothing has to be set: the
defaults below are the values measured on 0.2 vCPU. In brackets: the v1.4.0 value, which
restores the old behaviour of that one setting.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time


def _int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return min(high, max(low, value))


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None or not raw.strip() else raw.strip().lower() in ("1", "true", "yes", "on")


# Picture cards: zlib level instead of optimize=True (3x less CPU per card, file ~6% larger).
# [PERF_PNG_OPTIMIZE=1]
PNG_OPTIMIZE = _bool("PERF_PNG_OPTIMIZE", False)
PNG_LEVEL = _int("PERF_PNG_LEVEL", 6, 0, 9)
# Service channel check (3 Bot API calls) reused for this many seconds; an upload error
# resets it at once. [0]
CHANNEL_CHECK_TTL = _int("PERF_CHANNEL_CHECK_TTL", 600, 0, 3600)
# Cards waiting or in work before «Очередь занята». [4]
SHARE_QUEUE_MAX = _int("PERF_SHARE_QUEUE_MAX", 8, 1, 64)
# Draw the next card while the previous one uploads (still one drawing and one upload at a
# time). [0]
SHARE_PIPELINE = _bool("PERF_SHARE_PIPELINE", True)
# Mini App API protection, all users together: requests per minute and requests in work.
# 1800 matches what 0.2 vCPU serves with these optimizations (~1000 active users at ~1.8
# requests per minute each); with 1200 the bot refused 14% of requests at 800 active users
# while the processor was half idle. Requests in work stay capped, so an overloaded bot still
# answers «Слишком много запросов» at once instead of queueing. [1200, 64]
API_GLOBAL_PER_MIN = _int("PERF_API_GLOBAL_PER_MIN", 1800, 60, 100000)
API_INFLIGHT = _int("PERF_API_INFLIGHT", 64, 4, 1024)
# Finding group members through getChatMember: checks per group view, checks per second for
# the whole bot (0 = no limit), checks at a time, and whether the places summary of the
# «Рейтинг» tab also checks. [25, no limit, 1, yes]
MEMBER_CHECKS_PER_CALL = _int("PERF_MEMBER_CHECKS_PER_CALL", 25, 0, 200)
MEMBER_CHECKS_PER_SEC = _int("PERF_MEMBER_CHECKS_PER_SEC", 10, 0, 1000)
MEMBER_CHECK_CONCURRENCY = _int("PERF_MEMBER_CHECK_CONCURRENCY", 5, 1, 50)
PLACES_DISCOVERY = _bool("PERF_PLACES_DISCOVERY", False)
# Mini App open: rewrite the user's row only when the name changed or the row is older than
# this many seconds. [0 = on every request]
USER_TOUCH_SECONDS = _int("PERF_USER_TOUCH_SECONDS", 3600, 0, 86400)
# Global rating: seconds between recomputes caused only by saved forecasts. [30]
RATING_MIN_INTERVAL = _int("PERF_RATING_MIN_INTERVAL", 30, 0, 3600)
# Global rating: when only forecasts changed, answer with the current table at once and
# recompute it in the background (the table may lag by one recompute). Release v1.0 (BUG-08): on
# by default; 1.4.x had it off, and with 50 000 players the rating tab waited 10-13 s for every
# recompute on the 0.2 vCPU stand. New results are still computed before the answer. [1]
RATING_BACKGROUND = _bool("PERF_RATING_BACKGROUND", True)
# Memory (glibc on Linux, as in the Docker image): at most this many malloc arenas, and blocks
# from this size up go straight back to the system when freed. Load test, 0.2 vCPU: memory of
# the bot 320–395 → 195–240 MB at the same speed. [0 = glibc default]
# 1.4.0 fix 10: stage notifications in private chats, messages per second for the whole bot.
# Telegram allows about 30 per second to different chats; groups and answers need the rest.
NOTIFY_PER_SEC = _int("PERF_NOTIFY_PER_SEC", 10, 1, 25)
MALLOC_ARENA_MAX = _int("PERF_MALLOC_ARENA_MAX", 2, 0, 64)
MALLOC_MMAP_THRESHOLD = _int("PERF_MALLOC_MMAP_THRESHOLD", 131072, 0, 32 * 1024 * 1024)
MEMORY_STATUS = "не применялось"


class TokenBucket:
    """Process-wide rate limit: take() is False when the budget is spent (never waits)."""

    def __init__(self, rate: float, burst: float | None = None):
        self.rate = float(rate)
        self.capacity = float(burst if burst is not None else max(1.0, rate))
        self.tokens = self.capacity
        self.at = time.monotonic()

    def take(self) -> bool:
        if self.rate <= 0:
            return True
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


MEMBER_CHECKS = TokenBucket(MEMBER_CHECKS_PER_SEC, burst=MEMBER_CHECKS_PER_SEC * 3)


M_MMAP_THRESHOLD = -3   # glibc malloc.h
M_ARENA_MAX = -8


def apply_memory() -> str:
    """Sets the two glibc malloc options at start, before worker threads exist. The same values
    can also come as MALLOC_ARENA_MAX / MALLOC_MMAP_THRESHOLD_ from the Docker image; setting
    them here keeps them after an update of the code without rebuilding the image. Does nothing
    outside Linux or without glibc."""
    global MEMORY_STATUS
    if not sys.platform.startswith("linux"):
        MEMORY_STATUS = "не Linux, без изменений"
        return MEMORY_STATUS
    try:
        mallopt = ctypes.CDLL(None).mallopt
    except (OSError, AttributeError):
        MEMORY_STATUS = "нет glibc, без изменений"
        return MEMORY_STATUS
    mallopt.argtypes = (ctypes.c_int, ctypes.c_int)
    mallopt.restype = ctypes.c_int
    done = []
    if MALLOC_ARENA_MAX and mallopt(M_ARENA_MAX, MALLOC_ARENA_MAX) == 1:
        done.append(f"арен {MALLOC_ARENA_MAX}")
    if MALLOC_MMAP_THRESHOLD and mallopt(M_MMAP_THRESHOLD, MALLOC_MMAP_THRESHOLD) == 1:
        done.append(f"mmap от {MALLOC_MMAP_THRESHOLD // 1024} КБ")
    MEMORY_STATUS = ", ".join(done) or "по умолчанию glibc"
    return MEMORY_STATUS


def summary() -> str:
    """One line for the start log (no secrets here)."""
    png = "optimize" if PNG_OPTIMIZE else f"zlib {PNG_LEVEL}"
    return (f"картинки PNG {png}, очередь {SHARE_QUEUE_MAX}, конвейер {'да' if SHARE_PIPELINE else 'нет'}, "
            f"проверка канала {CHANNEL_CHECK_TTL} с; Mini App {API_GLOBAL_PER_MIN}/мин и {API_INFLIGHT} одновременно; "
            f"getChatMember {MEMBER_CHECKS_PER_CALL} за просмотр, {MEMBER_CHECKS_PER_SEC}/с, по {MEMBER_CHECK_CONCURRENCY}, "
            f"места {'с проверкой' if PLACES_DISCOVERY else 'по сохранённым'}; профиль раз в {USER_TOUCH_SECONDS} с; "
            f"рейтинг раз в {RATING_MIN_INTERVAL} с{', в фоне' if RATING_BACKGROUND else ''}; "
            f"уведомления в личку {NOTIFY_PER_SEC}/с; память: {MEMORY_STATUS}")
