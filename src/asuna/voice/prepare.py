"""Explicit installation command; never called by the Desktop or recognizer."""
import argparse
import hashlib
from pathlib import Path
import ssl

MODEL = "Systran/faster-whisper-small"
REVISION = "536b0662742c02347bc0e980a01041f333bce120"
FILES = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt", "README.md"]


def main():
    parser = argparse.ArgumentParser(description="Descarga explícita del STT small multilingüe (~500 MB).")
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    import httpx
    from huggingface_hub import snapshot_download, set_client_factory
    # Windows' system CA store is honored; certificate verification stays on.
    set_client_factory(lambda: httpx.Client(verify=ssl.create_default_context(), follow_redirects=True))
    path = snapshot_download(MODEL, revision=REVISION, local_dir=args.destination,
                             allow_patterns=FILES, token=False, max_workers=2)
    print(f"model={MODEL} revision={REVISION}")
    for name in FILES:
        target = Path(path) / name
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        print(name, target.stat().st_size, digest)


if __name__ == "__main__":
    main()
