"""Пересылка сообщений разработчика из Telegram в программу озвучки на ПК.

Подключение в боте (внутри main, после создания application):
    import tts_relay
    tts_relay.register(application, flask_app, is_developer)

Переменные окружения на Render:
    TTS_TOKEN     обязательная: длинный секрет, тот же вписывается в программу на ПК
    TTS_PASSWORD  пароль команды /tts (по умолчанию 321+)
"""
import hmac
import logging
import os
import threading
import time
from collections import deque

from flask import abort, jsonify, request
from telegram import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters

logger = logging.getLogger(__name__)

TOKEN = os.getenv("TTS_TOKEN", "").strip()
PASSWORD = os.getenv("TTS_PASSWORD", "321+").strip()
MAX_CHARS = 500     # длиннее обрезаем
MAX_AGE = 60        # сек: более старые реплики не озвучиваем
POLL_WAIT = 25      # сек: сколько держим запрос от ПК открытым
ONLINE_FOR = 40     # сек после последнего запроса считаем ПК подключённым

_active = set()     # user_id с включённым режимом, сбрасывается при перезапуске
_queue = deque(maxlen=20)
_cond = threading.Condition()
_last_seen = 0.0
_stop_pending = False  # команда «стоп» ждёт, пока ПК заберёт её

STOP_LABEL = "⏹ Стоп озвучки"  # текст кнопки под полем ввода


def _pc_online():
    return time.monotonic() - _last_seen < ONLINE_FOR


def _push(text):
    with _cond:
        _queue.append((time.monotonic(), text[:MAX_CHARS]))
        _cond.notify_all()


def _request_stop():
    """Сбрасывает очередь и просит ПК оборвать текущее воспроизведение."""
    global _stop_pending
    with _cond:
        _queue.clear()
        _stop_pending = _pc_online()  # если ПК не подключён, слать стоп некому
        _cond.notify_all()  # будим висящий запрос от ПК, чтобы стоп дошёл сразу


def _pull():
    """Ждёт реплики или стоп до POLL_WAIT секунд и забирает всё свежее."""
    global _last_seen, _stop_pending
    with _cond:
        _last_seen = time.monotonic()
        _cond.wait_for(lambda: _queue or _stop_pending, timeout=POLL_WAIT)
        now = _last_seen = time.monotonic()
        texts = [text for added, text in _queue if now - added < MAX_AGE]
        _queue.clear()
        stop, _stop_pending = _stop_pending, False
        return texts, stop


def _stop_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton(STOP_LABEL)]], resize_keyboard=True, is_persistent=True)


def register(application, flask_app, is_developer):
    async def tts_command(update, context):
        user = update.effective_user
        message = update.effective_message
        if not user or not is_developer(user.id) or update.effective_chat.type != "private":
            raise ApplicationHandlerStop  # посторонним не показываем, что команда есть
        arg = context.args[0] if context.args else ""
        if arg == "off":
            _active.discard(user.id)
            _request_stop()
            await message.reply_text("Озвучка выключена.", reply_markup=ReplyKeyboardRemove())
        elif hmac.compare_digest(arg.encode(), PASSWORD.encode()):
            _active.add(user.id)
            state = "ПК подключён." if _pc_online() else "Но программа на ПК сейчас не подключена."
            await message.reply_text(
                f"Озвучка включена. {state}\nОстановить речь: кнопка «{STOP_LABEL}» внизу или /tts stop\nВыключить: /tts off",
                reply_markup=_stop_keyboard())
        elif arg == "stop" and user.id in _active:
            _request_stop()
            await message.reply_text("⏹ Остановлено.")
        else:
            await message.reply_text("Формат: /tts пароль или /tts off")
        raise ApplicationHandlerStop

    async def tts_text(update, context):
        user = update.effective_user
        message = update.effective_message
        # Кнопка «Стоп» работает, даже если бот перезапускался и режим слетел
        if message.text == STOP_LABEL and is_developer(user.id):
            _request_stop()
            await message.reply_text("⏹ Остановлено.")
            raise ApplicationHandlerStop  # не озвучиваем и Амадеус не отвечает
        if user.id not in _active:
            return  # обычное сообщение, его обработает бот
        if _pc_online():
            _push(update.effective_message.text)
        else:
            await update.effective_message.reply_text("ПК не подключён, не озвучено.")
        raise ApplicationHandlerStop  # чтобы Амадеус на это не отвечала

    # group=-1: срабатывает раньше всех остальных обработчиков бота
    application.add_handler(CommandHandler("tts", tts_command), group=-1)
    application.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
        tts_text), group=-1)

    @flask_app.route("/tts/pull")
    def tts_pull():
        given = request.headers.get("X-TTS-Token", "")
        if not TOKEN or not hmac.compare_digest(given.encode(), TOKEN.encode()):
            abort(403)
        texts, stop = _pull()
        return jsonify(texts=texts, stop=stop)

    if not TOKEN:
        logger.warning("TTS_TOKEN не задан: программа на ПК не сможет подключиться")
