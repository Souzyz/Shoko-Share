# tests/ — suite automatizada

`pytest` (sin argumentos) ejecuta esta carpeta (`testpaths = ["tests"]`) con los marcadores de
smoke excluidos (`addopts` en `pyproject.toml`). No requiere red, credenciales ni servicios reales.

Recuento vigente de lo que pytest detecta y selecciona en tu checkout:

```bash
python -m pytest --collect-only -q | tail -3                 # selección por defecto
python -m pytest --collect-only -q -o addopts="" | tail -3   # todo lo detectable, sin filtro
```

## Entorno necesario para colectar toda la suite

`pip install -e '.[dev]'` **no basta**: sin los extras siguientes, la colección falla y `pytest`
se interrumpe (`Interrupted: N errors during collection`) antes de ejecutar ninguna prueba.

| Falta | Módulos afectados | Solución (sin cambiar pins) |
|---|---|---|
| Pillow (llega con el extra `pdf-ocr`; no está declarado en `dev`) | `test_hands_browser_vision`, `test_hands_continuity`, `test_hands_local_vision`, `test_hands_revision_wait`, `test_hands_understanding`, `test_hands_visual_evidence`, `test_hands_visual_status` | `pip install -e '.[dev,pdf-ocr]'` |
| `mcp` (extra `notion`) | `test_notion_client` | `pip install -e '.[dev,notion]'` |
| Bibliotecas de sistema de Qt en Linux (`libEGL.so.1`, `libpulse.so.0`) | `test_voice_audio`, `test_voice_avatar`, `test_voice_latency_desktop` y cualquier import de `PySide6.QtGui` | p. ej. `apt-get install libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3 libpulse0` |

Instalación completa usada para la línea base: `pip install -e '.[dev,agenda,notion,pdf-ocr,voice]'`.
`conftest.py` fija `QT_QPA_PLATFORM=offscreen` antes de crear cualquier `QApplication`.

## Convenciones que la estructura plana necesita

- No hay `tests/__init__.py`. Con el modo de importación por defecto de pytest (`prepend`), los
  nombres base deben ser **únicos** y los ayudantes se importan por nombre (`from hands_fakes import ...`,
  `from conftest import ...`). Por eso los ayudantes viven junto a los tests.
- 71 módulos de prueba localizan el repo con `Path(__file__).resolve().parents[N]` (o `.parent.parent`) y leen
  `pyproject.toml`, `docs/`, `packaging/`, `integrations/` o `qa/` por ruta. Mover un test de carpeta cambia ese cálculo.
- 39 módulos de prueba cargan o ejecutan scripts de [`qa/`](../qa/README.md) por ruta. Ver ese índice antes de mover nada.
- `test_desktop_smoke_guards.py` custodia por nombre los archivos de smoke de Desktop
  (`pytestmark = pytest.mark.desktop_smoke` y un candado por prueba).
- Los documentos de `docs/` citan rutas `tests/test_*.py` como evidencia fechada.

## Ayudantes (no son pruebas)

| Archivo | Uso |
|---|---|
| `conftest.py` | Aísla `ASUNA_*` y el estado de logging entre pruebas; Qt offscreen. |
| `hands_fakes.py` | Dobles de Manos compartidos por las pruebas `test_hands_*`. |
| `smoke_desktop_util.py` | Doble candado y utilidades de los smokes de Desktop. |
| `_proposal_reservations_audit.py` | Auditoría de reservas de propuestas (`test_proposal_reservations_audit`, `test_memoria_m2d3_invalidacion`). |
| `browser_extension_contract.cjs` | Contrato de la extensión de navegador; `test_hands_browser_tabs` lo ejecuta con `node --test` y se omite si `node` no está instalado. |
| `golden/` | Referencias doradas de contexto (`test_contexto_procedencia`; también las usa `qa/contraprueba_reauditoria.py`). |

## Familias por prefijo

| Prefijo | Ámbito |
|---|---|
| `test_hands_*` | Manos: control de escritorio, navegador, archivos y visión (buena parte presupone Windows). |
| `test_desktop_*` | Interfaz Desktop PySide6 (shell, vistas, binders, controladores, empaquetado, smokes). |
| `test_memoria_m*` | Memoria por hitos (M1, M2C, M2D, M2D2, M2D3, M2E). |
| `test_memory_*`, `test_memories_repo` | Dominio, servicios, enlaces, olvido y recuperación de memoria. |
| `test_voice_*`, `test_speech_flow`, `test_openai_speech_stream` | Voz: STT, TTS, latencia, interrupción. |
| `test_persona_*`, `test_rubrica_*`, `test_informe_persona`, `test_reanalisis_persona` | Persona y su evaluación. |
| `test_selector_*` | Selector de fecha y hora. |
| `test_avatar_*`, `test_presence_*` | Avatar y presencia. |
| `test_web_*`, `test_brightspace_*`, `test_notion_*`, `test_pdf_*`, `test_study_*` | Web pública, agenda, Notion, PDF, mesa de estudio. |
| `test_cli_*`, `test_conversation*`, `test_reminder*`, `test_scheduler` | CLI, conversación, recordatorios. |
| `test_soak_*`, `test_paginacion_*`, `test_benchmark_paginacion` | Soak y paginación (cargan `qa/soak_desktop.py`). |
| Resto (`test_config*`, `test_crypto`, `test_storage_db`, `test_llm_*`, …) | Núcleo: configuración, seguridad, almacenamiento, gateway LLM. |

## Límites al ejecutar en Linux

Manos existe solo en Windows y parte de su cobertura no lleva un `skipif` para otros sistemas, así que en
Linux varias pruebas de `test_hands_*` **fallan en lugar de omitirse**. Lo comprobado:

- `test_hands_visual_status.py` pide la fuente `C:/Windows/Fonts/segoeui.ttf` a Pillow
  (`OSError: cannot open resource`); afecta también a `test_hands_visual_evidence.py`. Causa directa.
- El código de Manos usa semántica de rutas de Windows: `src/asuna/hands/intent.py` (`_ABS_PATH`) solo
  reconoce `X:\...` y `policy.py`/`files.py` trabajan con `ntpath`. Muchas pruebas de Manos reciben rutas POSIX
  de `tmp_path`. Es la sospecha principal de los demás fallos de Manos en Linux, **pero no está confirmada**:
  parchear solo el regex de `intent.py` en memoria arregló 2 de 52, así que la dependencia es más profunda y
  cada grupo necesita su propio diagnóstico (mejor en Windows).

Una suite que pasa en Linux tampoco verifica el escritorio Windows, el micrófono, el modelo local, el avatar
Unity ni integraciones con cuentas reales.

## Pruebas reales o manuales (excluidas por defecto)

Se seleccionan solo con `-m <marcador>` y un candado explícito; el resto de la suite las ignora.

| Marcador | Archivos | Activación |
|---|---|---|
| `manual_smoke` | `test_openai_smoke.py`, `test_toast_smoke.py` | `ASUNA_SMOKE_OPENAI=1` (+ `ASUNA_LLM__API_KEY`); `ASUNA_SMOKE_TOAST=1` (Windows) |
| `local_smoke` | `test_local_smoke.py` | `ASUNA_SMOKE_LOCAL=1` (Ollama real) |
| `desktop_smoke` | `test_desktop_exe_smoke.py`, `test_desktop_flows_smoke.py`, `test_desktop_autostart_smoke.py` | `-m desktop_smoke` + `ASUNA_SMOKE_CONFIRM=1` (ver `docs/desktop_smokes.md`) |
| `hands_live` | `test_hands_terminal.py`, `test_hands_cdp_live.py`, `test_hands_windows_live.py`, `test_hands_frames_live.py`, `test_hands_files_live.py` | `-m hands_live` + `SHOKO_HANDS_LIVE=1`; solo Windows |
| `hardware_smoke` | (ninguno usa hoy el marcador) | Raspberry física; ver `docs/hardware_smoke.md` |

Además, algunas pruebas normales llevan `skipif(os.name != "nt")` (p. ej. `test_hands_pixel`,
`test_hands_local_vision`, `test_hands_tasks`, `test_local_note_exports`): en Linux se **omiten**, no se
verifican.

No lances los marcadores anteriores contra tu escritorio, navegador, micrófono o cuentas sin leer antes
el archivo correspondiente.
