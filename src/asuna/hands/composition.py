"""Composición de Manos para `build_app`.

Construye el servicio y la capacidad conversacional SIN tomar recursos del
sistema (el anfitrión de Windows, el navegador y los procesos nacen al primer
uso). Fuera de Windows no hay adaptadores probados: Manos no se ofrece.
Las rutas protegidas (datos, persona, claves y configuración de Shoko) se
derivan de la configuración real y ninguna ruta de Manos puede tocarlas.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from asuna.config.settings import AsunaSettings
from asuna.hands.capability import HandsCapability
from asuna.hands.journal import HandsJournal
from asuna.hands.policy import HandsPolicy
from asuna.hands.service import HandsPorts, HandsService
from asuna.security.crypto import FieldCrypto
from asuna.storage.db import Database
from asuna.storage.repos.hands import HandsRepo

logger = logging.getLogger(__name__)


def protected_roots(settings: AsunaSettings) -> tuple[str, ...]:
    roots: list[Path] = [settings.paths.data_dir, settings.paths.persona_dir]
    if settings.master_key_file is not None:
        roots.append(settings.master_key_file)
    if settings.hands.browser_profile_dir is not None:
        # Cookies y sesiones del perfil del navegador de Shoko: nunca por archivos.
        roots.append(settings.hands.browser_profile_dir)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "ASUNA")
        roots.append(Path(local) / "Shoko" / "browser")
        roots.append(Path(local) / "Programs" / "Shoko")
    roots.append(Path.cwd() / ".env")
    out = []
    for root in roots:
        try:
            out.append(str(Path(root).resolve()))
        except OSError:
            continue
    return tuple(dict.fromkeys(out))


def _own_secrets(settings: AsunaSettings) -> tuple[str, ...]:
    """Secretos de Shoko que no viven en variables de entorno del proceso
    (clave maestra, claves de proveedores): se tachan de toda salida de un
    comando de Manos. Nunca se registran ni se muestran."""
    values = []
    for secret in (settings.master_key, getattr(settings.llm, "api_key", None),
                   getattr(getattr(settings, "web", None), "tavily_api_key", None),
                   getattr(getattr(settings, "voice", None), "fish_api_key", None)):
        if secret is not None:
            try:
                value = secret.get_secret_value()
            except AttributeError:
                continue
            if value and len(value) >= 8:
                values.append(value)
    return tuple(values)


def build_ports(settings: AsunaSettings) -> HandsPorts:
    """Adaptadores de esta máquina. Cada uno falla por separado."""
    if os.name != "nt":
        return HandsPorts()
    hands = settings.hands
    ports = HandsPorts()
    try:
        from asuna.hands.windows.host_client import WindowsHost

        ports.desktop = WindowsHost()
    except Exception as error:  # noqa: BLE001 - la ruta queda no disponible
        logger.warning("Manos: escritorio no disponible (%s)", type(error).__name__)
    try:
        from asuna.hands.cdp.browser import ShokoBrowser, discover_executable, validate_executable

        # La ruta del navegador solo se ofrece si Edge o Chrome existen de verdad
        # en esta PC (si no, el bloque de capacidades lo sigue diciendo).
        if hands.browser_mode == "personal":
            from asuna.hands.personal_browser.adapter import PersonalBrowser

            ports.browser = PersonalBrowser(debugging_port_file=hands.browser_debugging_port_file)
        else:
            executable = (validate_executable(str(hands.browser_executable)) if hands.browser_executable
                          else discover_executable())
            if executable is not None:
                profile = hands.browser_profile_dir or (settings.paths.data_dir / "hands" / "browser-profile")
                ports.browser = ShokoBrowser(profile_dir=str(Path(profile).resolve()), executable=executable,
                                             headless=hands.browser_headless)
    except Exception as error:  # noqa: BLE001
        logger.warning("Manos: navegador no disponible (%s)", type(error).__name__)
    try:
        from asuna.hands.files import WorkspaceFiles

        ports.files = WorkspaceFiles(protected_roots=protected_roots(settings))
    except Exception as error:  # noqa: BLE001
        logger.warning("Manos: archivos no disponibles (%s)", type(error).__name__)
    try:
        from asuna.hands.terminal import ProcessManager

        ports.terminal = ProcessManager(known_secrets=_own_secrets(settings))
    except Exception as error:  # noqa: BLE001
        logger.warning("Manos: terminal no disponible (%s)", type(error).__name__)
    return ports


def build_hands(settings: AsunaSettings, db: Database, document_key: bytes | None, *, gateway=None,
                provider=None, reservations=None, ports: HandsPorts | None = None, budget=None, image_gateway=None
                ) -> tuple[HandsService, HandsCapability] | None:
    if not settings.hands.enabled or document_key is None:
        return None
    ports = ports if ports is not None else build_ports(settings)
    if settings.hands.vision and settings.pdf.ocr_enabled and ports.screen_text is None:
        from asuna.hands.visual_evidence import ScreenshotTextEvidence
        ports.screen_text = ScreenshotTextEvidence(settings.pdf).analyze
    planner = None
    if gateway is not None and provider is not None:
        from asuna.hands.planner import ModelPlanner

        schema = bool(getattr(provider, "supports_structured_output", False))
        images = bool(getattr(provider, "supports_images", False)) and provider.name in ("local", "fake")
        text_evidence = ports.screen_text if images and settings.hands.vision else None
        effort = settings.hands.planner_reasoning_effort
        if effort not in getattr(provider, "supported_reasoning_efforts", ()):
            effort = None
        planner = ModelPlanner(gateway, max_tokens=settings.hands.planner_max_tokens,
                               timeout_s=settings.hands.planner_timeout_s,
                               vision=settings.hands.vision, supports_schema=schema,
                               supports_images=images, text_evidence=text_evidence,
                               work_planning=settings.hands.planner_work_plan,
                               reasoning_effort=effort,
                               reasoning_max_tokens=settings.hands.planner_reasoning_max_tokens)
        if ports.vision is None and planner.vision_enabled:
            ports.vision = planner.locate
        if ports.describe_vision is None and planner.vision_enabled:
            ports.describe_vision = planner.describe
        if provider.name == "openai" and settings.hands.vision and os.name == "nt" \
                and (ports.vision is None or ports.describe_vision is None):
            from asuna.hands.local_vision import LocalVision
            ports.local_vision = LocalVision(settings.local, budget=budget,
                                             timeout_s=settings.hands.planner_timeout_s,
                                             text_evidence=ports.screen_text)
            if ports.vision is None:
                ports.vision = ports.local_vision.locate
            if ports.describe_vision is None:
                ports.describe_vision = ports.local_vision.describe
    roots = protected_roots(settings)
    if image_gateway is not None and settings.hands.vision and ports.describe_remote_vision is None:
        from asuna.hands.planner import ModelPlanner
        # Available only to the session's explicit OpenAI image grant. Ordinary
        # tasks and chat still use their existing local-only image routes.
        ports.describe_remote_vision = ModelPlanner(image_gateway, supports_images=True,
            timeout_s=min(45, settings.hands.planner_timeout_s), text_evidence=ports.screen_text,
            grounded_description=True).describe
    service = HandsService(
        journal=HandsJournal(HandsRepo(db), FieldCrypto(document_key), owner_id=settings.identity.owner_id),
        policy=HandsPolicy(protected_roots=roots, stop_hotkey=settings.hands.stop_hotkey),
        settings=settings.hands, ports=ports, owner_id=settings.identity.owner_id,
        reservations=reservations, planner=planner,
    )
    downloads = str(settings.hands.downloads_dir) if settings.hands.downloads_dir else None
    capability = HandsCapability(service, workspaces=settings.hands.workspaces, downloads_dir=downloads)
    return service, capability
