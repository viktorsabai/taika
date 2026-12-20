import asyncio
import logging
from contextlib import suppress

LOG = logging.getLogger(__name__)


async def slow_speech(mp3: bytes) -> bytes:
    """Stretch timing without lowering the pitch of Thai tones."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "mp3", "-i", "pipe:0",
            "-af", "atempo=0.86", "-codec:a", "libmp3lame", "-f", "mp3", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        LOG.warning("Slow playback unavailable; sending original audio")
        return mp3
    try:
        audio, _ = await asyncio.wait_for(process.communicate(mp3), timeout=12)
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            if process.returncode is None:
                process.kill()
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        LOG.warning("Slow playback timed out; sending original audio")
        return mp3
    if process.returncode or not audio:
        LOG.warning("Slow playback failed; sending original audio")
        return mp3
    return audio
