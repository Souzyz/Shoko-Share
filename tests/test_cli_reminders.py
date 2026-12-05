"""Pruebas de la CLI de recordatorios y del proceso scheduler.

Sin LLM, sin toast real (adapter inyectado) y con la clave maestra
provista por configuración de prueba. Cada comando abre y cierra su
propia Database, como el proceso real.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from asuna.config.settings import AsunaSettings
from asuna.core.reminders.models import ReminderEventKind
from asuna.core.reminders.service import ReminderService
from asuna.interfaces.cli.main import run_reminders, run_scheduler
from asuna.interfaces.notifications.fake import FakeNotificationAdapter
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)

KEY = generate_master_key()
TRAP = "regar las plantas del estudio"


def make_settings(tmp_path: Path, with_key: bool = True) -> AsunaSettings:
    values: dict[str, object] = {
        "_env_file": None,
        "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
    }
    if with_key:
        values["master_key"] = KEY
    return AsunaSettings(**values)  # type: ignore[arg-type]


async def seed_reminder(
    settings: AsunaSettings,
    due: bool = False,
    delivered: bool = False,
) -> str:
    """Crea un recordatorio confirmado y cierra la base."""
    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        crypto = FieldCrypto(KEY.encode("ascii"))
        if due or delivered:
            now = datetime.now(timezone.utc)
            reminder_id = "seed0001" + "0" * 24
            row = ReminderRow(
                id=reminder_id,
                content_ciphertext=crypto.encrypt(TRAP.encode("utf-8")),
                timezone="America/Mexico_City",
                local_time="2026-07-22 08:00",
                recurrence_kind="once",
                next_fire_utc=(
                    now - timedelta(minutes=5) if due else None
                ),
                status="delivered" if delivered else "scheduled",
                idempotency_key=f"reminder:seed:{reminder_id}",
                created_at=now - timedelta(hours=1),
                updated_at=now - timedelta(hours=1),
            )
            await RemindersRepo(db).insert(
                row,
                ReminderEventRow(
                    reminder_id=reminder_id,
                    event_kind=ReminderEventKind.CONFIRMED.value,
                    occurred_at=now - timedelta(hours=1),
                ),
            )
            return reminder_id
        service = ReminderService(
            RemindersRepo(db),
            PendingActionsRepo(db),
            crypto,
            timezone_name=settings.timezone,
        )
        await service.propose("cli-seed", f"{TRAP} mañana a las 8 am")
        view, _ = await service.confirm("cli-seed")
        return view.id
    finally:
        await db.close()


def args(**kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


class TestKeyRequirement:
    async def test_reminders_fail_early_without_key(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path, with_key=False)
        code = await run_reminders(settings, args(reminders_command="list"))
        assert code == 2
        err = capsys.readouterr().err
        assert "clave maestra" in err
        assert "chat general funciona" in err
        # Falla ANTES de operar: ni siquiera creó la base.
        assert not settings.paths.db_file.exists()

    async def test_scheduler_fails_early_without_key(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path, with_key=False)
        code = await run_scheduler(settings, once=True)
        assert code == 2
        assert "clave maestra" in capsys.readouterr().err


class TestRemindersCommands:
    async def test_list_show_done_history(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        reminder_id = await seed_reminder(settings)
        assert (
            await run_reminders(settings, args(reminders_command="list"))
            == 0
        )
        out = capsys.readouterr().out
        assert TRAP in out and reminder_id[:8] in out

        assert (
            await run_reminders(
                settings, args(reminders_command="show", id=reminder_id[:8])
            )
            == 0
        )
        assert TRAP in capsys.readouterr().out

        assert (
            await run_reminders(
                settings, args(reminders_command="done", id=reminder_id[:8])
            )
            == 0
        )
        capsys.readouterr()
        assert (
            await run_reminders(
                settings,
                args(reminders_command="history", id=reminder_id[:8]),
            )
            == 0
        )
        history = capsys.readouterr().out
        assert "confirmed" in history and "completed" in history
        # El historial jamás muestra contenido.
        assert TRAP not in history

    async def test_cancel_requires_explicit_si(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        reminder_id = await seed_reminder(settings)
        code = await run_reminders(
            settings,
            args(reminders_command="cancel", id=reminder_id[:8], si=False),
        )
        assert code == 1
        assert "Confirmación requerida" in capsys.readouterr().out
        code = await run_reminders(
            settings,
            args(reminders_command="cancel", id=reminder_id[:8], si=True),
        )
        assert code == 0
        assert "Cancelado" in capsys.readouterr().out

    async def test_snooze_requires_delivered(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        reminder_id = await seed_reminder(settings, delivered=True)
        code = await run_reminders(
            settings,
            args(reminders_command="snooze", id=reminder_id[:8], minutos=15),
        )
        assert code == 0
        assert "Pospuesto 15" in capsys.readouterr().out

    async def test_edit_requires_si_and_replaces(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        reminder_id = await seed_reminder(settings)
        code = await run_reminders(
            settings,
            args(
                reminders_command="edit",
                id=reminder_id[:8],
                texto="cambiar el filtro pasado mañana a las 9 am",
                si=False,
            ),
        )
        assert code == 1
        out = capsys.readouterr().out
        assert "Editar recordatorio" in out
        assert "Confirmación requerida" in out
        code = await run_reminders(
            settings,
            args(
                reminders_command="edit",
                id=reminder_id[:8],
                texto="cambiar el filtro pasado mañana a las 9 am",
                si=True,
            ),
        )
        assert code == 0
        assert "Editado" in capsys.readouterr().out

    async def test_unknown_id_is_safe_error(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        await seed_reminder(settings)
        code = await run_reminders(
            settings, args(reminders_command="show", id="zzzz")
        )
        assert code == 1
        assert "ambiguo o inexistente" in capsys.readouterr().err


class TestSchedulerCommands:
    async def test_once_delivers_due_reminder(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        await seed_reminder(settings, due=True)
        adapter = FakeNotificationAdapter()
        code = await run_scheduler(settings, once=True, adapter=adapter)
        assert code == 0
        out = capsys.readouterr().out
        assert "enviados=1" in out
        assert len(adapter.views) == 1
        # Privacidad por defecto (decisión 2): cuerpo genérico.
        assert TRAP not in adapter.views[0].body
        # Segunda pasada: nada vencido, nada duplicado.
        code = await run_scheduler(settings, once=True, adapter=adapter)
        assert "enviados=0" in capsys.readouterr().out
        assert len(adapter.views) == 1

    async def test_status_reports_without_delivering(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        await seed_reminder(settings, due=True)
        adapter = FakeNotificationAdapter()
        code = await run_scheduler(settings, status=True, adapter=adapter)
        assert code == 0
        out = capsys.readouterr().out
        assert "Recordatorios activos: 1" in out
        assert "Próximo vencimiento" in out
        assert adapter.views == []  # diagnóstico: no entrega

    async def test_once_exit_nonzero_on_delivery_failure(
        self, tmp_path: Path, capsys
    ) -> None:
        # Microfix 5: un recordatorio pendiente de reintento no es éxito.
        from asuna.interfaces.notifications.base import (
            DeliveryOutcome,
            NotificationErrorKind,
        )

        settings = make_settings(tmp_path)
        await seed_reminder(settings, due=True)
        adapter = FakeNotificationAdapter(
            script=[
                DeliveryOutcome(
                    accepted_by_backend=False,
                    error_kind=NotificationErrorKind.BACKEND_ERROR,
                )
            ]
        )
        code = await run_scheduler(settings, once=True, adapter=adapter)
        assert code != 0  # distinto de 0 por fallo de entrega
        out = capsys.readouterr().out
        assert "fallos=1" in out  # el conteo seguro se sigue mostrando
        assert TRAP not in out  # sin contenido personal en la salida

    async def test_once_exit_zero_when_clean(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        await seed_reminder(settings, due=True)
        code = await run_scheduler(
            settings, once=True, adapter=FakeNotificationAdapter()
        )
        assert code == 0
        assert "fallos=0" in capsys.readouterr().out
