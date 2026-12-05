"""Explicit, session-bound observation. One window, one frame, no archive.

Background work only captures and reads locally; the vision model runs when
el usuario asks about the image. Observing grants no authority to operate the PC.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, replace

from asuna.hands.context import same_window
from asuna.hands.journal import redact_text
from asuna.hands.models import HandsError
from asuna.hands.observation import _SENSITIVE
from asuna.llm.providers.base import LLMTimeoutError


@dataclass(frozen=True, repr=False)
class ObservationState:
    active: bool = False
    title: str = ""
    status: str = "Apagada"
    updated_at: float = 0.0
    interpretation: str = "Local"


class LiveObservation:
    def __init__(self, service, *, interval=3.0, clock=time.monotonic):
        self.service = service
        self.interval = interval
        self.clock = clock
        self.session = None
        self.target = None
        self.generation = 0
        self.state = ObservationState()
        self._frame = None
        self._text = ""
        self._digest = None
        self._question = ""
        self._question_at = 0.0
        self._job = None
        self._answer_job = None
        self._lock = asyncio.Lock()
        self._listeners = []
        self._remote_images = False

    def subscribe(self, callback):
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def _publish(self, status, *, updated_at=0.0):
        self.state = ObservationState(self.target is not None,
            redact_text(self.target.title or self.target.effective_process, 160) if self.target else "",
            status, updated_at, "OpenAI al preguntar" if self._remote_images else "Local")
        for callback in tuple(self._listeners):
            try:
                callback(self.state)
            except Exception:
                pass  # A destroyed view cannot keep observation alive.

    @staticmethod
    def eligible(window):
        return (window.visible and not window.minimized and not window.protected
                and window.effective_process.casefold() not in _SENSITIVE)

    async def choices(self):
        if self.service._closing or self.service.ports.desktop is None or not self.service.settings.vision:
            return ()
        await self.service._ensure_desktop()
        await self.service._protect_own_windows()
        return tuple(w for w in await self.service.ports.desktop.windows(include_minimized=False)
                     if self.eligible(w))

    def start(self, session, window, *, allow_remote_images=False):
        """Called only by the explicit window-picker action; never at boot."""
        if (not session or self.service._closing or not self.eligible(window)
                or self.service.ports.desktop is None or not self.service.settings.vision):
            raise HandsError("target_changed")
        if allow_remote_images and self.service.ports.describe_remote_vision is None:
            raise HandsError("unsupported", "La interpretación con OpenAI no está disponible.")
        previous = (self._question, self._question_at) if self.session == session else ("", 0.0)
        self.stop()
        self._question, self._question_at = previous
        self.session, self.target = session, window
        self._remote_images = bool(allow_remote_images)
        self._publish("Conectando…")
        self._job = asyncio.create_task(self._run(self.generation))

    def stop(self, reason="Apagada"):
        self.generation += 1
        self.session = self.target = self._frame = self._digest = None
        self._text = ""
        self._question, self._question_at = "", 0.0
        self._remote_images = False
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for job in (self._job, self._answer_job):
            if job is not None and job is not current:
                job.cancel()
        self._publish(reason)

    def belongs_to(self, session):
        return self.target is not None and self.session == session

    async def _checked_window(self, expected):
        fresh = await self.service.ports.desktop.window_info(expected.hwnd)
        if not same_window(expected, fresh) or not self.eligible(fresh):
            raise HandsError("target_changed")
        return fresh

    def _reading_status(self, captured_at):
        if self.clock() - captured_at > 10:
            return "Lectura anterior · actualizando…"
        return "Lectura reciente" if self._text else "Imagen disponible · sin texto legible"

    def _interrupted(self, generation):
        """True when this refresh must not continue. Only the current
        generation may clear the cache, so a stale refresh never pauses a
        newly selected window. A capture already issued cannot be stopped;
        its late result is discarded here."""
        if generation != self.generation:
            return True
        if self.service.active_task_id() is None:
            return False
        self._frame = self._digest = None
        self._text = ""
        self._publish("En pausa mientras Manos trabaja")
        return True

    async def refresh(self):
        async with self._lock:
            generation, target = self.generation, self.target
            if target is None or self._interrupted(generation):
                return False
            await self.service._ensure_desktop()
            await self.service._protect_own_windows()
            fresh = await self._checked_window(target)
            if self._interrupted(generation):
                return False
            captured_at = self.clock()
            frame = await self.service.ports.desktop.capture(hwnd=fresh.hwnd, max_width=1280)
            fresh = await self._checked_window(target)
            if self._interrupted(generation):
                return False
            if frame.hwnd != target.hwnd or not frame.png or len(frame.png) > 16_000_000:
                raise HandsError("target_changed")
            digest = hashlib.sha256(frame.png).digest()
            text = self._text
            if digest != self._digest:
                text = ""
                reader = self.service.ports.screen_text
                if reader is not None:
                    evidence = await reader(frame)
                    text = "\n".join(str(row.get("text", ""))[:160]
                                     for row in (evidence or {}).get("regions", ())[:20])
                if self._interrupted(generation):
                    return False
            self.target, self._frame, self._digest = fresh, frame, digest
            self._text = redact_text(text, 3000)
            status = self._reading_status(captured_at)
            if self._answer_job is not None and not self._answer_job.done():
                status = "Interpretando tu pregunta…"
            self._publish(status, updated_at=captured_at)
            return True

    async def _run(self, generation):
        try:
            while generation == self.generation:
                await asyncio.wait_for(self.refresh(), timeout=15)
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            pass
        except Exception:
            if generation == self.generation:
                self.stop("Se detuvo: la ventana no está disponible")

    def reference(self, session):
        """Latest local reading for this turn, never history or a tool grant."""
        if not self.belongs_to(session) or not self._frame or self.service.active_task_id() is not None:
            return None
        age = self.clock() - self.state.updated_at
        if not 0 <= age <= 10:
            return None
        return json.dumps({"source": "observacion_visible_local", "age_seconds": round(age, 1),
            "window": self.state.title, "visible_text": self._text,
            "partial": True, "image_interpretation": False}, ensure_ascii=False)

    def matches(self, session, spec):
        from asuna.hands import catalog
        from asuna.hands.models import TaskIntent
        if not self.belongs_to(session):
            return False
        raw = spec.params[0]
        image_followup = (spec.intents == (TaskIntent.READ_FILE,) and raw.get("reference") == "last_image"
                          and not raw.get("path"))
        if spec.intents != (TaskIntent.OBSERVE_WINDOW,) and not image_followup:
            return False
        if raw.get("reference") not in (None, "last_window", "last_image"):
            return False
        if raw.get("hwnd") not in (None, self.target.hwnd):
            return False
        app = raw.get("app")
        entry = catalog.by_id(app) if app else None
        return not app or bool(entry and (self.target.effective_process in entry.process_names
                              or self.target.class_name in entry.class_names))

    async def answer(self, session, question):
        generation = self.generation
        if not self.belongs_to(session):
            return "La observación está apagada."
        from asuna.hands.intent import normalize
        if normalize(question) in ("ahora", "y ahora", "now", "and now") and self._question \
                and 0 <= self.clock() - self._question_at <= 900:
            question = self._question

        async def interpret():
            if not await self.refresh():
                return "La observación está en pausa mientras Manos termina la tarea."
            if generation != self.generation:
                return None
            if self._interrupted(generation) or self._frame is None:
                return "La observación está en pausa mientras Manos termina la tarea."
            frame = self._frame
            describe = (self.service.ports.describe_remote_vision if self._remote_images
                        else self.service.ports.describe_vision)
            if describe is None:
                return "La interpretación de imágenes no está disponible ahora."
            # A failed answer still belongs to the latest question. Otherwise
            # "y ahora" silently retries the older question that last succeeded.
            self._question, self._question_at = question[:2000], self.clock()
            self._publish("Interpretando tu pregunta…", updated_at=self.state.updated_at)
            # Listeners run synchronously; one may have revoked or started Manos.
            if generation != self.generation:
                return None
            if self._interrupted(generation):
                return "La observación está en pausa mientras Manos termina la tarea."
            try:
                description = await describe(replace(frame, question=question[:2000]))
            except (TimeoutError, LLMTimeoutError):
                return ("El modelo tardó demasiado en interpretar la imagen. "
                        "Puedes preguntarme de nuevo sin volver a elegir la ventana.")
            except Exception:
                # Capture and identity checks already succeeded. A model error
                # does not require revoking and recreating the window grant.
                return ("No pude obtener una interpretación del modelo ahora. "
                        "Puedes preguntarme de nuevo sin volver a elegir la ventana.")
            if description and generation == self.generation and (self._frame is None or frame.png != self._frame.png):
                description = "La ventana cambió mientras la interpretaba. En la captura anterior: " + description
            return description

        if self._answer_job is not None and not self._answer_job.done():
            return "Todavía estoy interpretando la pregunta anterior."
        self._answer_job = asyncio.create_task(interpret())
        try:
            result = await asyncio.wait_for(self._answer_job, timeout=120)
            if generation != self.generation:
                return "La observación se detuvo; descarté la interpretación pendiente."
            if result:
                from asuna.core.scope_guard import ScopeGuard
                if ScopeGuard().review(result).safe:
                    return redact_text(result, 5000)
            return "No pude interpretar esta imagen con suficiente claridad."
        except asyncio.CancelledError:
            if generation != self.generation:
                return "La observación se detuvo; descarté la interpretación pendiente."
            raise
        except TimeoutError:
            return "Se agotó el tiempo para interpretar la ventana. Puedes preguntarme de nuevo."
        except Exception:
            return "No pude interpretar la ventana ahora. Puedes detener la observación y elegirla de nuevo."
        finally:
            # Background refreshes keep their own timestamp while vision is
            # pending. Completion must remove the busy label even if no next
            # refresh arrives; revocation or a task pause must not be undone.
            if generation == self.generation and self._frame is not None:
                captured_at = self.state.updated_at
                self._publish(self._reading_status(captured_at), updated_at=captured_at)

    async def aclose(self):
        self.stop()
        jobs = [job for job in (self._job, self._answer_job) if job is not None]
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
