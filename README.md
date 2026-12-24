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

## Freno de gastos

Un solo tope para todo lo que cobra: el modelo de lenguaje y la voz de Fish Audio. Se
pone en `.env`, en pesos, y se cambia reiniciando Shoko:

```bash
ASUNA_BUDGET__MONTHLY_LIMIT_MXN=2000   # unos 100 USD
```

- **Al llegar se detiene sola.** No sale ninguna llamada más, ni del modelo ni de la voz,
  hasta el día 1. Lo que no usa la nube (recordatorios, notas guardadas) sigue igual.
- **Avisa antes**, una vez, al pasar del 80 % (`ASUNA_BUDGET__WARN_RATIO`).
- **No se queda muda:** explica por qué dejó de contestar y cuándo vuelve. Los textos son
  fijos y están en `core/limit_notices.py`, para llevarlos ya grabados donde hable.
- **Un error no se acaba el mes en un día:** hay un tope diario, la décima parte del
  mensual si no pones `ASUNA_BUDGET__DAILY_LIMIT_MXN`.
- `asuna gastos` enseña cuánto va y cuánto fue de voz.

La voz se cuenta antes de enviarla, así que nunca pasa del tope. Lo que cuesta una
respuesta del modelo no se sabe hasta que termina: la última puede pasarse por lo que
cueste ella sola, normalmente centavos. Una llamada cortada a medias se cuenta de más, porque el
proveedor puede cobrarla.

Cada instalación cuenta solo lo suyo, y la voz que la app del iPhone pide con su propia
clave no pasa por aquí. Por eso conviene poner también un tope en cada proveedor, que
vale para todos los equipos a la vez:

- El modelo: el límite de gasto de tu cuenta, con la recarga automática apagada. En
  Claude está [aquí](https://platform.claude.com/spending/spend-limits).
- Fish Audio: el límite de gasto de la clave, al crearla o editarla.

Las tarifas están en `config/defaults.yaml`, con su fuente y su fecha. Si un proveedor
cambia de precio, se corrige ahí. Un modelo sin tarifa no se usa.

## Estructura

| Ruta | Contenido |
|---|---|
| `src/asuna/` | Paquete Python |
| `tests/` | Pruebas (algunas dependen de archivos omitidos y pueden fallar) |
| `packaging/` | Empaquetado para Windows |
