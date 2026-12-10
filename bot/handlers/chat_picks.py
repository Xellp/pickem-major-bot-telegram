"""Pick'em кнопками прямо в чате с ботом — запасной вариант, если Mini App
недоступна (нет HTTPS) или так удобнее."""
from __future__ import annotations

import copy
import secrets
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import texts
from ..config import STAGE_KEYS
from ..context import AppContext
from ..keyboards import PickCb, private_menu
from ..major import StageData
from ..scoring import (CAT_03, CAT_30, CAT_ADV, CAT_EMOJI, SWISS_CATS, SWISS_SLOTS, PickConflict, PickError,
                       validate_playoffs)
from ..service import submit_picks
from .common import safe_edit, user_dict

router = Router(name="chat_picks")
router.callback_query.filter(F.message.chat.type == "private")

SWISS_STEPS = (CAT_30, CAT_03, CAT_ADV)
STEP_HINT = {
    CAT_30: "пройдут без поражений (3-0)",
    CAT_03: "вылетят без побед (0-3)",
    CAT_ADV: "пройдут с 3-1 или 3-2",
}
PO_TITLES = ("Четвертьфинал 1", "Четвертьфинал 2", "Четвертьфинал 3", "Четвертьфинал 4",
             "Полуфинал 1", "Полуфинал 2", "Финал")


def open_stage(ctx: AppContext) -> StageData | None:
    # Prefer the officially open stage; otherwise a stage reopened manually by
    # an administrator (v1.3.1 central intake predicate).
    stages = [ctx.snapshot.stages.get(key) for key in STAGE_KEYS]
    for stage in stages:
        if stage is not None and stage.is_open():
            return stage
    for stage in stages:
        if stage is not None and stage.accepting():
            return stage
    return None


def roster(stage: StageData) -> list[Any]:
    """Release v1.0 (BUG-49): what the editor's buttons point at. Swiss: the team names in the order
    shown; playoffs: the quarter-final pairs."""
    if stage.kind == "playoffs":
        return [list(pair) for pair in stage.bracket]
    return list(stage.team_names())


def _same_teams(fixed: list[Any], stage: StageData) -> bool:
    """The stage still has the teams the editor was opened with (their order may differ)."""
    if stage.kind == "playoffs":
        return sorted(sorted(p) for p in fixed) == sorted(sorted(p) for p in stage.bracket)
    return sorted(fixed) == sorted(stage.team_names())


def new_draft(stage: StageData, existing: dict[str, Any] | None, revision: int = 0,
              number: int | None = None) -> dict[str, Any]:
    """A /chatpick draft. Release v1.0: it keeps the revision of the saved forecast it started from
    (BUG-23, BUG-70: saving checks it), the roster its buttons point at (BUG-49) and the number of
    its editor message (BUG-49, BUG-79: a button of another message is refused)."""
    fixed = roster(stage)
    number = number if number is not None else 1 + secrets.randbelow(2 ** 31 - 1)
    if stage.kind == "playoffs":
        picks: dict[str, Any] = {"qf": [None] * 4, "sf": [None] * 2, "final": None}
        if existing:
            try:
                picks = copy.deepcopy(validate_playoffs(existing, stage.bracket))
            except PickError:
                pass
        return {"stage": stage.key, "step": 0, "picks": picks, "revision": revision, "roster": fixed, "no": number}
    names = set(stage.team_names())
    picks = {cat: [] for cat in SWISS_CATS}
    if existing:
        for cat in SWISS_CATS:
            picks[cat] = [t for t in existing.get(cat, []) if t in names][:SWISS_SLOTS[cat]]
    return {"stage": stage.key, "step": 0, "picks": picks, "revision": revision, "roster": fixed, "no": number}


# ------------------------------------------------------------------ render
def _btn(text: str, act: str, stage: str, draft: dict[str, Any], v: int = -1) -> InlineKeyboardButton:
    # Release v1.0 (BUG-79): every button carries the step it was drawn for and the number of its
    # draft (editor message); a press that no longer matches the draft is refused.
    return InlineKeyboardButton(text=text[:60], callback_data=PickCb(act=act, stage=stage, v=v, s=draft["step"],
                                                                     d=draft["no"]).pack())


def render(ctx: AppContext, stage: StageData, draft: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    if stage.kind == "playoffs":
        return _render_playoffs(ctx, stage, draft)
    return _render_swiss(ctx, stage, draft)


def _lock_hint(ctx: AppContext, stage: StageData) -> str:
    if stage.lock_at:
        return f"\n\n🕒 Приём до {texts.fmt_dt(stage.lock_at, ctx.tz)}"
    return ""


def _render_swiss(ctx: AppContext, stage: StageData, draft: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    step, picks = draft["step"], draft["picks"]
    head = f"⌨️ <b>Pick'em · {texts.esc(stage.title)}</b>"
    kb = InlineKeyboardBuilder()
    if step < 3:
        cat = SWISS_STEPS[step]
        need = SWISS_SLOTS[cat]
        chosen = picks[cat]
        word = texts.plural(need, ("команду", "команды", "команд"))
        lines = [head, f"Шаг {step + 1}/3: выберите {need} {word}, которые {STEP_HINT[cat]} {CAT_EMOJI[cat]}",
                 f"Выбрано: <b>{len(chosen)}/{need}</b>"]
        done = [c for c in SWISS_STEPS[:step]]
        if done:
            lines.append("")
            lines += [line for line, c in zip(texts.swiss_pick_lines(picks, None), SWISS_CATS) if c in done]
        buttons = []
        # Release v1.0 (BUG-49): the buttons point at the draft's fixed roster, not at the live one.
        for i, team in enumerate(draft["roster"]):
            mark = next((CAT_EMOJI[c] + " " for c in SWISS_CATS if team in picks[c]), "")
            buttons.append(_btn(f"{mark}{team}", "t", stage.key, draft, i))
        kb.row(*buttons, width=2)
        back = "⬅️ Назад" if step > 0 else "✖️ Отмена"
        forward = "Далее ➡️" if len(chosen) == need else f"Далее ({len(chosen)}/{need})"
        kb.row(_btn(back, "back", stage.key, draft), _btn(forward, "next", stage.key, draft))
        return "\n".join(lines) + _lock_hint(ctx, stage), kb.as_markup()
    text = head + "\nПроверьте пик:\n\n" + "\n".join(texts.swiss_pick_lines(picks, None)) + _lock_hint(ctx, stage)
    kb.row(_btn("💾 Сохранить", "save", stage.key, draft))
    kb.row(_btn("⬅️ Назад", "back", stage.key, draft), _btn("🔄 Заново", "reset", stage.key, draft))
    return text, kb.as_markup()


def _po_pair(stage: StageData, picks: dict[str, Any], step: int, fixed: list[Any] | None = None) -> list[str | None]:
    if step < 4:
        return list((fixed if fixed is not None else stage.bracket)[step])
    if step == 4:
        return [picks["qf"][0], picks["qf"][1]]
    if step == 5:
        return [picks["qf"][2], picks["qf"][3]]
    return [picks["sf"][0], picks["sf"][1]]


def _po_current(picks: dict[str, Any], step: int) -> str | None:
    if step < 4:
        return picks["qf"][step]
    if step < 6:
        return picks["sf"][step - 4]
    return picks["final"]


def _render_playoffs(ctx: AppContext, stage: StageData, draft: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    step, picks = draft["step"], draft["picks"]
    head = "⌨️ <b>Pick'em · Плей-офф</b>"
    kb = InlineKeyboardBuilder()
    if step < 7:
        a, b = _po_pair(stage, picks, step, draft["roster"])
        current = _po_current(picks, step)
        lines = [head, f"Шаг {step + 1}/7 — <b>{PO_TITLES[step]}</b>: кто победит?",
                 "", f"{texts.esc(a)} vs {texts.esc(b)}"]
        chosen_qf = [t for t in picks["qf"] if t]
        if chosen_qf:
            lines += ["", "В полуфинал: " + ", ".join(texts.esc(t) for t in chosen_qf)]
        chosen_sf = [t for t in picks["sf"] if t]
        if chosen_sf:
            lines.append("В финал: " + ", ".join(texts.esc(t) for t in chosen_sf))
        kb.row(_btn(("✅ " if current == a else "") + str(a), "p", stage.key, draft, 0),
               _btn(("✅ " if current == b else "") + str(b), "p", stage.key, draft, 1))
        kb.row(_btn("⬅️ Назад" if step > 0 else "✖️ Отмена", "back", stage.key, draft))
        return "\n".join(lines) + _lock_hint(ctx, stage), kb.as_markup()
    text = head + "\nПроверьте прогноз:\n\n" + "\n".join(texts.playoff_pick_lines(picks, None)) + _lock_hint(ctx, stage)
    kb.row(_btn("💾 Сохранить", "save", stage.key, draft))
    kb.row(_btn("⬅️ Назад", "back", stage.key, draft), _btn("🔄 Заново", "reset", stage.key, draft))
    return text, kb.as_markup()


# ------------------------------------------------------------------- flow
async def start_flow(ctx: AppContext, user_id: int, target: Message, edit: bool) -> None:
    stage = open_stage(ctx)
    if stage is None:
        current = ctx.snapshot.stages[ctx.snapshot.current_stage_key()]
        text = (f"Сейчас приём пиков закрыт.\n<b>{texts.esc(current.title)}</b>: "
                f"{texts.stage_status_line(current, ctx.tz)}")
        if edit:
            await safe_edit(target, text)
        else:
            await target.answer(text)
        return
    # Release v1.0 (BUG-23, BUG-70): the draft remembers the revision of the saved forecast it
    # starts from; «Сохранить» sends it, so a newer save from the Mini App is never overwritten.
    saved, revisions = await ctx.db.get_user_pick_state(ctx.snapshot.key, user_id)
    draft = new_draft(stage, saved.get(stage.key), revisions.get(stage.key, 0))
    ctx.drafts[user_id] = draft
    text, markup = render(ctx, stage, draft)
    if edit:
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


@router.callback_query(PickCb.filter())
async def on_pick(call: CallbackQuery, callback_data: PickCb, ctx: AppContext) -> None:
    uid = call.from_user.id
    stage = ctx.snapshot.stages.get(callback_data.stage)
    draft = ctx.drafts.get(uid)
    if stage is None or not stage.accepting():
        ctx.drafts.pop(uid, None)
        await call.answer("Приём пиков на эту стадию уже закрыт", show_alert=True)
        await safe_edit(call.message, "🔒 Приём пиков на эту стадию закрыт.", private_menu(ctx))
        return
    if draft is None or draft.get("stage") != stage.key:
        await call.answer("Начнём заново")
        await start_flow(ctx, uid, call.message, edit=True)
        return
    # Release v1.0 (BUG-49, BUG-70, BUG-79): a button of another editor message (an older /chatpick)
    # is refused, and so is a button drawn for another step of this one (a second tap before the
    # message changed). Before, the press was applied to the current draft: a team of the 3-0 step
    # went to 0-3, and an old editor could save over a newer forecast.
    if callback_data.d != draft.get("no"):
        await call.answer("Это сообщение устарело: прогноз редактируется в новом сообщении.", show_alert=True)
        await safe_edit(call.message, "Это сообщение устарело. Начать заново: /chatpick", None)
        return
    if callback_data.s != draft["step"]:
        await call.answer("Экран уже изменился, нажмите ещё раз")
        text, markup = render(ctx, stage, draft)
        await safe_edit(call.message, text, markup)
        return
    if not _same_teams(draft["roster"], stage):
        ctx.drafts.pop(uid, None)
        await call.answer("Состав стадии изменился", show_alert=True)
        await safe_edit(call.message, "Состав стадии изменился, этот черновик не сохранён. Начать заново: /chatpick",
                        private_menu(ctx))
        return

    act, v = callback_data.act, callback_data.v
    picks = draft["picks"]
    alert: str | None = None

    if act == "back":
        if draft["step"] == 0:
            ctx.drafts.pop(uid, None)
            await safe_edit(call.message, "Пик отменён. Вернуться: /chatpick", None)
            await call.answer()
            return
        draft["step"] -= 1
    elif act == "reset":
        draft = {**new_draft(stage, None, draft["revision"], draft["no"]), "roster": draft["roster"]}
        ctx.drafts[uid] = draft
    elif act == "save":
        await call.answer("Сохраняю…")
        try:
            result = await submit_picks(ctx, user_dict(call.from_user), stage.key, picks, notify_private=False,
                                        expected_revision=draft["revision"])
        except PickConflict:
            ctx.drafts.pop(uid, None)
            await safe_edit(call.message, "⚠️ Прогноз изменился в Mini App или в другом сообщении, пока вы редактировали "
                                          "его здесь. Этот черновик не сохранён.\nНачать с сохранённой версии: /chatpick",
                            private_menu(ctx))
            return
        except PickError as exc:
            await safe_edit(call.message, f"❌ {texts.esc(exc)}", private_menu(ctx))
            return
        ctx.drafts.pop(uid, None)
        text = texts.picks_saved_text(ctx.snapshot, stage, result.picks, ctx.tz)
        if result.steam:
            text += f"\n🎮 Steam: {texts.esc(result.steam.get('text') or '')}"
        await safe_edit(call.message, text, private_menu(ctx))
        return
    elif stage.kind == "playoffs" and act == "p" and v in (0, 1) and draft["step"] < 7:
        step = draft["step"]
        team = _po_pair(stage, picks, step, draft["roster"])[v]
        if team:
            if step < 4:
                old = picks["qf"][step]
                picks["qf"][step] = team
                if old and old != team:
                    if picks["sf"][step // 2] == old:
                        picks["sf"][step // 2] = None
                    if picks["final"] == old:
                        picks["final"] = None
            elif step < 6:
                old = picks["sf"][step - 4]
                picks["sf"][step - 4] = team
                if old and old != team and picks["final"] == old:
                    picks["final"] = None
            else:
                picks["final"] = team
            draft["step"] += 1
    elif stage.kind == "swiss" and draft["step"] < 3:
        cat = SWISS_STEPS[draft["step"]]
        need = SWISS_SLOTS[cat]
        if act == "next":
            if len(picks[cat]) == need:
                draft["step"] += 1
            else:
                alert = f"Нужно выбрать {need}"
        elif act == "t":
            names = draft["roster"]
            if 0 <= v < len(names):
                team = names[v]
                if team in picks[cat]:
                    picks[cat].remove(team)
                elif len(picks[cat]) >= need:
                    alert = f"Уже выбрано {need} — сначала уберите одну команду"
                else:
                    for other in SWISS_CATS:
                        if team in picks[other]:
                            picks[other].remove(team)
                    picks[cat].append(team)

    if alert:
        await call.answer(alert, show_alert=True)
        return
    text, markup = render(ctx, stage, draft)
    await safe_edit(call.message, text, markup)
    await call.answer()


@router.callback_query(F.data.startswith("pk:"))
async def on_old_button(call: CallbackQuery) -> None:
    """Release v1.0 (BUG-49, BUG-79): a button of an editor message sent before 1.5.0 carries neither
    the step nor the draft number, so it cannot be matched to a draft."""
    await call.answer("Кнопка устарела. Начать заново: /chatpick", show_alert=True)
