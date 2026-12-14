"""Microphone capture backends.

All sources deliver mono float32 chunks at 16 kHz to a callback, from a background
thread. The subprocess backends (parec / pw-record) need no native Python libraries,
which keeps the package free of a PortAudio dependency.
"""

from __future__ import annotations

import abc
import logging
import shutil
import subprocess
import threading
from typing import Callable

import numpy as np

from sttw.engines.base import SAMPLE_RATE

log = logging.getLogger(__name__)

CHUNK = SAMPLE_RATE // 20  # 50 ms
Callback = Callable[[np.ndarray], None]


class AudioSource(abc.ABC):
    name = ""

    def __init__(self, device: str = ""):
        self.device = device

    @classmethod
    def available(cls) -> bool:
        return True

    @abc.abstractmethod
    def start(self, callback: Callback) -> None: ...

    @abc.abstractmethod
    def stop(self) -> None: ...


class _SubprocessSource(AudioSource):
    exe = ""

    @classmethod
    def available(cls) -> bool:
        return shutil.which(cls.exe) is not None

    def command(self) -> list[str]:
        raise NotImplementedError

    def start(self, callback: Callback) -> None:
        self._proc = subprocess.Popen(
            self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
        )
        self._thread = threading.Thread(target=self._pump, args=(callback,), daemon=True)
        self._thread.start()

    def _pump(self, callback: Callback) -> None:
        nbytes = CHUNK * 4
        stdout = self._proc.stdout
        assert stdout is not None
        buf = b""
        while True:
            data = stdout.read(nbytes - len(buf))
            if not data:
                break
            buf += data
            if len(buf) == nbytes:
                callback(np.frombuffer(buf, dtype="<f4").copy())
                buf = b""
        if self._proc.poll() not in (None, 0, -15):
            err = self._proc.stderr.read().decode(errors="replace") if self._proc.stderr else ""
            log.error("%s exited with %s: %s", self.exe, self._proc.returncode, err.strip())

    def stop(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
        thread = getattr(self, "_thread", None)
        if thread:
            thread.join(timeout=1)


class ParecSource(_SubprocessSource):
    """PulseAudio / pipewire-pulse capture (package: pulseaudio-utils)."""

    name = exe = "parec"

    def command(self) -> list[str]:
        cmd = ["parec", "--raw", "--format=float32le", f"--rate={SAMPLE_RATE}", "--channels=1",
               "--latency-msec=30", "--client-name=sttw"]
        if self.device:
            cmd.append(f"--device={self.device}")
        return cmd


class PwRecordSource(_SubprocessSource):
    """Native PipeWire capture (package: pipewire-bin)."""

    name = exe = "pw-record"

    def command(self) -> list[str]:
        cmd = ["pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1", "--format", "f32"]
        if self.device:
            cmd += ["--target", self.device]
        return cmd + ["-"]


class SoundDeviceSource(AudioSource):
    """PortAudio capture via the optional ``sounddevice`` package (needs libportaudio2)."""

    name = "sounddevice"

    @classmethod
    def available(cls) -> bool:
        try:
            import sounddevice  # noqa: F401
        except (ImportError, OSError):
            return False
        return True

    def start(self, callback: Callback) -> None:
        import sounddevice as sd

        def _cb(indata, frames, time_info, status):  # noqa: ARG001
            callback(indata[:, 0].copy())

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=CHUNK,
            device=self.device or None, callback=_cb,
        )
        self._stream.start()

    def stop(self) -> None:
        stream = getattr(self, "_stream", None)
        if stream:
            stream.stop()
            stream.close()


class FileSource(AudioSource):
    """Plays a 16-bit WAV file (``device``) in real time, then silence. For testing."""

    name = "file"

    def start(self, callback: Callback) -> None:
        import time
        import wave

        with wave.open(self.device) as w:
            data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
            rate = w.getframerate()
        if rate != SAMPLE_RATE:
            n = int(len(data) * SAMPLE_RATE / rate)
            data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data).astype(np.float32)
        self._running = threading.Event()
        self._running.set()

        def pump() -> None:
            i = 0
            while self._running.is_set():
                chunk = data[i:i + CHUNK]
                i += CHUNK
                if chunk.size < CHUNK:
                    chunk = np.concatenate([chunk, np.zeros(CHUNK - chunk.size, dtype=np.float32)])
                callback(chunk)
                time.sleep(CHUNK / SAMPLE_RATE)

        self._thread = threading.Thread(target=pump, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if getattr(self, "_running", None):
            self._running.clear()
            self._thread.join(timeout=1)


BACKENDS: dict[str, type[AudioSource]] = {
    "parec": ParecSource,
    "pw-record": PwRecordSource,
    "sounddevice": SoundDeviceSource,
}
TEST_BACKENDS: dict[str, type[AudioSource]] = {"file": FileSource}


def create_source(backend: str, device: str = "") -> AudioSource:
    if backend != "auto":
        cls = BACKENDS.get(backend) or TEST_BACKENDS[backend]
        if not cls.available():
            raise RuntimeError(f"audio backend {backend!r} is not available on this system")
        return cls(device)
    for cls in BACKENDS.values():
        if cls.available():
            return cls(device)
    raise RuntimeError("no audio backend found: install pulseaudio-utils or pipewire-bin")
