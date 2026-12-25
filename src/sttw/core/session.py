"""A single dictation session: mic -> VAD -> engine stream -> partial/final text.

Runs in its own thread and reports through plain callbacks, so it has no UI or
desktop dependencies and can be driven from tests with a fake source and engine.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

import numpy as np

from sttw.audio.vad import Vad
from sttw.engines.base import SAMPLE_RATE, SttEngine

log = logging.getLogger(__name__)


class Source(Protocol):
    def start(self, callback: Callable[[np.ndarray], None]) -> None: ...
    def stop(self) -> None: ...


class TextCleaner(Protocol):
    def clean(self, text: str) -> str: ...  # must not raise; returns `text` on failure


@dataclass
class SessionOptions:
    auto_stop: bool = True  # stop after `silence_timeout` of silence following speech
    silence_timeout: float = 2.0
    no_speech_timeout: float = 8.0
    max_duration: float = 300.0
    partial_interval: float = 0.4
    segment_pause: float = 0.6
    max_segment: float = 20.0


@dataclass
class SessionCallbacks:
    on_state: Callable[[str], None] = lambda state: None  # loading|listening|finalizing|cleaning
    on_level: Callable[[float], None] = lambda level: None  # 0..1 mic level
    on_partial: Callable[[str], None] = lambda text: None
    on_final: Callable[[str], None] = lambda text: None  # not called when cancelled
    on_error: Callable[[str], None] = lambda message: None
    on_done: Callable[[], None] = lambda: None  # always called last


class DictationSession(threading.Thread):
    def __init__(
        self,
        engine: SttEngine,
        engine_ready: threading.Event,
        source: Source,
        vad: Vad,
        options: SessionOptions,
        callbacks: SessionCallbacks,
        cleaner: TextCleaner | None = None,
    ):
        super().__init__(name="sttw-session", daemon=True)
        self.engine = engine
        self.engine_ready = engine_ready
        self.source = source
        self.vad = vad
        self.opts = options
        self.cb = callbacks
        self.cleaner = cleaner
        self._audio: queue.Queue[np.ndarray] = queue.Queue()
        self._stop_event = threading.Event()
        self._cancelled = False

    # -- control (any thread) ---------------------------------------------
    def stop(self) -> None:
        """Stop listening and produce the final transcript."""
        self._stop_event.set()

    def cancel(self) -> None:
        """Stop listening and discard everything."""
        self._cancelled = True
        self._stop_event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    # -- worker ------------------------------------------------------------
    def run(self) -> None:
        try:
            self._run()
        except Exception as exc:  # report, never crash the daemon
            log.exception("dictation session failed")
            self.cb.on_error(str(exc))
        finally:
            self.cb.on_done()

    def _run(self) -> None:
        # Start the mic immediately so nothing is lost while the model finishes loading.
        self.source.start(self._audio.put)
        try:
            if not self.engine_ready.is_set():
                self.cb.on_state("loading")
                while not self.engine_ready.wait(0.1):
                    if self._stop_event.is_set():
                        break
            self.cb.on_state("listening")
            text = self._listen()
        finally:
            self.source.stop()
        if self._cancelled:
            return
        if self.cleaner and text:
            self.cb.on_partial(text)  # show the complete raw text while it's being cleaned
            self.cb.on_state("cleaning")
            text = self.cleaner.clean(text)
            if self._cancelled:  # cancelled while waiting for the model
                return
        self.cb.on_final(text)

    def _listen(self) -> str:
        o = self.opts
        stream = self.engine.open_stream(segment_pause=o.segment_pause, max_segment=o.max_segment)
        start = time.monotonic()
        heard_speech = False  # anything in the whole session
        seg_speech = False  # anything since the last endpoint
        silence = 0.0  # seconds since speech was last detected
        since_endpoint = 0.0  # seconds of audio since the last endpoint
        new_audio = False
        last_partial = 0.0
        last_text = ""

        def feed(chunk: np.ndarray) -> None:
            nonlocal heard_speech, seg_speech, silence, since_endpoint, new_audio
            dur = chunk.size / SAMPLE_RATE
            rms = float(np.sqrt(np.mean(chunk * chunk))) if chunk.size else 0.0
            self.cb.on_level(min(1.0, rms * 8))
            stream.accept(chunk)
            new_audio = True
            since_endpoint += dur
            if self.vad.is_speech(chunk):
                heard_speech = seg_speech = True
                silence = 0.0
            else:
                silence += dur
            if silence >= o.segment_pause and since_endpoint >= o.segment_pause:
                stream.endpoint(seg_speech)
                seg_speech = False
                since_endpoint = 0.0

        while not self._stop_event.is_set():
            try:
                feed(self._audio.get(timeout=0.05))
                while True:  # drain backlog (e.g. audio captured while the model loaded)
                    feed(self._audio.get_nowait())
            except queue.Empty:
                pass

            now = time.monotonic()
            if seg_speech and new_audio and now - last_partial >= o.partial_interval:
                text = stream.partial()
                last_partial, new_audio = now, False
                if text != last_text:
                    last_text = text
                    self.cb.on_partial(text)

            elapsed = now - start
            if o.auto_stop and heard_speech and silence >= o.silence_timeout:
                log.info("stopping after %.1fs of silence", silence)
                break
            if o.auto_stop and not heard_speech and elapsed >= o.no_speech_timeout:
                log.info("no speech detected; cancelling")
                self._cancelled = True
                break
            if elapsed >= o.max_duration:
                log.info("max duration reached")
                break

        if self._cancelled:
            return ""
        self.cb.on_state("finalizing")
        # Let the source flush what it already captured (only if we keep the text).
        self.source.stop()
        try:
            while True:
                feed(self._audio.get_nowait())
        except queue.Empty:
            pass
        if not seg_speech:
            stream.endpoint(False)  # don't decode trailing silence
        return stream.finish()
