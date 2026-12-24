"""Voice orchestration on the existing chat, not a second conversational agent."""
import asyncio
import importlib.util
import logging
import json
from contextlib import aclosing

from PySide6.QtCore import QEvent, QObject, Signal, Qt
from asuna.interfaces.desktop.voice_widgets import VoiceBar
from asuna.interfaces.desktop.controllers.conversation import ConversationState

from asuna.config.voice import VoiceSettings
from asuna.voice.fish import FishSpeech, VoiceError
from asuna.voice.stt import LocalTranscriber
from asuna.voice.text import spoken_text
from asuna.voice.timing import WaitBudget
from asuna.voice.turn import SpeechTurn
from asuna.voice.interruption import InterruptionListener, SpeechDetector
from asuna.voice.latency import LatencyOutcome, LatencyStage, VoiceLatencyTrace

logger = logging.getLogger(__name__)

MESSAGES = {
    "not_configured": "Falta la clave o el identificador de voz de Fish.",
    "credential": "Fish no aceptó la clave. Revisa la configuración.",
    "credit": "Fish indica saldo insuficiente o que la clave llegó a su tope. El texto sigue disponible.",
    "rate_limit": "Fish está limitando las solicitudes. No se reintentó.",
    "text_limit": "Respuesta larga: quedó solo en texto para limitar el gasto.",
    "audio_limit": "Se alcanzó el límite de duración de voz.",
    "budget": "Límite mensual local de voz alcanzado. El chat sigue funcionando.",
    "spend_limit": "Se alcanzó el tope de gasto, que incluye la voz. El texto sigue disponible.",
    "budget_unavailable": "No pude comprobar el límite de voz; no envié la solicitud.",
    "connect_timeout": "Se agotó la espera al conectar con Fish. El texto sigue disponible.",
    "connection": "No pude conectar con Fish. El texto sigue disponible.",
    "request_timeout": "No pude enviar la solicitud de voz a tiempo. El texto sigue disponible.",
    "first_audio_timeout": "Fish no entregó el primer audio a tiempo. El texto sigue disponible.",
    "stream_timeout": "La voz se detuvo esperando más audio de Fish. El texto sigue disponible.",
    "stream_interrupted": "Se interrumpió la descarga de voz. El texto sigue disponible.",
    "network": "Falló la conexión al recibir la voz. El texto sigue disponible.",
    "playback_timeout": "La salida de sonido dejó de avanzar. Revisa el dispositivo de audio.",
    "provider": "No pude generar la voz; el texto sigue disponible.",
    "microphone": "No pude abrir el micrófono a 16 kHz mono. Revisa el dispositivo y sus permisos.",
    "speaker": "No pude reproducir audio. Revisa la salida de sonido.",
    "stt_not_configured": "Falta preparar el modelo local de reconocimiento.",
    "stt_failed": "No pude transcribir. Puedes escribir o intentarlo otra vez.",
}


class VoiceController(QObject):
    def __init__(self, view, settings: VoiceSettings, *, tts=None, stt=None,
                 microphone=None, player=None, detector=None, parent=None):
        super().__init__(parent or view)
        if microphone is None or player is None:
            Microphone, PcmPlayer = _audio_types()
        self.view = view
        self.settings = settings
        self.bar = VoiceBar(view)
        view.install_voice_bar(self.bar)
        self.tts = tts if tts is not None else FishSpeech(settings)
        self.stt = stt if stt is not None else LocalTranscriber(settings)
        self.mic = microphone if microphone is not None else Microphone(settings.max_recording_s, self)
        self.player = player if player is not None else PcmPlayer(self)
        self._session = None
        self._can_send = False
        self._generation = 0
        self._tasks = set()
        self._recording = False
        self._closed = False
        self._draft_revision = -1
        self._transcribing = False
        self._thinking = False
        self._conversation_state = None
        self._turn = None
        self._playing = False
        self._monitoring = False
        self._latency = None
        self._dictation_latency = None
        self._dictation_revision = None
        self._dictation_accepted = False
        self._listener = InterruptionListener(self._speech_detected, self._listener_failed, detector=detector)
        self.view._voice_output = self
        self._stt_ready = (stt is not None or (settings.stt_model_path is not None
                           and settings.stt_model_path.is_dir()
                           and importlib.util.find_spec("faster_whisper") is not None))
        self.bar.speak.setEnabled(settings.tts_configured)
        if not settings.tts_configured:
            self.bar.speak.setToolTip(MESSAGES["not_configured"] + " Consulta docs/VOZ_FISH.md.")
        self.bar.record.setEnabled(False)
        self.bar.stop.setEnabled(False)
        self.bar.record.pressed.connect(self.begin_recording)
        self.bar.record.released.connect(self.end_recording)
        self.bar.stop.clicked.connect(self.stop)
        self.bar.speak.toggled.connect(lambda enabled: self.stop() if not enabled else None)
        self.bar.interrupt.setEnabled((detector is not None or SpeechDetector.available())
                                      and hasattr(self.mic, "start_monitoring"))
        self.bar.interrupt.toggled.connect(self._interruption_changed)
        if hasattr(self.mic, "pcm_ready"):
            self.mic.pcm_ready.connect(self._listener.feed)
        self.mic.limit_reached.connect(self._recording_limit)
        self.mic.failed.connect(self._microphone_failed)
        self.view.companion_snapshot.connect(self.on_snapshot)
        self.view.admitted_response.connect(self.on_response)
        # Cosmetic avatar resets (hide, focus, embedding) do not own speech.
        # Conversation snapshots and explicit Stop/close own cancellation.
        self.view.installEventFilter(self)
        # No audio devices or recognizer process are opened by this constructor.
        self._idle_status()

    def _idle_status(self):
        text = "Mantén para dictar; revisa y envía." if self._stt_ready else MESSAGES["stt_not_configured"]
        if not self.settings.tts_configured:
            text += " Fish pendiente de clave y voz."
        self.bar.set_idle(text, attention=not self._stt_ready or not self.settings.tts_configured)

    def on_snapshot(self, snapshot) -> None:
        if self._closed:
            return
        session = snapshot.session_activa
        state = getattr(snapshot, "estado", None)
        invalidating_state = state in {
            ConversationState.INITIALIZING, ConversationState.LOADING_SESSION,
            ConversationState.PENDING_CONFIRMATION, ConversationState.CLOSING, ConversationState.CLOSED,
        } and state is not self._conversation_state
        if session != self._session or snapshot.creando or snapshot.eliminando or invalidating_state:
            self.stop()
        elif snapshot.pensando and not self._thinking:
            self.stop(preserve_dictation=True)
        self._conversation_state = state
        self._thinking = snapshot.pensando
        self._session = session
        self._can_send = bool(snapshot.puede_enviar and session)
        self._record_enabled()

    def _record_enabled(self):
        self.bar.record.setEnabled(self._stt_ready and self._can_send
                                   and not self._transcribing and not self._closed)

    def on_response(self, text: str) -> None:
        # This signal comes only from a completed CURRENT reply, never history
        # rendering or raw model tokens. Opt-in is sampled before any request.
        if self._closed or not self.bar.speak.isChecked():
            return
        self.stop()
        # Legacy completed-response route has no observed send/token boundary.
        self._latency = VoiceLatencyTrace(self._generation, origin="response_only")
        self._launch(self._speak(spoken_text(text), self._generation, self._latency))

    def note_send_accepted(self, draft_revision: int) -> None:
        """Called after an accepted send, before the view clears its draft.

        No message comparison/hash is retained. An edited/replaced draft is
        deliberately unlinked; its STT attempt is still recorded separately.
        """
        self._dictation_accepted = bool(
            self._dictation_latency is not None and self._dictation_latency.active
            and draft_revision == self._dictation_revision)
        if not self.bar.speak.isChecked() and self._dictation_latency is not None:
            self._finish_latency(self._dictation_latency, self._dictation_latency.generation, "complete")
            self._dictation_latency = None
            self._dictation_revision = None
            self._dictation_accepted = False

    def begin_turn(self):
        if self._closed or not self.bar.speak.isChecked() or not self._session:
            return None
        candidate = self._dictation_latency if self._dictation_accepted else None
        self.stop(preserve_dictation=candidate is not None)
        self._dictation_latency = None
        self._dictation_revision = None
        self._dictation_accepted = False
        if candidate is not None and candidate.transfer_to_reply(self._generation):
            self._latency = candidate
        else:
            if candidate is not None:
                self._finish_latency(candidate, candidate.generation, "cancelled")
            self._latency = VoiceLatencyTrace(self._generation)
        self._latency.mark(LatencyStage.SENT, generation=self._generation)
        self._turn = SpeechTurn(self, self._generation, latency=self._latency)
        return self._turn

    def _finish_latency(self, trace, generation, outcome):
        if trace is None:
            return
        if outcome == "complete":
            record = trace.as_record()
            if record["stages_ms"]["output_progress"] is not None:
                result = LatencyOutcome.COMPLETED
            elif record["stages_ms"]["first_pcm"] is None:
                result = LatencyOutcome.NO_AUDIO
            else:
                result = LatencyOutcome.OUTPUT_UNOBSERVED
        else:
            result = LatencyOutcome.CANCELLED if outcome == "cancelled" else LatencyOutcome.FAILED
        if trace.finish(result, generation=generation):
            logger.info("voice.latency %s", json.dumps(trace.as_record(), separators=(",", ":")))

    def _observe_output(self, trace, generation):
        marker = getattr(self.player, "at_first_progress", None)
        if marker is not None and trace is not None:
            def progressed():
                if generation == self._generation and not self._closed:
                    trace.mark(LatencyStage.OUTPUT_PROGRESS, generation=generation)
            marker(progressed)

    async def _speak_turn(self, turn):
        # Bounded lookahead lets the next admitted phrase arrive before the
        # device drains the previous one. Requests stay sequential and cancellable.
        audio = asyncio.Queue(maxsize=self.settings.speech_prefetch_s * 48000 // 1024)
        playback = WaitBudget(self.settings.max_audio_s + self.settings.playback_stall_timeout_s)
        started = asyncio.get_running_loop().time()
        first_chunk_ms = None
        outcome = "cancelled"
        async def produce():
            total = 0
            while turn.active:
                text = await turn.queue.get()
                if text is None:
                    return
                first = True
                async with aclosing(self.tts.stream(text)) as stream:
                    async for chunk in stream:
                        if chunk and turn.latency is not None:
                            turn.latency.mark(LatencyStage.FIRST_PCM, generation=turn.generation)
                        total += len(chunk)
                        if total > self.settings.max_audio_s * 48000:
                            raise VoiceError("audio_limit")
                        # Re-slice injected providers too; the queue is byte-bounded.
                        for offset in range(0, len(chunk), 1024):
                            await audio.put((text if first else None, chunk[offset:offset + 1024]))
                            first = False
        producer = None
        try:
            self.bar.status.setText("Preparando la primera frase · Fish")
            self.player.start()
            self._observe_output(turn.latency, turn.generation)
            producer = asyncio.create_task(produce())
            while turn.active:
                if audio.empty() and producer.done():
                    await producer
                    break
                item = asyncio.create_task(audio.get())
                try:
                    await asyncio.wait({item, producer}, return_when=asyncio.FIRST_COMPLETED)
                    if not item.done() and producer.done():
                        await producer
                        break
                    phrase, chunk = await item
                finally:
                    if not item.done():
                        item.cancel()
                        await asyncio.gather(item, return_exceptions=True)
                if phrase is not None:
                    self._phrase_gesture(phrase, turn)
                if first_chunk_ms is None:
                    first_chunk_ms = round((asyncio.get_running_loop().time() - started) * 1000)
                self._playback_started()
                await playback.wait(self.player.write(chunk), idle_s=self.settings.playback_stall_timeout_s)
                self.bar.status.setText("Hablando · puedes detener la voz")
            await playback.wait(self.player.drain(), idle_s=self.settings.playback_stall_timeout_s)
            if turn.active:
                outcome = "complete"
                self._idle_status()
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            outcome = "playback_timeout"
            if turn.active:
                self.bar.status.setText(MESSAGES["playback_timeout"])
        except Exception as error:
            code = error.code if isinstance(error, VoiceError) else "provider"
            outcome = code if code in MESSAGES else "provider"
            if turn.active:
                self.bar.status.setText(MESSAGES.get(code, MESSAGES["provider"]))
        finally:
            self._finish_latency(turn.latency, turn.generation, outcome)
            logger.log(logging.INFO if outcome in {"complete", "cancelled"} else logging.WARNING,
                       "voice.turn outcome=%s first_phrase_ms=%s first_chunk_ms=%s segments=%d playback_wait_ms=%d elapsed_ms=%d",
                       outcome, turn.first_phrase_ms, first_chunk_ms, turn.segments, round(playback.elapsed * 1000),
                       round((asyncio.get_running_loop().time() - started) * 1000))
            if producer is not None:
                if not producer.done():
                    producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            turn.discard()
            if turn.generation == self._generation:
                self._playback_ended()
                self.player.stop()

    def _phrase_gesture(self, phrase, turn):
        from asuna.core.avatar import AvatarGesture
        import re
        gesture = turn.gesture
        if gesture is None:
            if re.match(r"(?i)^(hello|hey|hi|good morning)\b", phrase):
                gesture = AvatarGesture.SALUDAR
            elif re.match(r"(?i)^(well done|congratulations|you did it)\b", phrase):
                gesture = AvatarGesture.CELEBRAR
            elif re.match(r"(?i)^(first|next|for example|let's start)\b", phrase):
                gesture = AvatarGesture.EXPLICAR
        turn.gesture = None
        if gesture is None:
            return
        def present():
            if turn.active:
                try:
                    self.view.present_avatar_gesture(gesture)
                except Exception:
                    logger.warning("Actuación visual no disponible; voz conservada.")
        marker = getattr(self.player, "at_next_audio", None)
        if marker is not None:
            marker(present)

    async def _speak(self, text: str, generation: int, latency=None):
        playback = WaitBudget(self.settings.max_audio_s + self.settings.playback_stall_timeout_s)
        started = asyncio.get_running_loop().time()
        first_chunk_ms = None
        outcome = "cancelled"
        try:
            self.bar.status.setText("Preparando voz · Fish")
            # Check the local device before a potentially billable request.
            self.player.start()
            self._observe_output(latency, generation)
            # Deterministic closure also on stop/error DURING player.write;
            # async-for alone leaves a suspended HTTP generator for GC to close.
            async with aclosing(self.tts.stream(text)) as stream:
                async for chunk in stream:
                    if generation != self._generation:
                        return
                    if chunk and latency is not None:
                        latency.mark(LatencyStage.FIRST_PCM, generation=generation)
                    if first_chunk_ms is None:
                        first_chunk_ms = round((asyncio.get_running_loop().time() - started) * 1000)
                    self._playback_started()
                    await playback.wait(self.player.write(chunk), idle_s=self.settings.playback_stall_timeout_s)
                    self.bar.status.setText("Reproduciendo · Detener voz para interrumpir")
                await playback.wait(self.player.drain(), idle_s=self.settings.playback_stall_timeout_s)
            outcome = "complete"
            if generation == self._generation:
                self._idle_status()
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            outcome = "playback_timeout"
            if generation == self._generation:
                self.bar.status.setText(MESSAGES[outcome])
        except Exception as error:
            code = error.code if isinstance(error, VoiceError) else "provider"
            outcome = code if code in MESSAGES else "provider"
            if generation == self._generation:
                self.bar.status.setText(MESSAGES[outcome])
        finally:
            self._finish_latency(latency, generation, outcome)
            logger.log(logging.INFO if outcome in {"complete", "cancelled"} else logging.WARNING,
                       "voice.playback outcome=%s first_chunk_ms=%s playback_wait_ms=%d elapsed_ms=%d",
                       outcome, first_chunk_ms, round(playback.elapsed * 1000),
                       round((asyncio.get_running_loop().time() - started) * 1000))
            # A previous task must never stop the next turn's player.
            if generation == self._generation:
                self._playback_ended()
                self.player.stop()

    def _playback_started(self):
        if not self._playing:
            self._playing = True
            self._interruption_changed(self.bar.interrupt.isChecked())

    def _playback_ended(self):
        self._playing = False
        self._listener.stop()
        if self._monitoring:
            self._monitoring = False
            self.mic.discard()

    def _interruption_changed(self, enabled):
        if not enabled:
            self._listener.stop()
            if self._monitoring:
                self._monitoring = False
                self.mic.discard()
        elif self._playing and not self._monitoring and not self._closed:
            try:
                self.mic.start_monitoring()
                self._monitoring = True
                self._listener.start()
            except Exception:
                self._listener_failed()

    def _listener_failed(self):
        self.bar.interrupt.setChecked(False)
        self.bar.interrupt.setToolTip("No pude activar la escucha local. Puedes usar Detener voz.")

    def _speech_detected(self):
        self.stop()
        self.bar.status.setText("Te dejé la palabra. Mantén para dictar; revisa y envía.")

    def begin_recording(self):
        if self._closed or not self._can_send or not self._stt_ready or self._transcribing:
            return
        if self.view.input_text().strip():
            self.bar.status.setText("Envía o vacía el borrador antes de dictar; no lo sobrescribiré.")
            return
        self.stop()
        self._draft_revision = self.view.draft_revision()
        try:
            self.mic.start()
        except VoiceError as error:
            self.bar.status.setText(MESSAGES.get(error.code, MESSAGES["microphone"]))
            return
        self._recording = True
        self.bar.stop.setEnabled(True)
        self.bar.status.setText("Grabando solo mientras pulsas · suelta para transcribir")
        if callable(getattr(self.stt, "prepare", None)):
            self._launch(self._prepare_recognizer())

    async def _prepare_recognizer(self):
        try:
            await self.stt.prepare()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Release still runs the normal checked transcribe path. Preparing
            # early is optional; a failure must neither lose PCM nor the draft.
            logger.info("voice.stt preparation_unavailable")

    def end_recording(self):
        if not self._recording:
            return
        self._recording = False
        pcm = self.mic.finish()
        if len(pcm) < 6400:  # <200 ms is not a usable utterance
            self._idle_status()
            self.bar.stop.setEnabled(False)
            return
        self._transcribing = True
        self._dictation_latency = VoiceLatencyTrace(self._generation, origin="dictation")
        self._dictation_latency.mark(LatencyStage.RECORDING_END, generation=self._generation)
        self._dictation_revision = None
        self._dictation_accepted = False
        self._record_enabled()
        self._launch(self._transcribe(pcm, self._generation, self._draft_revision, self._dictation_latency))

    async def _transcribe(self, pcm: bytes, generation: int, draft_revision: int, latency=None):
        try:
            self.bar.status.setText("Transcribiendo localmente · primera carga más lenta")
            text = await self.stt.transcribe(pcm)
            if generation != self._generation or self._closed:
                return
            if latency is not None:
                latency.mark(LatencyStage.STT_READY, generation=generation)
            if self.view.draft_revision() != draft_revision:
                self._finish_latency(latency, generation, "cancelled")
                self.bar.status.setText("El borrador cambió: descarté el dictado para no sobrescribirlo.")
            elif text:
                self.view.set_draft(text)
                self._dictation_revision = self.view.draft_revision()
                self.bar.status.setText("Revisa la transcripción y pulsa Enviar. Aún no se envió nada.")
            else:
                self._finish_latency(latency, generation, "complete")
                self.bar.status.setText("No detecté voz clara. Puedes intentarlo de nuevo.")
        except asyncio.CancelledError:
            self._finish_latency(latency, generation, "cancelled")
            raise
        except Exception:
            self._finish_latency(latency, generation, "failed")
            if generation == self._generation:
                self.bar.status.setText(MESSAGES["stt_failed"])
        finally:
            if generation == self._generation:
                self._transcribing = False
                self._record_enabled()

    def _launch(self, coroutine):
        previous = tuple(self._tasks)
        generation = self._generation
        async def ordered():
            entered = False
            try:
                if previous:
                    # Await cancellation cleanup before reusing the same model
                    # process / connection. No overlapping old and new playback.
                    await asyncio.shield(asyncio.gather(*previous, return_exceptions=True))
                if generation != self._generation or self._closed:
                    return
                entered = True
                await coroutine
            finally:
                if not entered:
                    coroutine.close()
        task = asyncio.create_task(ordered())
        self._tasks.add(task)
        self.bar.stop.setEnabled(True)
        def done(finished):
            # If cancellation happens before ordered() starts, its finally
            # cannot run. Closing an already awaited coroutine is harmless.
            coroutine.close()
            self._tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()  # observed; do not log contents
            if not self._tasks and not self._recording:
                self.bar.stop.setEnabled(False)
        task.add_done_callback(done)

    def stop(self, *, preserve_dictation=False):
        self._finish_latency(self._latency, self._generation, "cancelled")
        self._latency = None
        if not preserve_dictation:
            if self._dictation_latency is not None:
                self._finish_latency(self._dictation_latency, self._dictation_latency.generation, "cancelled")
            self._dictation_latency = None
            self._dictation_revision = None
            self._dictation_accepted = False
        self._playback_ended()
        if self._turn is not None:
            self._turn.discard()
            self._turn = None
        self._generation += 1
        self._recording = False
        self._transcribing = False
        self.mic.discard()
        self.player.stop()
        for task in tuple(self._tasks):
            if not task.done() and not task.cancelling():
                task.cancel()
        self._record_enabled()
        self.bar.stop.setEnabled(False)
        self._idle_status()

    def _recording_limit(self):
        self.stop()
        self.bar.status.setText("Límite de grabación alcanzado; audio descartado. Prueba una frase más corta.")

    def _microphone_failed(self):
        if self._monitoring:
            self._listener_failed()
            return
        self.stop()
        self.bar.status.setText(MESSAGES["microphone"])

    def eventFilter(self, watched, event):
        if watched is self.view and event.type() in {QEvent.Type.Hide, QEvent.Type.WindowDeactivate}:
            # A held microphone is discarded when its button loses focus.
            # An already admitted spoken reply continues in the background.
            if self._recording or self._transcribing:
                self.stop()
        return False

    async def aclose(self):
        self._closed = True
        self.stop()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        await self._listener.aclose()
        await self.stt.aclose()
        await self.tts.aclose()


def _audio_types():
    # Optional backend: a missing native library must not take down text chat.
    from asuna.interfaces.desktop.voice_audio import Microphone, PcmPlayer
    return Microphone, PcmPlayer


class UnavailableVoice(QObject):
    player = None

    def __init__(self, view):
        super().__init__(view)
        self.bar = VoiceBar(view)
        view.install_voice_bar(self.bar)
        for control in (self.bar.record, self.bar.stop, self.bar.speak, self.bar.interrupt):
            control.setEnabled(False)
        self.bar.status.setText("Audio no disponible en este entorno. Puedes seguir conversando por texto.")

    def stop(self):
        pass

    async def aclose(self):
        pass


def attach_voice(window, settings, data_dir, *, charge=None):
    try:
        _audio_types()
    except (ImportError, OSError):
        return UnavailableVoice(window.conversation)
    from asuna.voice.usage import VoiceAllowance
    allowance = VoiceAllowance(data_dir / "voice-usage.sqlite3", settings.max_monthly_text_bytes)
    return VoiceController(window.conversation, settings, parent=window,
                           tts=FishSpeech(settings, allowance=allowance, charge=charge))
