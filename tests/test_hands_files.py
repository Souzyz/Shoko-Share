"""Ruta de archivos de Manos: validación pura (todas las plataformas) y
efectos nativos de Windows confinados a `tmp_path`.

Ninguna prueba de esta suite toca la papelera real: las de `trash` sustituyen
la llamada al shell por una que falla la prueba si llegara a ejecutarse.
"""

from __future__ import annotations

import asyncio
import ctypes
import dataclasses
import hashlib
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from asuna.hands import files as files_mod
from asuna.hands.files import (
    Listing,
    WorkspaceEntry,
    WorkspaceFiles,
    decode_text,
    encode_like,
    is_reserved_name,
    validate_rel,
    validate_root,
)
from asuna.hands.models import ERROR_CODES, HandsError
from asuna.hands.ports import FileEntry, FileMove, FilesPort, FileWrite
from asuna.hands.windows import fileops

windows_only = pytest.mark.skipif(os.name != "nt", reason="solo Windows; otras plataformas fallan cerrado")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- Validación pura de rutas relativas -------------------------------------------

REL_OK = [
    ("", ()),
    ("a.txt", ("a.txt",)),
    ("a/b/c.txt", ("a", "b", "c.txt")),
    ("a\\b\\c.txt", ("a", "b", "c.txt")),
    ("mixto\\sep/x.md", ("mixto", "sep", "x.md")),
    ("carpeta/", ("carpeta",)),
    ("carpeta\\", ("carpeta",)),
    (".gitignore", (".gitignore",)),
    ("..a", ("..a",)),
    ("a..b", ("a..b",)),
    ("CONFIG.sys", ("CONFIG.sys",)),
    ("console.log", ("console.log",)),
    ("COM10.txt", ("COM10.txt",)),
    ("LPT.txt", ("LPT.txt",)),
    ("~/x", ("~", "x")),
    (" inicio.txt", (" inicio.txt",)),
    ("canción 🎵.txt", ("canción 🎵.txt",)),
    ("ñandú/ü é.md", ("ñandú", "ü é.md")),
    ("x" * 255, ("x" * 255,)),
    ("😀" * 127, ("😀" * 127,)),
]

REL_BAD = [
    ("/abs", "out_of_scope"),
    ("\\abs", "out_of_scope"),
    ("/", "out_of_scope"),
    ("C:/x", "out_of_scope"),
    ("c:x", "out_of_scope"),
    ("C:", "out_of_scope"),
    ("\\\\servidor\\recurso\\x", "out_of_scope"),
    ("//servidor/recurso", "out_of_scope"),
    ("..", "out_of_scope"),
    ("../x", "out_of_scope"),
    ("a/../../x", "out_of_scope"),
    ("a/..", "out_of_scope"),
    ("a\\..\\..\\b", "out_of_scope"),
    (".", "out_of_scope"),
    ("./a", "out_of_scope"),
    ("a//b", "invalid_args"),
    ("a.txt:secreto", "invalid_args"),
    ("a.txt::$DATA", "invalid_args"),
    ("a\x00b", "invalid_args"),
    ("a\nb", "invalid_args"),
    ("a\tb", "invalid_args"),
    ("a\x7fb", "invalid_args"),
    ("CON", "invalid_args"),
    ("con.txt", "invalid_args"),
    ("NUL .md", "invalid_args"),
    ("dir/aux.tar.gz", "invalid_args"),
    ("COM1", "invalid_args"),
    ("lpt9.log", "invalid_args"),
    ("COM¹", "invalid_args"),
    ("lpt³.txt", "invalid_args"),
    ("CONIN$", "invalid_args"),
    ("conout$.x", "invalid_args"),
    ("prn", "invalid_args"),
    ("final.", "invalid_args"),
    ("final ", "invalid_args"),
    ("dir./x", "invalid_args"),
    ("x" * 256, "invalid_args"),
    ("😀" * 128, "invalid_args"),
    ("a<b", "invalid_args"),
    ("a>b", "invalid_args"),
    ('a"b', "invalid_args"),
    ("a|b", "invalid_args"),
    ("a?b", "invalid_args"),
    ("a*b", "invalid_args"),
    ("a\u202eb.txt", "invalid_args"),
    ("a/" * 2100, "invalid_args"),
    (123, "invalid_args"),
    (None, "invalid_args"),
]


@pytest.mark.parametrize(("rel", "expected"), REL_OK)
def test_validate_rel_accepts(rel, expected):
    assert validate_rel(rel) == expected


@pytest.mark.parametrize(("rel", "code"), REL_BAD)
def test_validate_rel_rejects(rel, code):
    with pytest.raises(HandsError) as info:
        validate_rel(rel)
    assert info.value.code == code
    assert info.value.attempted is False


def test_validation_table_is_large_enough():
    assert len(REL_OK) + len(REL_BAD) >= 40


@pytest.mark.parametrize(("root", "expected"), [
    ("C:\\Users\\max\\proyecto", "C:\\Users\\max\\proyecto"),
    ("c:/Users/usuario/proyecto/", "C:\\Users\\max\\proyecto"),
    ("D:\\datos", "D:\\datos"),
])
def test_validate_root_accepts(root, expected):
    assert validate_root(root) == expected


@pytest.mark.parametrize(("root", "code"), [
    ("C:\\", "out_of_scope"),
    ("C:/", "out_of_scope"),
    ("\\\\servidor\\recurso\\x", "out_of_scope"),
    ("\\\\?\\C:\\x", "out_of_scope"),
    ("\\\\.\\C:\\x", "out_of_scope"),
    ("C:", "invalid_args"),
    ("C:x", "invalid_args"),
    ("relativa\\x", "invalid_args"),
    ("/home/max", "invalid_args"),
    ("C:\\a\\..\\b", "invalid_args"),
    ("C:\\a\\.\\b", "invalid_args"),
    ("C:\\a\\\\b", "invalid_args"),
    ("C:\\con", "invalid_args"),
    ("C:\\a:b", "invalid_args"),
    ("C:\\a\nb", "invalid_args"),
    ("C:\\fin.", "invalid_args"),
    ("", "invalid_args"),
    (None, "invalid_args"),
])
def test_validate_root_rejects(root, code):
    with pytest.raises(HandsError) as info:
        validate_root(root)
    assert info.value.code == code


def test_reserved_names():
    for name in ("CON", "con.txt", "Aux.tar.gz", "NUL .x", "COM0", "com9", "COM²", "LPT³.doc", "CONOUT$"):
        assert is_reserved_name(name), name
    for name in ("CONFIG", "COM10", "LPTX", "nula.txt", "console"):
        assert not is_reserved_name(name), name


def test_decode_text_variants():
    assert decode_text("hola ñ".encode(), complete=True) == "hola ñ"
    assert decode_text(b"\xef\xbb\xbfhola", complete=True) == "hola"
    assert decode_text(b"\xff\xfe" + "hola".encode("utf-16-le"), complete=True) == "hola"
    assert decode_text(b"\xfe\xff" + "hola".encode("utf-16-be"), complete=True) == "hola"
    # Corte a mitad de un carácter: se descarta solo si el contenido está truncado.
    assert decode_text("añ".encode()[:2], complete=False) == "a"
    for bad, reason in ((b"a\x00b", "binary"), (b"caf\xe9", "encoding"), (b"\xff\xfe\x00\x00x", "encoding")):
        with pytest.raises(HandsError) as info:
            decode_text(bad, complete=True)
        assert (info.value.code, info.value.detail["reason"]) == ("unsupported", reason)


def test_encode_like_keeps_bom_and_codec():
    assert encode_like("x", b"") == b"x"
    assert encode_like("x", b"\xef\xbb\xbfold") == b"\xef\xbb\xbfx"
    assert encode_like("x", b"\xff\xfe") == b"\xff\xfex\x00"
    with pytest.raises(HandsError) as info:
        encode_like("\udcff", b"")
    assert info.value.code == "invalid_args"


def test_adapter_satisfies_port_and_starts_nothing():
    adapter = WorkspaceFiles(protected_roots=("C:\\Users\\max\\AppData\\Roaming\\Shoko",))
    assert isinstance(adapter, FilesPort)
    assert adapter._executor is None
    assert "Shoko" not in repr(adapter)


def test_result_reprs_hide_paths_and_names():
    entry = WorkspaceEntry(rel="secreto/nombre.txt", name="nombre.txt", is_dir=False, size=3, mtime=0.0,
                           file_id="0" * 16 + ":" + "0" * 32, reparse=False)
    move = FileMove(src_rel="secreto/a", dst_rel="secreto/b", file_id="x", size=1)
    write = FileWrite(rel="secreto/c", sha256="0" * 64, size=1, created=True)
    for value in (entry, move, write, Listing([entry], truncated=True)):
        assert "secreto" not in repr(value)
        assert "nombre" not in repr(value)
    assert isinstance(entry, FileEntry)


def test_native_error_mapping():
    for err, code in ((2, "not_found"), (3, "not_found"), (17, "unsupported"), (80, "collision"),
                      (183, "collision"), (32, "io_error"), (1235, "stopped"), (99999, "io_error")):
        exc = fileops._fail("prueba", err, attempted=False)
        assert (exc.code, exc.detail["winerror"], exc.attempted) == (code, err, False)


def test_error_codes_are_closed():
    """Todo código que emite la ruta de archivos pertenece al vocabulario común."""
    assert set(fileops._WIN_CODES.values()) <= ERROR_CODES
    sources = Path(fileops.__file__).read_text(encoding="utf-8") + Path(files_mod.__file__).read_text(encoding="utf-8")
    codes = set(re.findall(r'HandsError\(\s*"([a-z_]+)"', sources))
    assert codes and codes <= ERROR_CODES


@pytest.mark.skipif(os.name == "nt", reason="comprueba el fallo cerrado fuera de Windows")
async def test_other_platforms_fail_closed():
    adapter = WorkspaceFiles()
    with pytest.raises(HandsError) as info:
        await adapter.list_dir("C:\\Users\\max\\proyecto")
    assert info.value.code == "unavailable_platform"
    with pytest.raises(HandsError) as info:
        with fileops.held_chain("C:\\Users\\max", ()):
            pass
    assert info.value.code == "unavailable_platform"
    await adapter.close()


async def test_closed_adapter_refuses_and_close_is_idempotent():
    adapter = WorkspaceFiles()
    await adapter.close()
    await adapter.close()
    with pytest.raises(HandsError) as info:
        await adapter.stat("C:\\Users\\max\\proyecto", "a.txt")
    assert info.value.code == "stopped"


# --- Efectos nativos (Windows, solo tmp_path) -------------------------------------------


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


@pytest.fixture
async def files():
    adapter = WorkspaceFiles()
    yield adapter
    await adapter.close()


@pytest.fixture
def no_real_bin(monkeypatch):
    """La suite normal nunca llega al shell ni a la papelera real."""

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("la suite normal no debe tocar la papelera real")

    monkeypatch.setattr(fileops, "_shell_delete", _forbidden)
    monkeypatch.setattr(fileops, "query_recycle_bin", lambda _root: (0, 0))
    monkeypatch.setattr(fileops, "recycle_settings", lambda _root: dict(_NO_BIN_SETTINGS))
    monkeypatch.setattr(fileops, "volume_bytes", lambda _root: 1 << 40)


_NO_BIN_SETTINGS = {"nuke_on_delete": None, "max_capacity_mb": None, "no_recycle_files": None,
                    "policy_percent": None}


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


@pytest.fixture
def outside(tmp_path: Path):
    """Carpeta FUERA del espacio con un secreto; los junctions apuntan aquí."""
    folder = tmp_path / "fuera"
    folder.mkdir()
    (folder / "secreto.txt").write_bytes(b"aguja secreta\n")
    links: list[Path] = []

    def make(link: Path) -> Path:
        _junction(link, folder)
        links.append(link)
        return link

    yield make
    for link in links:
        if os.path.lexists(link):
            os.rmdir(link)  # quita solo el junction, nunca su destino
    assert (folder / "secreto.txt").read_bytes() == b"aguja secreta\n"


def _no_leak(exc: HandsError, *fragments: str) -> None:
    text = f"{exc} {exc.detail!r}"
    for fragment in fragments:
        assert fragment not in text


@windows_only
async def test_write_read_list_stat_roundtrip(files, ws):
    root = str(ws)
    assert await files.mkdir(root, "notas") is True
    written = await files.write_text(root, "notas/día 1.txt", "hola\r\nmundo\n", expected_sha256=None)
    data = (ws / "notas" / "día 1.txt").read_bytes()
    assert data == b"hola\r\nmundo\n"
    assert written.created and written.sha256 == _sha(data) and written.size == len(data)
    assert written.rel == "notas/día 1.txt"
    text, digest, truncated = await files.read_text(root, "notas\\día 1.txt")
    assert (text, digest, truncated) == ("hola\r\nmundo\n", _sha(data), False)
    (ws / "b.txt").write_bytes(b"b")
    (ws / "A.txt").write_bytes(b"a")
    (ws / "zeta").mkdir()
    listing = await files.list_dir(root)
    assert [entry.name for entry in listing] == ["notas", "zeta", "A.txt", "b.txt"]
    assert isinstance(listing, Listing) and listing.truncated is False
    assert all(isinstance(entry, WorkspaceEntry) and entry.listable == entry.is_dir for entry in listing)
    inner = await files.list_dir(root, "notas")
    assert [entry.rel for entry in inner] == ["notas/día 1.txt"]
    entry = await files.stat(root, "notas/día 1.txt")
    assert (entry.size, entry.is_dir, entry.file_id) == (len(data), False, inner[0].file_id)
    assert re.fullmatch(r"[0-9a-f]{16}:[0-9a-f]{32}", entry.file_id)
    root_entry = await files.stat(root, "")
    assert root_entry.is_dir and root_entry.name == "ws"
    short = await files.list_dir(root, max_entries=2)
    assert len(short) == 2 and short.truncated is True


@windows_only
async def test_create_is_exclusive_and_never_overwrites(files, ws):
    (ws / "a.txt").write_bytes(b"original")
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "a.txt", "nuevo", expected_sha256=None)
    assert info.value.code == "collision" and info.value.attempted is False
    assert (ws / "a.txt").read_bytes() == b"original"
    (ws / "carpeta").mkdir()
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "carpeta", "x", expected_sha256=None)
    assert info.value.code == "collision" and info.value.attempted is False
    assert (ws / "carpeta").is_dir()
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "falta/a.txt", "x", expected_sha256=None)
    assert info.value.code == "not_found"


@windows_only
async def test_replace_requires_current_hash(files, ws):
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    before = await files.stat(str(ws), "a.txt")
    result = await files.write_text(str(ws), "a.txt", "dos", expected_sha256=_sha(b"uno").upper())
    assert target.read_bytes() == b"dos"
    assert (result.created, result.previous_sha256, result.sha256) == (False, _sha(b"uno"), _sha(b"dos"))
    after = await files.stat(str(ws), "a.txt")
    assert after.file_id != before.file_id  # es el temporal renombrado encima
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "a.txt", "tres", expected_sha256=_sha(b"uno"))
    assert info.value.code == "collision" and info.value.attempted is False
    assert info.value.detail["observed_sha256"] == _sha(b"dos")
    assert target.read_bytes() == b"dos"
    assert sorted(os.listdir(ws)) == ["a.txt"]  # ningún temporal olvidado
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "nuevo.txt", "x", expected_sha256=_sha(b"x"))
    assert info.value.code == "not_found"
    with pytest.raises(HandsError) as info:
        await files.write_text(str(ws), "a.txt", "x", expected_sha256="no-es-hash")
    assert info.value.code == "invalid_args"


@windows_only
async def test_replace_keeps_encoding_and_hidden_attribute(files, ws):
    utf16 = ws / "u16.txt"
    utf16.write_bytes(b"\xff\xfe" + "viejo".encode("utf-16-le"))
    text, digest, _ = await files.read_text(str(ws), "u16.txt")
    assert text == "viejo"
    await files.write_text(str(ws), "u16.txt", "nuevo ñ", expected_sha256=digest)
    assert utf16.read_bytes() == b"\xff\xfe" + "nuevo ñ".encode("utf-16-le")
    bom = ws / "bom.txt"
    bom.write_bytes(b"\xef\xbb\xbfviejo")
    _, digest, _ = await files.read_text(str(ws), "bom.txt")
    await files.write_text(str(ws), "bom.txt", "nuevo", expected_sha256=digest)
    assert bom.read_bytes() == b"\xef\xbb\xbfnuevo"
    hidden = ws / "oculto.txt"
    hidden.write_bytes(b"a")
    subprocess.run(["attrib", "+h", str(hidden)], check=True, capture_output=True)
    await files.write_text(str(ws), "oculto.txt", "b", expected_sha256=_sha(b"a"))
    assert os.stat(hidden).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN


@windows_only
async def test_replace_refuses_read_only(files, ws):
    target = ws / "ro.txt"
    target.write_bytes(b"a")
    os.chmod(target, stat.S_IREAD)
    try:
        with pytest.raises(HandsError) as info:
            await files.write_text(str(ws), "ro.txt", "b", expected_sha256=_sha(b"a"))
        assert info.value.code == "read_only" and info.value.attempted is False
        assert target.read_bytes() == b"a"
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


@windows_only
def test_replace_blocks_concurrent_writers_until_the_swap(ws):
    """Entre la comprobación de la huella y el reemplazo nadie puede escribir:
    el destino sigue sostenido sin compartir escritura."""
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    root = validate_root(str(ws))
    seen: list[str] = []

    def render(head: bytes) -> bytes:
        try:
            with open(target, "r+b"):
                seen.append("abierto")
        except PermissionError:
            seen.append("bloqueado")
        return b"dos"

    with fileops.held_chain(root, ("a.txt",)) as chain:
        result = fileops.replace_atomic(chain.target, render, _sha(b"uno"))
    assert seen == ["bloqueado"]
    assert target.read_bytes() == b"dos" and result.previous_sha256 == _sha(b"uno")


@windows_only
async def test_read_limits_binary_and_directories(files, ws):
    (ws / "grande.txt").write_bytes("ñ".encode() * 10)
    text, digest, truncated = await files.read_text(str(ws), "grande.txt", max_bytes=5)
    assert truncated is True and text == "ññ"  # el tercer «ñ» quedó cortado
    assert digest == _sha("ñ".encode() * 10)  # la huella es del archivo completo
    (ws / "bin.dat").write_bytes(b"\x89PNG\x00\x00")
    with pytest.raises(HandsError) as info:
        await files.read_text(str(ws), "bin.dat")
    assert (info.value.code, info.value.detail["reason"]) == ("unsupported", "binary")
    (ws / "dir").mkdir()
    with pytest.raises(HandsError) as info:
        await files.read_text(str(ws), "dir")
    assert info.value.code == "unsupported"
    with pytest.raises(HandsError) as info:
        await files.read_text(str(ws), "falta.txt")
    assert info.value.code == "not_found"
    with pytest.raises(HandsError) as info:
        await files.read_text(str(ws), "a.txt", max_bytes=0)
    assert info.value.code == "invalid_args"


@windows_only
async def test_mkdir_creates_parents_inside(files, ws):
    assert await files.mkdir(str(ws), "a/b/c") is True
    assert (ws / "a" / "b" / "c").is_dir()
    assert await files.mkdir(str(ws), "a/b/c") is False
    assert await files.mkdir(str(ws), "") is False
    (ws / "archivo").write_bytes(b"x")
    with pytest.raises(HandsError) as info:
        await files.mkdir(str(ws), "archivo")
    assert info.value.code == "collision"
    with pytest.raises(HandsError) as info:
        await files.mkdir(str(ws), "archivo/sub")
    assert info.value.code == "collision"
    with pytest.raises(HandsError) as info:
        await files.mkdir(str(ws), "../escape")
    assert info.value.code == "out_of_scope"


@windows_only
async def test_move_within_workspace_is_verified(files, ws):
    (ws / "a.txt").write_bytes(b"contenido")
    (ws / "destino").mkdir()
    before = await files.stat(str(ws), "a.txt")
    move = await files.move(str(ws), "a.txt", "destino/b.txt")
    assert (move.src_rel, move.dst_rel, move.file_id, move.size, move.is_dir) == (
        "a.txt", "destino/b.txt", before.file_id, 9, False)
    assert not (ws / "a.txt").exists() and (ws / "destino" / "b.txt").read_bytes() == b"contenido"
    assert await files.verify_move(str(ws), move) == "done"
    (ws / "carpeta" / "sub").mkdir(parents=True)
    (ws / "carpeta" / "sub" / "x.txt").write_bytes(b"x")
    moved = await files.move(str(ws), "carpeta", "destino/carpeta2")
    assert moved.is_dir and (ws / "destino" / "carpeta2" / "sub" / "x.txt").read_bytes() == b"x"
    with pytest.raises(HandsError) as info:
        await files.move(str(ws), "destino/b.txt", "no-existe/b.txt")
    assert info.value.code == "not_found" and info.value.attempted is False


@windows_only
async def test_move_collision_keeps_both(files, ws):
    (ws / "a.txt").write_bytes(b"A")
    (ws / "b.txt").write_bytes(b"B")
    with pytest.raises(HandsError) as info:
        await files.move(str(ws), "a.txt", "b.txt")
    assert info.value.code == "collision" and info.value.attempted is False
    assert (ws / "a.txt").read_bytes() == b"A" and (ws / "b.txt").read_bytes() == b"B"


@windows_only
async def test_move_case_only_rename(files, ws):
    (ws / "readme.md").write_bytes(b"r")
    move = await files.move(str(ws), "readme.md", "README.md")
    assert os.listdir(ws) == ["README.md"]
    assert await files.verify_move(str(ws), move) == "done"


@windows_only
async def test_move_outside_or_into_itself_is_rejected(files, ws, tmp_path):
    (ws / "a.txt").write_bytes(b"a")
    (ws / "dir").mkdir()
    for dst, code in (("../fuera.txt", "out_of_scope"), (str(tmp_path / "fuera.txt"), "out_of_scope"),
                      ("C:/fuera.txt", "out_of_scope"), ("\\\\srv\\x\\a.txt", "out_of_scope"),
                      ("dir/../../a.txt", "out_of_scope"), ("", "invalid_args"), ("a.txt", "invalid_args")):
        with pytest.raises(HandsError) as info:
            await files.move(str(ws), "a.txt", dst)
        assert info.value.code == code, dst
    with pytest.raises(HandsError) as info:
        await files.move(str(ws), "dir", "DIR/sub")
    assert info.value.code == "invalid_args"
    assert (ws / "a.txt").read_bytes() == b"a"
    assert not (tmp_path / "fuera.txt").exists()


@windows_only
def test_move_detects_a_swap_right_before_the_effect(ws):
    """Si el origen se cambia por otro archivo justo antes de moverlo, el
    movimiento se informa como intentado y NO comprobado."""
    (ws / "a.txt").write_bytes(b"original")
    root = validate_root(str(ws))

    class Swap(fileops.StopToken):
        def check(self, *, attempted: bool = False) -> None:
            os.rename(ws / "a.txt", ws / "a-original.txt")
            (ws / "a.txt").write_bytes(b"impostor")

    with fileops.held_chain(root, ("a.txt",)) as source, fileops.held_chain(root, ("b.txt",)) as target:
        with pytest.raises(HandsError) as info:
            fileops.move_no_replace(source.target, target.target, token=Swap())
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert re.fullmatch(r"[0-9a-f]{16}:[0-9a-f]{32}", info.value.detail["file_id"])
    assert (ws / "a-original.txt").read_bytes() == b"original"


@windows_only
def test_held_chain_blocks_ancestor_renames(ws):
    (ws / "a" / "b").mkdir(parents=True)
    root = validate_root(str(ws))
    with fileops.held_chain(root, ("a", "b", "x.txt")) as chain:
        assert len(chain.identities) >= 4
        for old, new in ((ws / "a", ws / "a2"), (ws / "a" / "b", ws / "a" / "b2"), (ws, ws.parent / "ws2")):
            with pytest.raises(PermissionError):
                os.rename(old, new)
        # Los hijos del objetivo siguen libres: solo se sostiene la cadena.
        (ws / "a" / "b" / "libre.txt").write_bytes(b"x")
    os.rename(ws / "a", ws / "a2")


@windows_only
async def test_junction_inside_workspace_is_rejected(files, ws, outside):
    link = outside(ws / "enlace")
    (ws / "a.txt").write_bytes(b"a")
    for call in (
        files.read_text(str(ws), "enlace/secreto.txt"),
        files.list_dir(str(ws), "enlace"),
        files.move(str(ws), "enlace/secreto.txt", "robado.txt"),
        files.move(str(ws), "enlace", "otro"),
        files.move(str(ws), "a.txt", "enlace/a.txt"),
        files.copy(str(ws), "enlace/secreto.txt", "copia.txt"),
        files.write_text(str(ws), "enlace/nuevo.txt", "x", expected_sha256=None),
        files.mkdir(str(ws), "enlace/sub"),
        files.list_dir(str(link)),
    ):
        with pytest.raises(HandsError) as info:
            await call
        assert info.value.code == "out_of_scope" and info.value.attempted is False
        _no_leak(info.value, "secreto.txt", "robado", "nuevo.txt", str(ws), str(link))
    listing = await files.list_dir(str(ws))
    junction = next(entry for entry in listing if entry.name == "enlace")
    assert junction.reparse is True and junction.listable is False
    assert (await files.stat(str(ws), "enlace")).reparse is True
    assert not (ws / "robado.txt").exists() and not (ws / "copia.txt").exists()
    assert (ws / "a.txt").exists()


@windows_only
async def test_symlink_is_rejected(files, ws, tmp_path):
    secret = tmp_path / "secreto.txt"
    secret.write_bytes(b"s")
    try:
        os.symlink(secret, ws / "enlace.txt")
    except OSError:
        pytest.skip("crear symlinks exige modo desarrollador o privilegio; se cubre con junctions")
    for call in (files.read_text(str(ws), "enlace.txt"),
                 files.write_text(str(ws), "enlace.txt", "x", expected_sha256=_sha(b"s")),
                 files.move(str(ws), "enlace.txt", "otro.txt")):
        with pytest.raises(HandsError) as info:
            await call
        assert info.value.code == "out_of_scope"
    assert secret.read_bytes() == b"s"


@windows_only
async def test_hardlink_blocks_write_and_move_but_not_read(files, ws, tmp_path, no_real_bin):
    outside_file = tmp_path / "fuera.txt"
    outside_file.write_bytes(b"compartido")
    os.link(outside_file, ws / "duro.txt")
    text, digest, _ = await files.read_text(str(ws), "duro.txt")
    assert text == "compartido"
    for call in (files.write_text(str(ws), "duro.txt", "x", expected_sha256=digest),
                 files.move(str(ws), "duro.txt", "otro.txt"),
                 files.trash(str(ws), "duro.txt")):
        with pytest.raises(HandsError) as info:
            await call
        assert (info.value.code, info.value.detail.get("reason")) == ("out_of_scope", "hardlink")
    assert outside_file.read_bytes() == b"compartido"


@windows_only
async def test_alternate_streams_are_never_touched(files, ws):
    (ws / "a.txt").write_bytes(b"a")
    for call in (files.read_text(str(ws), "a.txt:oculto"),
                 files.write_text(str(ws), "a.txt:oculto", "x", expected_sha256=None),
                 files.write_text(str(ws), "a.txt::$DATA", "x", expected_sha256=_sha(b"a"))):
        with pytest.raises(HandsError) as info:
            await call
        assert info.value.code == "invalid_args"
    with pytest.raises(FileNotFoundError):
        open(str(ws / "a.txt") + ":oculto", "rb").close()


@windows_only
async def test_protected_roots_lexical(ws, no_real_bin):
    (ws / "padre" / "Shoko").mkdir(parents=True)
    (ws / "padre" / "Shoko" / "datos.txt").write_bytes(b"memoria")
    adapter = WorkspaceFiles(protected_roots=(str(ws / "padre" / "Shoko"),))
    try:
        root = str(ws)
        for call in (
            adapter.list_dir(root, "padre/shoko"),
            adapter.read_text(root, "PADRE/SHOKO/datos.txt"),
            adapter.write_text(root, "padre/Shoko/nuevo.txt", "x", expected_sha256=None),
            adapter.move(root, "padre", "padre2"),
            adapter.move(root, "padre/Shoko", "robado"),
            adapter.trash(root, "padre"),
            adapter.list_dir(str(ws / "padre" / "Shoko")),
            adapter.list_dir(str(ws / "padre" / "Shoko" / "sub")),
        ):
            with pytest.raises(HandsError) as info:
                await call
            assert info.value.code == "policy_denied" and info.value.attempted is False
        # Leer el padre sí se puede: la carpeta protegida aparece, no se entra.
        assert [entry.name for entry in await adapter.list_dir(root, "padre")] == ["Shoko"]
        assert (ws / "padre" / "Shoko" / "datos.txt").read_bytes() == b"memoria"
    finally:
        await adapter.close()


@windows_only
async def test_protected_roots_by_identity_through_an_alias(ws, tmp_path, no_real_bin):
    real = ws / "exterior" / "datos"
    real.mkdir(parents=True)
    (real / "memoria.txt").write_bytes(b"aguja privada")
    alias = tmp_path / "alias"
    _junction(alias, real)
    adapter = WorkspaceFiles(protected_roots=(str(alias),))
    try:
        root = str(ws)
        for call in (
            adapter.list_dir(root, "exterior/datos"),
            adapter.read_text(root, "exterior/datos/memoria.txt"),
            adapter.stat(root, "exterior/datos"),
            adapter.move(root, "exterior/datos", "robado"),
            adapter.move(root, "exterior", "exterior2"),
            adapter.trash(root, "exterior"),
        ):
            with pytest.raises(HandsError) as info:
                await call
            assert info.value.code == "policy_denied", info.value.code
        assert await adapter.search(root, pattern="aguja") == ()
    finally:
        await adapter.close()
        os.rmdir(alias)
    assert (real / "memoria.txt").read_bytes() == b"aguja privada"


@windows_only
async def test_protected_files_like_env_and_master_key(ws, tmp_path, no_real_bin):
    """La composición protege también ARCHIVOS (.env, clave maestra). Se niegan
    por nombre y, cuando llegan por otro camino, por identidad."""
    secret = ws / ".env"
    secret.write_bytes(b"CLAVE=aguja\n")
    (ws / "otro.txt").write_bytes(b"aguja publica\n")
    lexical = WorkspaceFiles(protected_roots=(str(secret),))
    alias = tmp_path / "alias"
    _junction(alias, ws)
    by_identity = WorkspaceFiles(protected_roots=(str(alias / ".env"),))
    try:
        await lexical.write_text(str(ws), "nuevo.txt", "x", expected_sha256=None)  # lo demás sigue libre
        for adapter in (lexical, by_identity):
            for call in (
                adapter.read_text(str(ws), ".env"),
                adapter.read_text(str(ws), ".ENV") if adapter is lexical else adapter.stat(str(ws), ".env"),
                adapter.write_text(str(ws), ".env", "x", expected_sha256=_sha(b"CLAVE=aguja\n")),
                adapter.copy(str(ws), ".env", "fuga.txt"),
                adapter.move(str(ws), ".env", "movido.env"),
                adapter.trash(str(ws), ".env"),
            ):
                with pytest.raises(HandsError) as info:
                    await call
                assert info.value.code == "policy_denied" and info.value.attempted is False
            found = await adapter.search(str(ws), pattern="aguja")
            assert [hit["rel"] for hit in found] == ["otro.txt"]
        with pytest.raises(HandsError) as info:
            await lexical.write_text(str(ws / "sub"), ".env", "x", expected_sha256=None)
        assert info.value.code in ("policy_denied", "not_found")
    finally:
        await lexical.close()
        await by_identity.close()
        os.rmdir(alias)
    assert secret.read_bytes() == b"CLAVE=aguja\n" and not (ws / "fuga.txt").exists()


@windows_only
async def test_copy_is_verified_and_never_replaces(files, ws):
    (ws / "a.txt").write_bytes(b"datos" * 1000)
    result = await files.copy(str(ws), "a.txt", "b.txt")
    assert (result.created, result.sha256, result.size, result.rel) == (True, _sha(b"datos" * 1000), 5000, "b.txt")
    assert (ws / "b.txt").read_bytes() == b"datos" * 1000
    assert (await files.stat(str(ws), "b.txt")).file_id != (await files.stat(str(ws), "a.txt")).file_id
    (ws / "c.txt").write_bytes(b"otro")
    with pytest.raises(HandsError) as info:
        await files.copy(str(ws), "a.txt", "c.txt")
    assert info.value.code == "collision" and info.value.attempted is False
    assert (ws / "c.txt").read_bytes() == b"otro"
    (ws / "dir").mkdir()
    with pytest.raises(HandsError) as info:
        await files.copy(str(ws), "dir", "dir2")
    assert info.value.code == "unsupported"


@windows_only
def test_copy_holds_the_source_against_swaps(ws):
    (ws / "a.txt").write_bytes(b"original")
    root = validate_root(str(ws))
    seen: list[str] = []

    class Swap(fileops.StopToken):
        def check(self, *, attempted: bool = False) -> None:
            try:
                os.rename(ws / "a.txt", ws / "a-movido.txt")
                seen.append("renombrado")
            except PermissionError:
                seen.append("bloqueado")

    with fileops.held_chain(root, ("a.txt",)) as source, fileops.held_chain(root, ("b.txt",)) as target:
        fileops.copy_no_replace(source.target, target.target, token=Swap())
    assert set(seen) == {"bloqueado"}
    assert (ws / "b.txt").read_bytes() == b"original"


@windows_only
async def test_verify_move_outcomes(files, ws):
    (ws / "a.txt").write_bytes(b"a")
    move = await files.move(str(ws), "a.txt", "b.txt")
    assert await files.verify_move(str(ws), move) == "done"
    os.rename(ws / "b.txt", ws / "a.txt")  # el usuario lo devolvió a mano
    assert await files.verify_move(str(ws), move) == "not_done"
    shutil.copyfile(ws / "a.txt", ws / "b.txt")  # otro objeto en el destino
    assert await files.verify_move(str(ws), move) == "not_done"
    os.remove(ws / "a.txt")
    assert await files.verify_move(str(ws), move) == "unknown"
    bogus = FileMove(src_rel="b.txt", dst_rel="c.txt", file_id="0" * 16 + ":" + "0" * 32, size=1)
    assert await files.verify_move(str(ws), bogus) == "unknown"
    gone_parent = FileMove(src_rel="nada/x.txt", dst_rel="b.txt", file_id=move.file_id, size=1)
    assert await files.verify_move(str(ws), gone_parent) == "unknown"
    with pytest.raises(HandsError) as info:
        await files.verify_move(str(ws), FileMove(src_rel="a", dst_rel="b", file_id="x", size=1))
    assert info.value.code == "invalid_args"


@windows_only
async def test_search_glob_pattern_limits_and_skips(files, ws, outside):
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "src" / "pkg" / "uno.py").write_bytes(b"import os\nAGUJA = 1\n")
    (ws / "src" / "dos.py").write_bytes(b"nada\n")
    (ws / "notas.md").write_bytes("línea\ncon aguja aquí\n".encode())
    for skipped in (".git", "node_modules", ".venv", "__pycache__"):
        (ws / skipped).mkdir()
        (ws / skipped / "x.py").write_bytes(b"aguja\n")
    (ws / "bin.dat").write_bytes(b"aguja\x00\x00")
    (ws / "enorme.txt").write_bytes(b"aguja" + b" " * (1024 * 1024))
    outside(ws / "enlace")
    found = await files.search(str(ws), pattern="Aguja")
    assert [(hit["rel"], hit["line"]) for hit in found] == [("notas.md", 2), ("src/pkg/uno.py", 2)]
    assert found[0]["excerpt"] == "con aguja aquí" and found[0]["match"] == "content"
    assert isinstance(found, Listing) and found.truncated is False
    py = await files.search(str(ws), glob="*.PY")
    assert [hit["rel"] for hit in py] == ["src/dos.py", "src/pkg/uno.py"]
    both = await files.search(str(ws), glob="src/*", pattern="aguja")
    assert [hit["rel"] for hit in both] == ["src/pkg/uno.py"]
    limited = await files.search(str(ws), glob="*", max_results=2)
    assert len(limited) == 2 and limited.truncated is True
    names = await files.search(str(ws), glob="enlace*")
    assert [(hit["rel"], hit["reparse"]) for hit in names] == [("enlace", True)]
    with pytest.raises(HandsError) as info:
        await files.search(str(ws))
    assert info.value.code == "invalid_args"


@windows_only
async def test_long_paths_over_max_path(files, ws):
    parts = ["carpeta-larga-" + "x" * 50 + str(i) for i in range(5)]
    rel = "/".join(parts)
    long_base = "\\\\?\\" + str(ws)
    try:
        assert await files.mkdir(str(ws), rel) is True
        assert len(str(ws) + "\\" + rel.replace("/", "\\")) > 300
        written = await files.write_text(str(ws), rel + "/archivo.txt", "largo", expected_sha256=None)
        text, digest, _ = await files.read_text(str(ws), rel + "/archivo.txt")
        assert text == "largo" and digest == written.sha256
        assert [entry.name for entry in await files.list_dir(str(ws), rel)] == ["archivo.txt"]
        replaced = await files.write_text(str(ws), rel + "/archivo.txt", "más largo", expected_sha256=digest)
        copy = await files.copy(str(ws), rel + "/archivo.txt", rel + "/copia.txt")
        assert copy.sha256 == replaced.sha256
        move = await files.move(str(ws), rel + "/copia.txt", parts[0] + "/copia.txt")
        assert await files.verify_move(str(ws), move) == "done"
        found = await files.search(str(ws), pattern="más largo")
        assert sorted(hit["rel"] for hit in found) == sorted([parts[0] + "/copia.txt", rel + "/archivo.txt"])
    finally:
        shutil.rmtree(long_base + "\\" + parts[0], ignore_errors=True)
    assert not os.path.exists(long_base + "\\" + parts[0])


@windows_only
async def test_unicode_names(files, ws):
    name = "canción 🎵 ñandú.txt"
    await files.write_text(str(ws), name, "música", expected_sha256=None)
    assert (ws / name).read_text(encoding="utf-8") == "música"
    move = await files.move(str(ws), name, "año 😀.txt")
    assert (ws / "año 😀.txt").exists() and await files.verify_move(str(ws), move) == "done"
    assert [entry.name for entry in await files.list_dir(str(ws))] == ["año 😀.txt"]


@windows_only
async def test_stop_prevents_effects_until_reset(files, ws):
    (ws / "a.txt").write_bytes(b"a")
    await files.stop()
    assert files.stopped
    for call in (files.write_text(str(ws), "nuevo.txt", "x", expected_sha256=None),
                 files.mkdir(str(ws), "carpeta"),
                 files.move(str(ws), "a.txt", "b.txt"),
                 files.copy(str(ws), "a.txt", "c.txt"),
                 files.list_dir(str(ws))):
        with pytest.raises(HandsError) as info:
            await call
        assert info.value.code == "stopped" and info.value.attempted is False
    assert sorted(os.listdir(ws)) == ["a.txt"]
    await files.reset_stop()
    await files.write_text(str(ws), "nuevo.txt", "x", expected_sha256=None)
    assert (ws / "nuevo.txt").exists()


@windows_only
async def test_cancellation_before_the_effect_leaves_nothing(files, ws):
    gate = threading.Event()
    blocker = files._get_executor().submit(gate.wait, 10)
    task = asyncio.create_task(files.write_text(str(ws), "cancelado.txt", "x", expected_sha256=None))
    await asyncio.sleep(0.05)
    task.cancel()
    asyncio.get_running_loop().call_later(0.1, gate.set)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert blocker.result(timeout=5) is True
    assert not (ws / "cancelado.txt").exists()
    # El adaptador sigue sirviendo después de una cancelación.
    await files.write_text(str(ws), "despues.txt", "x", expected_sha256=None)
    assert (ws / "despues.txt").exists()


@windows_only
async def test_close_waits_and_refuses_afterwards(ws):
    adapter = WorkspaceFiles()
    await adapter.write_text(str(ws), "a.txt", "x", expected_sha256=None)
    assert adapter._executor is not None
    await adapter.close()
    assert adapter._executor is None
    with pytest.raises(HandsError) as info:
        await adapter.read_text(str(ws), "a.txt")
    assert info.value.code == "stopped"


@windows_only
async def test_trash_refusals_never_reach_the_shell(files, ws, outside, monkeypatch, no_real_bin):
    (ws / "a.txt").write_bytes(b"0123456789" * 10)
    monkeypatch.setattr(fileops, "RECYCLE_MAX_BYTES", 16)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "a.txt")
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "oversized")
    (ws / "dir").mkdir()
    (ws / "dir" / "b.txt").write_bytes(b"0123456789" * 10)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "dir")
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "oversized")
    monkeypatch.setattr(fileops, "RECYCLE_MAX_BYTES", 1 << 30)
    monkeypatch.setattr(fileops, "recycle_settings", lambda _root: {**_NO_BIN_SETTINGS, "nuke_on_delete": 1})
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "a.txt")
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "recycle_disabled")
    outside(ws / "enlace")
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "enlace")
    assert info.value.code == "out_of_scope"
    (ws / "con-enlace").mkdir()
    outside(ws / "con-enlace" / "dentro")
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "con-enlace")
    assert (info.value.code, info.value.detail["reason"]) == ("out_of_scope", "contains_reparse")
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "")
    assert info.value.code == "invalid_args"
    deep = "/".join(["d" * 60] * 4)
    await files.mkdir(str(ws), deep)
    await files.write_text(str(ws), deep + "/x.txt", "x", expected_sha256=None)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), deep + "/x.txt")
    assert (info.value.code, info.value.detail["reason"]) == ("unsupported", "long_path")
    shutil.rmtree("\\\\?\\" + str(ws / ("d" * 60)))
    assert (ws / "a.txt").exists() and (ws / "dir" / "b.txt").exists()


@windows_only
async def test_incomplete_walks_are_reported_not_hidden(files, ws, no_real_bin):
    """Una carpeta que no se pudo recorrer (aquí, por profundidad) marca la
    búsqueda como truncada y bloquea la papelera: sin medir todo, Windows
    podría borrar para siempre algo que no se contó."""
    deep = "/".join(["d"] * 70)
    await files.mkdir(str(ws), deep)
    await files.write_text(str(ws), deep + "/fondo.txt", "aguja", expected_sha256=None)
    found = await files.search(str(ws), pattern="aguja")
    assert found == () and found.truncated is True
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "d")
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "unmeasurable")
    assert (ws / "d").is_dir()


@windows_only
async def test_listing_fallback_class_matches_identities(files, ws, monkeypatch):
    (ws / "a.txt").write_bytes(b"a")
    (ws / "sub").mkdir()
    extended = {entry.name: entry.file_id for entry in await files.list_dir(str(ws))}
    monkeypatch.setitem(fileops._EXTD_UNSUPPORTED, "value", True)
    legacy = {entry.name: entry.file_id for entry in await files.list_dir(str(ws))}
    assert legacy == extended and len(legacy) == 2


def _file_reparse_point(path: Path) -> None:
    """Convierte un archivo propio en reparse point con una etiqueta de
    terceros (no requiere privilegios, a diferencia de un symlink)."""
    import ctypes
    import struct
    import uuid

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                     ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.DeviceIoControl.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                         ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                         ctypes.c_void_p)
    kernel32.DeviceIoControl.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel32.CreateFileW("\\\\?\\" + str(path), 0x40000000 | 0x100 | 0x80, 7, None, 3,
                                  0x02000000 | 0x00200000, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        payload = b"shoko"
        buffer = struct.pack("<IHH", 0x00001234, len(payload), 0) + uuid.uuid4().bytes_le + payload
        returned = ctypes.c_uint32(0)
        if not kernel32.DeviceIoControl(handle, 0x000900A4, buffer, len(buffer), None, 0,
                                        ctypes.byref(returned), None):
            pytest.skip("este volumen no admite reparse points de terceros")
    finally:
        kernel32.CloseHandle(handle)


@windows_only
async def test_file_reparse_point_is_rejected(files, ws, no_real_bin):
    target = ws / "marcador.txt"
    target.write_bytes(b"x")
    _file_reparse_point(target)
    (ws / "otro.txt").write_bytes(b"o")
    try:
        for call in (files.read_text(str(ws), "marcador.txt"),
                     files.write_text(str(ws), "marcador.txt", "y", expected_sha256=_sha(b"x")),
                     files.move(str(ws), "marcador.txt", "movido.txt"),
                     files.copy(str(ws), "marcador.txt", "copia.txt"),
                     files.trash(str(ws), "marcador.txt")):
            with pytest.raises(HandsError) as info:
                await call
            assert (info.value.code, info.value.detail.get("reason")) == ("out_of_scope", "reparse")
        listing = {entry.name: entry for entry in await files.list_dir(str(ws))}
        assert listing["marcador.txt"].reparse is True
        found = await files.search(str(ws), glob="*.txt")
        assert {hit["rel"]: hit["reparse"] for hit in found} == {"marcador.txt": True, "otro.txt": False}
        assert sorted(os.listdir(ws)) == ["marcador.txt", "otro.txt"]
    finally:
        os.remove(target)  # quita el reparse point propio


@windows_only
async def test_hardlink_into_protected_data_is_denied(ws):
    protected = ws / "Shoko"
    protected.mkdir()
    (protected / "memoria.db").write_bytes(b"aguja privada")
    os.link(protected / "memoria.db", ws / "copia-oculta.db")
    (ws / "a.txt").write_bytes(b"aguja publica")
    os.link(ws / "a.txt", ws / "a-enlace.txt")  # enlace duro inocente: se puede leer
    adapter = WorkspaceFiles(protected_roots=(str(protected),))
    try:
        for call in (adapter.read_text(str(ws), "copia-oculta.db"),
                     adapter.copy(str(ws), "copia-oculta.db", "fuga.db")):
            with pytest.raises(HandsError) as info:
                await call
            assert (info.value.code, info.value.detail["reason"]) == ("policy_denied", "protected_link")
        assert (await adapter.read_text(str(ws), "a-enlace.txt"))[0] == "aguja publica"
        found = await adapter.search(str(ws), pattern="aguja")
        assert sorted(hit["rel"] for hit in found) == ["a-enlace.txt", "a.txt"]
        assert not (ws / "fuga.db").exists()
    finally:
        await adapter.close()


@windows_only
def test_replace_falls_back_to_movefileex(ws, monkeypatch):
    """Sin renombrado POSIX (p. ej. FAT) se suelta el destino y se usa
    MoveFileExW(REPLACE_EXISTING | WRITE_THROUGH); el resultado se comprueba igual."""
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    monkeypatch.setattr(fileops, "_rename_by_handle", lambda *_a, **_k: fileops.ERROR_NOT_SUPPORTED)
    root = validate_root(str(ws))
    with fileops.held_chain(root, ("a.txt",)) as chain:
        result = fileops.replace_atomic(chain.target, b"dos", _sha(b"uno"))
    assert target.read_bytes() == b"dos" and result.sha256 == _sha(b"dos")
    assert os.listdir(ws) == ["a.txt"]


@windows_only
def test_stop_between_temp_and_rename_cleans_the_temp(ws):
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    root = validate_root(str(ws))
    token = fileops.StopToken()

    def render(head: bytes) -> bytes:
        token.cancel()  # la parada llega con el temporal a medio camino
        return b"dos"

    with fileops.held_chain(root, ("a.txt",)) as chain:
        with pytest.raises(HandsError) as info:
            fileops.replace_atomic(chain.target, render, _sha(b"uno"), token=token)
    assert info.value.code == "stopped" and info.value.attempted is False
    assert target.read_bytes() == b"uno" and os.listdir(ws) == ["a.txt"]


@windows_only
def test_copy_cancelled_midway_leaves_no_partial_file(ws):
    source = ws / "grande.bin"
    source.write_bytes(os.urandom(8 * 1024 * 1024))
    destination = ws / "copia.bin"
    root = validate_root(str(ws))

    class StopOnceCopying(fileops.StopToken):
        @property
        def stopped(self) -> bool:  # se activa en cuanto CopyFileExW crea el destino
            return destination.exists()

    with fileops.held_chain(root, ("grande.bin",)) as src, fileops.held_chain(root, ("copia.bin",)) as dst:
        with pytest.raises(HandsError) as info:
            fileops.copy_no_replace(src.target, dst.target, token=StopOnceCopying())
    # 1235 = ERROR_REQUEST_ABORTED: lo canceló la rutina de progreso de CopyFileExW.
    assert (info.value.code, info.value.detail["winerror"], info.value.attempted) == ("stopped", 1235, False)
    assert not destination.exists()


@windows_only
async def test_non_local_roots_are_rejected(files):
    for root, code in (("C:\\", "out_of_scope"), ("\\\\localhost\\c$\\Users", "out_of_scope"),
                       ("\\\\?\\C:\\Users", "out_of_scope")):
        with pytest.raises(HandsError) as info:
            await files.list_dir(root)
        assert info.value.code == code


# --- Regresiones de la revisión adversarial ------------------------------------------------


def test_recycle_never_drags_connected_files_and_warns_before_nuking(monkeypatch):
    """Regresión (alta): sin FOF_NO_CONNECTED_ELEMENTS, mandar `x.html` a la
    papelera arrastraba `x_files\\` (sin medirla ni validarla). El shell
    recibe exactamente las banderas cerradas, con deshacer."""
    assert fileops.RECYCLE_FLAGS & 0x2000  # FOF_NO_CONNECTED_ELEMENTS
    assert fileops.RECYCLE_FLAGS & 0x4000  # FOF_WANTNUKEWARNING: nunca destruye en silencio
    assert fileops.RECYCLE_FLAGS & 0x40  # FOF_ALLOWUNDO
    assert fileops.RECYCLE_FLAGS < 0x10000  # cabe en el WORD `fFlags`
    seen: dict[str, object] = {}

    class FakeShell:
        def SHFileOperationW(self, op_ref):
            op = op_ref._obj
            seen.update(flags=op.fFlags, func=op.wFunc, source=ctypes.wstring_at(op.pFrom))
            return 0

    class FakeOle:
        def CoInitializeEx(self, *_args):
            return 1

        def CoUninitialize(self):
            seen["uninitialized"] = True

    monkeypatch.setattr(fileops, "_load_shell", lambda: (FakeShell(), FakeOle()))
    assert fileops._shell_delete("C:\\espacio\\informe.html") == (0, False)
    assert seen == {"flags": fileops.RECYCLE_FLAGS, "func": 3, "source": "C:\\espacio\\informe.html",
                    "uninitialized": True}


def test_bin_capacity_is_estimated_low_when_the_registry_does_not_fix_it():
    """Regresión (media): sin `MaxCapacity` en el registro no se comprobaba
    la capacidad; Windows usa un porcentaje del volumen y podía borrar para
    siempre algo de 150 MiB en un volumen fijo de 1 GB."""
    gib = 1 << 30
    unset = dict(_NO_BIN_SETTINGS)
    small = fileops.effective_bin_capacity(unset, gib)
    assert small == gib * fileops.DEFAULT_BIN_PERCENT // 100
    assert not fileops.fits_in_bin(150 << 20, 1, small)  # el escenario de la revisión
    assert fileops.fits_in_bin(1 << 20, 1, small)
    assert fileops.effective_bin_capacity(unset, None) is None  # sin volumen: no se adivina
    assert fileops.effective_bin_capacity({**unset, "max_capacity_mb": 100}, None) == 100 << 20
    assert fileops.effective_bin_capacity({**unset, "max_capacity_mb": 100, "policy_percent": 1}, gib) == gib // 100
    assert fileops.effective_bin_capacity({**unset, "max_capacity_mb": 100, "policy_percent": 1}, None) is None
    assert fileops.effective_bin_capacity({**unset, "max_capacity_mb": 0}, gib) == 0
    assert not fileops.fits_in_bin(0, 1, 0)
    # Muchos archivos diminutos ocupan un clúster cada uno.
    assert fileops.bin_footprint(10, 1000) >= 1000 * 4096
    assert not fileops.fits_in_bin(1000, 1000, 4 << 20)


@windows_only
async def test_trash_refuses_when_the_bin_may_be_too_small(files, ws, monkeypatch, no_real_bin):
    (ws / "a.bin").write_bytes(b"x" * 200_000)
    (ws / "dir").mkdir()
    for index in range(40):
        (ws / "dir" / f"{index}.txt").write_bytes(b"x")
    monkeypatch.setattr(fileops, "volume_bytes", lambda _root: 2 * 1024 * 1024)  # 5 % ≈ 100 KiB
    for rel in ("a.bin", "dir"):  # la carpeta: 40 bytes, pero 41 clústeres
        with pytest.raises(HandsError) as info:
            await files.trash(str(ws), rel)
        assert (info.value.code, info.value.detail["reason"], info.value.attempted) == (
            "escalation_required", "bin_capacity", False)
    monkeypatch.setattr(fileops, "volume_bytes", lambda _root: None)
    with pytest.raises(HandsError) as info:
        await files.trash(str(ws), "a.bin")
    assert (info.value.code, info.value.detail["reason"]) == ("escalation_required", "bin_capacity_unknown")
    assert (ws / "a.bin").exists() and len(os.listdir(ws / "dir")) == 40


@windows_only
def test_replace_blocks_rename_away_during_the_check(ws):
    """Regresión (media): el destino se sostenía compartiendo borrado; un
    editor que guarda con «renombrar a copia y escribir nuevo» durante la
    preparación perdía su versión y el reemplazo decía éxito."""
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    root = validate_root(str(ws))
    seen: list[str] = []

    def render(head: bytes) -> bytes:
        try:
            os.rename(target, ws / "a.txt.bak")
        except PermissionError:
            seen.append("bloqueado")
            try:
                os.remove(target)
                seen.append("borrado")
            except PermissionError:
                seen.append("borrado bloqueado")
        else:
            seen.append("renombrado")
            (ws / "a.txt").write_bytes(b"EDICION-DE-MAX")
        return b"dos"

    with fileops.held_chain(root, ("a.txt",)) as chain:
        result = fileops.replace_atomic(chain.target, render, _sha(b"uno"))
    assert seen == ["bloqueado", "borrado bloqueado"]
    assert target.read_bytes() == b"dos" and result.previous_sha256 == _sha(b"uno")
    assert sorted(os.listdir(ws)) == ["a.txt"]


@windows_only
def test_replace_reports_a_swap_in_the_last_window(ws, monkeypatch):
    """La ventana mínima entre soltar la guardia y renombrar no se puede
    cerrar sin perder la atomicidad; si alguien aparta el archivo justo ahí,
    el reemplazo NO se da por bueno: `collision` intentada, nunca éxito."""
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    root = validate_root(str(ws))
    real = fileops._rename_by_handle

    def racing(handle, path, *, replace):
        os.rename(target, ws / "a.txt.bak")
        (ws / "a.txt").write_bytes(b"EDICION-DE-MAX")
        return real(handle, path, replace=replace)

    monkeypatch.setattr(fileops, "_rename_by_handle", racing)
    with fileops.held_chain(root, ("a.txt",)) as chain:
        with pytest.raises(HandsError) as info:
            fileops.replace_atomic(chain.target, b"dos", _sha(b"uno"))
    assert (info.value.code, info.value.attempted, info.value.detail["reason"]) == (
        "collision", True, "concurrent_change")
    assert (ws / "a.txt.bak").read_bytes() == b"uno"  # lo comprobado sigue intacto
    assert target.read_bytes() == b"dos"


def _write_stream(path: Path, name: str, data: bytes) -> None:
    with open(f"{path}:{name}", "wb") as stream:
        stream.write(data)


def _read_stream(path: Path, name: str) -> bytes:
    with open(f"{path}:{name}", "rb") as stream:
        return stream.read()


@windows_only
async def test_replace_keeps_alternate_streams_like_mark_of_the_web(files, ws):
    """Regresión (media): el reemplazo quitaba `Zone.Identifier`; un script
    descargado y editado dejaba de contar como descargado."""
    target = ws / "script.ps1"
    target.write_bytes(b"Write-Output 1\n")
    zone = b"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=https://example.invalid/x.ps1\r\n"
    _write_stream(target, "Zone.Identifier", zone)
    _write_stream(target, "vacio", b"")
    _, digest, _ = await files.read_text(str(ws), "script.ps1")
    await files.write_text(str(ws), "script.ps1", "Write-Output 2\n", expected_sha256=digest)
    assert target.read_bytes() == b"Write-Output 2\n"
    assert _read_stream(target, "Zone.Identifier") == zone
    assert _read_stream(target, "vacio") == b""
    assert sorted(os.listdir(ws)) == ["script.ps1"]


@windows_only
async def test_replace_refuses_streams_it_cannot_keep(files, ws, monkeypatch):
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    _write_stream(target, "grande", b"x" * 64)
    _write_stream(target, "otro", b"y")
    for limit, value in (("MAX_STREAM_BYTES", 16), ("MAX_STREAMS", 1)):
        with monkeypatch.context() as patch:
            patch.setattr(fileops, limit, value)
            with pytest.raises(HandsError) as info:
                await files.write_text(str(ws), "a.txt", "dos", expected_sha256=_sha(b"uno"))
        assert (info.value.code, info.value.detail["reason"], info.value.attempted) == (
            "unsupported", "alternate_streams", False), limit
    assert target.read_bytes() == b"uno" and _read_stream(target, "grande") == b"x" * 64
    assert sorted(os.listdir(ws)) == ["a.txt"]


@windows_only
async def test_replace_refuses_when_permissions_would_change(files, ws):
    """Regresión (media): el temporal hereda la DACL de la carpeta; con ACE
    explícitas o herencia desactivada, reemplazar cambiaría quién puede
    leer el archivo. Se niega sin tocarlo (solo archivos propios de la prueba)."""
    explicit = ws / "explicito.txt"
    explicit.write_bytes(b"uno")
    subprocess.run(["icacls", str(explicit), "/grant", "*S-1-5-32-545:(R)"], check=True, capture_output=True)
    protected = ws / "protegido.txt"
    protected.write_bytes(b"uno")
    subprocess.run(["icacls", str(protected), "/inheritance:d"], check=True, capture_output=True)
    (ws / "normal.txt").write_bytes(b"uno")
    for name in ("explicito.txt", "protegido.txt"):
        with pytest.raises(HandsError) as info:
            await files.write_text(str(ws), name, "dos", expected_sha256=_sha(b"uno"))
        assert (info.value.code, info.value.detail["reason"], info.value.attempted) == (
            "unsupported", "acl", False), name
        assert (ws / name).read_bytes() == b"uno"
    await files.write_text(str(ws), "normal.txt", "dos", expected_sha256=_sha(b"uno"))  # heredada: se puede
    assert sorted(os.listdir(ws)) == ["explicito.txt", "normal.txt", "protegido.txt"]


@windows_only
@pytest.mark.parametrize("which", ["target", "temp"])
def test_replace_refuses_efs_mismatch(ws, monkeypatch, which):
    """Regresión (media): un archivo cifrado con EFS se reemplazaba por uno
    en claro. Sin certificado EFS en la máquina de pruebas, el atributo se
    simula; el objetivo real queda intacto y el temporal se limpia."""
    target = ws / "a.txt"
    target.write_bytes(b"uno")
    root = validate_root(str(ws))
    original = fileops.stat_path(fileops.PREFIX + str(target)).identity
    real = fileops.file_info

    def with_efs(handle):
        info = real(handle)
        chosen = info.identity == original if which == "target" else (info.identity != original and not info.is_dir)
        if chosen:
            return dataclasses.replace(info, attributes=info.attributes | fileops.FILE_ATTRIBUTE_ENCRYPTED)
        return info

    monkeypatch.setattr(fileops, "file_info", with_efs)
    with fileops.held_chain(root, ("a.txt",)) as chain:
        with pytest.raises(HandsError) as info:
            fileops.replace_atomic(chain.target, b"dos", _sha(b"uno"))
    assert (info.value.code, info.value.detail["reason"], info.value.attempted) == ("unsupported", "encrypted", False)
    assert target.read_bytes() == b"uno" and os.listdir(ws) == ["a.txt"]
