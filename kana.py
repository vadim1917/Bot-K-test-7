"""Скрытый тренажёр каны для админов бота: /kana в личке."""
import json
import logging
import os
import random
from pathlib import Path

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

logger = logging.getLogger(__name__)
BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "kana_state.json"
PACKS = json.loads((BASE / "kana.json").read_text(encoding="utf-8"))["packs"]

MODES = {"read": "Распознавание", "write": "Обратное", "pair": "Пара", "mix": "Смешанная тренировка"}
SCRIPTS = {"hira": "Хирагана", "kata": "Катакана", "both": "Обе"}

questions: dict[int, dict] = {}    # текущий вопрос (в памяти)
serial = 0


def _load() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.error(f"kana: не прочитать статистику: {e}")
        if STATE_FILE.exists():    # не затираем повреждённый файл
            STATE_FILE.replace(STATE_FILE.with_suffix(".broken"))
        return {}


state = _load()


def _save():
    tmp = STATE_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        logger.error(f"kana: не сохранить статистику: {e}")


def user_data(uid: int) -> dict:
    d = state.setdefault(str(uid), {})
    d.setdefault("packs", [p["id"] for p in PACKS if p["default"]])
    d.setdefault("script", "hira")
    d.setdefault("mode", "read")
    for k in ("total", "right", "streak"):
        d.setdefault(k, 0)
    return d


def stats_line(d: dict) -> str:
    percent = round(100 * d["right"] / d["total"]) if d["total"] else 0
    return f"Отвечено: {d['total']} · Верно: {d['right']} ({percent}%) · Серия: {d['streak']}"


def make_question(uid: int) -> dict | None:
    global serial
    d = user_data(uid)
    active = [(p["id"], i) for p in PACKS if p["id"] in d["packs"] for i in p["items"]]
    if not active:
        return None
    modes = ["read", "write", "pair"] if d["mode"] == "mix" else [d["mode"]]
    scripts = ["hira", "kata"] if d["script"] == "both" else [d["script"]]
    pool = [(pack, item, m, s) for pack, item in active for m in modes for s in scripts]
    last = questions.get(uid, {}).get("key")
    # тот же символ подряд не спрашиваем, если есть другие
    fresh = [q for q in pool if q[1]["hira"] != last] or pool
    pack, item, mode, script = random.choice(fresh)

    def sound(x):
        return x["ru"].split(" (")[0]

    same = [i for p, i in active if p == pack]
    rest = [i for p, i in active if p != pack]
    everything = [i for p in PACKS for i in p["items"]]
    chosen, used = [item], {sound(item)}
    for group in (same, rest, everything):    # сначала из той же пачки
        for other in random.sample(group, len(group)):
            if len(chosen) < 4 and sound(other) not in used:
                chosen.append(other)
                used.add(sound(other))
    random.shuffle(chosen)

    other_script = "kata" if script == "hira" else "hira"
    if mode == "read":
        shown, field, title = item[script], "ru", "Как читается?"
    elif mode == "write":
        shown, field, title = item["ru"], script, f"Выбери знак ({SCRIPTS[script].lower()})"
    else:
        shown, field, title = item[script], other_script, f"Найди пару ({SCRIPTS[other_script].lower()})"

    serial = serial + 1 if serial else random.randint(1, 10**8)
    q = {"id": serial, "key": item["hira"], "shown": shown, "title": title,
         "options": [c[field] for c in chosen], "answer": chosen.index(item), "done": False}
    questions[uid] = q
    return q


def question_text(d: dict, q: dict, verdict: str = "") -> str:
    return f"{MODES[d['mode']]} · {q['title']}\n\n　　　{q['shown']}\n\n{verdict}{stats_line(d)}"


def question_keyboard(q: dict, picked: int | None = None) -> InlineKeyboardMarkup:
    buttons = []
    for n, label in enumerate(q["options"]):
        if picked is not None and n == q["answer"]:
            label = f"✅ {label}"
        elif picked is not None and n == picked:
            label = f"❌ {label}"
        buttons.append(Btn(label, callback_data=f"kana_a_{q['id']}_{n}"))
    rows = [buttons[:2], buttons[2:]]
    if picked is not None:
        rows.append([Btn("Дальше ▶", callback_data="kana_next")])
    rows.append([Btn("⚙ Меню", callback_data="kana_menu")])
    return InlineKeyboardMarkup(rows)


def menu(d: dict):
    def mark(on, label):
        return f"● {label}" if on else label

    rows = [[Btn(mark(d["mode"] == k, v), callback_data=f"kana_mode_{k}") for k, v in list(MODES.items())[:3]],
            [Btn(mark(d["mode"] == "mix", MODES["mix"]), callback_data="kana_mode_mix")],
            [Btn(mark(d["script"] == k, v), callback_data=f"kana_script_{k}") for k, v in SCRIPTS.items()]]
    packs = [Btn(f"{'✅' if p['id'] in d['packs'] else '▫'} {p['title']}", callback_data=f"kana_pack_{p['id']}")
             for p in PACKS]
    rows += [packs[i:i + 2] for i in range(0, len(packs), 2)]
    rows += [[Btn("▶ Тренироваться", callback_data="kana_next")],
             [Btn("Сбросить статистику", callback_data="kana_reset")]]
    return f"🇯🇵 Тренажёр каны\n\n{stats_line(d)}", InlineKeyboardMarkup(rows)


async def _edit(query, text, keyboard):
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


def handlers(is_admin, unknown):
    async def command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or not is_admin(user.id) or update.effective_chat.type != "private":
            await unknown(update, context)    # для остальных команды как будто нет
            return
        text, keyboard = menu(user_data(user.id))
        await update.effective_message.reply_text(text, reply_markup=keyboard)

    async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        uid = query.from_user.id
        if not is_admin(uid):
            await query.answer()
            return
        d = user_data(uid)
        parts = query.data.split("_")
        action = parts[1]

        if action == "a":
            q = questions.get(uid)
            if not q or q["done"] or str(q["id"]) != parts[2]:
                await query.answer("Этот вопрос уже неактуален, нажми «Меню».")
                return
            picked = int(parts[3])
            correct = picked == q["answer"]
            q["done"] = True
            d["total"] += 1
            d["right"] += correct
            d["streak"] = d["streak"] + 1 if correct else 0
            _save()
            await query.answer("Верно!" if correct else "Неверно")
            verdict = "✅ Верно!\n" if correct else f"❌ Правильно: {q['options'][q['answer']]}\n"
            await _edit(query, question_text(d, q, verdict), question_keyboard(q, picked))
            return

        if action == "next":
            q = make_question(uid)
            if not q:
                await query.answer("Включи хотя бы одну пачку.", show_alert=True)
                return
            await query.answer()
            await _edit(query, question_text(d, q), question_keyboard(q))
            return

        if action == "reset":
            await query.answer()
            await _edit(query, "Точно сбросить статистику?", InlineKeyboardMarkup(
                [[Btn("Да", callback_data="kana_wipe"), Btn("Нет", callback_data="kana_menu")]]))
            return

        value = parts[2] if len(parts) > 2 else ""
        if action == "mode" and value in MODES:
            d["mode"] = value
        elif action == "script" and value in SCRIPTS:
            d["script"] = value
        elif action == "pack":
            d["packs"] = [x for x in d["packs"] if x != value] if value in d["packs"] else d["packs"] + [value]
        elif action == "wipe":
            d.update(total=0, right=0, streak=0)
        _save()
        await query.answer()
        await _edit(query, *menu(d))

    return [CommandHandler("kana", command), CallbackQueryHandler(callback, pattern="^kana_")]
