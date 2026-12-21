import unittest

import httpx

from taika_bot.asr_migration_qa import compare
from taika_bot.config import Config


class CompareTranscriptionTest(unittest.IsolatedAsyncioTestCase):
    async def test_report_distinguishes_a_missing_name_from_a_routed_but_wrong_reply(self):
        requests = []

        def backend(request):
            requests.append(request)
            data = request.content
            if b"gpt-4o-mini-transcribe" in data:
                heard = "" if b"thai-audio" in data else "Где вокзал?"
            else:
                heard = "Karon." if b"thai-audio" in data else "Где аэропорт?"
            return httpx.Response(200, json={"text": heard})

        cases = [
            ({"file": "thai.ogg", "language": "th", "accepted": ["Karon", "กะรน"],
              "question": "ไปหาดไหนบ่อยคะ"}, b"OggS thai-audio"),
            ({"file": "russian.ogg", "language": "ru", "accepted": ["Где такси?"]}, b"OggS russian-audio"),
        ]
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
            report = await compare(client, "test-key", cases)
        old, new, _, ru = requests
        self.assertIn(b'name="language"\r\n\r\nth', old.content)
        self.assertIn(b'name="languages[]"\r\n\r\nth', new.content)
        self.assertIn("ไปหาดไหนบ่อยคะ".encode(), new.content)
        self.assertNotIn(b'name="prompt"', ru.content)
        self.assertEqual(report["counts"][Config.asr_model],
                         {"error": 0, "empty": 0, "matches_reference": 1, "can_continue": 2,
                          "routed_needs_review": 1})
        self.assertEqual(report["counts"]["gpt-4o-mini-transcribe"]["empty"], 1)
        self.assertFalse(report["rows"][0]["results"][Config.asr_model]["routed_needs_review"])
        self.assertTrue(report["rows"][1]["results"][Config.asr_model]["routed_needs_review"])
