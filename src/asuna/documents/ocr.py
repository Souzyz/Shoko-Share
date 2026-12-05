"""CPU OCR over bounded PDFium page rasters. Instantiated only by the worker."""
import math

from asuna.config.pdf import PdfSettings
from asuna.documents.models import PdfError
from asuna.documents.ocr_models import verified_models


def create_ocr_engine(settings: PdfSettings):
    """One pinned local engine configuration for PDFs and screenshot evidence."""
    paths = verified_models(settings.ocr_model_dir)
    try:
        import cv2
        from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
    except ImportError:
        raise PdfError("ocr_unavailable") from None
    cv2.setNumThreads(1)
    return RapidOCR(params={
        "Global.log_level": "critical", "Global.text_score": settings.ocr_min_score,
        "Global.max_side_len": 2000,
        "Det.model_path": str(paths[0]), "Det.ocr_version": OCRVersion.PPOCRV5,
        "Det.model_type": ModelType.MOBILE, "Det.limit_type": "max", "Det.limit_side_len": 1280,
        "Cls.model_path": str(paths[1]),
        "Rec.model_path": str(paths[2]), "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.lang_type": LangRec.LATIN, "Rec.model_type": ModelType.MOBILE,
        "Rec.rec_batch_num": 4,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "EngineConfig.onnxruntime.use_cuda": False,
        "EngineConfig.onnxruntime.use_dml": False,
    })


class LocalPdfOcr:
    def __init__(self, raw: bytes, settings: PdfSettings):
        self.settings = settings
        try:
            import pypdfium2 as pdfium
        except ImportError:
            raise PdfError("ocr_unavailable") from None
        self.pdf = pdfium.PdfDocument(raw)
        try:
            self.engine = create_ocr_engine(settings)
        except BaseException:
            self.pdf.close()
            raise

    def read_page(self, index: int) -> str:
        import pypdfium2.raw as pdfium_c
        page = self.pdf.get_page(index)
        try:
            width, height = page.get_size()
            if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                return ""
            scale = min(self.settings.ocr_render_dpi / 72,
                math.sqrt(self.settings.ocr_max_pixels / (width * height)), 4000 / max(width, height))
            # Reject extreme page dimensions rather than allocating an unsafe
            # raster or describing a tiny resample as a legible document.
            if scale < 0.25:
                return ""
            while math.ceil(width * scale) * math.ceil(height * scale) > self.settings.ocr_max_pixels:
                scale *= 0.999
            bitmap = page.render(scale=scale, draw_annots=False, force_bitmap_format=pdfium_c.FPDFBitmap_BGR)
            try:
                result = self.engine(bitmap.to_numpy())
                texts = result.txts if result.txts is not None else ()
                scores = result.scores if result.scores is not None else ()
                return "\n".join(text.strip() for text, score in zip(texts, scores)
                    if isinstance(text, str) and text.strip() and math.isfinite(float(score))
                    and float(score) >= self.settings.ocr_min_score).replace("\x00", "")
            finally:
                bitmap.close()
        finally:
            page.close()

    def close(self) -> None:
        self.pdf.close()
