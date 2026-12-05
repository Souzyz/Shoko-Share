# Shoko (ASUNA)

Asistente personal de escritorio en Python 3.12 + PySide6. `asuna` es el nombre
técnico del paquete. Esta es una copia de demostración: se omitieron la
persona real, la documentación interna, las integraciones con cuentas y los
scripts de QA de escritorio. La persona incluida es un ejemplo genérico.

## Instalación

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
export QT_QPA_PLATFORM=offscreen
.venv/bin/python -m pytest tests/test_context_assembler.py -q
```

Copia `.env.example` a `.env` y pon tus propias claves si quieres usar
proveedores externos. `data/` y `.env` nunca se versionan.

## Estructura

| Ruta | Contenido |
|---|---|
| `src/asuna/` | Paquete Python |
| `tests/` | Pruebas (algunas dependen de archivos omitidos y pueden fallar) |
| `packaging/` | Empaquetado para Windows |
