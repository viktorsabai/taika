import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import api
import realtime_tts

THAI = "ไปไหนคะ"
PCM = b"\x00\x01\x00\xff" * 2400


class FakeSocket:
    def __init__(self, events):
        self.events = events
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        for event in self.events:
            yield json.dumps(event)


def audio_events(transcript=THAI, status="completed"):
    return [
        {"type": "response.output_audio.delta", "delta": base64.b64encode(PCM[:101]).decode()},
        {"type": "response.output_audio.delta", "delta": base64.b64encode(PCM[101:]).decode()},
        {"type": "response.output_audio_transcript.done", "transcript": transcript},
        {"type": "response.done", "response": {"status": status}},
    ]


class RealtimeSpeechTest(unittest.IsolatedAsyncioTestCase):
    async def test_complete_realtime_audio_is_a_decodable_mp3(self):
        ws = FakeSocket(audio_events("ไปไหน คะ?"))
        with patch.object(realtime_tts, "connect", return_value=ws) as connect:
            audio = await realtime_tts.synthesize(
                THAI, model=realtime_tts.DEFAULT_MODEL, voice="marin", api_key="test-key",
            )
        self.assertIn("model=gpt-realtime-2.1-mini", connect.call_args.args[0])
        self.assertEqual(connect.call_args.kwargs["additional_headers"]["Authorization"], "Bearer test-key")
        event, = ws.sent
        self.assertEqual(event["type"], "response.create")
        self.assertEqual(event["response"]["input"][0]["content"][0]["text"], THAI)
        self.assertEqual(event["response"]["audio"]["output"]["voice"], "marin")
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0", "-f", "s16le", "pipe:1"],
            input=audio, capture_output=True, check=True, timeout=10,
        )
        self.assertTrue(decoded.stdout)

    async def test_wrong_text_incomplete_audio_and_provider_errors_are_rejected(self):
        for events in (
            audio_events("กินข้าวหรือยังคะ"),
            audio_events(""),
            audio_events(status="incomplete"),
            audio_events()[:-1],
            [{"type": "error"}],
        ):
            with self.subTest(events=[event["type"] for event in events]):
                with patch.object(realtime_tts, "connect", return_value=FakeSocket(events)):
                    with self.assertRaises(realtime_tts.SpeechError):
                        await realtime_tts.synthesize(THAI, model="gpt-realtime-2.1-mini", voice="marin", api_key="test")

    def test_numeric_punctuation_and_thai_tones_are_significant(self):
        normalize = realtime_tts._spoken_text
        self.assertEqual(normalize("จ่าย 100."), normalize("จ่าย100"))
        self.assertNotEqual(normalize("1.5"), normalize("15"))
        self.assertNotEqual(normalize("ค่ะ"), normalize("คะ"))


class BackendProviderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(api, "_TTS_CACHE_DIR", Path(cache)))
        self.enterContext(patch.object(api, "OPENAI_API_KEY", "test-key"))

    async def test_tts_preserves_wire_contract_and_distinguishes_models(self):
        synthesize = self.enterContext(patch.object(realtime_tts, "synthesize", new_callable=AsyncMock))
        synthesize.return_value = b"new-mp3"
        request = api.TtsReq(text_th=THAI, voice="nova")
        with patch.object(api, "OPENAI_TTS_MODEL", realtime_tts.DEFAULT_MODEL):
            first = await api.tts_thai(request)
            cached = await api.tts_thai(request)
        self.assertEqual(first.headers["content-type"], "audio/mpeg")
        self.assertEqual(first.headers["x-tts-cache"], "miss")
        self.assertEqual(cached.headers["x-tts-cache"], "hit")
        self.assertEqual(cached.body, b"new-mp3")
        synthesize.assert_awaited_once_with(THAI, model=realtime_tts.DEFAULT_MODEL, voice="marin", api_key="test-key")
        with patch.object(api, "OPENAI_TTS_MODEL", "tts-1"), patch.object(api, "_legacy_tts", return_value=b"old-mp3"):
            rollback = await api.tts_thai(request)
        self.assertEqual(rollback.headers["x-tts-cache"], "miss")
        self.assertEqual(rollback.body, b"old-mp3")

    async def test_tts_failure_does_not_cache_or_call_legacy_provider(self):
        with (
            patch.object(api, "OPENAI_TTS_MODEL", realtime_tts.DEFAULT_MODEL),
            patch.object(api, "_legacy_tts") as legacy,
            patch.object(realtime_tts, "synthesize", side_effect=[realtime_tts.SpeechError("incomplete"), b"mp3"]),
        ):
            with self.assertRaises(HTTPException) as error:
                await api.tts_thai(api.TtsReq(text_th=THAI))
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(list(api._TTS_CACHE_DIR.iterdir()), [])
            self.assertEqual((await api.tts_thai(api.TtsReq(text_th=THAI))).headers["x-tts-cache"], "miss")
            legacy.assert_not_called()

    def test_chat_json_supports_new_defaults_and_explicit_legacy_override(self):
        with (
            patch.object(api, "OPENAI_MODEL", "gpt-6-luna"),
            patch.object(api.requests, "post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"choices": [{"message": {"content": '{"thai":"ไปไหนคะ"}'}}]}
            params = {"system": "Reply in JSON", "user": "Куда идёшь?", "temperature": 0.3, "timeout": 1}
            self.assertEqual(api._openai_chat_json(**params), {"thai": THAI})
            modern = post.call_args.kwargs["json"]
            self.assertEqual(modern["model"], "gpt-6-luna")
            self.assertEqual(modern["reasoning_effort"], "none")
            self.assertNotIn("temperature", modern)
            self.assertEqual(api._openai_chat_json(**params, model="gpt-4o"), {"thai": THAI})
            legacy = post.call_args.kwargs["json"]
            self.assertEqual(legacy["temperature"], 0.3)
            self.assertNotIn("reasoning_effort", legacy)
