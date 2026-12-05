# Local OCR dependencies and model provenance

Shoko uses RapidOCR 3.9.2 (Apache-2.0), ONNX Runtime 1.30.0 (MIT), and
pypdfium2 5.13.0 (Apache-2.0/BSD-3-Clause; PDFium and its dependencies retain
the licenses shipped in that wheel). These libraries are installed through
the `pdf-ocr` extra; their source code is not vendored into Shoko.

Models: PaddlePaddle PP-OCRv5 mobile text detection, PP-OCRv2 mobile line
orientation, and PP-OCRv5 mobile Latin-script recognition. PaddlePaddle
publishes these models under Apache-2.0. RapidAI supplies the ONNX conversions.
The three exact artifact URLs and publisher SHA256 values are fixed in
`ocr_models.py`, copied from RapidOCR 3.9.2 `default_models.yaml`. The selected
artifacts total 13,309,621 bytes. No models are downloaded while reading a PDF.

Sources checked 2026-09-20:

- https://github.com/RapidAI/RapidOCR/tree/v3.9.2
- https://github.com/RapidAI/RapidOCR/blob/v3.9.2/python/rapidocr/default_models.yaml
- https://github.com/RapidAI/RapidOCR/blob/v3.9.2/LICENSE
- https://huggingface.co/PaddlePaddle/latin_PP-OCRv5_mobile_rec
- https://paddlepaddle.github.io/PaddleOCR/latest/en/version3.x/algorithm/PP-OCRv5/PP-OCRv5_multi_languages.html
- https://pypdfium2-team.github.io/pypdfium2/readme.html#licensing
- https://github.com/microsoft/onnxruntime/blob/main/LICENSE

`OCR_LICENSE.txt` is the Apache-2.0 license distributed by RapidOCR v3.9.2;
SHA256 3e0af25fdd06aa9586ae97adb00ea927ebe5a3805ac77d2d3a81ce5f55693333.
The explicit `python -m asuna.documents.prepare_ocr` command stores this notice,
the license, and a manifest with the models. Keep these notices with any copied
model files. Code licenses do not imply that unrelated avatars or voices may
be copied.

## Runtime behavior

OCR runs on CPU in the existing killable PDF child, using only prepared and
hash-verified local models. It processes pages without a text layer, preserves
physical page numbers, and marks text/ocr/unreadable separately. Text layers
remain on the fast pypdf path. Empty pages and pages beyond the OCR count limit
remain explicitly unreadable; no substitute text is fabricated.

Defaults: 20 OCR pages per PDF, 144 DPI, at most 4 million rendered pixels per
page, two ONNX CPU threads, 0.65 line confidence threshold, 30-second overall
timeout, and 1024 MiB process allocation limit. Windows uses a Job Object process
memory limit; Linux uses RLIMIT_AS (not measured in this task). PDF-worker Python
network calls are blocked by an audit hook. These limits are not a VM sandbox.

Recognition is fallible, particularly handwriting, formulas, tables, columns,
rotation other than straight/180 degrees, and poor scans. OCR marks provenance,
not factual certainty. Image understanding and rendering the original PDF in
the chat are separate capabilities. No original PDF or page raster is persisted
by this extractor; it returns bounded text to the encrypted document service.
