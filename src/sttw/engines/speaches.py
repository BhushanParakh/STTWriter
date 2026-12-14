"""Transcription through a speaches server (OpenAI-compatible Whisper API, usually in Docker).

Options (``[engines.speaches]`` in the config):

- ``url``      base URL of the server, default ``http://localhost:8000``
- ``model``    model id as listed by ``GET /v1/models``
- ``language`` ISO code like ``en``; empty lets Whisper auto-detect
- ``timeout``  seconds per HTTP request
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import uuid
import wave
from typing import Any

import numpy as np

from sttw.engines.base import SAMPLE_RATE, SttEngine

DEFAULTS: dict[str, Any] = {
    "url": "http://localhost:8000",
    "model": "Systran/faster-distil-whisper-large-v3",
    "language": "",
    "timeout": 30.0,
}


class SpeachesError(RuntimeError):
    pass


def to_wav(samples: np.ndarray) -> bytes:
    """float32 [-1, 1] mono 16 kHz -> 16-bit PCM WAV bytes."""
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def encode_multipart(fields: dict[str, str], file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    """Build a multipart/form-data body by hand so we don't need an HTTP library.

    Each part is ``--boundary\\r\\n<headers>\\r\\n\\r\\n<value>\\r\\n``; the body ends with
    ``--boundary--``. Returns (body, content-type header value).
    """
    boundary = uuid.uuid4().hex
    out = io.BytesIO()
    for name, value in fields.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        out.write(value.encode() + b"\r\n")
    out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
              f'filename="{filename}"\r\nContent-Type: audio/wav\r\n\r\n'.encode())
    out.write(data + b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


class SpeachesEngine(SttEngine):
    name = "speaches"

    def __init__(self, settings):
        super().__init__(settings)
        self.opts = {**DEFAULTS, **settings.options}
        self.url = str(self.opts["url"]).rstrip("/")
        self.model = str(self.opts["model"])
        self.timeout = float(self.opts["timeout"])

    # -- HTTP --------------------------------------------------------------
    def _request(self, req: urllib.request.Request) -> Any:
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise SpeachesError(f"speaches returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            reason = getattr(exc, "reason", exc)
            raise SpeachesError(f"cannot reach speaches at {self.url} ({reason})") from exc

    def list_models(self) -> list[str]:
        data = self._request(urllib.request.Request(f"{self.url}/v1/models"))
        return [m["id"] for m in data.get("data", [])]

    # -- engine API ----------------------------------------------------------
    def load(self) -> None:
        models = self.list_models()
        if models and self.model not in models:
            raise SpeachesError(f"model {self.model!r} not available on speaches; it has: {', '.join(models)}")
        # Warm-up: makes speaches load the model now (it unloads idle ones) instead of
        # on the first real utterance.
        self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32))

    def transcribe(self, samples: np.ndarray) -> str:
        fields = {
            "model": self.model,
            "response_format": "json",
            # Whisper invents text ("Thank you.") from silence; let the server's VAD drop it.
            "vad_filter": "true",
        }
        if self.opts["language"]:
            fields["language"] = str(self.opts["language"])
        body, ctype = encode_multipart(fields, "file", "audio.wav", to_wav(samples))
        req = urllib.request.Request(f"{self.url}/v1/audio/transcriptions", data=body,
                                     headers={"Content-Type": ctype}, method="POST")
        return str(self._request(req).get("text", "")).strip()
