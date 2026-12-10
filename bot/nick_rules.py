"""1.5.2: the rules of «Свой ник» for the global rating (Xel 2026-12-05; rewritten after the second full
audit of 1.5.1, findings FB-01 and FB-02).

The rules, as the Mini App and the site tell them to players, did not change:
- 3 to 16 characters; spaces at the ends are cut and several spaces in a row count as one;
- Russian and Latin letters, digits 0-9, the space, «_» and «-»; at least one letter;
- never the name of the bot, its staff or brands, never swear words, slurs or Nazi words;
- unique: one nick belongs to one player, and a nick that only looks different is not another nick.

What 1.5.2 changes in how they are checked:
- letters: Latin letters with accents and marks are letters (Àdmin reads as admin), a few Latin letters
  without a base letter read as one (ı, ł, ø, đ…), and the letters that are not letters to a reader
  (ǀ ǃ, historic or rare Cyrillic letters) are refused. Cyrillic: Russian, plus the letters of Ukrainian,
  Belarusian and Kazakh;
- every nick is read three ways and each banned word is looked for in the reading of its own script:
  as Latin by its look («аdmіn» with Cyrillic letters, «Adm1n», «HŁTV»), as Cyrillic by its look
  («cyka», «xyй»), and as Latin by its sound (a Russian word in Latin letters: «Blyat», «Pizdec»);
- a banned root is looked for inside words only where it does not occur in ordinary words; roots that do
  (moder, nazi, манда) count as a whole word, roots at the start of a word (suka, eban) count there only,
  and a short list of ordinary words that hold a banned root (Badminton, Supporter, Valverde, Scunthorpe,
  Барсуки, Сукачёв, Психуем…) is read as safe. Words joined by a space, «_» or «-» are also read as one
  («f u c k», «Ad Min»), so splitting a word does not hide it;
- the compared form of a nick (``nick_key``) reads all of that as one: letter case, accents, «ё»/«е»,
  separators, Latin and Cyrillic letters of the same look, 0 and o, and i, l, 1 (Silver Fox = Sılver Fox =
  S1lver Fox); the other digits stay digits («Fox 6» and «Fox 8» are two nicks).

The refusal says which rule a nick broke: a name of the bot, its staff or a brand, or a rude word.
A stored nick whose compared form is not of these rules is checked again at start (rating.migrate_nicks).

1.5.3 (third full audit of 1.5.2, findings FC-02 and FC-03; Xel 2026-12-09: rude words that still pass are
accepted, so nothing new is refused):
- a word written in Cyrillic letters is not read by its sound when rude words are looked for: Cyrillic
  rude words are looked for in Cyrillic («большую», «чую», «Шуя» read as «...shuyu», «chuyu», «shuya» held
  «huy»); names of the bot, its staff and brands are still looked for in every reading («хлтв»);
- «huy» does not count right after «c», «s» or «z» of the same word (the «h» of «ch», «sh», «zh»: Chuy,
  Schuyler); «eblan» and «droch» by sound count at the start of a word (LeBlanc, Hydrochloric); the whole
  nick «хер» is read only as Cyrillic (Her);
- a banned word found across words joined counts only from the start of a word to the end of a word
  («Ad Min», «f u c k», «Ye Bat» still do; «Bad Mind», «Rush It», «Job Attend» do not);
- more ordinary words are safe (Ébano, Naciste, Колебания, Дебаты, Şehitler, Schladming, бадмінтон…);
- the compared form also reads Cyrillic «з», «б», «ч» as the digits 3, 6, 4, «rn» as «m» and «vv» as «w»
  («Fox З» = «Fox 3», «Marnba» = «Mamba», «VVolf» = «Wolf»); its edition is «3:», so the stored nicks are
  checked again at the first start of 1.5.3: of two that now read as one, the player who chose first keeps it;
- «ẞ» is a letter, as «ß» is.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable

NICK_MIN, NICK_MAX = 3, 16
NICK_RULES = "От 3 до 16 символов: русские и латинские буквы, цифры, пробел, «_» и «-»"
SEPARATORS = " _-"

LENGTH_TEXT = f"Ник — от {NICK_MIN} до {NICK_MAX} символов"
CHARS_TEXT = "В нике можно использовать только русские и латинские буквы, цифры, пробел, «_» и «-»"
LETTER_TEXT = "В нике должна быть хотя бы одна буква"
STAFF_TEXT = "Этот ник нельзя использовать: он похож на имя бота, администрации или бренда. Выберите другой"
ABUSE_TEXT = "Этот ник нельзя использовать: в нём грубое или запрещённое слово. Выберите другой"
TAKEN_TEXT = "Этот ник уже занят. Выберите другой"


class NickError(ValueError):
    """A nick refused by ``check_nick``; the message is shown to the player as it is. ``kind``: length,
    chars, letter, staff or abuse."""

    def __init__(self, text: str, kind: str = "") -> None:
        super().__init__(text)
        self.kind = kind


# ----------------------------------------------------------------------------------------------- letters
# Cyrillic letters besides the Russian ones (А-я, Ёё): Ukrainian, Belarusian, Kazakh.
_CYRILLIC_EXTRA = frozenset("ёєіїґўәғқңөұүһ" + "ЁЄІЇҐЎӘҒҚҢӨҰҮҺ")
# Latin letters (Latin-1 Supplement, Latin Extended-A) that have no base letter to read them by.
_LATIN_SPECIAL = {"æ": "ae", "ð": "d", "ø": "o", "þ": "p", "đ": "d", "ħ": "h", "ı": "i", "ĸ": "k",
                  "ł": "l", "ŋ": "n", "œ": "oe", "ŧ": "t"}


def _latin_letter(ch: str) -> bool:
    if ch.casefold() in _LATIN_SPECIAL or ch in "ßẞ":
        return True
    base = unicodedata.normalize("NFKD", ch)[:1]
    return base.isascii() and base.isalpha()


# Letters outside ASCII that a nick may hold, found once: a Latin letter is a base letter with accents or
# marks, or one of _LATIN_SPECIAL; «ǀ», «ǃ» (letters of click sounds that read as «l» and «!») and the
# like have no base letter and are not in the list.
_LETTERS = frozenset(chr(c) for c in range(0xC0, 0x250) if chr(c).isalpha() and _latin_letter(chr(c))) \
    | frozenset(chr(c) for c in range(0x410, 0x450)) | _CYRILLIC_EXTRA | frozenset("ẞ")
# 1.5.4 (fourth audit, FD-02): «ſ» (long s) is read as «s» but looks like «f» («Oſſicial», «ſox» next to
# «Fox»): it is not a letter of a nick. No modern language writes it.
_LETTERS -= frozenset("ſ")


def _marked_latin(ch: str) -> bool:
    """A base Latin letter with marks only (canonically), as in Vietnamese «ễ», «ộ»."""
    parts = unicodedata.normalize("NFD", ch)
    return len(parts) > 1 and parts[0].isascii() and parts[0].isalpha() \
        and all(unicodedata.combining(c) for c in parts[1:])


# 1.5.3 (third audit, remark): Latin Extended Additional, the letters with two marks among them (Vietnamese).
_LETTERS |= frozenset(chr(c) for c in range(0x1E00, 0x1F00) if _marked_latin(chr(c)))


def is_letter(ch: str) -> bool:
    return (ch.isascii() and ch.isalpha()) or ch in _LETTERS


def fold(text: str) -> str:
    """Lower case without accents and marks; ı, ł, ø… as i, l, o…; «ё» as «е», «й» as «и»."""
    out = []
    for ch in unicodedata.normalize("NFKC", text).casefold():
        rep = _LATIN_SPECIAL.get(ch)
        if rep is not None:
            out.append(rep)
            continue
        out.extend(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
    return "".join(c for c in out if c.isalnum())


# ----------------------------------------------------------------------------------------------- readings
# By look, as Latin: Cyrillic letters of the same look, digits written for letters, and i, l, 1 as one.
_LOOK_LATIN = str.maketrans({
    "а": "a", "в": "b", "ь": "b", "е": "e", "є": "e", "к": "k", "қ": "k", "м": "m", "н": "h", "ң": "h",
    "һ": "h", "о": "o", "ө": "o", "р": "p", "с": "c", "т": "t", "у": "y", "ү": "y", "ұ": "y", "х": "x",
    "і": "i", "п": "n", "г": "r", "и": "u", "ш": "w",
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "6": "b", "7": "t", "8": "b", "9": "g", "l": "i"})
# By look, as Cyrillic: Latin letters and digits of the same look.
_LOOK_CYRILLIC = str.maketrans({
    "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "k": "к", "m": "м", "n": "п", "o": "о", "p": "р",
    "r": "г", "t": "т", "u": "и", "x": "х", "y": "у", "w": "ш", "0": "о", "3": "з", "4": "ч", "6": "б",
    "є": "е", "і": "и", "ґ": "г", "ә": "а", "ғ": "г", "қ": "к", "ң": "н", "ө": "о", "ұ": "у", "ү": "у",
    "һ": "н"})
# By sound, as Latin: Cyrillic transliterated, digits as the letters they stand for in Russian words.
_SOUND_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya", "є": "ye", "і": "i", "ґ": "g", "ў": "u", "ә": "a", "ғ": "g", "қ": "k", "ң": "n", "ө": "o",
    "ұ": "u", "ү": "u", "һ": "h",
    "0": "o", "1": "i", "3": "z", "4": "ch", "5": "s", "6": "b", "7": "t", "8": "v"})
_SOUND_SAME = (("kh", "h"), ("x", "h"), ("ck", "k"), ("q", "k"), ("w", "v"), ("j", "y"), ("yo", "e"),
               ("ye", "e"), ("ts", "c"))


def look_latin(folded: str) -> str:
    return folded.translate(_LOOK_LATIN)


def look_cyrillic(folded: str) -> str:
    return folded.translate(_LOOK_CYRILLIC)


def sound_latin(folded: str) -> str:
    text = folded.translate(_SOUND_LATIN)
    for a, b in _SOUND_SAME:
        text = text.replace(a, b)
    return text


# How a nick is read; «rn» set close reads as «m» (adrnin), so the nick is also read with «rn» as «m».
READINGS: dict[str, Callable[[str], str]] = {"look_latin": look_latin,
                                              "look_latin_m": lambda text: look_latin(text).replace("rn", "m"),
                                              "look_cyrillic": look_cyrillic, "sound_latin": sound_latin}
# How a banned word is read for each reading of the nick (never with «rn» as «m»: «porn» stays «porn»).
_WORD_READINGS: dict[str, Callable[[str], str]] = {**READINGS, "look_latin_m": look_latin}


# Two nicks are compared by look with the digits 2-9 kept as digits: bans read «4» as «a» and «8» as «b»,
# but «Fox 6» and «Fox 8» are two nicks. Only 0 (o) and 1 (i, l) are written alike.
# 1.5.3 (third audit, FC-03): the Cyrillic letters that look like those digits are read as them («Fox З» is
# «Fox 3»), and «rn» set close as «m», «vv» as «w».
_KEY_LATIN = {code: to for code, to in _LOOK_LATIN.items() if chr(code) not in "23456789"} \
    | {ord("з"): "3", ord("б"): "6", ord("ч"): "4"}
_KEY_SAME = (("rn", "m"), ("vv", "w"))
# The compared form names the edition of these rules. A stored nick whose form names another edition (1.5.1
# wrote letters and digits only, 1.5.2 «2:», 1.5.3 «3:») was checked under other rules or compared in another
# form: it is checked again at the next start (rating.migrate_nicks). Change the edition whenever check_nick
# starts refusing more or the compared form reads more nicks as one. 1.5.4 «4:»: names of the bot, staff and
# brands split inside a word (FD-01) and «ſ» (FD-02) are refused.
KEY_EDITION = "4:"


def nick_key(nick: str) -> str:
    """The form two nicks are compared in: the rules' edition, then letters and digits only, read by their
    look as Latin (case, accents, «ё»/«е», separators, Latin and Cyrillic letters of the same look, 0/o and
    i/l/1, з/3, б/6, ч/4, rn/m and vv/w do not make another nick; the other digits stay digits)."""
    text = fold(nick).translate(_KEY_LATIN)
    for a, b in _KEY_SAME:
        text = text.replace(a, b)
    return KEY_EDITION + text


# ----------------------------------------------------------------------------------------------- banned
# (word, kind, readings, where): kind staff or abuse; readings the word is looked for in (it is read the
# same way); where: in = anywhere in a word, or across words joined from the start of a word to the end of
# a word (1.5.3); for names of the bot, staff and brands also from the start of a word or to the end of a
# word (1.5.4, fourth audit, FD-01: «Ad mins», «MyAd min»); «in:<letters>» = the same, but not right after
# one of those letters of the same word;
# start = at the start of a word, ending in it or at the end of a later word; word = a whole word or words
# joined; re = a whole word or words joined that match the pattern (Russian words with their endings,
# written as after fold: «й» as «и», «ё» as «е»). By sound (_S), rude words are looked for in the words
# written in Latin letters only (1.5.3); names of the bot, staff and brands in every word.
_L, _C, _S = ("look_latin", "look_latin_m"), ("look_cyrillic",), ("sound_latin",)
_BANNED: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    # the bot, its staff and brands
    *((w, "staff", _L + _S, "in") for w in ("admin", "moderator", "official", "pickem", "telegram", "hltv",
                                            "valve", "support", "hiddenplayer")),
    *((w, "staff", _C + _S, "in") for w in ("админ", "модератор", "саппорт", "поддержк", "пикем", "вальв",
                                            "телеграм", "официальн", "скрытыйигрок")),
    ("moder", "staff", _L + _S, "word"),
    ("модер(?:а|ы|у|ом|ов|ам|ами|ах)?", "staff", _C, "re"),
    # swear words, slurs, Nazi words
    *((w, "abuse", _C, "in") for w in (
        "хуй", "хуе", "хуя", "хуи", "пизд", "ебан", "ебат", "ебал", "ебуч", "еблан", "ебло", "уебок", "уебан",
        "заеб", "выеб", "долбоеб", "бляд", "блят", "сука", "суки", "сучк", "мудак", "мудил", "пидор", "пидар",
        "педик", "гандон", "гондон", "шлюх", "залуп", "дроч", "мразь", "гитлер", "нацист", "нацизм", "зигхайль")),
    *((w, "abuse", _L, "in") for w in ("fuck", "shit", "bitch", "cunt", "whore", "slut", "nigger", "nigga",
                                       "faggot", "asshole", "porn", "hitler", "nazis", "nazism", "neonazi",
                                       "siegheil")),
    *((w, "abuse", _S, "in") for w in ("blyad", "blyat", "bliad", "bliat", "pizd", "pisd", "zaeb",
                                       "mudak", "mudil", "pidor", "pidar", "gandon", "gondon", "zalup",
                                       "dolboeb", "shluh", "shlyuh", "natsist", "zighail", "zighajl")),
    ("huy", "abuse", _S, "in:csz"),   # by sound «huj» is «huy» too; Polish «chuj» is looked for by look,
    ("chuj", "abuse", _L, "start"),   # at the start of a word («podsłuchuje», «cechuje» are ordinary words)
    *((w, "abuse", _S, "start") for w in ("suka", "suchk", "eban", "ebat", "ebal", "ebuch", "eblan", "droch")),
    *((w, "abuse", _C, "re") for w in ("манд(?:а|ы|е|у|ои|ою|ам|ами|ах)", "бля", "хер(?:а|у|ом|ы|ов)?", "наци",
                                       "(?:на|по|ни)?хую")),
    *((w, "abuse", _L + _S, "word") for w in ("nazi", "blya", "hui")),
)
# Whole nicks (every word joined) that read as the bot, the system or a placeholder of the rating.
_ALL = tuple(READINGS)
_WHOLE: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    *((w, "staff", _ALL) for w in ("бот", "bot", "система", "system", "steam", "стим", "игрок", "player",
                                   "имянедоступно", "nobody", "никто", "аноним", "anonymous", "anon")),
    ("бля", "abuse", _ALL), ("хер", "abuse", _C))   # 1.5.3: «Her» is not «хер»
# Ordinary words that hold a banned root, read as safe when a word of the nick is one of them (as typed,
# after fold: «Сукачёв» = «сукачев»). The whole word must match, so «Badmintonadmin» is not safe.
_SAFE = re.compile(
    "badmintons?|supporters?|valverde|scunthorpe|tsukasa|huynh|thuy|shii?take|slutsk|sniggers?|"
    "барсук(?:и|ов|ам|ами|ах)?|сукачев(?:а|у|ым)?|(?:за)?страху(?:ем|ет|ешь|ете|ют|ю)|психу(?:ем|ет|ешь|ете|ют|ю)|"
    "педикюр(?:а|ы|у|ом)?|"
    # 1.5.3 (third audit, FC-02): ordinary words of the audit's word lists that hold a banned root
    "ebano|ebanos|ebanista|ebanisteria|naciste|nacisteis|jobangebot(?:e|en|s)?|schladming|"
    "sehitler(?:imiz|imizi|imize|in|i|e|de|den)?|huyu|huylu|huysuz|ruhuyla|cechuj\\w*|abstrahuj\\w*|"
    "zakochuj\\w*|колебан\\w*|дебат\\w*|бад[мm][иі]нтон\\w*|раху\\w*|(?:від|під|за|по|ви)?штовху\\w*|закоху\\w*")

_TABLE: dict[str, list[tuple[Any, str, str, str]]] = {name: [] for name in READINGS}
for _word, _kind, _readings, _where in _BANNED:
    _where, _, _not_after = _where.partition(":")
    for _name in _readings:
        _target = re.compile(_word) if _where == "re" else _WORD_READINGS[_name](fold(_word))
        _TABLE[_name].append((_target, _kind, _where, _not_after))
_WHOLE_KEYS = {(_name, _WORD_READINGS[_name](fold(w))): kind for w, kind, names in _WHOLE for _name in names}


def _runs(words: list[str | None]) -> list[str]:
    """Every word and every run of neighbouring words joined (a safe word, None, ends a run)."""
    out = []
    for i in range(len(words)):
        text = ""
        for w in words[i:]:
            if w is None:
                break
            text += w
            out.append(text)
    return out


def _cyrillic_word(word: str) -> bool:
    """1.5.3: a word written in Cyrillic letters only (digits aside)."""
    letters = [ch for ch in word if ch.isalpha()]
    return bool(letters) and all("\u0400" <= ch <= "\u04ff" for ch in letters)


def _segments(parts: list[str | None]) -> list[tuple[str, list[tuple[int, int]], set[int], set[int], set[int]]]:
    """The words between safe ones (None), joined, each with the spans of its words, the word starts, the
    word ends and the boundaries inside (between two words)."""
    out, current = [], []
    for p in parts + [None]:
        if p is not None:
            current.append(p)
            continue
        if current:
            spans, pos = [], 0
            for w in current:
                spans.append((pos, pos + len(w)))
                pos += len(w)
            starts = {a for a, _ in spans}
            ends = {b for _, b in spans}
            out.append(("".join(current), spans, starts, ends, ends - {pos}))
        current = []
    return out


def _hit(target: Any, where: str, not_after: str, segments, runs: list[str], anchored: bool = False) -> bool:
    """1.5.3: a match counts inside one word anywhere, across words only from the start of a word to the end
    of a word; with ``not_after``, not right after one of those letters of the same word. 1.5.4 (fourth
    audit, FD-01): with ``anchored`` (names of the bot, staff and brands) a match across words also counts
    when it starts at the start of a word or ends at the end of one: «Ad mins», «Подд ержка1», «MyAd min»
    are refused as in 1.5.2, «Bad Mind» (both ends inside words) still passes."""
    if where == "word":
        return target in runs
    if where == "re":
        return any(target.fullmatch(r) for r in runs)
    n = len(target)
    for text, spans, starts, ends, inner in segments:
        if where == "start":
            for a, b in spans:
                if text.startswith(target, a) and (a + n <= b or a + n in ends):
                    return True
            continue
        i = text.find(target)
        if i >= 0 and not inner and not not_after:
            return True
        while i >= 0:
            j = i + n
            if not (not_after and i > 0 and i not in starts and text[i - 1] in not_after) \
                    and (not any(i < b < j for b in inner)
                         or ((i in starts or j in ends) if anchored else (i in starts and j in ends))):
                return True
            i = text.find(target, i + 1)
    return False


def banned(nick: str) -> str | None:
    """«staff» or «abuse» when the nick holds a banned word, else None."""
    words = [fold(w) for w in re.split(f"[{SEPARATORS}]+", nick) if w]
    words = [w for w in words if w]
    plain = "".join(words)
    for name, read in READINGS.items():
        kind = _WHOLE_KEYS.get((name, read(plain)))
        if kind:
            return kind
    masked = [None if _SAFE.fullmatch(w) else w for w in words]
    found = None
    for name, read in READINGS.items():
        # The words between safe ones, joined: «f u c k» is read as «fuck»; a safe word breaks the text.
        parts = [None if w is None else read(w) for w in masked]
        variants = {"staff": parts, "abuse": parts}
        if name == "sound_latin":   # 1.5.3: Cyrillic words are not read by sound for rude words
            variants["abuse"] = [None if w is None or _cyrillic_word(w) else read(w) for w in masked]
        cache: dict[int, tuple[list, list[str], str]] = {}
        for target, kind, where, not_after in _TABLE[name]:
            chosen = variants[kind]
            if id(chosen) not in cache:
                segments = _segments(chosen)
                cache[id(chosen)] = (segments, _runs(chosen), "|".join(seg[0] for seg in segments))
            segments, runs, joined = cache[id(chosen)]
            if where in ("in", "start") and target not in joined:
                continue
            if _hit(target, where, not_after, segments, runs, anchored=kind == "staff"):
                if kind == "abuse":
                    return "abuse"
                found = found or kind
    return found


def check_nick(raw: Any) -> tuple[str, str]:
    """(nick as shown, nick_key) for a nick the player typed, or NickError with the reason."""
    if not isinstance(raw, str):
        raise NickError("Введите ник", "length")
    nick = " ".join(part for part in unicodedata.normalize("NFC", raw).split(" ") if part)
    if not NICK_MIN <= len(nick) <= NICK_MAX:
        raise NickError(LENGTH_TEXT, "length")
    if not all(is_letter(ch) or ch in "0123456789" or ch in SEPARATORS for ch in nick):
        raise NickError(CHARS_TEXT, "chars")
    if not any(is_letter(ch) for ch in nick):
        raise NickError(LETTER_TEXT, "letter")
    kind = banned(nick)
    if kind:
        raise NickError(ABUSE_TEXT if kind == "abuse" else STAFF_TEXT, kind)
    return nick, nick_key(nick)
