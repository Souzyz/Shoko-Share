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

## La app del iPhone

`asuna glasses serve` atiende a la app: platicar con Shoko, ver y corregir lo que
recuerda, y preguntarle por una foto del iPhone o de las gafas. Todo va en la misma
plática, la de `ASUNA_GLASSES__SESSION_ID`. Desde el teléfono no hay Manos ni
recordatorios: si se le pide uno, Shoko dice que no quedó guardado.

1. `asuna glasses token` imprime una clave. Ponla en `.env` como
   `ASUNA_GLASSES__TOKEN` y en el iPhone.
2. `asuna glasses serve` escucha en `127.0.0.1:8787`, sin cifrar.
3. En la Raspberry, `tailscale serve --bg 8787` lo publica con HTTPS solo para
   tus propios dispositivos.

Sin clave maestra (`ASUNA_MASTER_KEY`) el chat funciona, pero sin recuerdos.
`GET /v1/gafas/estado` dice qué hay: `photos`, `chat` y `memories`.

### Platicar

```bash
curl https://TU-RASPBERRY.ts.net/v1/shoko/mensajes \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" \
  -d '{"message_id":"<UUID nuevo>","text":"recuerda que me gusta el té"}'
```

La respuesta trae `status`, `text` y `mood`. Con `"spoken": true` Shoko contesta corto y
sin Markdown, porque se va a leer en voz alta. Si quiere recordar algo llega aparte, en
`proposal`, y no se guarda hasta mandar `{"id", "version", "accept"}` a
`/v1/shoko/propuestas`. Un dato muy personal contesta `confirmar` con otra propuesta, que
pide un segundo sí. `"suggest_memory": false` evita que Shoko proponga por su cuenta.

### Lo que recuerda

| Ruta | Qué hace |
|---|---|
| `GET /v1/shoko/recuerdos` | La lista. Los privados llegan con `text` vacío (`null`) |
| `POST /v1/shoko/recuerdos/ver` | Enseña uno privado |
| `POST /v1/shoko/recuerdos/corregir` | Cambia el texto por el de `text` |
| `POST /v1/shoko/recuerdos/olvidar` | Lo borra |

Las tres últimas reciben el `id` y la `version` de la lista. Ver y corregir contestan
`confirmar` si hace falta repetir la petición con `"sure": true`.

### Fotos

Una foto solo se conversa: no puede crear recuerdos y no se guarda.

```bash
curl https://TU-RASPBERRY.ts.net/v1/gafas/capturas \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" \
  -d '{"capture_id":"<UUID nuevo>","mode":"preguntar","question":"¿Qué planta es?","photo":"<JPEG en base64>"}'
```

`mode` es `describir`, `leer` o `preguntar` (el único que lleva `question`). La
respuesta siempre trae `status` y `text`, también cuando algo falla. Cuando sale
bien trae además `mood`, el ánimo de Shoko: `{"mode": "entusiasmo", "level": 1}`.
Con `"follow_up": true` en la petición, Shoko puede terminar con una pregunta de sí
o no, que llega aparte en `follow_up`; el «sí» se manda como otra captura con la misma
foto. Reintentar con el mismo `capture_id` o `message_id` devuelve la misma respuesta sin volver a
cobrarla.

`/v1/gafas/preguntas` contesta sobre lo que ya se vio, sin foto nueva: recibe
`question_id`, `question` y `memories`, una lista de `{"when", "text"}` de lo más nuevo
a lo más viejo. Si la respuesta sale de una de ellas, `memory` dice cuál, contando desde
0. Una captura en modo `preguntar` también puede llevar `memories`.

**Con otro proveedor** (por ejemplo, un adaptador de Anthropic): basta con que
declare `supports_images = True` y convierta `ChatMessage.images` al formato de
su API. Son textos en base64; `image_media_type` (en `llm/models.py`) dice si
cada uno es JPEG o PNG.

## Estructura

| Ruta | Contenido |
|---|---|
| `src/asuna/` | Paquete Python |
| `tests/` | Pruebas (algunas dependen de archivos omitidos y pueden fallar) |
| `packaging/` | Empaquetado para Windows |
