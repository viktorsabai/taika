import asyncio
import shutil
import struct
import unittest

from taika_bot.audio import slow_speech


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for the audio integration test")
class AudioTest(unittest.IsolatedAsyncioTestCase):
    async def ffmpeg(self, *args: str, data: bytes = b"") -> bytes:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", *args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await process.communicate(data)
        self.assertEqual(process.returncode, 0)
        return output

    async def test_slower_audio_preserves_pitch(self):
        source = await self.ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5", "-f", "mp3", "pipe:1",
        )
        slow = await slow_speech(source)

        async def measure(mp3: bytes) -> tuple[float, float]:
            pcm = await self.ffmpeg(
                "-f", "mp3", "-i", "pipe:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1", data=mp3,
            )
            samples = [value for (value,) in struct.iter_unpack("<h", pcm)]
            centre = samples[4000:-4000]
            crossings = sum(a <= 0 < b for a, b in zip(centre, centre[1:]))
            return len(samples) / 16000, crossings * 16000 / len(centre)

        original_span, original_pitch = await measure(source)
        slow_span, slow_pitch = await measure(slow)
        self.assertGreater(slow_span, original_span * 1.12)
        self.assertLess(slow_span, original_span * 1.22)
        self.assertAlmostEqual(original_pitch, slow_pitch, delta=3)
