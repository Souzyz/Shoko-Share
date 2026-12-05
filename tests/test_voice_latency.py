"""Clock and lifecycle contracts; no devices, providers or private content."""
import json

import pytest

from asuna.voice.latency import LatencyOutcome, LatencyStage as Stage, VoiceLatencyTrace


class Clock:
    def __init__(self):
        self.now = 10_000_000_000

    def __call__(self):
        return self.now

    def advance(self, milliseconds):
        self.now += milliseconds * 1_000_000


def test_dictation_latency_excludes_editable_review_pause():
    clock = Clock()
    trace = VoiceLatencyTrace(1, origin="dictation", clock_ns=clock)
    assert trace.mark(Stage.RECORDING_END, generation=1)
    clock.advance(300)
    assert trace.mark(Stage.STT_READY, generation=1)
    clock.advance(9000)
    assert trace.transfer_to_reply(3)
    assert trace.mark(Stage.SENT, generation=3)
    clock.advance(400)
    assert trace.mark(Stage.FIRST_CONTENT, generation=3)
    clock.advance(500)
    assert trace.mark(Stage.FIRST_PCM, generation=3)
    clock.advance(40)
    assert trace.mark(Stage.OUTPUT_PROGRESS, generation=3)
    assert trace.finish(LatencyOutcome.COMPLETED, generation=3)
    record = trace.as_record()
    assert record["durations_ms"] == {
        "recording_to_stt": 300.0, "human_review": 9000.0,
        "sent_to_content": 400.0, "content_to_pcm": 500.0,
        "sent_to_pcm": 900.0, "pcm_to_output": 40.0,
        "sent_to_output": 940.0, "recording_to_output": 10240.0,
        "system_wait_excluding_review": 1240.0,
    }
    assert record["output_observation"] == "device_progress_not_acoustic"


def test_buffered_reply_has_no_invented_first_token_or_dictation_time():
    clock = Clock()
    trace = VoiceLatencyTrace(1, clock_ns=clock)
    assert trace.mark(Stage.SENT, generation=1)
    clock.advance(60)
    assert trace.mark(Stage.FIRST_PCM, generation=1)
    clock.advance(20)
    assert trace.mark(Stage.OUTPUT_PROGRESS, generation=1)
    record = trace.as_record()
    assert record["stages_ms"]["first_content"] is None
    assert record["durations_ms"]["human_review"] is None
    assert record["durations_ms"]["recording_to_stt"] is None
    assert record["durations_ms"]["sent_to_output"] == 80.0
    assert record["durations_ms"]["system_wait_excluding_review"] == 80.0


@pytest.mark.parametrize("stage", list(Stage))
def test_duplicate_markers_do_not_move_first_observation(stage):
    clock = Clock()
    trace = VoiceLatencyTrace(4, origin="dictation", clock_ns=clock)
    for current in Stage:
        assert trace.mark(current, generation=4)
        if current is stage:
            first = trace.as_record()
            clock.advance(250)
            assert not trace.mark(current, generation=4)
            assert trace.as_record() == first
            return
        clock.advance(10)


@pytest.mark.parametrize("origin, prior, rejected", [
    ("typed", [], Stage.RECORDING_END),
    ("dictation", [], Stage.STT_READY),
    ("dictation", [Stage.RECORDING_END], Stage.SENT),
    ("typed", [], Stage.FIRST_CONTENT),
    ("typed", [], Stage.FIRST_PCM),
    ("typed", [Stage.SENT], Stage.OUTPUT_PROGRESS),
    ("typed", [Stage.SENT, Stage.FIRST_PCM], Stage.FIRST_CONTENT),
])
def test_out_of_order_markers_are_ignored(origin, prior, rejected):
    trace = VoiceLatencyTrace(1, origin=origin)
    for stage in prior:
        assert trace.mark(stage, generation=1)
    before = trace.as_record()
    assert not trace.mark(rejected, generation=1)
    assert trace.as_record() == before


@pytest.mark.parametrize("outcome", [LatencyOutcome.CANCELLED, LatencyOutcome.FAILED])
def test_terminal_trace_rejects_late_callbacks_and_cannot_be_completed(outcome):
    trace = VoiceLatencyTrace(2)
    assert trace.mark(Stage.SENT, generation=2)
    assert trace.finish(outcome, generation=2)
    record = trace.as_record()
    assert not trace.mark(Stage.FIRST_PCM, generation=2)
    assert not trace.mark(Stage.OUTPUT_PROGRESS, generation=2)
    assert not trace.finish(LatencyOutcome.COMPLETED, generation=2)
    assert trace.as_record() == record
    control = VoiceLatencyTrace(3)
    assert control.mark(Stage.SENT, generation=3)
    assert control.mark(Stage.FIRST_PCM, generation=3)
    assert control.mark(Stage.OUTPUT_PROGRESS, generation=3)
    assert control.finish(LatencyOutcome.COMPLETED, generation=3)


def test_stale_generation_cannot_mutate_or_cancel_new_reply():
    trace = VoiceLatencyTrace(5, origin="dictation")
    assert trace.mark(Stage.RECORDING_END, generation=5)
    assert trace.mark(Stage.STT_READY, generation=5)
    assert trace.transfer_to_reply(7)
    assert not trace.mark(Stage.SENT, generation=5)
    assert not trace.finish(LatencyOutcome.CANCELLED, generation=5)
    assert trace.mark(Stage.SENT, generation=7)
    assert trace.mark(Stage.FIRST_PCM, generation=7)
    assert not trace.mark(Stage.OUTPUT_PROGRESS, generation=True)
    assert trace.mark(Stage.OUTPUT_PROGRESS, generation=7)


def test_transfer_requires_ready_dictation_and_is_one_time():
    trace = VoiceLatencyTrace(1, origin="dictation")
    assert not trace.transfer_to_reply(2)
    assert trace.mark(Stage.RECORDING_END, generation=1)
    assert not trace.transfer_to_reply(2)
    assert trace.mark(Stage.STT_READY, generation=1)
    assert not trace.transfer_to_reply(1)
    assert not trace.transfer_to_reply(True)
    assert trace.transfer_to_reply(2)
    assert not trace.transfer_to_reply(3)
    assert trace.mark(Stage.SENT, generation=2)
    assert not trace.transfer_to_reply(4)
    assert not VoiceLatencyTrace(1).transfer_to_reply(2)


def test_no_output_is_not_reported_as_complete_playback():
    trace = VoiceLatencyTrace(1)
    assert trace.mark(Stage.SENT, generation=1)
    assert not trace.finish(LatencyOutcome.COMPLETED, generation=1)
    assert trace.finish(LatencyOutcome.NO_AUDIO, generation=1)
    assert trace.as_record()["durations_ms"]["sent_to_output"] is None
    control = VoiceLatencyTrace(2)
    assert control.mark(Stage.SENT, generation=2)
    assert control.mark(Stage.FIRST_PCM, generation=2)
    assert not control.finish(LatencyOutcome.NO_AUDIO, generation=2)


def test_backwards_or_invalid_clock_is_rejected_without_corrupting_trace():
    clock = Clock()
    trace = VoiceLatencyTrace(1, clock_ns=clock)
    assert trace.mark(Stage.SENT, generation=1)
    record = trace.as_record()
    clock.advance(-1)
    assert not trace.mark(Stage.FIRST_CONTENT, generation=1)
    assert not trace.finish(LatencyOutcome.CANCELLED, generation=1)
    assert trace.as_record() == record
    clock.advance(21)
    assert trace.mark(Stage.FIRST_CONTENT, generation=1)
    assert trace.as_record()["durations_ms"]["sent_to_content"] == 20
    clock.now = float("nan")
    assert not trace.mark(Stage.FIRST_PCM, generation=1)


def test_record_has_closed_fields_and_no_free_form_labels():
    trace = VoiceLatencyTrace(1)
    private = "fictional secret transcript or key"
    assert not trace.mark(private, generation=1)
    assert not trace.finish(private, generation=1)
    assert trace.mark(Stage.SENT, generation=1)
    record = trace.as_record()
    assert private not in json.dumps(record)
    assert set(record) == {"schema", "trace_id", "generation", "origin", "outcome",
                           "output_observation", "recording_observation", "stages_ms",
                           "durations_ms", "closed_after_ms"}
    assert len(record["trace_id"]) == 32
    record["stages_ms"]["sent"] = 999999
    assert trace.as_record()["stages_ms"]["sent"] != 999999
    assert repr(trace) == "VoiceLatencyTrace()"


def test_response_only_measures_output_without_inventing_a_send():
    trace = VoiceLatencyTrace(1, origin="response_only")
    assert not trace.mark(Stage.SENT, generation=1)
    assert not trace.mark(Stage.FIRST_CONTENT, generation=1)
    assert trace.mark(Stage.FIRST_PCM, generation=1)
    assert trace.mark(Stage.OUTPUT_PROGRESS, generation=1)
    assert trace.finish(LatencyOutcome.COMPLETED, generation=1)
    assert trace.as_record()["durations_ms"]["sent_to_output"] is None


@pytest.mark.parametrize("generation, origin", [(-1, "typed"), (True, "typed"), (1, "arbitrary")])
def test_constructor_rejects_invalid_closed_fields(generation, origin):
    with pytest.raises(ValueError):
        VoiceLatencyTrace(generation, origin=origin)
