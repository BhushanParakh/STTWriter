"""The STT engine plugin interface.

An engine only has to implement :meth:`SttEngine.load` and :meth:`SttEngine.transcribe`
(offline, whole-utterance recognition). The core then gets live partial results by
re-transcribing the current speech segment (see :class:`RetranscribeStream`).

Engines that can stream natively (emit partial hypotheses incrementally) override
:meth:`SttEngine.open_stream` to return their own :class:`TranscriptionStream`.

All audio handed to engines is mono float32 in [-1, 1] at ``SAMPLE_RATE`` (16 kHz).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, ClassVar

import numpy as np

SAMPLE_RATE = 16_000


@dataclass
class EngineSettings:
    """Engine-independent knobs passed to every engine."""

    options: dict[str, Any] = field(default_factory=dict)  # [engines.<name>] table


class TranscriptionStream(abc.ABC):
    """One dictation session's worth of recognition state."""

    @abc.abstractmethod
    def accept(self, samples: np.ndarray) -> None:
        """Append audio (float32, 16 kHz mono)."""

    @abc.abstractmethod
    def partial(self) -> str:
        """Best current transcript of everything heard so far (may change later)."""

    def endpoint(self, had_speech: bool) -> None:
        """Hint from the VAD that the speaker paused.

        ``had_speech`` says whether the audio since the previous endpoint contained
        speech. Batch-style streams use this to commit a segment; native streams may
        ignore it.
        """

    @abc.abstractmethod
    def finish(self) -> str:
        """Flush remaining audio and return the final transcript."""


class SttEngine(abc.ABC):
    #: unique registry name, e.g. "speaches"
    name: ClassVar[str] = ""

    def __init__(self, settings: EngineSettings):
        self.settings = settings

    # -- recognition -------------------------------------------------------
    @abc.abstractmethod
    def load(self) -> None:
        """Load the model into memory. Called once, off the UI thread."""

    @abc.abstractmethod
    def transcribe(self, samples: np.ndarray) -> str:
        """Recognise a complete utterance."""

    def open_stream(self, *, segment_pause: float = 0.6, max_segment: float = 20.0) -> TranscriptionStream:
        return RetranscribeStream(self, max_segment=max_segment)


def join_text(*parts: str) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


class RetranscribeStream(TranscriptionStream):
    """Live transcription for offline engines.

    Audio is split into segments at VAD pauses. Finished segments are transcribed once
    and committed; the in-progress segment is re-transcribed on every :meth:`partial`
    call. This keeps per-refresh cost bounded by ``max_segment`` regardless of how long
    the dictation runs.
    """

    KEEP_TAIL_S = 0.3  # audio kept when dropping silence, so speech onsets aren't clipped

    def __init__(self, engine: SttEngine, max_segment: float = 20.0):
        self.engine = engine
        self.max_samples = int(max_segment * SAMPLE_RATE)
        self.committed: list[str] = []
        self._chunks: list[np.ndarray] = []
        self._n = 0
        self._tentative = ""
        self._dirty = False

    def _segment(self) -> np.ndarray:
        if len(self._chunks) > 1:
            self._chunks = [np.concatenate(self._chunks)]
        return self._chunks[0] if self._chunks else np.zeros(0, dtype=np.float32)

    def _reset(self, keep: np.ndarray | None = None) -> None:
        self._chunks = [keep] if keep is not None and keep.size else []
        self._n = sum(c.size for c in self._chunks)
        self._tentative = ""
        self._dirty = False

    def _commit(self) -> None:
        seg = self._segment()
        if seg.size:
            text = self.engine.transcribe(seg)
            if text.strip():
                self.committed.append(text.strip())
        self._reset()

    def accept(self, samples: np.ndarray) -> None:
        self._chunks.append(samples)
        self._n += samples.size
        self._dirty = True
        if self._n >= self.max_samples:
            self._commit()

    def endpoint(self, had_speech: bool) -> None:
        if had_speech:
            self._commit()
        else:
            tail = int(self.KEEP_TAIL_S * SAMPLE_RATE)
            self._reset(self._segment()[-tail:])

    def partial(self) -> str:
        if self._dirty:
            seg = self._segment()
            self._tentative = self.engine.transcribe(seg) if seg.size >= SAMPLE_RATE // 10 else ""
            self._dirty = False
        return join_text(*self.committed, self._tentative)

    def finish(self) -> str:
        self._commit()
        return join_text(*self.committed)
