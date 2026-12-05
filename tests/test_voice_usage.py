import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3

import httpx
import pytest

from asuna.config.voice import VoiceSettings
from asuna.voice.usage import VoiceAllowance
from asuna.voice.fish import FishSpeech, VoiceError


def test_allowance_persists_without_text_or_credentials(tmp_path):
    path = tmp_path / "voice.sqlite3"
    now = datetime(2026, 9, 14, tzinfo=timezone.utc)
    VoiceAllowance(path, 100).reserve(60, now=now)
    VoiceAllowance(path, 100).reserve(40, now=now)
    with pytest.raises(VoiceError, match="budget"):
        VoiceAllowance(path, 100).reserve(1, now=now)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM voice_allowance").fetchall() == [("2026-09", 100)]
    VoiceAllowance(path, 100).reserve(100, now=now.replace(month=10))


def test_concurrent_reservations_cannot_exceed_allowance(tmp_path):
    allowance = VoiceAllowance(tmp_path / "usage.sqlite3", 100)
    def attempt():
        try:
            allowance.reserve(60)
            return True
        except VoiceError:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == [False, True]


async def test_budget_blocks_before_http_and_error_does_not_refund(tmp_path):
    settings = VoiceSettings(fish_api_key="fake", fish_voice_id="voice")
    allowance = VoiceAllowance(tmp_path / "usage.sqlite3", 100)
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(503)
    speech = FishSpeech(settings, transport=httpx.MockTransport(handle), allowance=allowance)
    with pytest.raises(VoiceError, match="provider"):
        _ = [c async for c in speech.stream("a" * 100)]
    with pytest.raises(VoiceError, match="budget"):
        _ = [c async for c in speech.stream("a")]
    assert len(requests) == 1
    await speech.aclose()


async def test_fish_key_registered_in_logging_redactor():
    from asuna.config.settings import AsunaSettings
    from asuna.logging_bootstrap import build_redactor
    from asuna.security.secrets import MasterKey
    import inspect
    settings = AsunaSettings(_env_file=None, voice={"fish_api_key": "fictional-voice-secret"})
    redactor = build_redactor(settings)
    assert "fictional-voice-secret" not in redactor.redact("oops fictional-voice-secret")
