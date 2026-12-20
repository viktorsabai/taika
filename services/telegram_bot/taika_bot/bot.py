import asyncio
import logging
import re
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from html import escape
from uuid import uuid4

from telegram import BotCommand, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Message, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .api import Phrase, ServiceError, Services
from .card import render_card
from .config import Config
from .store import SavedPhrase, Store, bangkok_day

LOG = logging.getLogger(__name__)
VOICE_SECONDS = 30
VOICE_BYTES = 2 * 1024 * 1024
RUSSIAN_LIMIT = 120
TONE_NAMES = {"Mid": "средний", "Low": "низкий", "Falling": "нисходящий", "High": "высокий", "Rising": "восходящий"}
TONE_TIPS = {
    "Mid": "Держи голос ровно, на обычной высоте.",
    "Low": "Произнеси слог чуть ниже обычного.",
    "Falling": "Начни выше и опусти голос к концу слога.",
    "High": "Произнеси слог выше обычного.",
    "Rising": "Начни ниже и подними голос к концу слога.",
}
NO_TONE = "Не удалось расслышать тон. Запиши фразу ещё раз в тихом месте, не торопясь."
START_TITLE = "Привет! Я Тайка 🇹🇭"
START = (
    f"<b>{START_TITLE}</b>\n"
    "Напиши или запиши голосом то, что хочешь сказать по-русски. "
    "Я покажу, как это звучит по-тайски и как прочитать фразу русскими буквами.\n\n"
    "<i>Например: «Сколько стоит доехать до аэропорта?»</i>"
)
BUILDING = "⏳ Собираю фразу по-тайски…"
SERVICE_MESSAGES = {
    "translate": "Не получилось перевести. Попробуй ещё раз или напиши короче.",
    "transcribe": "Не получилось распознать голосовое. Попробуй ещё раз или напиши фразу.",
    "tts": "Не получилось озвучить фразу. Попробуй ещё раз.",
    "words": "Сейчас не получилось разобрать фразу по словам. Попробуй ещё раз.",
    "assess": "Не получилось проверить запись. Попробуй произнести фразу ещё раз.",
}


def _button(text: str, action: str, *, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=action, style=style)


def phrase_buttons(phrase_id: str, phrase: Phrase, full_access: bool) -> InlineKeyboardMarkup:
    rows = [
        [_button("По словам", f"words:{phrase_id}"),
         _button("Сказать самому" if full_access else "🔒 Сказать самому", f"practice:{phrase_id}",
                 style="primary" if full_access else None)],
    ]
    secondary = []
    if len(phrase.thai.encode("utf-16-le")) // 2 <= 256:
        secondary.append(InlineKeyboardButton("Скопировать тайский", copy_text=CopyTextButton(phrase.thai)))
    if full_access:
        secondary.append(_button("Карточка", f"card:{phrase_id}"))
    if secondary:
        rows.append(secondary)
    return InlineKeyboardMarkup(rows)


@asynccontextmanager
async def progress(message: Message, text: str):
    status = await message.reply_text(text, disable_notification=True)
    try:
        yield status
    finally:
        with suppress(TelegramError):
            await status.delete()


def assessment_text(data: dict) -> str:
    syllables = data.get("syllables")
    if not isinstance(syllables, list):
        return NO_TONE
    heard, missed, unknown = 0, [], []
    for index, syllable in enumerate(syllables, 1):
        if not isinstance(syllable, dict):
            continue
        expected, actual = syllable.get("tone_expected"), syllable.get("tone_actual")
        if not isinstance(expected, str) or expected not in TONE_NAMES:
            continue
        if not isinstance(actual, str) or actual not in TONE_NAMES:
            unknown.append(index)
            continue
        heard += 1
        if actual != expected:
            score = syllable.get("tone_score")
            label = syllable.get("syllable")
            reading = f" («{label}»)" if isinstance(label, str) and re.search("[а-яё]", label, re.I) else ""
            missed.append((score if type(score) in (int, float) else 100, index, reading, expected, actual))
    if not heard:
        return NO_TONE
    score = data.get("total_score")
    lines = [f"Оценка тонов: {score}/100."] if type(score) is int and 0 <= score <= 100 else []
    for _, index, reading, expected, actual in sorted(missed)[:2]:
        lines.append(
            f"Слог {index}{reading}: нужен {TONE_NAMES[expected]} тон, прозвучал {TONE_NAMES[actual]}. "
            f"{TONE_TIPS[expected]}"
        )
    if unknown:
        indexes = ", ".join(str(index) for index in unknown[:3])
        lines.append(f"Не расслышал тон в слогах: {indexes}. Попробуй произнести их отчётливее.")
    if not missed and not unknown:
        lines.append("Все услышанные тоны совпали с образцом.")
    return "\n".join(lines)


class TaikaBot:
    def __init__(self, config: Config, services: Services, store: Store):
        self.config = config
        self.services = services
        self.store = store
        # Serialize each user's updates while other chats can use the APIs in parallel.
        self.locks = [asyncio.Lock() for _ in range(64)]

    def _lock(self, user_id: int) -> asyncio.Lock:
        return self.locks[user_id % len(self.locks)]

    def _has_full_access(self, user_id: int) -> bool:
        return user_id == self.config.owner_user_id or user_id in self.config.pilot_user_ids

    def _settings(self, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        female = self.store.politeness(user_id) == "female"
        gender = "женщина" if female else "мужчина"
        ending = "ค่ะ / คะ" if female else "ครับ"
        switch = (
            _button("Переключить на мужской вариант", "style:male", style="primary") if female else
            _button("Переключить на женский вариант", "style:female", style="primary")
        )
        return (f"<b>✓ Я говорю как: {gender}</b>\nВежливое окончание: {ending}",
                InlineKeyboardMarkup([[switch], [_button("Мой доступ", "plan")]]))

    async def start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            self.store.clear_practice(user_id)
            label, markup = self._settings(user_id)
            await message.reply_text(f"{START}\n\n{label}", parse_mode=ParseMode.HTML, reply_markup=markup)

    async def settings(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            label, markup = self._settings(user_id)
            await message.reply_text(label, parse_mode=ParseMode.HTML, reply_markup=markup)

    async def _show_plan(self, message: Message, user_id: int) -> None:
        if self._has_full_access(user_id):
            title = "Доступ владельца" if user_id == self.config.owner_user_id else "Пилотный доступ"
            await message.reply_text(
                f"<b>✓ {title}</b>\nФразы без дневного лимита, проверка тонов и карточки. Оплата не нужна.",
                parse_mode=ParseMode.HTML,
            )
            return
        used = self.store.used(user_id, bangkok_day())
        remaining = max(self.config.daily_limit - used, 0)
        await message.reply_text(
            f"<b>Твой доступ · бесплатно</b>\n"
            f"Сегодня выдано: <b>{used} из {self.config.daily_limit}</b>. Осталось: {remaining}.\n"
            "Считаются только новые фразы с озвучкой. Кнопки под фразой лимит не тратят. "
            "Он обновляется в полночь по Бангкоку.\n\n"
            "<b>Расширенный доступ</b>\nФразы без лимита, проверка тонов и карточки для пересылки. "
            "Оплата пока не подключена.\n\n"
            f"Telegram ID для пилота: <code>{user_id}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def _locked_feature(self, message: Message, action: str) -> None:
        title = "Проверка тонов" if action == "practice" else "Карточки для пересылки"
        await message.reply_text(
            f"🔒 <b>{title}</b>\nДоступно участникам пилота. "
            "Это нажатие не тратит фразу из дневного лимита.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[_button("Что входит в мой доступ", "plan")]]),
        )

    async def plan(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._show_plan(update.effective_message, update.effective_user.id)

    async def cancel(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            self.store.clear_practice(user_id)
            await message.reply_text("Проверка отменена. Напиши или скажи следующую фразу по-русски.")

    async def unsupported(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text("Пришли текст или запиши голосовое прямо в Telegram.")

    async def _download_voice(self, message: Message) -> bytes | None:
        voice = message.voice
        duration = voice.duration
        seconds = duration.total_seconds() if isinstance(duration, timedelta) else duration
        if seconds > VOICE_SECONDS or (voice.file_size or 0) > VOICE_BYTES:
            await message.reply_text("Запиши короткое голосовое до 30 секунд.")
            return None
        try:
            file = await voice.get_file()
            if (file.file_size or 0) > VOICE_BYTES:
                await message.reply_text("Запиши короткое голосовое до 30 секунд.")
                return None
            data = await file.download_as_bytearray()
        except TelegramError:
            await message.reply_text("Не получилось скачать голосовое. Запиши его ещё раз.")
            return None
        if len(data) > VOICE_BYTES or not data.startswith(b"OggS"):
            await message.reply_text("Не получилось прочитать запись. Запиши короткое голосовое прямо в Telegram.")
            return None
        return bytes(data)

    async def input(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            if self.store.handled(user_id, message.message_id):
                return
            try:
                practice_id = self.store.practice(user_id)
                if message.voice and practice_id:
                    await self._practice(message, user_id, practice_id)
                else:
                    if practice_id:
                        self.store.clear_practice(user_id)
                    await self._translate(message, user_id)
            except ServiceError as exc:
                await message.reply_text(SERVICE_MESSAGES[exc.step])

    async def _translate(self, message: Message, user_id: int) -> None:
        day = bangkok_day()
        full_access = self._has_full_access(user_id)
        if not full_access and self.store.used(user_id, day) >= self.config.daily_limit:
            await message.reply_text(
                "<b>Лимит на сегодня закончился</b>\nНовые фразы снова доступны в полночь по Бангкоку. "
                "Озвучки и разбор уже выданных фраз остаются доступны.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[_button("Мой доступ", "plan")]]),
            )
            return
        politeness = self.store.politeness(user_id)
        if message.voice:
            async with progress(message, "🎙 Слушаю голосовое…") as status:
                voice = await self._download_voice(message)
                if voice is None:
                    return
                ru = await self._validate_ru(message, await self.services.transcribe(voice))
                if ru is None:
                    return
                with suppress(TelegramError):
                    await status.edit_text(BUILDING)
                phrase = await self._send_phrase(message, user_id, ru, politeness, None if full_access else day)
        else:
            ru = await self._validate_ru(message, message.text)
            if ru is None:
                return
            async with progress(message, BUILDING):
                phrase = await self._send_phrase(message, user_id, ru, politeness, None if full_access else day)
        if full_access and phrase is not None:
            await self._send_card(message, phrase)

    @staticmethod
    async def _validate_ru(message: Message, text: str) -> str | None:
        ru = " ".join(text.split())
        if not any(ch.isalnum() for ch in ru):
            await message.reply_text("Не разобрал фразу. Напиши или скажи короткую фразу по-русски.")
            return None
        if len(ru) > RUSSIAN_LIMIT:
            await message.reply_text("Фраза длиннее 120 символов. Сократи её или раздели на две.")
            return None
        return ru

    async def _send_phrase(
        self, message: Message, user_id: int, ru: str, politeness: str, quota_day: str | None
    ) -> Phrase | None:
        phrase = await self.services.translate(ru, politeness)
        if len(phrase.caption.encode("utf-16-le")) // 2 > 1024:
            await message.reply_text("Перевод получился слишком длинным. Раздели фразу на две.")
            return None
        audio = await self.services.speak(phrase.thai)
        phrase_id = uuid4().hex
        await message.reply_voice(
            InputFile(audio, filename="taika.mp3"),
            caption=f"<b>{escape(phrase.ru)}</b>\n\n{escape(phrase.thai)}\n<i>{escape(phrase.phonetic)}</i>",
            parse_mode=ParseMode.HTML, reply_markup=phrase_buttons(phrase_id, phrase, quota_day is None),
        )
        self.store.delivered(user_id, message.message_id, SavedPhrase(phrase_id, phrase), quota_day)
        return phrase

    async def _practice(self, message: Message, user_id: int, phrase_id: str) -> None:
        if not self._has_full_access(user_id):
            await self._locked_feature(message, "practice")
            self.store.clear_practice(user_id, message.message_id)
            return
        item = self.store.practice_phrase(user_id, phrase_id)
        if item is None:
            await message.reply_text("Время для проверки вышло. Нажми «Сказать самому» под фразой ещё раз.")
            self.store.clear_practice(user_id, message.message_id)
            return
        async with progress(message, "🎙 Слушаю и проверяю тоны…"):
            voice = await self._download_voice(message)
            if voice is None:
                return
            result = await self.services.assess(item.phrase, voice)
        await message.reply_text(assessment_text(result))
        self.store.clear_practice(user_id, message.message_id)

    async def _send_card(self, message: Message, phrase: Phrase) -> None:
        try:
            image = await asyncio.to_thread(render_card, phrase, self.config.latin_font, self.config.thai_font)
            await message.reply_photo(InputFile(image, filename="taika.png"))
        except (OSError, ValueError, TelegramError) as exc:
            LOG.warning("Card failed (%s)", type(exc).__name__)
            await message.reply_text("Не получилось отправить картинку. Нажми «Карточка» под фразой ещё раз.")

    async def callback(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        message = update.effective_message
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
            await query.answer()
            return
        user_id = query.from_user.id
        action, _, value = query.data.partition(":")
        if action == "replay":
            # Old replies still have this button. Telegram playback is managed by the client.
            await query.answer("Чтобы послушать ещё раз, нажми ▶ на этом голосовом.")
            return
        if action == "style":
            variant = "Женский" if value == "female" else "Мужской"
            await query.answer(f"{variant} вариант выбран")
        else:
            await query.answer()
        async with self._lock(user_id):
            try:
                await self._callback(message, user_id, action, value)
            except ServiceError as exc:
                await message.reply_text(SERVICE_MESSAGES[exc.step])

    async def _callback(self, message: Message, user_id: int, action: str, value: str) -> None:
        if action == "style":
            self.store.set_politeness(user_id, value)
            label, markup = self._settings(user_id)
            from_start = (message.text or "").startswith((START_TITLE, "Напиши или скажи голосовым по-русски"))
            text = f"{START}\n\n{label}" if from_start else label
            try:
                await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            return
        if action == "plan":
            await self._show_plan(message, user_id)
            return
        item = self.store.phrase(user_id, value)
        if item is None:
            await message.reply_text("Эта фраза больше не доступна. Пришли её заново.")
            return
        if action in ("practice", "card") and not self._has_full_access(user_id):
            await self._locked_feature(message, action)
            return
        if action == "words":
            parts = item.phrase.parts
            if not parts:
                parts = await self.services.words(item.phrase)
                if parts:
                    self.store.set_parts(item.id, parts)
            lines = "\n".join(f"{part.reading} — {part.meaning}" for part in parts)
            await message.reply_text(lines[:2000] if lines else "Для этой фразы пока нет разбора по словам.")
        elif action == "practice":
            await message.reply_text(
                f"🎙 <b>Твоя очередь</b>\n{escape(item.phrase.phonetic)}\n\n"
                "Запиши эту фразу по-тайски. Я проверю тоны в следующем голосовом.\n"
                "Отменить: /cancel",
                parse_mode=ParseMode.HTML,
            )
            self.store.arm_practice(user_id, item.id)
        elif action == "card":
            await self._send_card(message, item.phrase)


def register(application: Application, bot: TaikaBot) -> None:
    private = filters.ChatType.PRIVATE
    application.add_handler(CommandHandler("start", bot.start, filters=private))
    application.add_handler(CommandHandler("settings", bot.settings, filters=private))
    application.add_handler(CommandHandler("plan", bot.plan, filters=private))
    application.add_handler(CommandHandler("cancel", bot.cancel, filters=private))
    application.add_handler(MessageHandler(private & ~filters.COMMAND & (filters.TEXT | filters.VOICE), bot.input))
    application.add_handler(MessageHandler(private, bot.unsupported))
    application.add_handler(CallbackQueryHandler(
        bot.callback, pattern=re.compile(r"^(?:(?:replay|words|practice|card):[0-9a-f]{32}|style:(?:female|male)|plan)\Z")
    ))
    application.add_error_handler(on_error)


async def setup_commands(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Что умеет Taika"),
        BotCommand("settings", "Я говорю как…"),
        BotCommand("plan", "Мой доступ и лимит"),
        BotCommand("cancel", "Отменить проверку"),
    ])


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    LOG.error("Telegram update failed (%s)", type(context.error).__name__)
    if isinstance(update, Update) and isinstance(update.effective_message, Message):
        try:
            await update.effective_message.reply_text("Не получилось ответить. Попробуй ещё раз чуть позже.")
        except TelegramError:
            pass
