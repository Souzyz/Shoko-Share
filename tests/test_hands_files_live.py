"""Papelera REAL de Windows para la ruta de archivos de Manos (doble candado).

Solo se envían a la papelera archivos y carpetas que la propia prueba crea en
`tmp_path`, con nombres reconocibles («shoko-manos-prueba-…»). Nada se borra
para siempre y la papelera nunca se vacía: los elementos de prueba quedan en
ella para que el usuario los revise o los elimine.

    $env:SHOKO_HANDS_LIVE='1'
    python -m pytest -m hands_live tests/test_hands_files_live.py
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path

import pytest

from asuna.hands.files import WorkspaceFiles
from asuna.hands.models import HandsError
from asuna.hands.windows import fileops

pytestmark = [
    pytest.mark.hands_live,
    pytest.mark.skipif(os.name != "nt", reason="solo Windows"),
    pytest.mark.skipif(os.environ.get("SHOKO_HANDS_LIVE") != "1",
                       reason="doble candado: -m hands_live + SHOKO_HANDS_LIVE=1"),
]

_FSCTL_SET_SPARSE = 0x000900C4


@pytest.fixture
async def files():
    adapter = WorkspaceFiles()
    yield adapter
    await adapter.close()


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


def _bin_items(path: Path) -> int:
    return fileops.query_recycle_bin(str(path)[:3])[1]


async def test_recycle_a_file_for_real(files, ws):
    target = ws / "shoko-manos-prueba-archivo.txt"
    target.write_bytes(b"Prueba de Manos de Shoko: se puede eliminar.\n")
    identity = (await files.stat(str(ws), target.name)).file_id
    before = _bin_items(ws)
    entry = await files.trash(str(ws), target.name)
    assert not target.exists()
    assert _bin_items(ws) > before
    assert (entry.is_dir, entry.size, entry.file_id, entry.rel) == (False, 45, identity, target.name)


async def test_recycle_a_folder_for_real(files, ws):
    folder = ws / "shoko-manos-prueba-carpeta"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"a" * 10)
    (folder / "sub" / "b.txt").write_bytes(b"b" * 20)
    before = _bin_items(ws)
    entry = await files.trash(str(ws), folder.name)
    assert not folder.exists()
    assert _bin_items(ws) > before
    assert (entry.is_dir, entry.size) == (True, 30)


async def test_oversized_sparse_file_is_refused(files, ws):
    """300 MiB lógicos sin ocupar disco: Windows podría borrarlo para siempre,
    así que se pide decisión del usuario y no se toca."""
    import msvcrt  # solo Windows: se importa aquí para que la colección no falle en WSL

    target = ws / "shoko-manos-prueba-grande.bin"
    with open(target, "wb") as stream:
        handle = msvcrt.get_osfhandle(stream.fileno())
        returned = ctypes.c_uint32(0)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.DeviceIoControl.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                             ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                             ctypes.c_void_p)
        kernel32.DeviceIoControl.restype = ctypes.c_int
        assert kernel32.DeviceIoControl(handle, _FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None)
        stream.truncate(300 * 1024 * 1024)
    assert os.stat(target).st_file_attributes & 0x200  # FILE_ATTRIBUTE_SPARSE_FILE
    before = _bin_items(ws)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), target.name)
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "oversized")
    assert info.value.attempted is False
    assert target.exists() and _bin_items(ws) == before
    os.remove(target)  # archivo propio, creado por la prueba (no es un borrado de datos del usuario)


async def test_recycle_leaves_connected_files_alone(files, ws):
    """Regresión (alta): el shell aplicaba la «conexión de archivos» y, al
    mandar `x.html` a la papelera, se llevaba también `x_files\\` (sin medir
    ni validar). Ahora solo se va lo pedido, en ambos sentidos."""
    html = ws / "shoko-manos-prueba-informe.html"
    html.write_bytes(b"<html>Prueba de Manos de Shoko: se puede eliminar.</html>\n")
    companion = ws / "shoko-manos-prueba-informe_files"
    companion.mkdir()
    (companion / "estilo.css").write_bytes(b"body{}\n")
    before = _bin_items(ws)
    entry = await files.trash(str(ws), html.name)
    assert not html.exists() and _bin_items(ws) > before
    assert (entry.is_dir, entry.rel) == (False, html.name)
    assert (companion / "estilo.css").read_bytes() == b"body{}\n"  # el compañero no se tocó
    other = ws / "shoko-manos-prueba-otro.html"
    other.write_bytes(b"<html>otro</html>\n")
    other_files = ws / "shoko-manos-prueba-otro_files"
    other_files.mkdir()
    (other_files / "x.css").write_bytes(b"x")
    before = _bin_items(ws)
    folder_entry = await files.trash(str(ws), other_files.name)
    assert not other_files.exists() and _bin_items(ws) > before
    assert (folder_entry.is_dir, folder_entry.size) == (True, 1)
    assert other.read_bytes() == b"<html>otro</html>\n"  # la carpeta no arrastró su .html


def test_bin_capacity_is_estimated_for_the_test_drive(tmp_path):
    """Solo lectura: en la unidad de pruebas la capacidad se puede estimar
    (con o sin `MaxCapacity` en el registro) y no es mayor que el volumen."""
    root = str(tmp_path)[:3]
    volume = fileops.volume_bytes(root)
    capacity = fileops.effective_bin_capacity(fileops.recycle_settings(root), volume)
    assert volume and capacity is not None and 0 < capacity <= volume


async def test_limit_is_enforced_for_folders(files, ws, monkeypatch):
    folder = ws / "shoko-manos-prueba-limite"
    folder.mkdir()
    (folder / "a.bin").write_bytes(b"x" * 64)
    monkeypatch.setattr(fileops, "RECYCLE_MAX_BYTES", 32)
    before = _bin_items(ws)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), folder.name)
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "oversized")
    assert (folder / "a.bin").exists() and _bin_items(ws) == before
