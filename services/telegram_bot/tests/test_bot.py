import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from time import time
from unittest.mock import patch

import httpx
from PIL import Image
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from taika_bot.api import Part, Phrase, ServiceError, Services
from taika_bot.bot import APP_STORE_URL, BUILDING, LISTENING, START_TITLE, TaikaBot, register
from taika_bot.card import PINK_MILK, pink_milk_gradient, render_card
from taika_bot.config import Config
from taika_bot.dialogue import DIALOGUE_TTL, DIALOGUE_TURNS, OPENING, OPENINGS
from taika_bot.presentation import (
    NO_TONE, WORD_GAP, display_pronunciation, display_russian, reading, request_steps, spaced_thai, tone_feedback,
    word_breakdown,
)
from taika_bot.store import PRACTICE_TTL, Store, bangkok_day

OGG = b"OggS fake incoming Telegram voice"
MP3 = b"ID3 fake Taika pronunciation"
RU = "Здравствуйте"
TH = "สวัสดีค่ะ"
READING = "са↘-ват↘-ди→ кха↘"
INTRO = "Давай познакомимся."
INTRO_TH = "มาทำความรู้จักกันเถอะ ค่ะ"
INTRO_READING = "ма→ там→-кхвам→-ру↑-джак↓ кан→ тхё↓ кха↘"
DIALOGUE_HEARD = "สบายดีครับ แล้วคุณล่ะครับ"
DIALOGUE_REPLY = "สบายดีค่ะ แล้ววันนี้ทำอะไรอยู่คะ"
DIALOGUE_RU = "Всё хорошо. А ты чем сегодня занимаешься?"
ACCOUNT = 42
OTHER = 43


def account(user_id):
    return {"id": user_id, "is_bot": False, "first_name": "Pilot"}


def message(user_id, message_id, **kwargs):
    return {
        "message_id": message_id, "date": 1700000000,
        "chat": {"id": user_id, "type": "private"}, **kwargs,
    }


class TelegramStub(BaseRequest):
    read_timeout = 5

    def __init__(self):
        self.calls = []
        self.uploads = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((name, params))
        if request_data:
            self.uploads.extend(request_data.multipart_data.values())
        uid = params.get("chat_id", ACCOUNT)
        if name == "getMe":
            result = {"id": 100, "is_bot": True, "first_name": "Taika", "username": "TaikaTestBot"}
        elif name == "getFile":
            result = {"file_id": "input", "file_unique_id": "input", "file_path": "voice.oga"}
        elif name == "voice.oga":
            return 200, OGG
        elif name == "sendVoice":
            result = message(uid, 1000, voice={"file_id": "taika-file", "file_unique_id": "taika", "duration": 1})
        elif name in {"sendMessage", "sendPhoto", "editMessageText", "editMessageCaption"}:
            result = message(uid, 1002 if params.get("text", "").startswith("На этом остановимся") else 1001)
        elif name in {"answerCallbackQuery", "deleteMessage"}:
            result = True
        else:
            raise AssertionError(f"Unexpected Telegram call: {name}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("taika_bot.dialogue.choice", side_effect=lambda candidates: candidates[0]))
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "taika.db"
        self.config = Config("123:dummy", "mock-key", db_path=self.db, daily_limit=1,
                             pilot_user_ids=frozenset({OTHER}))
        self.store = Store(self.db)
        self.backend_calls = []
        self.backend_telegram_predecessors = []
        self.tts_fails = False
        self.assess_fails = False
        self.has_parts = True
        self.words_fail_for = None
        self.asr_text = f" {RU} "
        self.thai_asr_text = DIALOGUE_HEARD
        self.dialogue_fails = False
        self.dialogue_reply = (DIALOGUE_REPLY, DIALOGUE_RU)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.backend))
        self.telegram = TelegramStub()
        self.app = Application.builder().token(self.config.bot_token).request(self.telegram).updater(None).build()
        self.bot = TaikaBot(self.config, Services(
            self.client, self.config.api_base, self.config.openai_key, self.config.asr_model,
            dialogue_model=self.config.dialogue_model,
        ), self.store)
        register(self.app, self.bot)
        await self.app.initialize()
        self.update_id = 0

    async def asyncTearDown(self):
        await self.app.shutdown()
        await self.client.aclose()
        self.store.close()
        self.temp.cleanup()

    def backend(self, request):
        path = request.url.path
        self.backend_calls.append((path, request))
        self.backend_telegram_predecessors.append((path, self.telegram.calls[-1]))
        if path == "/smart_speaker":
            payload = json.loads(request.content)
            if payload["text_ru"] == INTRO:
                return httpx.Response(200, json={"thai": INTRO_TH, "phonetic": INTRO_READING, "parts": []})
            if payload["text_ru"] == "Где аптека?":
                return httpx.Response(200, json={
                    "thai": "ร้านขายยาอยู่ที่ไหนคะ",
                    "phonetic": "ран↗ кхай↗-йа→ ю↘ тхи↘-най↗ кха↗",
                    "parts": [],
                })
            politeness = payload["politeness"]
            return httpx.Response(200, json={
                "thai": TH if politeness == "female" else "สวัสดีครับ",
                "phonetic": READING if politeness == "female" else "са↘-ват↘-ди→ кхрап↗",
                "parts": [{"p": "са↘-ват↘-ди→", "m": "здравствуйте"}] if self.has_parts else [],
            })
        if path == "/tts":
            return httpx.Response(503) if self.tts_fails else httpx.Response(
                200, content=MP3, headers={"content-type": "audio/mpeg"}
            )
        if path == "/phrase_parts":
            if json.loads(request.content)["text_ru"] == self.words_fail_for:
                return httpx.Response(503)
            return httpx.Response(200, json={"parts": [{"p": READING, "m": "приветствие"}]})
        if path == "/v1/audio/transcriptions":
            thai = b'name="languages[]"\r\n\r\nth\r\n' in request.content
            return httpx.Response(200, json={"text": self.thai_asr_text if thai else self.asr_text})
        if path == "/v1/chat/completions":
            thai, ru = self.dialogue_reply
            body = {"choices": [{"message": {"content": json.dumps({"thai": thai, "ru": ru})}}]}
            return httpx.Response(503) if self.dialogue_fails else httpx.Response(200, json=body)
        if path == "/thai_phonetic":
            return httpx.Response(200, json={
                "phonetic": "са↓-бай→-ди→ кха↘ лэу↑ ван→-ни↑ там→ а↓-рай→ ю↓ кха↗",
            })
        if path == "/assess":
            if self.assess_fails:
                return httpx.Response(503)
            return httpx.Response(200, json={"total_score": 79, "syllables": [
                {"syllable": "са↘", "tone_expected": "Falling", "tone_actual": "Mid", "tone_score": 79},
                {"syllable": "ват↘", "tone_expected": "Falling", "tone_actual": "Falling"},
                {"syllable": "ди→", "tone_expected": "Mid", "tone_actual": None},
            ]})
        raise AssertionError(f"Unexpected service call: {path}")

    async def update(self, **payload):
        self.update_id += 1
        await self.app.process_update(Update.de_json({"update_id": self.update_id, **payload}, self.app.bot))

    async def text(self, text, user=ACCOUNT, message_id=None):
        extra = {"entities": [{"type": "bot_command", "offset": 0, "length": len(text)}]} if text.startswith("/") else {}
        await self.update(message=message(user, message_id or self.update_id + 1,
                                          text=text, **{"from": account(user)}, **extra))

    async def voice(self, user=ACCOUNT, duration=2, message_id=None):
        await self.update(message=message(
            user, message_id or self.update_id + 1, **{"from": account(user)},
            voice={"file_id": "input", "file_unique_id": "input", "duration": duration, "file_size": len(OGG)}
        ))

    async def click(self, data, user=ACCOUNT, old_text=None, *, from_voice=False):
        extra = {"text": old_text} if old_text else {}
        if from_voice:
            extra["voice"] = {"file_id": "taika-file", "file_unique_id": "taika", "duration": 1}
        await self.update(callback_query={
            "id": str(self.update_id + 1), "from": account(user), "chat_instance": "chat",
            "data": data, "message": message(user, 1000, **extra),
        })

    def calls(self, method):
        return [params for name, params in self.telegram.calls if name == method]

    def requests(self, path):
        return [request for name, request in self.backend_calls if name == path]

    def actions(self):
        return [button["callback_data"]
                for row in self.calls("sendVoice")[-1]["reply_markup"]["inline_keyboard"] for button in row
                if "callback_data" in button]

    async def test_start_settings_and_free_phrase(self):
        await self.text("/start")
        start = self.calls("sendMessage")[-1]
        self.assertIn("<b>кха↘</b>", start["text"])
        self.assertNotIn("ค่ะ", start["text"])
        self.assertIn("Я тут местная.", start["text"])
        self.assertEqual(len(start["reply_markup"]["inline_keyboard"]), 2)
        female, male = start["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(female["text"], "✓ Женщина · кха")
        self.assertEqual(male["text"], "Мужчина · кхрап")
        await self.click("style:male", old_text=START_TITLE)
        edit = self.calls("editMessageText")[-1]
        self.assertIn("<b>кхрап↑</b>", edit["text"])
        self.assertNotIn("ครับ", edit["text"])
        self.assertIn(START_TITLE, edit["text"])
        self.assertEqual(self.calls("answerCallbackQuery")[-1]["text"], "Мужской вариант выбран")
        self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][1]["style"], "primary")
        await self.text(RU)
        self.assertEqual(json.loads(self.requests("/smart_speaker")[0].content), {"text_ru": RU, "politeness": "male"})
        voice = self.calls("sendVoice")[0]
        self.assertEqual(voice["caption"], f"{RU}\n\n<b>са↘·ват↘·ди→{WORD_GAP}кхрап↗</b>\n{spaced_thai('สวัสดีครับ')}")
        self.assertEqual(voice["parse_mode"], "HTML")
        self.assertEqual(voice["reply_markup"]["inline_keyboard"][1][0]["copy_text"]["text"], "สวัสดีครับ")
        self.assertEqual(voice["reply_markup"]["inline_keyboard"][1][0]["text"], "Копировать тайский")
        self.assertEqual(self.telegram.uploads[0][:2], ("taika.mp3", MP3))
        self.assertEqual(len(self.actions()), 2)
        self.assertFalse(self.calls("sendPhoto"))

    async def test_verified_app_store_link_is_available_without_interrupting_start(self):
        await self.text("/settings")
        button, = self.calls("sendMessage")[-1]["reply_markup"]["inline_keyboard"][-1]
        self.assertEqual(button["url"], APP_STORE_URL)
        self.assertEqual(APP_STORE_URL, "https://apps.apple.com/app/id6811925740")
        await self.text("/app")
        self.assertEqual(self.calls("sendMessage")[-1]["reply_markup"]["inline_keyboard"], [[button]])
        self.assertFalse(self.backend_calls)

    async def test_free_words_and_paywall_still_work_after_quota(self):
        await self.text(RU)
        words, practice = self.actions()
        await self.text("Где аптека?")
        self.assertIn("Лимит на сегодня закончился", self.calls("sendMessage")[-1]["text"])
        await self.click(practice.replace("practice:", "replay:"))
        self.assertIn("▶", self.calls("answerCallbackQuery")[-1]["text"])
        self.assertEqual(len(self.calls("sendVoice")), 1)
        await self.click(words)
        breakdown = self.calls("sendMessage")[-1]
        self.assertEqual(breakdown["text"], "🔎 <b>По словам</b>\n\n<b>са↘·ват↘·ди→</b> — здравствуйте")
        self.assertEqual(breakdown["parse_mode"], "HTML")
        self.assertEqual(breakdown["reply_parameters"]["message_id"], 1000)
        await self.click(practice)
        locked = self.calls("sendMessage")[-1]["text"]
        self.assertIn("Проверка тонов", locked)
        self.assertIn("не тратит фразу", locked)
        await self.click("plan")
        self.assertIn("Оплата пока не подключена", self.calls("sendMessage")[-1]["text"])
        self.assertIn("Сегодня выдано: <b>1 из 1</b>", self.calls("sendMessage")[-1]["text"])
        self.assertNotEqual(locked, self.calls("sendMessage")[-1]["text"])
        await self.click(practice.replace("practice:", "card:"))
        await self.click(practice.replace("practice:", "card:") + ":show")
        self.assertFalse(self.calls("sendPhoto"))
        self.assertEqual(len(self.backend_calls), 2)
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 1)

    async def test_russian_ogg_transcribed_and_sent_to_the_same_flow(self):
        await self.voice()
        asr = self.requests("/v1/audio/transcriptions")[0]
        self.assertEqual(asr.headers["authorization"], "Bearer mock-key")
        self.assertIn(b'filename="request.ogg"', asr.content)
        self.assertIn(b'name="model"\r\n\r\ngpt-transcribe\r\n', asr.content)
        # Ordinary voice notes are auto-detected; dialogue still sends an explicit language.
        self.assertNotIn(b'name="languages[]"', asr.content)
        self.assertNotIn(b'name="language"', asr.content)
        self.assertIn(OGG, asr.content)
        translation = self.requests("/smart_speaker")[0]
        self.assertNotIn("authorization", translation.headers)
        self.assertEqual(json.loads(translation.content), {"text_ru": RU, "politeness": "female"})
        self.assertEqual(json.loads(self.requests("/tts")[0].content), {"text_th": TH})
        self.assertEqual(self.calls("sendVoice")[0]["caption"],
                         f"{RU}\n\n<b>са↘·ват↘·ди→{WORD_GAP}кха↘</b>\n{spaced_thai(TH)}")
        self.assertEqual(self.calls("sendMessage")[0]["text"], LISTENING)
        self.assertIn(self.calls("editMessageText")[-1]["text"], BUILDING)
        self.assertEqual(self.calls("deleteMessage")[-1]["message_id"], 1001)

    async def test_legacy_transcription_override_uses_the_singular_language_hint(self):
        services = Services(self.client, self.config.api_base, self.config.openai_key, "gpt-4o-mini-transcribe",
                            dialogue_model=self.config.dialogue_model)
        await services.transcribe(OGG)
        asr, = self.requests("/v1/audio/transcriptions")
        self.assertIn(b'name="language"\r\n\r\nru\r\n', asr.content)
        self.assertNotIn(b'name="languages[]"', asr.content)

    async def test_thai_voice_is_understood_translated_and_read_back(self):
        self.asr_text = "ช้าๆ หน่อย"
        self.dialogue_reply = ("unused", "Помедленнее, пожалуйста.")
        await self.voice()
        self.assertFalse(self.requests("/smart_speaker"))
        completion = json.loads(self.requests("/v1/chat/completions")[0].content)
        self.assertEqual(completion["messages"][-1]["content"], "ช้าๆ หน่อย")
        self.assertEqual(completion["model"], Config.dialogue_model)
        self.assertEqual(completion["reasoning_effort"], "none")
        self.assertEqual(json.loads(self.requests("/thai_phonetic")[0].content), {"text_th": "ช้าๆ หน่อย"})
        self.assertEqual(json.loads(self.requests("/tts")[0].content), {"text_th": "ช้าๆ หน่อย"})
        voice, = self.calls("sendVoice")
        self.assertIn("Я услышала", voice["caption"])
        self.assertIn("Помедленнее, пожалуйста.", voice["caption"])
        self.assertEqual(self.store.used(OTHER, bangkok_day()), 0)

    async def test_thai_text_is_translated_without_a_mode_switch(self):
        self.dialogue_reply = ("unused", "Сколько стоит?")
        await self.text("ราคาเท่าไหร่")
        self.assertFalse(self.requests("/smart_speaker"))
        self.assertIn("Сколько стоит?", self.calls("sendVoice")[0]["caption"])

    async def test_thai_understanding_failure_is_friendly_and_free(self):
        self.asr_text = "ช้าๆ หน่อย"
        self.dialogue_fails = True
        await self.voice(OTHER)
        self.assertFalse(self.calls("sendVoice"))
        self.assertEqual(self.store.used(OTHER, bangkok_day()), 0)

    async def test_airport_voice_updates_one_waiting_message_after_recognition(self):
        self.asr_text = "Сколько стоит доехать до аэропорта?"
        translate = self.bot.services.translate

        async def hold_for_cues(*args):
            for _ in range(5):
                await asyncio.sleep(0)
            return await translate(*args)

        with patch("taika_bot.bot.WAIT_CUE_SECONDS", 0), patch.object(self.bot.services, "translate", hold_for_cues):
            await self.voice()
        self.assertEqual(len(self.calls("sendMessage")), 1)
        edits = self.calls("editMessageText")
        self.assertIn("В аэропорт?", edits[0]["text"])
        self.assertIn("чемодан", edits[1]["text"])
        self.assertTrue(all(edit["message_id"] == 1001 for edit in edits))
        self.assertEqual(len(self.calls("deleteMessage")), 1)

    async def test_asr_text_is_tidied_for_display_without_rewriting_backend_input(self):
        self.asr_text = " привет  как дела ? "
        await self.voice(OTHER)
        request, = self.requests("/smart_speaker")
        self.assertEqual(json.loads(request.content)["text_ru"], "привет как дела ?")
        self.assertTrue(self.calls("sendVoice")[0]["caption"].startswith("Привет, как дела?\n"))
        self.assertFalse(self.calls("sendPhoto"))
        await self.click(self.actions()[1], OTHER)
        self.assertIn("Привет, как дела?\n", self.calls("sendVoice")[-1]["caption"])

    async def test_pilot_voice_assesses_selected_phrase_and_card_is_separate(self):
        await self.text(RU, OTHER)
        _, practice, card = self.actions()
        self.assertEqual(self.calls("sendVoice")[0]["reply_markup"]["inline_keyboard"][1][1]["text"], "Карточка")
        await self.text("Где аптека?", OTHER)
        self.assertFalse(self.calls("sendPhoto"))
        await self.click(card, OTHER)
        self.assertEqual(len(self.calls("sendPhoto")), 1)
        self.assertEqual(self.calls("sendPhoto")[0]["reply_parameters"]["message_id"], 1000)
        photo = next(data for filename, data, _ in self.telegram.uploads if filename == "taika-show.png")
        with Image.open(BytesIO(photo)) as image:
            image.verify()
        await self.click(card.removesuffix(":show") + ":say", OTHER)  # previous "Сказать" button
        await self.click(card.removesuffix(":show"), OTHER)  # older "Карточка" button
        self.assertEqual(len(self.calls("sendPhoto")), 3)
        self.assertEqual([name for name, _, _ in self.telegram.uploads if name.endswith(".png")],
                         ["taika-show.png", "taika-say.png", "taika-say.png"])
        self.assertEqual(len(self.backend_calls), 4)  # only translation and voice, no API calls for cards
        await self.click(practice, OTHER)
        self.assertIn(f"са↘·ват↘·ди→{WORD_GAP}кха↘", self.calls("sendVoice")[-1]["caption"])
        self.assertEqual(json.loads(self.requests("/tts")[-1].content)["text_th"], TH)
        self.store.close()
        self.bot.store = self.store = Store(self.db)
        await self.voice(OTHER, message_id=500)
        assessment = self.requests("/assess")[0].content
        self.assertIn(b'filename="practice.ogg"', assessment)
        self.assertIn(b'name="text"\r\n\r\n' + TH.encode(), assessment)
        self.assertIn(b'name="phonetic"\r\n\r\n' + READING.encode(), assessment)
        self.assertIn(OGG, assessment)
        result = self.calls("sendMessage")[-1]
        self.assertIn("Давай только <b>«са»</b> подправим.", result["text"])
        self.assertEqual(result["reply_parameters"]["message_id"], 500)
        self.assertEqual(len(result["reply_markup"]["inline_keyboard"]), 1)  # single phrase has no next step
        self.assertFalse(self.requests("/v1/audio/transcriptions"))
        await self.voice(OTHER, message_id=500)
        self.assertEqual(len(self.requests("/assess")), 1)
        await self.voice(OTHER)
        self.assertEqual(len(self.requests("/v1/audio/transcriptions")), 1)
        self.assertEqual(self.store.used(OTHER, bangkok_day()), 0)

    async def test_practice_retries_and_can_be_cancelled(self):
        await self.text(RU, OTHER)
        practice = self.actions()[1]
        await self.click(practice, OTHER)
        self.assess_fails = True
        await self.voice(OTHER)
        self.assertIn("Скажи ещё раз", self.calls("sendMessage")[-1]["text"])
        self.assess_fails = False
        await self.voice(OTHER)
        self.assertEqual(len(self.requests("/assess")), 2)
        await self.click(practice, OTHER)
        await self.text("/cancel", OTHER)
        await self.voice(OTHER)
        self.assertEqual(len(self.requests("/assess")), 2)
        self.assertEqual(len(self.requests("/v1/audio/transcriptions")), 1)

    async def test_owner_dialogue_remembers_turns_while_russian_help_does_not_change_topic(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        self.assertIn("Я начну", self.calls("sendVoice")[-1]["caption"])
        self.assertEqual(json.loads(self.requests("/tts")[0].content)["text_th"], OPENING.thai)
        meaning, _, old_end = self.actions()
        await self.click(meaning)
        self.assertIn(OPENING.ru, self.calls("sendMessage")[-1]["text"])
        await self.voice(message_id=500)
        _, help_button, _ = self.actions()
        self.store.close()
        self.bot.store = self.store = Store(self.db)
        await self.click(help_button)
        self.asr_text = "Я сегодня был на пляже."
        await self.voice(message_id=501)
        self.assertIn("Я сегодня был на пляже.", self.calls("sendVoice")[-1]["caption"])
        self.assertEqual(len(self.store.dialogue(ACCOUNT).history), 1)
        self.assertFalse(self.store.dialogue(ACCOUNT).help_pending)
        self.assertEqual(json.loads(self.requests("/smart_speaker")[0].content)["text_ru"], self.asr_text)
        await self.voice(message_id=502)
        await self.voice(message_id=502)  # duplicates don't generate a second reply
        requests = self.requests("/v1/chat/completions")
        self.assertEqual(len(requests), 2)
        payload = json.loads(requests[-1].content)
        self.assertEqual(payload["model"], "gpt-6-luna")
        self.assertEqual(payload["reasoning_effort"], "none")
        prompt, *recent = payload["messages"]
        self.assertIn("ขอบคุณที่ถามนะคะ", prompt["content"])
        self.assertIn("everyday Central Thai", prompt["content"])
        self.assertEqual([(entry["role"], entry["content"]) for entry in recent],
                         [("assistant", OPENING.thai), ("user", DIALOGUE_HEARD),
                          ("assistant", DIALOGUE_REPLY), ("user", DIALOGUE_HEARD)])
        asr = self.requests("/v1/audio/transcriptions")
        for request, language in zip(asr, (b"th", b"ru", b"th"), strict=True):
            self.assertIn(b'name="languages[]"\r\n\r\n' + language + b"\r\n", request.content)
        self.assertIn(OPENING.thai.encode(), asr[0].content)
        self.assertNotIn(b'name="prompt"', asr[1].content)
        self.assertIn(DIALOGUE_REPLY.encode(), asr[2].content)
        self.assertFalse(self.requests("/assess"))
        await self.click(old_end)
        self.assertIn("старой реплики", self.calls("sendMessage")[-1]["text"])
        end = self.actions()[-1]
        await self.click(end)
        self.assertIsNone(self.store.dialogue(ACCOUNT))
        summary = self.calls("sendMessage")[-1]
        self.assertIn("от тебя: <b>2</b>", summary["text"])
        practice = summary["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await self.click(practice)
        await self.voice(message_id=503)
        assessment, = self.requests("/assess")
        self.assertIn(self.asr_text.encode(), self.calls("sendVoice")[-1]["caption"].encode())
        self.assertIn(b'name="text"\r\n\r\n' + TH.encode(), assessment.content)
        await self.text(RU)
        self.assertEqual(len(self.requests("/v1/chat/completions")), 2)
        self.assertEqual(len(self.requests("/smart_speaker")), 2)
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 0)

    async def test_new_dialogue_changes_opening_but_resume_and_context_keep_the_selected_one(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        first = self.store.dialogue(ACCOUNT)
        self.assertEqual(first.opening_thai, OPENINGS[0].thai)
        await self.text("/dialog_end")
        self.store.close()
        self.bot.store = self.store = Store(self.db)

        await self.text("/dialog")
        second = self.store.dialogue(ACCOUNT)
        self.assertEqual(second.latest, OPENINGS[1])
        self.assertEqual(json.loads(self.requests("/tts")[-1].content)["text_th"], second.latest.thai)
        await self.click(self.actions()[0], from_voice=True)
        self.assertIn(second.latest.ru, self.calls("editMessageCaption")[-1]["caption"])
        await self.text("/dialog")
        self.assertEqual(len(self.calls("sendVoice")), 2)
        self.assertEqual(self.store.dialogue(ACCOUNT), second)

        self.thai_asr_text = "กินแล้วครับ"
        await self.voice()
        self.store.close()
        self.bot.store = self.store = Store(self.db)
        await self.voice()
        self.assertIn(second.latest.thai.encode(), self.requests("/v1/audio/transcriptions")[0].content)
        prompt = json.loads(self.requests("/v1/chat/completions")[-1].content)["messages"]
        self.assertEqual(prompt[1], {"role": "assistant", "content": second.latest.thai})
        self.assertEqual(prompt[3], {"role": "assistant", "content": DIALOGUE_REPLY})

    async def test_failed_opening_delivery_does_not_replace_the_last_opening(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        await self.text("/cancel")
        self.tts_fails = True
        await self.text("/dialog")
        self.assertIsNone(self.store.dialogue(ACCOUNT))
        self.assertEqual(self.store.last_dialogue_opening(ACCOUNT), OPENING.thai)
        self.tts_fails = False
        await self.text("/dialog")
        self.assertEqual(self.store.dialogue(ACCOUNT).latest, OPENINGS[1])

    async def test_existing_dialogue_payload_without_an_opening_keeps_its_context(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        await self.voice()
        with self.store.db:
            row = self.store.db.execute("SELECT payload FROM dialogues WHERE user_id = ?", (ACCOUNT,)).fetchone()
            payload = json.loads(row["payload"])
            del payload["opening_thai"]
            self.store.db.execute("UPDATE dialogues SET payload = ? WHERE user_id = ?", (json.dumps(payload), ACCOUNT))
        self.assertEqual(self.store.dialogue(ACCOUNT).latest.thai, DIALOGUE_REPLY)
        await self.voice()
        prompt = json.loads(self.requests("/v1/chat/completions")[-1].content)["messages"]
        self.assertEqual(prompt[1], {"role": "assistant", "content": OPENING.thai})

    async def open_beach_dialogue(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        self.dialogue_reply = ("ไปหาดไหนบ่อยคะ", "На какой пляж ты часто ходишь?")
        await self.voice()
        return self.store.dialogue(ACCOUNT)

    async def test_dialogue_passes_a_spoken_beach_name_and_question_context(self):
        state = await self.open_beach_dialogue()
        self.thai_asr_text = "Karon"
        self.dialogue_reply = ("หาดกะรนเหรอคะ ดีเลย", "Карон? Здорово!")
        await self.voice()

        transcription = self.requests("/v1/audio/transcriptions")[-1].content
        self.assertIn(b'name="prompt"', transcription)
        self.assertIn(state.latest.thai.encode(), transcription)
        self.assertNotIn(b"Karon", transcription)
        messages = json.loads(self.requests("/v1/chat/completions")[-1].content)["messages"]
        self.assertEqual([(entry["role"], entry["content"]) for entry in messages[1:]], [
            ("assistant", OPENING.thai), ("user", DIALOGUE_HEARD),
            ("assistant", state.latest.thai), ("user", "Karon"),
        ])
        self.assertEqual(self.store.dialogue(ACCOUNT).history[-1], ("Karon", self.dialogue_reply[0]))

    async def test_dialogue_can_retry_a_missed_beach_name_in_text(self):
        state = await self.open_beach_dialogue()
        self.thai_asr_text = ""
        await self.voice()

        self.assertIn("как на карте", self.calls("sendMessage")[-1]["text"])
        self.assertEqual(len(self.requests("/v1/chat/completions")), 1)
        self.assertEqual(self.store.dialogue(ACCOUNT), state)

        # A map spelling or familiar Russian spelling belong to the same turn.
        self.dialogue_reply = ("หาดบางเทากับหาดกะรนเหรอคะ", "Банг Тао и Карон?")
        await self.text("Bang Tao, Карон")
        self.assertEqual(len(self.requests("/v1/chat/completions")), 2)
        self.assertEqual(self.store.dialogue(ACCOUNT).history[-1], ("Bang Tao, Карон", self.dialogue_reply[0]))
        self.assertFalse(self.requests("/smart_speaker"))

    async def test_dialogue_does_not_accept_non_thai_as_names_without_a_name_question(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        await self.text("Karon")
        self.assertIn("Скажи ещё раз по-тайски", self.calls("sendMessage")[-1]["text"])
        self.assertFalse(self.requests("/v1/chat/completions"))

    async def test_dialogue_translation_toggles_in_place_without_changing_help_mode(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        meaning, help_button, _ = self.actions()
        keyboard = self.calls("sendVoice")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["text"] for button in keyboard[0]], ["Перевод ответа", "Помоги ответить"])
        before = len(self.calls("sendMessage"))
        await self.click(meaning, from_voice=True)
        expanded, = self.calls("editMessageCaption")
        self.assertIn(f"<b>По-русски:</b> {OPENING.ru}", expanded["caption"])
        hide = expanded["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(hide["text"], "Скрыть перевод")
        await self.click(hide["callback_data"], from_voice=True)
        self.assertNotIn(OPENING.ru, self.calls("editMessageCaption")[-1]["caption"])
        self.assertEqual(len(self.calls("sendMessage")), before)
        self.assertFalse(self.store.dialogue(ACCOUNT).help_pending)
        await self.click(help_button, from_voice=True)
        prompt = self.calls("sendMessage")[-1]
        self.assertIn("Следующее сообщение — по-русски", prompt["text"])
        self.assertEqual(prompt["reply_parameters"]["message_id"], 1000)
        await self.click(meaning, from_voice=True)
        self.assertTrue(self.store.dialogue(ACCOUNT).help_pending)
        back = prompt["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(back["text"], "Продолжить по-тайски")
        await self.click(back["callback_data"])
        self.assertFalse(self.store.dialogue(ACCOUNT).help_pending)

    async def test_dialogue_is_locked_even_for_ordinary_pilot_users(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog", OTHER)
        self.assertIn("оплата не открыта", self.calls("sendMessage")[-1]["text"])
        await self.click("dialog", OTHER)
        await self.click(f"dlg:help:{'c' * 32}:0", OTHER)
        self.assertIsNone(self.store.dialogue(OTHER))
        self.assertFalse(self.backend_calls)

    async def test_dialogue_retry_and_expiry_do_not_route_thai_voice_into_translation(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        self.thai_asr_text = ""
        await self.voice()
        self.assertIn("не разобрала", self.calls("sendMessage")[-1]["text"])
        self.assertFalse(self.requests("/v1/chat/completions"))
        self.thai_asr_text = DIALOGUE_HEARD
        self.dialogue_fails = True
        await self.voice()
        self.assertIn("ответ сейчас не сложился", self.calls("sendMessage")[-1]["text"])
        self.assertFalse(self.store.dialogue(ACCOUNT).history)
        self.dialogue_fails = False
        await self.voice()
        self.assertEqual(len(self.store.dialogue(ACCOUNT).history), 1)
        with patch("taika_bot.bot.time.time", return_value=time() + DIALOGUE_TTL + 1):
            await self.voice()
        self.assertIsNone(self.store.dialogue(ACCOUNT))
        self.assertFalse(self.requests("/smart_speaker"))
        self.assertEqual(len(self.requests("/v1/audio/transcriptions")), 3)

    async def test_dialogue_cap_prevents_another_model_call(self):
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/dialog")
        state = self.store.dialogue(ACCOUNT)
        self.store.save_dialogue(ACCOUNT, replace(state, history=((DIALOGUE_HEARD, DIALOGUE_REPLY),) * DIALOGUE_TURNS))
        await self.voice()
        self.assertFalse(self.requests("/v1/chat/completions"))
        self.assertFalse(self.requests("/v1/audio/transcriptions"))
        self.assertIsNone(self.store.dialogue(ACCOUNT))

    async def test_failed_practice_reference_does_not_arm_practice(self):
        await self.text(RU, OTHER)
        practice = self.actions()[1]
        self.tts_fails = True
        await self.click(practice, OTHER)
        self.assertIsNone(self.store.practice(OTHER))
        self.assertIn("Не получилось включить голос", self.calls("sendMessage")[-1]["text"])
        self.tts_fails = False
        await self.click(practice, OTHER)
        self.assertIn("Скажи за мной", self.calls("sendVoice")[-1]["caption"])
        self.assertIsNotNone(self.store.practice(OTHER))

    async def test_expired_practice_does_not_send_thai_to_russian_asr(self):
        await self.text(RU, OTHER)
        await self.click(self.actions()[1], OTHER)
        with patch("taika_bot.store.time.time", return_value=time() + PRACTICE_TTL + 1):
            await self.voice(OTHER)
        self.assertIn("Время для проверки вышло", self.calls("sendMessage")[-1]["text"])
        self.assertFalse(self.requests("/assess"))
        self.assertFalse(self.requests("/v1/audio/transcriptions"))

    async def test_fallback_words_cached_and_callbacks_owned_by_user(self):
        self.has_parts = False
        await self.text(RU)
        words, _ = self.actions()
        await self.click(words, OTHER)
        self.assertIn("Эта фраза больше не доступна", self.calls("sendMessage")[-1]["text"])
        await self.click(words)
        await self.click(words)
        request, = self.requests("/phrase_parts")
        self.assertEqual(json.loads(request.content), {"text_ru": RU, "text_th": TH, "phonetic": READING})
        self.assertEqual(len(self.requests("/tts")), 1)

    async def test_multiple_replicas_share_one_quoted_breakdown_even_if_one_lookup_fails(self):
        self.words_fail_for = INTRO
        await self.text(f"{RU}. {INTRO}")
        before = len(self.calls("sendMessage"))
        await self.click(self.actions()[0])
        status, breakdown = self.calls("sendMessage")[before:]
        self.assertIn("разберу", status["text"])
        self.assertEqual(breakdown["reply_parameters"]["message_id"], 1000)
        self.assertIn(f"<b>1. {RU}.</b>", breakdown["text"])
        self.assertIn(f"<b>2. {INTRO}</b>\nНе получилось разобрать.", breakdown["text"])
        self.words_fail_for = None
        await self.click(self.actions()[0])
        self.assertNotIn("Не получилось", self.calls("sendMessage")[-1]["text"])
        self.assertEqual(len(self.requests("/phrase_parts")), 2)

    async def test_invalid_inputs_and_failed_tts_do_not_spend_quota(self):
        await self.voice(duration=31)
        await self.text("а" * 121)
        self.assertFalse(self.calls("getFile"))
        self.assertFalse(self.backend_calls)
        self.tts_fails = True
        await self.text(RU, message_id=600)
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 0)
        self.assertIn("Я пока без голоса", self.calls("sendMessage")[-1]["text"])
        self.assertEqual(len(self.calls("deleteMessage")), 2)  # includes the overlength voice attempt
        self.tts_fails = False
        await self.text(RU, message_id=600)
        await self.text(RU, message_id=600)
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 1)
        self.assertEqual(len(self.calls("sendVoice")), 1)

    async def test_quota_is_persistent_and_new_bangkok_day_resets_it(self):
        with patch("taika_bot.bot.bangkok_day", return_value="2026-12-20"):
            await self.text(RU)
            self.store.close()
            self.bot.store = self.store = Store(self.db)
            await self.text(RU)
            self.assertEqual(len(self.calls("sendVoice")), 1)
        with patch("taika_bot.bot.bangkok_day", return_value="2026-12-21"):
            await self.text(RU)
            self.assertEqual(len(self.calls("sendVoice")), 2)
            self.assertEqual(self.store.used(ACCOUNT, "2026-12-21"), 1)

    async def test_concurrent_updates_do_not_overspend_the_last_free_phrase(self):
        await asyncio.gather(self.text(RU, message_id=100), self.text(RU, message_id=101))
        self.assertEqual(len(self.requests("/smart_speaker")), 1)
        self.assertEqual(len(self.calls("sendVoice")), 1)
        self.assertIn("Лимит на сегодня закончился", self.calls("sendMessage")[-1]["text"])

    async def test_owner_bypasses_an_existing_free_limit_without_joining_pilot_list(self):
        await self.text(RU)
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 1)
        self.bot.config = replace(self.config, owner_user_id=ACCOUNT)
        await self.text("/plan")
        self.assertIn("Доступ владельца", self.calls("sendMessage")[-1]["text"])
        self.assertIn("Оплата не нужна", self.calls("sendMessage")[-1]["text"])
        await self.text(RU)
        await self.text(RU)
        self.assertEqual(len(self.calls("sendVoice")), 3)
        self.assertFalse(self.calls("sendPhoto"))
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 1)
        await self.click(self.actions()[1])
        await self.voice()
        self.assertEqual(len(self.requests("/assess")), 1)
        self.assertFalse(self.requests("/v1/audio/transcriptions"))

    async def test_progress_precedes_translation_and_is_removed_after_voice(self):
        await self.text("Можно <чай> & кофе?")
        first_path, (first_ui_call, params) = self.backend_telegram_predecessors[0]
        self.assertEqual((first_path, first_ui_call), ("/smart_speaker", "sendMessage"))
        self.assertIn("у стойки", params["text"])
        self.assertTrue(params["disable_notification"])
        order = [name for name, _ in self.telegram.calls]
        self.assertLess(order.index("sendVoice"), order.index("deleteMessage"))
        self.assertIn("Можно &lt;чай&gt; &amp; кофе?", self.calls("sendVoice")[0]["caption"])

    async def test_multiple_steps_share_one_voice_response_and_one_free_quota(self):
        await self.text(f"Привет, как дела? {INTRO}")
        calls = [json.loads(req.content) for req in self.requests("/smart_speaker")]
        self.assertEqual([payload["text_ru"] for payload in calls], ["Привет, как дела?", INTRO])
        audio, = self.calls("sendVoice")
        self.assertIn("<b>1.</b> Привет, как дела?", audio["caption"])
        self.assertIn(f"<b>2.</b> {INTRO}", audio["caption"])
        self.assertEqual(json.loads(self.requests("/tts")[0].content)["text_th"], f"{TH}\n\n{INTRO_TH}")
        self.assertEqual(self.store.used(ACCOUNT, bangkok_day()), 1)

    async def test_multi_step_practice_uses_selected_reference_after_restart(self):
        await self.text(f"Привет, как дела?\n{INTRO}", OTHER)
        practice = self.actions()[1]
        self.store.close()
        self.bot.store = self.store = Store(self.db)
        await self.click(practice, OTHER)
        options = self.calls("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        await self.click(options[0][0]["callback_data"], OTHER)
        self.assertIn("1/2", self.calls("sendVoice")[-1]["caption"])
        self.assertEqual(json.loads(self.requests("/tts")[-1].content)["text_th"], TH)
        await self.voice(OTHER)
        first_result = self.calls("sendMessage")[-1]
        next_button, = first_result["reply_markup"]["inline_keyboard"][1]
        self.assertEqual(next_button["text"], "Следующая реплика →")
        self.assertEqual(next_button["callback_data"], options[1][0]["callback_data"])
        await self.click(next_button["callback_data"], OTHER)
        prompt = self.calls("sendVoice")[-1]
        self.assertIn("2/2", prompt["caption"])
        self.assertEqual(json.loads(self.requests("/tts")[-1].content)["text_th"], INTRO_TH)
        await self.voice(OTHER)
        first_assessment, assessment = self.requests("/assess")
        self.assertIn(b'name="text"\r\n\r\n' + TH.encode(), first_assessment.content)
        self.assertIn(b'name="text"\r\n\r\n' + INTRO_TH.encode(), assessment.content)
        self.assertIn(b'name="phonetic"\r\n\r\n' + INTRO_READING.encode(), assessment.content)
        self.assertEqual(len(self.calls("sendMessage")[-1]["reply_markup"]["inline_keyboard"]), 1)
        self.assertFalse(self.requests("/v1/audio/transcriptions"))

    async def test_previous_release_pending_practice_still_resolves(self):
        await self.text(RU, OTHER)
        phrase_id = self.actions()[1].partition(":")[2]
        self.store.arm_practice(OTHER, phrase_id)
        await self.voice(OTHER)
        self.assertEqual(len(self.requests("/assess")), 1)


class PilotVoiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_speech_uses_pilot_host_and_token(self):
        requests = []

        def backend(request):
            requests.append(request)
            if request.url.path == "/tts":
                return httpx.Response(200, content=MP3, headers={"Content-Type": "audio/mpeg"})
            return httpx.Response(200, json={"thai": TH, "phonetic": READING})

        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
            services = Services(client, Config.api_base, "key", Config.asr_model, dialogue_model=Config.dialogue_model,
                                tts_base="https://pilot.example", tts_token="pilot-key")
            self.assertEqual(await services.speak(TH), MP3)
            self.assertEqual((await services.translate(RU, "female")).thai, TH)
        speech, translate = requests
        self.assertEqual(str(speech.url), "https://pilot.example/tts")
        self.assertEqual(speech.headers["Authorization"], "Bearer pilot-key")
        self.assertEqual(str(translate.url), f"{Config.api_base}/smart_speaker")
        self.assertNotIn("Authorization", translate.headers)

    async def test_no_redirect_or_implicit_production_fallback(self):
        def backend(request):
            self.assertEqual(str(request.url), "https://pilot.example/tts")
            return httpx.Response(307, headers={"location": f"{Config.api_base}/tts"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(backend), follow_redirects=True) as client:
            services = Services(client, Config.api_base, "key", Config.asr_model, dialogue_model=Config.dialogue_model,
                                tts_base="https://pilot.example", tts_token="pilot-key")
            with self.assertRaises(ServiceError):
                await services.speak(TH)


class UnitTest(unittest.TestCase):
    def test_pilot_voice_config_requires_isolated_https_origin_and_token(self):
        env = {"TELEGRAM_BOT_TOKEN": "123:dummy", "OPENAI_API_KEY": "mock-key"}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(Config.from_env().tts_base, "")
        for origin, token in (
            ("https://pilot.example", ""), ("", "pilot-key"), ("http://pilot.example", "pilot-key"),
            (Config.api_base, "pilot-key"), ("https://user@pilot.example", "pilot-key"),
        ):
            with self.subTest(origin=origin), patch.dict(
                "os.environ", env | {"TAIKA_TTS_BASE_URL": origin, "TAIKA_STAGING_TOKEN": token}, clear=True
            ), self.assertRaisesRegex(ValueError, "TAIKA_TTS_BASE_URL"):
                Config.from_env()
        with patch.dict("os.environ", env | {
            "TAIKA_TTS_BASE_URL": "https://pilot.example/", "TAIKA_STAGING_TOKEN": "pilot-key",
        }, clear=True):
            config = Config.from_env()
            self.assertEqual(config.tts_base, "https://pilot.example")
            self.assertNotIn("pilot-key", repr(config))

    def test_owner_id_is_loaded_from_environment_and_validated(self):
        env = {"TELEGRAM_BOT_TOKEN": "123:dummy", "OPENAI_API_KEY": "mock-key", "TAIKA_OWNER_USER_ID": "42"}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(Config.from_env().owner_user_id, 42)
        with patch.dict("os.environ", env | {"TAIKA_OWNER_USER_ID": "-1"}, clear=True):
            with self.assertRaisesRegex(ValueError, "TAIKA_OWNER_USER_ID"):
                Config.from_env()

    def test_calendar_boundary_at_bangkok_midnight(self):
        self.assertEqual(bangkok_day(datetime(2026, 12, 20, 16, 59, tzinfo=timezone.utc)), "2026-12-20")
        self.assertEqual(bangkok_day(datetime(2026, 12, 20, 17, 0, tzinfo=timezone.utc)), "2026-12-21")

    def test_silence_is_not_scored_as_a_wrong_tone(self):
        self.assertEqual(tone_feedback({"total_score": 0, "syllables": [
            {"tone_expected": "Mid", "tone_actual": None, "tone_score": None}
        ]}), NO_TONE)

    def test_coach_gives_one_sayable_correction_without_diagnosing_other_syllables(self):
        text = tone_feedback({"total_score": 60, "syllables": [
            {"syllable": "кхун→", "tone_expected": "Mid", "tone_actual": "Rising"},
            {"syllable": "ват↓", "tone_expected": "Low", "tone_actual": "Low"},
            {"syllable": "банг↘", "tone_expected": "Falling", "tone_actual": "Mid"},
            {"syllable": "ди→", "tone_expected": "Mid", "tone_actual": None},
        ]})
        self.assertIn("<b>«кхун»</b>", text)
        self.assertIn("напеваешь одну ноту", text)
        for absent in ("ват", "банг", "ди→", "60", "↗"):
            self.assertNotIn(absent, text)

    def test_coach_distinguishes_full_and_partial_matches(self):
        match = {"syllable": "са", "tone_expected": "Low", "tone_actual": "Low"}
        self.assertIn("Вот теперь похоже", tone_feedback({"syllables": [match]}))
        partial = tone_feedback({"syllables": [match, {"tone_expected": "Mid", "tone_actual": None}]})
        self.assertIn("То, что я расслышала", partial)
        self.assertNotIn("Вот теперь похоже", partial)

    def test_spaced_thai_does_not_change_the_source_letters(self):
        original = "สวัสดีเป็นยังไงบ้าง"
        spaced = spaced_thai(original)
        self.assertGreater(len(spaced.split()), 1)
        self.assertEqual(spaced.replace(" ", ""), original)

    def test_reading_does_not_drop_the_particle_when_gloss_is_partial(self):
        phrase = Phrase(RU, TH, READING, (Part("са↘-ват↘-ди→", "здравствуйте"),))
        self.assertIn("кха↘", reading(phrase))

    def test_speaker_reading_marks_syllables_inside_words_without_touching_reference(self):
        phrase = Phrase(RU, TH, "са↘-ват ↘—ди→ · кха↘")
        self.assertEqual(reading(phrase), f"са↘·ват↘·ди→{WORD_GAP}кха↘")
        self.assertEqual(phrase.phonetic, "са↘-ват ↘—ди→ · кха↘")
        self.assertEqual(display_pronunciation("ха→лло→‐а↗"), "ха→·лло→·а↗")

    def test_legacy_reading_joins_yang_ngai_only_when_the_thai_word_is_present(self):
        raw = "са↓-ват↓-ди→ пен→ янг→ нгай→ банг↘"
        self.assertEqual(reading(Phrase(RU, "สวัสดีเป็นยังไงบ้าง", raw)),
                         WORD_GAP.join(("са↓·ват↓·ди→", "пен→", "янг→·нгай→", "банг↘")))
        self.assertIn(f"янг→{WORD_GAP}нгай→", reading(Phrase(RU, TH, raw)))

    def test_russian_display_normalization_is_conservative(self):
        self.assertEqual(display_russian(" привет как дела ? "), "Привет, как дела?")
        self.assertEqual(display_russian("«где BTS ?»"), "«Где BTS?»")
        self.assertEqual(display_russian("500.50 бат, Si Lom"), "500.50 бат, Si Lom")

    def test_card_gradient_uses_all_three_ios_brand_stops(self):
        gradient = pink_milk_gradient(5, 5)
        self.assertEqual(gradient.getpixel((0, 0)), PINK_MILK[0])
        self.assertEqual(gradient.getpixel((2, 2)), PINK_MILK[1])
        self.assertEqual(gradient.getpixel((4, 4)), PINK_MILK[2])

    def test_long_breakdown_paginates_without_splitting_or_injecting_markup(self):
        phrase = Phrase("можно <чай> ?", TH, READING)
        parts = (Part("са↓-ват↓", "<&>" * 110),) * 10
        pages = word_breakdown([(phrase, parts), (phrase, ())])
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page.encode("utf-16-le")) // 2 <= 4000 for page in pages))
        self.assertTrue(all(page.count("<b>") == page.count("</b>") for page in pages))
        self.assertEqual(sum(page.count("<b>са↓·ват↓</b>") for page in pages), 10)
        self.assertIn("Можно &lt;чай&gt;?", pages[0])
        self.assertIn("&lt;&amp;&gt;", pages[0])

    def test_split_leaves_decimals_and_addresses_intact(self):
        self.assertEqual(request_steps("Это ул. Сукхумвит, д. 2. Стоит 2.50 бат."),
                         ("Это ул. Сукхумвит, д. 2.", "Стоит 2.50 бат."))

    def test_card_wraps_long_thai_and_cyrillic(self):
        phrase = Phrase("Где аптека? " * 10, TH * 30, f"{READING} " * 15)
        for mode, surface in (("say", (32, 32, 37)), ("show", (255, 249, 255))):
            with self.subTest(mode=mode):
                raw = render_card(phrase, Config.latin_font, Config.thai_font, mode=mode)
                with Image.open(BytesIO(raw)) as image:
                    self.assertGreater(image.height, 940)
                    self.assertLessEqual(image.width + image.height, 10000)
                    self.assertEqual(image.getpixel((470, 48)), surface)
