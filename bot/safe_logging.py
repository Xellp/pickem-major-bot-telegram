"""Do not emit raw HTTP/Telegram payloads, URLs with secrets or tracebacks."""
import logging
import os
import re
import signal
from urllib.parse import urlsplit

_SENSITIVE = re.compile(r"(?i)(?:authorization|initdata|init_data|x-telegram-init-data|steamidkey|steam_encryption_key|bot_token|api_key|steam_api_key|code|token|hash|key)\s*['\"]?\s*[:=]\s*[^\s&,;]+")
_URL = re.compile(r"https?://[^\s<>\"']+")
_CODE = re.compile(r"\b[A-Za-z0-9]{4}-[A-Za-z0-9]{5}-[A-Za-z0-9]{4}\b")
_TG_TOKEN = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b")

def redact(message):
    for name in ("BOT_TOKEN","PANDASCORE_API_TOKEN","STEAM_API_KEY","STEAM_ENCRYPTION_KEY","CLOUDFLARED_TOKEN","HLTV_PROXY","UPDATE_MANIFEST_URL"):
        value=os.getenv(name)
        if value: message=message.replace(value,"[secret]")
    message=re.sub(r"(?i)(authorization|x-telegram-init-data|initdata|init_data)\s*[:=].*", "[auth]",message)
    def origin(match):
        try:
            url=urlsplit(match.group())
            return f"{url.scheme}://{url.hostname}" + (f":{url.port}" if url.port else "") if url.hostname else "[url]"
        except ValueError: return "[url]"
    message=_URL.sub(origin,message)
    message=_SENSITIVE.sub("[credential]",message)
    message=_CODE.sub("[code]",message)
    return _TG_TOKEN.sub("[token]",message)

# 1.4.1 fix 1: what aiogram reports about its connection to Telegram is named. The owner's log
# showed «Событие внешней библиотеки (ERROR)» ten times in a day and a lost connection could not
# be told from a failure of the bot. Only fixed text is printed, plus three things taken from the
# record: the class of the error, the name of the signal and the pause in seconds. The text of the
# error is never printed: it can hold the address of the request with the bot's token.
#
# Nothing is printed on the word of the record alone. The class of the error is printed when the
# argument next to it is an exception of exactly that class, so the word is the name of a class of
# the program and not a text that only looks like one; the signal when it is one the system has;
# the pause when it is a plain number from zero to an hour. Only exact types are read (str, tuple,
# int, float): a subclass can print as something else than it holds, and its own methods can fail.
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_SIGNALS = frozenset(member.name for member in signal.Signals)

def _error(args, index):
    """The class of the error a library names at ``index``, or None."""
    if type(args) is not tuple or len(args) < index + 2:
        return None
    name, error = args[index], args[index + 1]
    if type(name) is not str or not _IDENT.match(name) or not issubclass(type(error), BaseException):
        return None
    real = type(error).__name__
    return name if type(real) is str and real == name else None

def _signal(args):
    name = args[0] if type(args) is tuple and args else None
    return name if type(name) is str and name in _SIGNALS else None

def _pause(args):
    """The pause in seconds when it is a plain number from zero to an hour (nan, inf and an int
    too large for a float are not)."""
    value = args[0] if type(args) is tuple and args else None
    if not (type(value) is int or type(value) is float):
        return None
    return value + 0.0 if 0 <= value <= 3600 else None

def library_event(record):
    """The Russian line for a known message of aiogram (matched by its fixed format string), or
    None: every other message of a library stays «Событие внешней библиотеки»."""
    msg = record.msg if type(record.msg) is str else ""
    args = record.args
    if record.name == "aiogram.dispatcher":
        if msg.startswith("Failed to fetch updates"):
            return f"Telegram: обновления не получены ({_error(args, 0) or 'ошибка без названия'}); бот повторит запрос сам"
        if msg.startswith("Sleep for"):
            delay = _pause(args)
            return "Telegram: повторный запрос" + (f" через {delay:.1f} с" if delay is not None else "")
        if msg.startswith("Connection established"):
            return "Telegram: связь восстановлена"
        if msg.startswith("Start polling"):
            return "Telegram: опрос обновлений запускается"
        if msg.startswith("Run polling"):
            return "Telegram: бот принимает обновления"
        if msg.startswith("Polling stopped for bot"):
            return "Telegram: опрос обновлений остановлен"
        if msg.startswith("Polling stopped"):
            return "Telegram: приём обновлений завершён"
        if msg.startswith("Received %s signal"):
            return f"Получен сигнал остановки ({_signal(args) or 'без названия'})"
    elif record.name == "aiogram.event" and msg.startswith("Cause exception while process update"):
        return f"Ошибка при обработке обновления Telegram ({_error(args, 2) or 'ошибка без названия'})"
    return None

class SafeFormatter(logging.Formatter):
    def format(self, record):
        # Work with a copy: other handlers must not inherit exception payloads.
        r=logging.makeLogRecord(record.__dict__.copy())
        # 1.4.1 fix 1: a record is read as data only. An attribute that shadows the method
        # (``extra={"getMessage": ...}``) would print its own text instead of the line chosen
        # here; a name or a level name that is not a plain text would make the formatter raise,
        # and logging would then print the raw message and its arguments to the error output.
        r.__dict__.pop("getMessage",None)
        if type(r.name) is not str: r.name="?"
        if type(r.levelname) is not str: r.levelname="?"
        library=not (r.name=="bot" or r.name.startswith("bot."))
        # Dynamic exception messages in third-party logging may contain entire requests.
        if library:
            # Whatever a library left in the record, naming it must not raise.
            try: named=library_event(r)
            except Exception: named=None
            r.msg=named if type(named) is str else "Событие внешней библиотеки ("+r.levelname+")"
        else:
            # A line of the bot is printed from its own text. When that text cannot be made from the
            # record (its arguments do not fit the text, a text in another form than %, an exc_info
            # that is not an exception), a fixed line: the formatter raised, and logging printed the
            # raw message and its arguments to the error output.
            try:
                if r.exc_info and r.exc_info[0]:    # (None, None, None): logged with exc_info outside an except block
                    text="Ошибка операции ("+r.exc_info[0].__name__+")"
                else:
                    text=redact(r.getMessage())
            except Exception:
                text=None
            r.msg=text if type(text) is str else "Строка журнала не разобрана"
        r.args=()
        r.exc_info=None
        r.exc_text=None
        r.stack_info=None
        try:
            return super().format(r)
        except Exception:
            # The moment of the record is the last thing read from it: when that is not a time,
            # the same line is printed with the moment it is printed. The bot's own lines too:
            # logging would otherwise print the raw message and its arguments to the error output.
            fresh=logging.LogRecord(r.name,logging.NOTSET,"",0,r.msg,(),None)
            fresh.levelname=r.levelname
            return super().format(fresh)
