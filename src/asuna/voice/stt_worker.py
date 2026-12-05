"""Private line protocol. Not a server; no microphone, network or audio files."""
import base64
import json
import sys


def main() -> int:
    try:
        import numpy as np
        from faster_whisper import WhisperModel
        model = WhisperModel(sys.argv[1], device="cpu", compute_type="int8",
                             cpu_threads=int(sys.argv[2]), num_workers=1,
                             local_files_only=True)
        while True:
            line = sys.stdin.buffer.readline(2_600_001)
            if not line:
                return 0
            if len(line) > 2_600_000 or not line.endswith(b"\n"):
                return 2
            request = json.loads(line)
            language = request["language"]
            if language not in {"auto", "en", "es", "ja"}:
                return 2
            pcm = base64.b64decode(request["pcm"], validate=True)
            if not pcm or len(pcm) % 2 or len(pcm) > 16000 * 2 * 60:
                return 2
            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
            # Skip digital silence without hallucinating a subtitle. This is
            # not a guarantee against real-room noise: transcript stays editable.
            text = ""
            if float(np.sqrt(np.mean(samples * samples))) >= 0.002:
                segments, _ = model.transcribe(
                    samples, language=None if language == "auto" else language,
                    task="transcribe", beam_size=1, vad_filter=True,
                    temperature=0.0,  # one decode, not up to six temperature retries
                    vad_parameters={"min_silence_duration_ms": 500},
                    condition_on_previous_text=False, word_timestamps=False,
                )
                text = " ".join(s.text.strip() for s in segments)
                if len(text) > 8000:
                    return 2
            sys.stdout.write(json.dumps({"text": text}, ensure_ascii=True) + "\n")
            sys.stdout.flush()
            del pcm, samples, request, line, text
    except Exception:
        # Errors may contain transcript/path: never return their repr/traceback.
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
