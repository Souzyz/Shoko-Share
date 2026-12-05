"""Explicit OCR model installation. Never called when reading a user PDF."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import urllib.request

from asuna.config.pdf import default_ocr_model_dir
from asuna.documents.ocr_models import MODELS, verified_models


def prepare(destination: Path) -> list[dict]:
    destination.mkdir(parents=True, exist_ok=True)
    records = []
    for model in MODELS:
        target = destination / model.name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == model.sha256:
            records.append({"name": model.name, "sha256": model.sha256, "bytes": target.stat().st_size, "source": model.url})
            continue
        # Reuse the exact classifier shipped by the pinned RapidOCR wheel.
        import importlib.util
        spec = importlib.util.find_spec("rapidocr")
        bundled = Path(spec.origin).parent / "models" / model.name if spec and spec.origin else None
        with tempfile.TemporaryDirectory(prefix="prepare-", dir=destination) as temporary:
            staged = Path(temporary) / model.name
            if bundled and bundled.is_file() and hashlib.sha256(bundled.read_bytes()).hexdigest() == model.sha256:
                shutil.copyfile(bundled, staged)
            else:
                with urllib.request.urlopen(model.url, timeout=60) as response, staged.open("wb") as output:
                    total = 0
                    while chunk := response.read(128 * 1024):
                        total += len(chunk)
                        if total > 30_000_000:
                            raise ValueError("OCR artifact exceeds installation limit")
                        output.write(chunk)
            with staged.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != model.sha256:
                    raise ValueError("OCR artifact failed SHA256 verification")
            staged.replace(target)
        records.append({"name": model.name, "sha256": model.sha256, "bytes": target.stat().st_size, "source": model.url})
    verified_models(str(destination))
    (destination / "manifest.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
    for name in ("OCR_NOTICE.md", "OCR_LICENSE.txt"):
        shutil.copyfile(Path(__file__).with_name(name), destination / name)
    return records


def main():
    parser = argparse.ArgumentParser(description="Preparar OCR latino local; descarga explícita con SHA256 fijo.")
    parser.add_argument("--destination", type=Path, default=Path(default_ocr_model_dir()))
    args = parser.parse_args()
    print(json.dumps(prepare(args.destination), indent=2))


if __name__ == "__main__":
    main()
