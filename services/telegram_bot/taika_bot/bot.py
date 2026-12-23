import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import timedelta
from html import escape, unescape
from uuid import uuid4

from telegram import (
    BotCommand, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Message, ReplyParameters, Update,
    WebAppInfo,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .api import AUTO_ASR_PROMPT, Part, Phrase, ServiceError, Services
from .card import CardMode, render_card
from .config import Config
from .dialogue import (
    DIALOGUE_HINTS, DIALOGUE_TTL, DIALOGUE_TURNS, Dialogue,
    choose_opening, expects_name, has_thai, looks_like_name, recognition_prompt,
)
from .presentation import display_russian, phrase_caption, reading, request_steps, spaced_thai, tone_feedback, word_breakdown
from .store import SavedPhrase, Store, bangkok_day

LOG = logging.getLogger(__name__)
VOICE_SECONDS = 30
VOICE_BYTES = 2 * 1024 * 1024
RUSSIAN_LIMIT = 120
APP_STORE_URL = "https://apps.apple.com/app/id6811925740"
START_TITLE = "Привет! Я Тайка 🇹🇭"
START = (
    f"<b>{START_TITLE}</b>\n"
    "Я тут местная. Пиши или говори по-русски, тайский на мне.\n\n"
    "<i>Например: «Сколько стоит доехать до аэропорта?»</i>"
)
BUILDING = (
    "☝️ Секунду. Подберу слова, чтобы тебя поняли с первого раза.",
    "☝️ Так, сейчас скажем по-нашему. Учебник можешь закрыть.",
    "☝️ Собираю фразу. Сейчас скажем словами, а не руками.",
)
LISTENING = "🎙 Ну-ка, что ты хочешь сказать?"
WAIT_CUE_SECONDS = 4
SENSITIVE = re.compile(r"\b(?:бол(?:ит|ьн|ь)|врач|больниц|скорая|полици|помогите|авари|паспорт|аллерги)", re.I)
TOPIC_CUES = (
    (re.compile(r"аэропорт|самол[её]т|рейс|вылет", re.I), (
        "✈️ В аэропорт? Сейчас подберу слова, чтобы не пришлось объясняться на пальцах.",
        "Ещё секунда. Фразу собираю, чемодан — это уже к тебе.",
        "Почти. Хочу дать тебе и слова, и голос.",
    )),
    (re.compile(r"\b(?:кофе|чай|чая|чаю|заказ\w*|меню)\b", re.I), (
        "☕ Так, у стойки сейчас разберёмся. Собираю фразу.",
        "Один момент. Подберу слова, которые удобно сказать вслух.",
    )),
    (re.compile(r"такси|водител|тук[ -]?тук", re.I), (
        "🚕 Тайка на связи. Подберу слова, чтобы с водителем не пришлось объясняться руками.",
        "Ещё немного, сверяю фразу.",
    )),
)
SERVICE_MESSAGES = {
    "translate": "Фраза пока не складывается. Давай ещё раз, можно покороче.",
    "transcribe": "Не разобрала голосовое. Ну-ка ещё раз, ближе к микрофону. Или напиши.",
    "tts": "Я пока без голоса. Пришли фразу ещё раз, попробую озвучить.",
    "words": "Слова пока не сложились в разбор. Нажми ещё раз, я попробую.",
    "assess": "Не смогла проверить запись. Скажи ещё раз, не торопись.",
    "understand": "Тайский я услышала, но перевести не вышло. Скажи ещё раз чуть медленнее.",
    "dialogue": "Я на связи, но ответ сейчас не сложился. Попробуй сказать ещё раз.",
}


def mostly_thai(text: str) -> bool:
    thai = len(re.findall(r"[ก-๛]", text))
    return thai > 0 and thai >= len(re.findall(r"[а-яёА-ЯЁ]", text))


def _button(text: str, action: str, *, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=action, style=style)


def _app_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("Taika в App Store ↗", url=APP_STORE_URL)


def _caption_size(html: str) -> int:
    return len(unescape(re.sub(r"</?b>", "", html)).encode("utf-16-le")) // 2


def translation_cues(ru: str, message_id: int) -> tuple[str, ...]:
    if SENSITIVE.search(ru):
        return "Тут важна точность. Собираю фразу по-тайски.", "Ещё немного, готовлю озвучку."
    for pattern, cues in TOPIC_CUES:
        if pattern.search(ru):
            return cues
    return BUILDING[message_id % len(BUILDING)], "Ещё немного. Хочу дать тебе и фразу, и голос."


@asynccontextmanager
async def waiting_cues(status: Message, cues: tuple[str, ...], *, update_now: bool = False):
    async def rotate() -> None:
        for cue in cues:
            await asyncio.sleep(WAIT_CUE_SECONDS)
            with suppress(TelegramError):
                await status.edit_text(cue)

    if update_now:
        with suppress(TelegramError):
            await status.edit_text(cues[0])
        cues = cues[1:]
    task = asyncio.create_task(rotate())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def phrase_buttons(phrase_id: str, phrase: Phrase, full_access: bool) -> InlineKeyboardMarkup:
    rows = [
        [_button("По словам", f"words:{phrase_id}"),
         _button("Сказать самому" if full_access else "🔒 Сказать самому", f"practice:{phrase_id}",
                 style="primary" if full_access else None)],
    ]
    secondary = []
    if len(phrase.thai.encode("utf-16-le")) // 2 <= 256:
        secondary.append(InlineKeyboardButton("Копировать тайский", copy_text=CopyTextButton(phrase.thai)))
    if full_access:
        secondary.append(_button("Карточка", f"card:{phrase_id}:show"))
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

    def _can_dialogue(self, user_id: int) -> bool:
        # Owner-only evaluation until Telegram payments grant a real entitlement.
        return user_id == self.config.owner_user_id

    def _can_reels(self, user_id: int) -> bool:
        # Internal tool: owner only, and only once the mini app has a public https address.
        return user_id == self.config.owner_user_id and bool(self.config.reels_url)

    def _reels_button(self) -> InlineKeyboardButton:
        return InlineKeyboardButton("🎬 Reels Maker", web_app=WebAppInfo(f"{self.config.reels_url}/reels"))

    async def reels(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._can_reels(update.effective_user.id):
            await self.unsupported(update, _context)
            return
        await update.effective_message.reply_text(
            "Камера за кадром: суфлёр с транскрипцией и карточка «Показать ей».",
            reply_markup=InlineKeyboardMarkup([[self._reels_button()]]),
        )

    def _settings(self, user_id: int, *, show_app: bool = True) -> tuple[str, InlineKeyboardMarkup]:
        female = self.store.politeness(user_id) == "female"
        ending = (
            "<b>кха↘</b>, в вопросах обычно <b>кха↗</b>" if female else "<b>кхрап↑</b>"
        )
        rows = [[
            _button("✓ Женщина · кха" if female else "Женщина · кха", "style:female",
                    style="primary" if female else None),
            _button("Мужчина · кхрап" if female else "✓ Мужчина · кхрап", "style:male",
                    style=None if female else "primary"),
        ], [_button("Диалог с Тайкой" if self._can_dialogue(user_id) else "🔒 Диалог с Тайкой", "dialog"),
            _button("Мой доступ", "plan")]]
        if self._can_reels(user_id):
            rows.append([self._reels_button()])
        if show_app:
            rows.append([_app_button()])
        return f"<b>Я говорю как</b>\nВ конце фразы: {ending}.", InlineKeyboardMarkup(rows)

    async def start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            self.store.clear_practice(user_id)
            self.store.clear_dialogue(user_id)
            label, markup = self._settings(user_id, show_app=False)
            await message.reply_text(f"{START}\n\n{label}", parse_mode=ParseMode.HTML, reply_markup=markup)

    async def settings(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            label, markup = self._settings(user_id)
            await message.reply_text(label, parse_mode=ParseMode.HTML, reply_markup=markup)

    async def app(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(
            "Я и на iPhone. Там у Taika есть курсы, уроки и Спикер.",
            reply_markup=InlineKeyboardMarkup([[_app_button()]]),
        )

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
            if self.store.dialogue(user_id):
                self.store.clear_dialogue(user_id)
                await message.reply_text("Вышли из диалога. Снова могу переводить твои фразы по одной.")
                return
            self.store.clear_practice(user_id)
            await message.reply_text("Ладно, без репетиции. Что ещё хочешь сказать по-тайски?")

    async def unsupported(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text("Мне нужны слова. Напиши по-русски или запиши голосовое.")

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
                dialog = self.store.dialogue(user_id)
                if dialog:
                    if not self._can_dialogue(user_id) or self._dialogue_expired(dialog):
                        self.store.clear_dialogue(user_id)
                        await message.reply_text("Диалог закрыт. Чтобы поговорить снова, набери /dialog.")
                    elif message.message_id > dialog.last_input:
                        await self._dialogue_input(message, user_id, dialog)
                    return
                practice_id = self.store.practice(user_id)
                if message.voice and practice_id:
                    await self._practice(message, user_id, practice_id)
                else:
                    if practice_id:
                        self.store.clear_practice(user_id)
                    await self._translate(message, user_id)
            except ServiceError as exc:
                await message.reply_text(SERVICE_MESSAGES[exc.step])

    @staticmethod
    def _dialogue_expired(state: Dialogue) -> bool:
        return time.time() - state.updated_at >= DIALOGUE_TTL

    @staticmethod
    def _dialogue_buttons(
        state: Dialogue, *, show_meaning: bool = True, meaning_visible: bool = False,
    ) -> InlineKeyboardMarkup:
        key = f"{state.id}:{len(state.history)}"
        row = []
        if show_meaning:
            row.append(_button("Скрыть перевод", f"dlg:hide:{key}") if meaning_visible else
                       _button("Перевод ответа", f"dlg:meaning:{key}"))
        if len(state.history) < DIALOGUE_TURNS and state.hints_used < DIALOGUE_HINTS:
            row.append(_button("Помоги ответить", f"dlg:help:{key}"))
        rows = [row] if row else []
        rows.append([_button("Закончить диалог", f"dlg:end:{key}")])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _dialogue_instruction(state: Dialogue) -> str:
        if not state.history:
            return "Я начну, а ты ответь голосовым по-тайски. Если застрянешь, я рядом."
        if len(state.history) == DIALOGUE_TURNS:
            return "На этом остановимся? Нажми «Закончить диалог»."
        return "Твой ход."

    async def dialog(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            try:
                await self._open_dialogue(message, user_id)
            except ServiceError as exc:
                await message.reply_text(SERVICE_MESSAGES[exc.step])

    async def _open_dialogue(self, message: Message, user_id: int) -> None:
        if not self._can_dialogue(user_id):
            await message.reply_text(
                "🔒 Диалог с Тайкой будет отдельной платной функцией. Пока оплата не открыта. "
                "Переводить фразы по-прежнему можно в этом чате."
            )
            return
        state = self.store.dialogue(user_id)
        if state and not self._dialogue_expired(state):
            if state.help_pending:
                await self._dialogue_help_prompt(message, state)
            else:
                text = ("Нажми «Закончить диалог», и подведём итог." if len(state.history) == DIALOGUE_TURNS
                        else "Мы ещё разговариваем. Ответь по-тайски или нажми «Помоги ответить».")
                await message.reply_text(text, reply_markup=self._dialogue_buttons(state))
            return
        self.store.clear_practice(user_id)
        self.store.clear_dialogue(user_id)
        previous = self.store.last_dialogue_opening(user_id) or (state.opening_thai if state else None)
        opening = choose_opening(previous)
        state = Dialogue(uuid4().hex, latest=opening, opening_thai=opening.thai)
        async with progress(message, "Сейчас начну…"):
            await self._dialogue_voice(
                message, state.latest, self._dialogue_buttons(state),
                self._dialogue_instruction(state),
            )
        self.store.save_dialogue(user_id, state, new_session=True)

    @staticmethod
    def _dialogue_caption(phrase: Phrase, instruction: str, *, show_russian: bool = False) -> str:
        russian = f"<b>По-русски:</b> {escape(display_russian(phrase.ru))}\n\n" if show_russian else ""
        return f"{russian}<b>{escape(reading(phrase))}</b>\n{escape(spaced_thai(phrase.thai))}\n\n{instruction}"

    async def _dialogue_voice(
        self, message: Message, phrase: Phrase, markup: InlineKeyboardMarkup, instruction: str, *, hint: bool = False,
    ) -> None:
        caption = self._dialogue_caption(phrase, instruction, show_russian=hint)
        if _caption_size(caption) > 1024 or len(phrase.thai) > 400:
            raise ServiceError("dialogue")
        audio = await self.services.speak(phrase.thai)
        await message.reply_voice(
            InputFile(audio, filename="taika.mp3"), caption=caption,
            parse_mode=ParseMode.HTML, reply_markup=markup,
        )

    async def _dialogue_input(self, message: Message, user_id: int, state: Dialogue) -> None:
        if len(state.history) >= DIALOGUE_TURNS:
            await self._finish_dialogue(message, user_id, state)
            return
        help_mode = state.help_pending
        cue = "Подбираю, как это сказать…" if help_mode else "Слушаю тебя…"
        async with progress(message, cue):
            if message.voice:
                audio = await self._download_voice(message)
                if audio is None:
                    return
                text = await self.services.transcribe(
                    audio, language="ru" if help_mode else "th",
                    prompt=None if help_mode else recognition_prompt(state.latest),
                )
            else:
                text = message.text
            text = " ".join(text.split())
            if help_mode:
                if not re.search(r"[а-яё]", text, re.I):
                    await message.reply_text("Скажи по-русски, что хочешь ответить, и я подскажу.")
                    return
                ru = await self._validate_ru(message, text)
                if ru is None:
                    return
                hint = await self.services.translate(ru, self.store.politeness(user_id))
                if self._can_reels(user_id):
                    self.store.reels_remember(user_id, hint, "dialog")
                next_state = replace(
                    state, hint=hint, help_pending=False, hints_used=state.hints_used + 1,
                    last_input=message.message_id,
                )
                await self._dialogue_voice(
                    message, hint, self._dialogue_buttons(next_state, show_meaning=False),
                    "Теперь скажи это мне по-тайски. Мы на том же месте.", hint=True,
                )
            else:
                name_question = expects_name(state.latest)
                if not has_thai(text) and not (name_question and looks_like_name(text)):
                    retry = (
                        "Название не расслышала. Напиши его как на карте — можно латиницей. Продолжим отсюда."
                        if name_question else
                        "Я не разобрала. Скажи ещё раз по-тайски. Если не хватает слов, помогу ответить."
                    )
                    await message.reply_text(
                        retry,
                        reply_markup=self._dialogue_buttons(state, show_meaning=False),
                    )
                    return
                if len(text) > RUSSIAN_LIMIT:
                    await message.reply_text("Давай покороче: одну мысль за реплику.")
                    return
                reply = await self.services.dialogue_turn(state.opening_thai, state.history, text)
                next_state = replace(
                    state, latest=reply, history=(*state.history, (text, reply.thai)), last_input=message.message_id,
                )
                await self._dialogue_voice(
                    message, reply, self._dialogue_buttons(next_state), self._dialogue_instruction(next_state),
                )
        self.store.save_dialogue(user_id, next_state)

    async def dialog_end(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id, message = update.effective_user.id, update.effective_message
        async with self._lock(user_id):
            state = self.store.dialogue(user_id)
            if state is None or not self._can_dialogue(user_id) or self._dialogue_expired(state):
                self.store.clear_dialogue(user_id)
                await message.reply_text("Диалог сейчас не открыт. Для нового разговора набери /dialog.")
                return
            await self._finish_dialogue(message, user_id, state)

    async def _finish_dialogue(self, message: Message, user_id: int, state: Dialogue) -> None:
        if not state.history and state.hint is None:
            await message.reply_text("На сегодня только поздоровались. Снова перевожу фразы.")
        else:
            phrase = state.hint or state.latest
            phrase_id = uuid4().hex
            hints = f" Подсказок по-русски: <b>{state.hints_used}</b>." if state.hints_used else ""
            summary = await message.reply_text(
                f"На этом остановимся. Тайских реплик от тебя: <b>{len(state.history)}</b>.{hints}"
                f"\n\nХочешь закрепить одну фразу? <b>{escape(display_russian(phrase.ru))}</b>"
                "\n\nЯ снова в режиме перевода.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[_button("Сказать самому", f"practice:{phrase_id}")]]),
            )
            self.store.delivered(user_id, summary.message_id, SavedPhrase(phrase_id, phrase), None)
        self.store.clear_dialogue(user_id)

    async def _dialogue_callback(self, message: Message, user_id: int, value: str) -> None:
        action, dialogue_id, revision = value.split(":")
        state = self.store.dialogue(user_id)
        if not self._can_dialogue(user_id) or state is None or self._dialogue_expired(state):
            await message.reply_text("Этот диалог уже не открыт. Для нового разговора набери /dialog.")
            return
        if dialogue_id != state.id or int(revision) != len(state.history):
            await message.reply_text("Это кнопка от старой реплики. Нужные кнопки — под последним голосовым.")
            return
        if action in ("meaning", "hide"):
            await self._dialogue_meaning(message, state, show=action == "meaning")
        elif action == "end":
            await self._finish_dialogue(message, user_id, state)
        elif action == "back":
            self.store.save_dialogue(user_id, replace(state, help_pending=False))
            await message.reply_text("Хорошо, остаёмся на тайском.", reply_markup=self._dialogue_buttons(state))
        elif action == "help" and len(state.history) < DIALOGUE_TURNS and state.hints_used < DIALOGUE_HINTS:
            await self._dialogue_help_prompt(message, state)
            self.store.save_dialogue(user_id, replace(state, help_pending=True))

    @staticmethod
    async def _dialogue_help_prompt(message: Message, state: Dialogue) -> None:
        key = f"{state.id}:{len(state.history)}"
        await message.reply_text(
            "<b>Помогу ответить по-тайски.</b>\nСледующее сообщение — по-русски, текстом или голосом. "
            "Например: «Я сегодня работаю».",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[_button("Продолжить по-тайски", f"dlg:back:{key}")],
                                               [_button("Закончить диалог", f"dlg:end:{key}")]]),
            reply_parameters=(
                ReplyParameters(message.message_id, allow_sending_without_reply=True) if message.voice else None
            ),
        )

    async def _dialogue_meaning(self, message: Message, state: Dialogue, *, show: bool) -> None:
        # A previous release also placed the meaning button under text-only messages.
        if message.voice:
            caption = self._dialogue_caption(state.latest, self._dialogue_instruction(state), show_russian=show)
            if _caption_size(caption) <= 1024:
                try:
                    await message.edit_caption(
                        caption, parse_mode=ParseMode.HTML,
                        reply_markup=self._dialogue_buttons(state, meaning_visible=show),
                    )
                    return
                except BadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        return
        if show:
            await message.reply_text(
                f"По-русски: {display_russian(state.latest.ru)}",
                reply_parameters=ReplyParameters(message.message_id, allow_sending_without_reply=True),
            )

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
        quota_day = None if full_access else day
        if message.voice:
            async with progress(message, LISTENING) as status:
                voice = await self._download_voice(message)
                if voice is None:
                    return
                heard = await self.services.transcribe(voice, language=None, prompt=AUTO_ASR_PROMPT)
                if mostly_thai(heard):
                    async with waiting_cues(status, ("☝️ Слышу тайский. Перевожу.",), update_now=True):
                        await self._send_heard(message, user_id, heard, quota_day)
                    return
                ru = await self._validate_ru(message, heard)
                if ru is None:
                    return
                async with waiting_cues(status, translation_cues(ru, message.message_id), update_now=True):
                    await self._send_phrase(message, user_id, ru, politeness, quota_day)
        elif mostly_thai(message.text or ""):
            async with progress(message, "☝️ Читаю тайский. Перевожу.") as _status:
                await self._send_heard(message, user_id, message.text, quota_day)
        else:
            ru = await self._validate_ru(message, message.text)
            if ru is None:
                return
            cue, *followups = translation_cues(ru, message.message_id)
            async with progress(message, cue) as status:
                async with waiting_cues(status, tuple(followups)):
                    await self._send_phrase(message, user_id, ru, politeness, quota_day)

    async def _send_heard(self, message: Message, user_id: int, heard: str, quota_day: str | None) -> None:
        """The user spoke or wrote Thai: show what was understood, its Russian meaning and the reading."""
        thai = " ".join(heard.split())
        if len(thai) > 200:
            await message.reply_text("Фраза длинная. Скажи покороче, одну мысль за раз.")
            return
        phrase = await self.services.understand(thai)
        caption = "🎙 <i>Я услышала:</i>\n" + phrase_caption((phrase,))
        if _caption_size(caption) > 1024:
            caption = "🎙 <i>Я услышала:</i>\n" + phrase_caption((phrase,), pretty=False)
        if _caption_size(caption) > 1024:
            await message.reply_text("Перевод получился слишком длинным. Скажи покороче.")
            return
        audio = await self.services.speak(phrase.thai)
        phrase_id = uuid4().hex
        await message.reply_voice(
            InputFile(audio, filename="taika.mp3"), caption=caption, parse_mode=ParseMode.HTML,
            reply_markup=phrase_buttons(phrase_id, phrase, quota_day is None),
        )
        if self._can_reels(user_id):
            self.store.reels_remember(user_id, phrase, "heard")
        self.store.delivered(user_id, message.message_id, SavedPhrase(phrase_id, phrase), quota_day)

    @staticmethod
    async def _validate_ru(message: Message, text: str) -> str | None:
        ru = " ".join(text.split())
        if not any(ch.isalnum() for ch in ru):
            await message.reply_text("Не разобрал фразу. Напиши или скажи короткую фразу по-русски.")
            return None
        if len(ru) > RUSSIAN_LIMIT:
            await message.reply_text("Фраза длиннее 120 символов. Сократи её или раздели на две.")
            return None
        return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())

    async def _send_phrase(
        self, message: Message, user_id: int, ru: str, politeness: str, quota_day: str | None
    ) -> None:
        steps = tuple(await asyncio.gather(*(self.services.translate(step, politeness) for step in request_steps(ru))))
        phrase = steps[0] if len(steps) == 1 else Phrase(
            " ".join(step.ru for step in steps),
            "\n\n".join(step.thai for step in steps),
            "\n\n".join(step.phonetic for step in steps),
        )
        caption = phrase_caption(steps)

        if _caption_size(caption) > 1024:
            caption = phrase_caption(steps, pretty=False)
        if _caption_size(caption) > 1024 or len(phrase.thai) > 400:
            await message.reply_text("Перевод получился слишком длинным. Раздели фразу на две.")
            return
        audio = await self.services.speak(phrase.thai)
        phrase_id = uuid4().hex
        if self._can_reels(user_id):
            for step in steps:
                self.store.reels_remember(user_id, step, "translate")
        await message.reply_voice(
            InputFile(audio, filename="taika.mp3"),
            caption=caption,
            parse_mode=ParseMode.HTML, reply_markup=phrase_buttons(phrase_id, phrase, quota_day is None),
        )
        item = SavedPhrase(phrase_id, phrase, steps if len(steps) > 1 else ())
        self.store.delivered(user_id, message.message_id, item, quota_day)

    async def _practice(self, message: Message, user_id: int, target: str) -> None:
        if not self._has_full_access(user_id):
            await self._locked_feature(message, "practice")
            self.store.clear_practice(user_id, message.message_id)
            return
        item = self.store.practice_phrase(user_id, target)
        slot = target.partition(":")[2]
        index = int(slot) if slot.isdigit() else 0
        if item is None or index >= len(item.segments):
            await message.reply_text("Время для проверки вышло. Нажми «Сказать самому» под фразой ещё раз.")
            self.store.clear_practice(user_id, message.message_id)
            return
        async with progress(message, "🎙 Слушаю. Сейчас сравню с моим вариантом."):
            voice = await self._download_voice(message)
            if voice is None:
                return
            result = await self.services.assess(item.segments[index], voice)
        rows = [[
            _button("▶ Послушать", f"listen:{item.id}:{index}"),
            _button("Ещё попытка", f"practice:{item.id}:{index}"),
        ]]
        if index + 1 < len(item.segments):
            rows.append([_button("Следующая реплика →", f"practice:{item.id}:{index + 1}", style="primary")])
        await message.reply_text(
            tone_feedback(result), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows),
            reply_parameters=ReplyParameters(message.message_id, allow_sending_without_reply=True),
        )
        self.store.clear_practice(user_id, message.message_id)

    async def _send_card(self, message: Message, steps: tuple[Phrase, ...], mode: CardMode) -> None:
        try:
            image = await asyncio.to_thread(
                render_card, steps, self.config.latin_font, self.config.thai_font, self.config.reading_font, mode=mode,
            )
            await message.reply_photo(
                InputFile(image, filename=f"taika-{mode}.png"),
                reply_parameters=ReplyParameters(message.message_id, allow_sending_without_reply=True),
            )
        except (OSError, ValueError, TelegramError) as exc:
            LOG.warning("Card failed (%s)", type(exc).__name__)
            await message.reply_text("Не получилось отправить карточку. Попробуй ещё раз под фразой.")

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
            from_start = (message.text or "").startswith((START_TITLE, "Напиши или скажи голосовым по-русски"))
            label, markup = self._settings(user_id, show_app=not from_start)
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
        if action == "dialog":
            await self._open_dialogue(message, user_id)
            return
        if action == "dlg":
            await self._dialogue_callback(message, user_id, value)
            return
        phrase_id, separator, slot = value.partition(":")
        index = int(slot) if slot.isdigit() else 0
        item = self.store.phrase(user_id, phrase_id)
        if item is None or index >= len(item.segments):
            await message.reply_text("Эта фраза больше не доступна. Пришли её заново.")
            return
        if action in ("practice", "card", "listen") and not self._has_full_access(user_id):
            await self._locked_feature(message, "card" if action == "card" else "practice")
            return
        if action == "words":
            sections: list[tuple[Phrase, tuple[Part, ...] | None]] = []
            # A failed lookup for one replica should not hide the rest of the breakdown.
            status = (progress(message, "Сейчас разберу по кусочкам. Тут всё не так страшно.")
                      if any(not step.parts for step in item.segments) else nullcontext())
            async with status:
                for position, step in enumerate(item.segments):
                    parts = step.parts
                    if not parts:
                        try:
                            parts = await self.services.words(step)
                        except ServiceError:
                            sections.append((step, None))
                            continue
                        if parts:
                            self.store.set_parts(item, position, parts)
                    sections.append((step, parts))
            for text in word_breakdown(sections):
                await message.reply_text(
                    text, parse_mode=ParseMode.HTML,
                    reply_parameters=ReplyParameters(message.message_id, allow_sending_without_reply=True),
                )
        elif action == "practice":
            if item.steps and not separator:
                options = [[_button(f"{position + 1} · {display_russian(step.ru)[:28]}", f"practice:{item.id}:{position}")]
                           for position, step in enumerate(item.segments)]
                await message.reply_text(
                    "<b>Всё сразу не тараторим.</b>\nВыбери реплику. Пройдём её отдельно.",
                    parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(options),
                )
                self.store.clear_practice(user_id)
                return
            step = item.segments[index]
            position = f" · {index + 1}/{len(item.segments)}" if item.steps else ""
            title = f"🎙 <b>Скажи за мной{position}</b>\n{escape(display_russian(step.ru))}"
            instruction = "Теперь запиши голосовое. Выйти: /cancel"
            caption = f"{title}\n<b>{escape(reading(step))}</b>\n\n{instruction}"
            if _caption_size(caption) > 1024:
                caption = f"{title}\n\n{instruction}"
            self.store.clear_practice(user_id)
            try:
                async with progress(message, "Сейчас скажу первой…"):
                    audio = await self.services.speak(step.thai)
                    await message.reply_voice(
                        InputFile(audio, filename="taika.mp3"),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                    )
            except ServiceError:
                await message.reply_text("Не получилось включить голос. Нажми кнопку ещё раз.")
                return
            self.store.arm_practice(user_id, f"{item.id}:{index}")
        elif action == "listen":
            step = item.segments[index]
            async with progress(message, "Сейчас покажу, как звучит эта реплика…"):
                audio = await self.services.speak(step.thai)
                await message.reply_voice(InputFile(audio, filename="taika.mp3"), caption=display_russian(step.ru))
        elif action == "card":
            await self._send_card(message, item.segments, "show" if slot == "show" else "say")


def register(application: Application, bot: TaikaBot) -> None:
    private = filters.ChatType.PRIVATE
    application.add_handler(CommandHandler("start", bot.start, filters=private))
    application.add_handler(CommandHandler("settings", bot.settings, filters=private))
    application.add_handler(CommandHandler("plan", bot.plan, filters=private))
    application.add_handler(CommandHandler("cancel", bot.cancel, filters=private))
    application.add_handler(CommandHandler("app", bot.app, filters=private))
    application.add_handler(CommandHandler("dialog", bot.dialog, filters=private))
    application.add_handler(CommandHandler("dialog_end", bot.dialog_end, filters=private))
    application.add_handler(CommandHandler("reels", bot.reels, filters=private))
    application.add_handler(MessageHandler(private & ~filters.COMMAND & (filters.TEXT | filters.VOICE), bot.input))
    application.add_handler(MessageHandler(private, bot.unsupported))
    application.add_handler(CallbackQueryHandler(
        bot.callback, pattern=re.compile(
            r"^(?:(?:replay|words):[0-9a-f]{32}|card:[0-9a-f]{32}(?::(?:say|show))?|practice:[0-9a-f]{32}(?::[0-3])?|"
            r"listen:[0-9a-f]{32}:[0-3]|style:(?:female|male)|plan|dialog|"
            r"dlg:(?:help|meaning|hide|back|end):[0-9a-f]{32}:[0-8])\Z"
        )
    ))
    application.add_error_handler(on_error)


async def setup_commands(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Что умеет Taika"),
        BotCommand("settings", "Я говорю как…"),
        BotCommand("plan", "Мой доступ и лимит"),
        BotCommand("cancel", "Отменить проверку"),
        BotCommand("app", "Taika для iPhone"),
        BotCommand("dialog", "Диалог с Тайкой"),
        BotCommand("dialog_end", "Закончить диалог"),
    ])


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    LOG.error("Telegram update failed (%s)", type(context.error).__name__)
    if isinstance(update, Update) and isinstance(update.effective_message, Message):
        try:
            await update.effective_message.reply_text("Не получилось ответить. Попробуй ещё раз чуть позже.")
        except TelegramError:
            pass
