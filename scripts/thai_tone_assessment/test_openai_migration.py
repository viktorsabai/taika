import asyncio
import base64
import csv
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Request

import api
import realtime_tts
import voice_migration_qa as qa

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
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reference.mp3"
            path.write_bytes(audio)
            self.assertGreater(qa._audio_seconds(path), 0)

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

    async def test_timeout_does_not_wait_past_the_ios_budget(self):
        async def stalled(*_args, **_kwargs):
            await asyncio.sleep(10)

        with patch.object(realtime_tts, "SPEECH_TIMEOUT_S", 0.01), patch.object(realtime_tts, "_realtime_pcm", stalled):
            with self.assertRaisesRegex(realtime_tts.SpeechError, "TimeoutError"):
                await realtime_tts.synthesize(THAI, model=realtime_tts.DEFAULT_MODEL, voice="marin", api_key="test")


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

    async def test_staging_gate_blocks_billing_without_changing_production_contract(self):
        async def route(method, path, headers=()):
            request = Request({"type": "http", "method": method, "path": path, "headers": headers})
            return await api.require_staging_token(request, downstream)

        downstream = AsyncMock(return_value=object())
        with patch.object(api, "_STAGING_TOKEN", "staging-only"):
            self.assertEqual((await route("POST", "/tts")).status_code, 401)
            self.assertEqual((await route("POST", "/smart_speaker")).status_code, 401)
            downstream.assert_not_called()
            self.assertIs(await route("GET", "/health"), downstream.return_value)
            self.assertIs(await route("POST", "/tts", [(b"authorization", b"Bearer staging-only")]),
                          downstream.return_value)
        with patch.object(api, "_STAGING_TOKEN", ""):
            self.assertIs(await route("POST", "/tts"), downstream.return_value)


class VoiceMigrationQaTest(unittest.TestCase):
    def test_selected_corpus_has_24_distinct_audio_references(self):
        cases = qa.voice_cases(api._steps_path())
        self.assertEqual(len(cases), 24)
        self.assertEqual(len({case["thai"] for case in cases}), 24)
        self.assertEqual({case["source"] for case in cases}, {"steps", "canon"})
        self.assertTrue(any(case["thai"].endswith("คะ") for case in cases))
        self.assertTrue(any(case["thai"].endswith("ครับ") for case in cases))

    def test_ab_report_keeps_paired_audio_and_does_not_count_a_warm_cache(self):
        class FakeAPI:
            def __init__(self):
                self.requests = []
                self.transcribed = {}

            def get(self, url, **_kwargs):
                response = api.requests.Response()
                response.status_code = 200
                response._content = json.dumps({"tts_model": url}).encode()
                return response

            def post(self, url, **kwargs):
                response = api.requests.Response()
                response.status_code = 200
                if url == qa.ASR_URL:
                    self.assert_independent_input(kwargs)
                    file, audio, _ = kwargs["files"]["file"]
                    self.transcribed[file] = audio.read()
                    transcript = "ไป ไหนคะ?" if kwargs["files"]["file"][0] == "01-before.mp3" else "ไปไหน"
                    response._content = json.dumps({"text": transcript}).encode()
                    return response
                if url == qa.GOOGLE_TTS_URL:
                    assert kwargs["headers"] == {"Authorization": "Bearer google-qa", "x-goog-user-project": "qa"}
                    assert kwargs["json"] == {"input": {"text": THAI},
                                              "voice": {"languageCode": "th-TH", "name": qa.GOOGLE_TTS_VOICE},
                                              "audioConfig": {"audioEncoding": "MP3"}}
                    response._content = json.dumps({"audioContent": base64.b64encode(b"chirp-mp3").decode()}).encode()
                    return response
                assert kwargs["headers"] == {"Authorization": "Bearer taika-qa"}
                self.requests.append((url, kwargs["json"]))
                response.headers = {"Content-Type": "audio/mpeg", "X-TTS-Cache": "hit" if "before" in url else "miss"}
                response._content = b"mp3"
                return response

            def assert_independent_input(self, request):
                assert request["data"] == {"model": "gpt-transcribe", "languages[]": "th"}
                assert request["headers"]["Authorization"] == "Bearer test-key"

        with tempfile.TemporaryDirectory() as temp, patch.object(qa, "_audio_seconds", return_value=2.5):
            out = Path(temp) / "ab"
            http = FakeAPI()
            urls = {side: f"http://{side}" for side in qa.SIDES}
            report = qa.run(http, urls, [{"ru": "<тест>", "thai": THAI, "phonetic": "пай→ най↗ кха↑",
                                         "reference": "пай→ най↗ кха↑"}], out, "speech",
                            asr_key="test-key", staging_token="taika-qa", google=("qa", "google-qa"))
            self.assertEqual(len(report["failures"]), 1)
            self.assertEqual(report["speech"][0]["before"]["audio_asr"]["status"], "match")
            self.assertEqual(report["speech"][0]["after"]["audio_asr"]["status"], "review")
            self.assertEqual(report["speech"][0]["reserve"]["audio_asr"]["status"], "review")
            self.assertEqual(http.transcribed, {"01-before.mp3": b"mp3", "01-after.mp3": b"mp3",
                                                "01-reserve.mp3": b"chirp-mp3"})
            self.assertEqual([body for _, body in http.requests], [{"text_th": THAI, "voice": "nova"}] * 2)
            self.assertEqual((out / "01-after.mp3").read_bytes(), b"mp3")
            page = (out / "review.html").read_text(encoding="utf-8")
            self.assertIn("&lt;тест&gt;", page)
            self.assertIn("01-before.mp3", page)
            self.assertIn("01-reserve.mp3", page)
            with (out / "listening.csv").open(encoding="utf-8-sig", newline="") as file:
                headings, grades = csv.reader(file)
            self.assertEqual(grades, ["1", THAI, "", "", "", ""])
            self.assertIn("ได้ยินความต่างแต่ยอมรับได้", headings[4])
