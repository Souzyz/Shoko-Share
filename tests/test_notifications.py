"""Pruebas de los adapters de notificación. El toast de Windows se prueba
con ejecutor inyectado: JAMÁS se lanza PowerShell real en la suite."""

from __future__ import annotations

import asyncio

import pytest

from asuna.interfaces.notifications.base import (
    DeliveryOutcome,
    NotificationErrorKind,
    NotificationView,
)
from asuna.interfaces.notifications.console import ConsoleNotificationAdapter
from asuna.interfaces.notifications.fake import FakeNotificationAdapter
from asuna.interfaces.notifications.windows_toast import (
    SCRIPT_PATH,
    WindowsToastAdapter,
)


def view(body: str = "Tienes un recordatorio de ASUNA.") -> NotificationView:
    return NotificationView(
        title="ASUNA",
        body=body,
        reminder_id="r1",
        occurrence_id="r1:2026-07-23T14:00:00+00:00",
    )


ADVERSARIAL_BODIES = [
    'cita "importante" con comillas',
    "línea uno\nlínea dos",
    "pagar $(Remove-Item C:\\todo) ya",
    "uno; dos; Invoke-Expression tres",
    "con `backticks` y $variables",
    "Remove-Item -Recurse -Force $HOME",
    "unicode: café, mañana, 💜, ½",
]


class TestWindowsToastCommand:
    def test_static_script_and_args_as_data(self) -> None:
        adapter = WindowsToastAdapter()
        argv = adapter.build_command(view())
        # Prefijo fijo: sin shell, script estático empaquetado.
        assert argv[0] == "powershell"
        assert "-NoProfile" in argv and "-NonInteractive" in argv
        assert argv[argv.index("-File") + 1] == str(SCRIPT_PATH)
        assert SCRIPT_PATH.is_file()

    @pytest.mark.parametrize("body", ADVERSARIAL_BODIES)
    def test_adversarial_content_stays_a_single_argument(
        self, body: str
    ) -> None:
        adapter = WindowsToastAdapter()
        argv = adapter.build_command(view(body=body))
        # El contenido es EXACTAMENTE un argumento: jamás concatenado a
        # código PowerShell ni dividido por el shell (no hay shell).
        assert argv[argv.index("-Body") + 1] == body
        assert argv.count(body) == 1
        for element in argv:
            if element == body:
                continue
            assert body not in element

    def test_script_never_interpolates_content(self) -> None:
        script = SCRIPT_PATH.read_text(encoding="utf-8")
        # El script usa CreateTextNode (datos) y jamás Invoke-Expression.
        assert "CreateTextNode" in script
        assert "Invoke-Expression" not in script
        assert "$Tag" in script and "$Body" in script

    def test_tag_is_truncated_to_64(self) -> None:
        long_view = NotificationView(
            title="ASUNA",
            body="x",
            reminder_id="r1",
            occurrence_id="o" * 200,
        )
        argv = WindowsToastAdapter().build_command(long_view)
        assert len(argv[argv.index("-Tag") + 1]) == 64


class TestWindowsToastOutcomes:
    async def test_rc0_means_accepted_by_backend_only(self) -> None:
        calls: list[list[str]] = []

        async def runner(argv: list[str], timeout_s: float) -> int:
            calls.append(argv)
            return 0

        adapter = WindowsToastAdapter(runner=runner)
        outcome = await adapter.notify(view())
        assert outcome.accepted_by_backend is True
        assert outcome.error_kind is None
        assert len(calls) == 1

    async def test_timeout_is_typed_not_raised(self) -> None:
        async def runner(argv: list[str], timeout_s: float) -> int:
            raise TimeoutError()

        outcome = await WindowsToastAdapter(runner=runner).notify(view())
        assert outcome.accepted_by_backend is False
        assert outcome.error_kind is NotificationErrorKind.TIMEOUT

    async def test_missing_powershell_is_backend_unavailable(self) -> None:
        async def runner(argv: list[str], timeout_s: float) -> int:
            raise FileNotFoundError("powershell")

        outcome = await WindowsToastAdapter(runner=runner).notify(view())
        assert outcome.error_kind is (
            NotificationErrorKind.BACKEND_UNAVAILABLE
        )

    async def test_nonzero_rc_is_backend_error(self) -> None:
        async def runner(argv: list[str], timeout_s: float) -> int:
            return 1

        outcome = await WindowsToastAdapter(runner=runner).notify(view())
        assert outcome.error_kind is NotificationErrorKind.BACKEND_ERROR

    async def test_cancellation_propagates(self) -> None:
        async def runner(argv: list[str], timeout_s: float) -> int:
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await WindowsToastAdapter(runner=runner).notify(view())


class TestOtherAdapters:
    async def test_console_prints_and_accepts(self, capsys) -> None:
        outcome = await ConsoleNotificationAdapter().notify(view())
        assert outcome.accepted_by_backend is True
        assert "recordatorio de ASUNA" in capsys.readouterr().out

    async def test_fake_scripted_outcomes(self) -> None:
        adapter = FakeNotificationAdapter(
            script=[
                DeliveryOutcome(
                    accepted_by_backend=False,
                    error_kind=NotificationErrorKind.BACKEND_ERROR,
                )
            ]
        )
        first = await adapter.notify(view())
        assert first.accepted_by_backend is False
        second = await adapter.notify(view())
        assert second.accepted_by_backend is True
        assert len(adapter.views) == 2

    def test_view_repr_hides_body(self) -> None:
        private = view(body="CUERPO-TRAMPA-PRIVADO")
        assert "CUERPO-TRAMPA-PRIVADO" not in repr(private) + str(private)
