from pathlib import Path
import hashlib
import uuid

import pytest

from asuna.hands.models import HandsError
from asuna.hands.personal_browser.adapter import PersonalBrowser
from asuna.hands.cdp.browser import prepare_download_directory


class DownloadConnection:
    closed = False

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.calls = []
        self.token = str(uuid.uuid4())
        self.source = tmp_path / "browser-downloads/Shoko/staging" / self.token / "payload"
        self.status_override = {}

    async def call(self, method, params=None, **kwargs):
        self.calls.append((method, params))
        if method == "Manos.downloadBegin":
            self.url = params["url"]
            self.source.parent.mkdir(parents=True, exist_ok=True)
            self.source.write_bytes(b"verified fixture\n")
            return {"downloadId": 91, "token": self.token}
        if method == "Manos.downloadStatus":
            return {"state": "complete", "path": str(self.source), "url": self.url,
                    "sourceUrl": self.url, "exists": True, "size": self.source.stat().st_size,
                    "token": self.token, "mime": "text/plain", **self.status_override}
        if method == "Manos.downloadDiscard":
            self.source.unlink(missing_ok=True)
            return {}
        raise AssertionError(method)


async def test_personal_download_verifies_bytes_and_never_overwrites(tmp_path):
    conn = DownloadConnection(tmp_path)
    browser = PersonalBrowser(); browser._conn = conn
    dest = tmp_path / "chosen/new-folder"
    first = await browser.download(dest_dir=str(dest), url="https://example.test/report.txt")
    second = await browser.download(dest_dir=str(dest), url="https://example.test/report.txt")
    assert first.path != second.path and second.renamed_for_collision
    assert Path(first.path).read_bytes() == Path(second.path).read_bytes() == b"verified fixture\n"
    assert first.sha256 == hashlib.sha256(b"verified fixture\n").hexdigest()
    assert not conn.source.exists()
    assert len([c for c in conn.calls if c[0] == "Manos.downloadDiscard"]) == 2
    assert len(list(dest.iterdir())) == 2


@pytest.mark.parametrize("override", [
    {"url": "https://another.test/"}, {"token": "wrong"}, {"exists": False},
    {"path": "C:/unrelated.txt"}, {"size": 123456}, {"state": "interrupted"},
])
async def test_unverified_download_is_rejected_and_own_stage_cleaned(tmp_path, override):
    conn = DownloadConnection(tmp_path); conn.status_override = override
    browser = PersonalBrowser(); browser._conn = conn
    with pytest.raises(HandsError):
        await browser.download(dest_dir=str(tmp_path / "dest"), url="https://example.test/report.txt")
    assert not conn.source.exists()
    assert not list((tmp_path / "dest").iterdir())


async def test_missing_link_or_credentials_never_start_download(tmp_path):
    conn = DownloadConnection(tmp_path); browser = PersonalBrowser(); browser._conn = conn
    with pytest.raises(HandsError):
        await browser.download(dest_dir=str(tmp_path), url="https://user:secret@example.test/")
    assert conn.calls == []


def test_download_destination_rejects_directory_links(tmp_path):
    target = tmp_path / "outside"; target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(HandsError):
        prepare_download_directory(str(link / "inside"))
    assert not list(target.iterdir())
