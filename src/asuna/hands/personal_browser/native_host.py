"""Host nativo de la extensión: stdio ↔ socket autenticado de loopback.

Un solo cliente por host. EOF del cliente libera el debugger de la pestaña;
EOF de Opera termina el host. Nunca guarda páginas, cookies ni mensajes.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading

from .protocol import packet, read_message, state_path
from .popup_host import PopupHost


def main() -> int:
    # Windows abre stdin/stdout en texto salvo que se indique lo contrario.
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    manifest = json.loads((Path(__file__).parents[4] /
                           "integrations/shoko_browser/manifest.json").read_text("utf-8"))
    import base64
    import hashlib
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    extension_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
    if len(sys.argv) < 2 or sys.argv[1] != f"chrome-extension://{extension_id}/":
        return 2
    token = secrets.token_hex(32)
    state = state_path()
    state.parent.mkdir(parents=True, exist_ok=True)
    output_lock, client_lock = threading.Lock(), threading.Lock()
    client = [None]
    client_id = [None]
    slots = threading.BoundedSemaphore(8)
    live = threading.Event()
    live.set()

    def send(value):
        with output_lock:
            sys.stdout.buffer.write(packet(value, 1024 * 1024))
            sys.stdout.buffer.flush()

    def send_client(message):
        with client_lock:
            target = client[0]
            if target is not None and message.get("bridge") == client_id[0]:
                try:
                    target.sendall(packet(message))
                except OSError:
                    with contextlib.suppress(OSError):
                        target.shutdown(socket.SHUT_RDWR)

    popups = PopupHost(send, send_client)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    server.settimeout(1)
    temp = state.with_name(f"connection-{token[:12]}.tmp")
    temp.write_text(json.dumps({"version": 1, "port": server.getsockname()[1], "token": token}), "utf-8")
    os.replace(temp, state)

    def handle(conn):
        # Authentication has a short deadline; an untrusted local client
        # cannot leave this acceptor waiting indefinitely.
        conn.settimeout(2)
        stream = conn.makefile("rb", buffering=0)
        try:
            hello = read_message(stream)
            if not hmac.compare_digest(str(hello.get("token", "")), token):
                return
            if hello.get("probe") is True:
                conn.sendall(packet({"ready": True}))
                return
            identity = secrets.token_hex(16)
            with client_lock:
                if client[0] is not None:
                    conn.sendall(packet({"ready": False}))
                    return
                client[0] = conn
                client_id[0] = identity
            conn.sendall(packet({"ready": True}))
            conn.settimeout(None)
            while live.is_set():
                message = read_message(stream)
                message["bridge"] = identity
                popups.policy(identity, message.get("submitPolicy", {}))
                if message.get("method") == "Manos.popupsStart":
                    popups.start(message)
                elif message.get("method") == "Manos.release":
                    popups.release(identity, message)
                else:
                    send(message)
        except (OSError, EOFError, ValueError):
            pass
        finally:
            with client_lock:
                if client[0] is conn:
                    with contextlib.suppress(OSError, ValueError):
                        popups.release(identity, {"method": "Manos.release", "params": {}, "bridge": identity})
                    client[0] = None
                    client_id[0] = None
            stream.close()
            conn.close()
            slots.release()

    def accept():
        while live.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True, name="ShokoBrowserBridge").start()
    try:
        send({"method": "Manos.ready"})
        while True:
            message = read_message(sys.stdin.buffer)
            if not popups.feed(message):
                send_client(message)
    except (OSError, EOFError, ValueError):
        return 0
    finally:
        live.clear()
        server.close()
        popups.close()
        with client_lock:
            if client[0] is not None:
                with contextlib.suppress(OSError):
                    client[0].shutdown(socket.SHUT_RDWR)
                client[0].close()
        with contextlib.suppress(OSError, ValueError):
            if json.loads(state.read_text("utf-8")).get("token") == token:
                state.unlink()


if __name__ == "__main__":
    raise SystemExit(main())
