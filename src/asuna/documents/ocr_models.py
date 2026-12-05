"""Pinned OCR artifacts. Runtime only verifies local files; no downloading."""
from dataclasses import dataclass
import hashlib
from pathlib import Path

from asuna.documents.models import PdfError


@dataclass(frozen=True)
class OcrModel:
    name: str
    url: str
    sha256: str


# SHA256 values published in rapidocr 3.9.2/default_models.yaml.
MODELS = (
    OcrModel("ch_PP-OCRv5_det_mobile.onnx", "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/det/ch_PP-OCRv5_det_mobile.onnx", "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae"),
    OcrModel("ch_ppocr_mobile_v2.0_cls_mobile.onnx", "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_mobile.onnx", "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c"),
    OcrModel("latin_PP-OCRv5_rec_mobile.onnx", "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/rec/latin_PP-OCRv5_rec_mobile.onnx", "b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a"),
)


def verified_models(directory: str) -> tuple[Path, ...]:
    root = Path(directory)
    result = []
    for model in MODELS:
        path = root / model.name
        try:
            if not path.is_file() or path.stat().st_size > 30_000_000:
                raise PdfError("ocr_unavailable")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != model.sha256:
                raise PdfError("ocr_unavailable")
        except OSError:
            raise PdfError("ocr_unavailable") from None
        result.append(path)
    return tuple(result)
