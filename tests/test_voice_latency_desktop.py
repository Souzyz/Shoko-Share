"""Production voice/controller/Qt clock boundaries with synthetic I/O only."""
import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from PySide6.QtMultimedia import QtAudio

from asuna.core.scope_guard import ScopeGuard
from asuna.core.speech import SpeechAdmission
from asuna.interfaces.desktop import voice_audio as audio
from asuna.voice.latency import VoiceLatencyTrace
from test_voice_audio import Device, Sink
from test_voice_desktop import voice, settled, Player
from test_voice_latency import Clock
from test_conversation import db, persona_dir


class MeasuredPlayer(Player):
    """Held output makes received PCM distinct from processed samples."""
    def __init__(self):
        super().__init__()
        self.progressed = None
        self.written = asyncio.Event()
        self.release = asyncio.Event()

    def at_first_progress(self, callback):
        self.progressed = callback

    async def write(self, pcm):
        await super().write(pcm)
        self.written.set()

    async def drain(self):
        await self.release.wait()


def records(caplog):
    return [json.loads(r.getMessage().removeprefix("voice.latency "))
            for r in caplog.records if r.getMessage().startswith("voice.latency ")]


async def test_controller_correlates_dictation_and_voice_without_review_delay(voice, monkeypatch, caplog):
    from asuna.interfaces.desktop import voice as module
    clock = Clock()
    monkeypatch.setattr(module, "VoiceLatencyTrace", lambda generation, **kw:
                        VoiceLatencyTrace(generation, clock_ns=clock, **kw))
    player = MeasuredPlayer()
    voice.player = player
    voice.bar.speak.setChecked(True)
    async def transcribe(pcm):
        clock.advance(250)
        return "Fictional study question."
    voice.stt.transcribe = transcribe
    with caplog.at_level(logging.INFO, logger="asuna.interfaces.desktop.voice"):
        voice.begin_recording()
        voice.end_recording()
        await settled(voice)
        dictated = voice._dictation_latency
        assert dictated.as_record()["durations_ms"]["recording_to_stt"] == 250
        clock.advance(5000)
        # Same transition the binder causes before it clears the accepted draft.
        voice.on_snapshot(SimpleNamespace(session_activa="s1", pensando=True,
                          creando=False, eliminando=False, puede_enviar=False))
        voice.note_send_accepted(voice.view.draft_revision())
        voice.view.clear_input()
        turn = voice.begin_turn()
        assert turn.latency is dictated
        clock.advance(150)
        SpeechAdmission(turn, ScopeGuard()).push("Hello there. ")
        await asyncio.wait_for(player.written.wait(), 2)
        assert turn.latency.as_record()["stages_ms"]["output_progress"] is None
        clock.advance(40)
        player.progressed()
        player.release.set()
        turn.finish("Hello there.")
        await settled(voice)
    rows = records(caplog)
    assert len(rows) == 1 and rows[0]["outcome"] == "completed"
    timing = rows[0]["durations_ms"]
    assert timing["human_review"] == 5000
    assert timing["sent_to_content"] == 150
    assert timing["pcm_to_output"] == 40
    assert timing["system_wait_excluding_review"] == 440
    assert "Fictional study question" not in caplog.text and "Hello there" not in caplog.text
    await voice.aclose()


async def test_stop_records_once_and_late_device_progress_cannot_change_new_turn(voice, caplog):
    player = MeasuredPlayer()
    voice.player = player
    voice.bar.speak.setChecked(True)
    with caplog.at_level(logging.INFO, logger="asuna.interfaces.desktop.voice"):
        old = voice.begin_turn()
        old.offer("Old fictional phrase. ")
        await asyncio.wait_for(player.written.wait(), 2)
        late = player.progressed
        voice.stop()
        old_record = old.latency.as_record()
        current = voice.begin_turn()
        late()
        old.mark_first_content()
        assert old.latency.as_record() == old_record
        assert current.latency.as_record()["stages_ms"]["output_progress"] is None
        current.finish("")
        await settled(voice)
    rows = records(caplog)
    assert [row["outcome"] for row in rows] == ["cancelled", "no_audio"]
    assert rows[0]["trace_id"] != rows[1]["trace_id"]
    await voice.aclose()


async def test_edited_dictation_is_not_attached_to_an_unproven_reply(voice, caplog):
    voice.bar.speak.setChecked(True)
    voice.begin_recording()
    voice.end_recording()
    await settled(voice)
    dictated = voice._dictation_latency
    voice.view.set_draft("A different fictional question.")
    voice.on_snapshot(SimpleNamespace(session_activa="s1", pensando=True,
                      creando=False, eliminando=False, puede_enviar=False))
    voice.note_send_accepted(voice.view.draft_revision())
    with caplog.at_level(logging.INFO, logger="asuna.interfaces.desktop.voice"):
        turn = voice.begin_turn()
        assert turn.latency is not dictated
        assert turn.latency.as_record()["origin"] == "typed"
        assert dictated.as_record()["outcome"] == "cancelled"
        turn.finish("")
        await settled(voice)
    assert len(records(caplog)) == 2
    await voice.aclose()


async def test_dictation_with_output_disabled_closes_at_accepted_send(voice, caplog):
    voice.begin_recording()
    voice.end_recording()
    await settled(voice)
    with caplog.at_level(logging.INFO, logger="asuna.interfaces.desktop.voice"):
        voice.note_send_accepted(voice.view.draft_revision())
    assert voice._dictation_latency is None
    assert records(caplog)[0]["outcome"] == "no_audio"
    await voice.aclose()


async def test_native_player_reports_first_progress_only_after_processed_pcm(qtbot, monkeypatch):
    monkeypatch.setattr(audio, "QAudioSink", Sink)
    monkeypatch.setattr(audio.QMediaDevices, "defaultAudioOutput", Device)
    player = audio.PcmPlayer()
    player.start()
    observations = []
    player.at_first_progress(lambda: observations.append("progress"))
    await player.write(b"\0\x10" * 2400)
    player._meter()
    assert observations == []
    player._sink._time = 2000
    player._meter()
    player._meter()
    assert observations == ["progress"]
    player.stop()
    player.start()
    player.at_first_progress(lambda: observations.append("late"))
    player.stop()
    player._meter()
    assert observations == ["progress"]


async def test_short_native_reply_observes_clock_on_drain_between_timer_ticks(qtbot, monkeypatch):
    class EndedSink(Sink):
        def state(self):
            return QtAudio.State.IdleState
    monkeypatch.setattr(audio, "QAudioSink", EndedSink)
    monkeypatch.setattr(audio.QMediaDevices, "defaultAudioOutput", Device)
    player = audio.PcmPlayer()
    player.start()
    observations = []
    player.at_first_progress(lambda: observations.append("short"))
    await player.write(b"\0\x10" * 48)
    player._sink._time = 2000
    await player.drain()
    assert observations == ["short"]
    player.stop()


@pytest.mark.parametrize("bad", [False, True])
async def test_real_binder_core_and_transport_preserve_first_content_and_cancel(db, persona_dir, voice, caplog, bad):
    from test_speech_flow import test_desktop_to_facade_core_http_and_fish_stream_with_real_binder as run_flow
    accepted = []
    original = voice.note_send_accepted
    def note_send(revision):
        accepted.append(revision)
        original(revision)
    voice.note_send_accepted = note_send
    with caplog.at_level(logging.INFO, logger="asuna.interfaces.desktop.voice"):
        await run_flow(db, persona_dir, voice, bad)
    assert len(accepted) == 1
    rows = records(caplog)
    assert len(rows) == 1
    assert rows[0]["stages_ms"]["sent"] is not None
    assert rows[0]["stages_ms"]["first_content"] is not None
    assert rows[0]["stages_ms"]["first_pcm"] is not None
    # The existing integration deliberately has a Player with no device clock.
    assert rows[0]["stages_ms"]["output_progress"] is None
    assert rows[0]["outcome"] == ("cancelled" if bad else "output_unobserved")


async def test_real_view_sending_avatar_reset_preserves_reviewed_dictation(db, persona_dir, voice, monkeypatch):
    from asuna.interfaces.desktop import voice as module
    from asuna.interfaces.desktop.app import ensure_conversation
    from asuna.interfaces.presentation.facade import PresentationFacade
    from asuna.core.session import SessionService
    from asuna.storage.repos.session_state import SessionStateRepo
    from asuna.llm.budget import BudgetService
    from asuna.llm.providers.local import LocalProvider
    from asuna.storage.repos.usage_costs import UsageCostsRepo
    from asuna.config.settings import BudgetSettings
    from test_conversation import build_service, NOW
    from test_speech_flow import ndjson

    clock = Clock()
    monkeypatch.setattr(module, "VoiceLatencyTrace", lambda generation, **kw:
                        VoiceLatencyTrace(generation, clock_ns=clock, **kw))
    client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, content=ndjson("Hello there.") + ndjson("", done=True,
            done_reason="stop", prompt_eval_count=10, eval_count=3))))
    core = build_service(db, persona_dir, LocalProvider(client, "local-test", stream=True))
    session = SessionService(SessionStateRepo(db))
    await session.create_session("dictation-flow", NOW)
    facade = PresentationFacade(provider_name="local", conversation=core, session=session,
        budget=BudgetService(UsageCostsRepo(db), BudgetSettings(), "America/Mexico_City"), clock=lambda: NOW)
    tasks = []
    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    controller = ensure_conversation({}, view=voice.view, facade=facade, availability="disponible",
        spawn=spawn, on_ember=lambda _: None, on_chip=lambda _: None)
    async def transcribe(_):
        clock.advance(120)
        return "A fictional study question."
    voice.stt.transcribe = transcribe
    try:
        await asyncio.gather(*tasks)
        voice.bar.speak.setChecked(True)
        voice.begin_recording()
        voice.end_recording()
        await settled(voice)
        trace = voice._dictation_latency
        clock.advance(2500)
        # Actual render emits both companion_snapshot and avatar_context_changed.
        # A direct on_snapshot call does not exercise this formerly broken route.
        voice.view.send_requested.emit(voice.view.input_text())
        await asyncio.gather(*tasks)
        await settled(voice)
        assert voice._latency is trace
        record = trace.as_record()
        assert record["origin"] == "dictation"
        assert record["durations_ms"]["recording_to_stt"] == 120
        assert record["durations_ms"]["human_review"] == 2500
        assert record["stages_ms"]["first_content"] is not None
    finally:
        await controller.aclose()
        await voice.aclose()
        await client.aclose()
