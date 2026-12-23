import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from taika_bot.api import Phrase, ServiceError
from taika_bot.bot import TaikaBot
from taika_bot.config import Config
from taika_bot.reels import ReelsApp, build_app, verify_init_data
from taika_bot.store import Store

TOKEN = "123:TEST"
OWNER = 1001
STRANGER = 2002
PHRASE = Phrase("Сколько стоит?", "ราคาเท่าไหร่คะ", "ра→-кхаа→ тхао↘-рай↘ кха↑")


def signed(user_id, *, age=0, token=TOKEN):
    fields = {"auth_date": str(int(time.time()) - age), "query_id": "AA", "user": json.dumps({"id": user_id})}
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class FakeServices:
    fail = False

    async def translate(self, ru, politeness):
        if self.fail:
            raise ServiceError("translate")
        return Phrase(ru, PHRASE.thai, PHRASE.phonetic)

    async def speak(self, thai):
        return b"ID3 fake mp3"


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_video(self, chat_id, video, **kwargs):
        self.sent.append(("video", chat_id, video.filename, len(video.input_file_content)))

    async def send_document(self, chat_id, document, **kwargs):
        self.sent.append(("document", chat_id, document.filename, len(document.input_file_content)))


class InitDataTest(unittest.TestCase):
    def test_valid_signature_returns_user(self):
        self.assertEqual(verify_init_data(signed(OWNER), TOKEN)["id"], OWNER)

    def test_rejects_wrong_token_tampering_stale_and_garbage(self):
        self.assertIsNone(verify_init_data(signed(OWNER, token="999:OTHER"), TOKEN))
        self.assertIsNone(verify_init_data(signed(OWNER).replace("1001", "1002"), TOKEN))
        self.assertIsNone(verify_init_data(signed(OWNER, age=2 * 24 * 3600), TOKEN))
        self.assertIsNone(verify_init_data("", TOKEN))
        self.assertIsNone(verify_init_data("hash=abc", TOKEN))


class ReelsApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        self.services, self.bot = FakeServices(), FakeBot()
        config = Config(bot_token=TOKEN, openai_key="k", owner_user_id=OWNER, reels_url="https://example.test")
        self.client = TestClient(TestServer(build_app(ReelsApp(config, self.services, self.store, self.bot))))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.store.close()
        self.tmp.cleanup()

    def auth(self, user_id=OWNER, **kwargs):
        return {"X-Init-Data": signed(user_id), **kwargs}

    async def test_page_is_served_and_has_no_secrets(self):
        response = await self.client.get("/reels")
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("Reels Maker", text)
        self.assertNotIn(TOKEN, text)

    async def test_api_requires_owner_signature(self):
        for headers in ({}, {"X-Init-Data": "garbage"}, self.auth(STRANGER)):
            for method, path in (("get", "/reels/api/phrases"), ("post", "/reels/api/take"),
                                 ("get", "/reels/api/speak/x"), ("post", "/reels/api/phrases")):
                response = await getattr(self.client, method)(path, headers=headers)
                self.assertEqual(response.status, 403, (method, path, headers))
        self.assertEqual(self.bot.sent, [])

    async def test_add_list_speak_and_forget_phrase(self):
        response = await self.client.post("/reels/api/phrases", json={"ru": "Сколько стоит?"}, headers=self.auth())
        added = await response.json()
        self.assertEqual(response.status, 200)
        self.assertIn("кха", added["reading"])
        self.assertEqual(added["thai"], PHRASE.thai)

        listed = await (await self.client.get("/reels/api/phrases", headers=self.auth())).json()
        self.assertEqual([p["id"] for p in listed["phrases"]], [added["id"]])

        spoken = await self.client.get(f"/reels/api/speak/{added['id']}", headers=self.auth())
        self.assertEqual((spoken.status, spoken.content_type), (200, "audio/mpeg"))

        await self.client.delete(f"/reels/api/phrases/{added['id']}", headers=self.auth())
        listed = await (await self.client.get("/reels/api/phrases", headers=self.auth())).json()
        self.assertEqual(listed["phrases"], [])
        self.assertEqual((await self.client.get(f"/reels/api/speak/{added['id']}", headers=self.auth())).status, 404)

    async def test_phrase_validation_and_translate_failure(self):
        for body in ({"ru": ""}, {"ru": "!!!"}, {"ru": "я" * 121}):
            response = await self.client.post("/reels/api/phrases", json=body, headers=self.auth())
            self.assertEqual(response.status, 400)
        self.services.fail = True
        response = await self.client.post("/reels/api/phrases", json={"ru": "Привет"}, headers=self.auth())
        self.assertEqual(response.status, 502)

    async def test_take_goes_to_owner_chat_only(self):
        response = await self.client.post("/reels/api/take", data=b"x" * 10, headers=self.auth(**{"Content-Type": "video/mp4"}))
        self.assertEqual(response.status, 200)
        response = await self.client.post("/reels/api/take", data=b"y" * 5, headers=self.auth(**{"Content-Type": "video/webm"}))
        self.assertEqual(response.status, 200)
        self.assertEqual(self.bot.sent, [("video", OWNER, "take.mp4", 10), ("document", OWNER, "take.webm", 5)])
        response = await self.client.post("/reels/api/take", data=b"z", headers=self.auth(**{"Content-Type": "text/plain"}))
        self.assertEqual(response.status, 415)
        response = await self.client.post("/reels/api/take", data=b"", headers=self.auth(**{"Content-Type": "video/mp4"}))
        self.assertEqual(response.status, 413)


class ReelsGatingTest(unittest.TestCase):
    def buttons(self, user_id, reels_url):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.db")
            config = Config(bot_token=TOKEN, openai_key="k", owner_user_id=OWNER, reels_url=reels_url)
            bot = TaikaBot(config, FakeServices(), store)
            _text, markup = bot._settings(user_id)
            store.close()
            return [b for row in markup.inline_keyboard for b in row if b.web_app]

    def test_button_only_for_owner_and_only_with_public_url(self):
        self.assertEqual([b.web_app.url for b in self.buttons(OWNER, "https://x.test")], ["https://x.test/reels"])
        self.assertEqual(self.buttons(STRANGER, "https://x.test"), [])
        self.assertEqual(self.buttons(OWNER, None), [])


class ReelsStoreTest(unittest.TestCase):
    def test_history_is_per_user_deduplicated_and_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.db")
            first = store.reels_remember(OWNER, PHRASE, "translate")
            store.reels_remember(OWNER, Phrase("Привет", "สวัสดีค่ะ", "са↓-ват↓-ди→ кха↘"), "dialog")
            self.assertEqual(store.reels_remember(OWNER, PHRASE, "translate"), first)
            store.reels_remember(STRANGER, PHRASE, "translate")
            self.assertEqual([p.ru for _, p, _ in store.reels_phrases(OWNER)], ["Сколько стоит?", "Привет"])
            store.reels_forget(STRANGER, first)
            self.assertEqual(len(store.reels_phrases(OWNER)), 2)
            store.close()


if __name__ == "__main__":
    unittest.main()
