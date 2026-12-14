"""Voice activity detection: a simple RMS-energy detector.

It only decides where to split segments for the live preview; the speaches server runs its
own VAD before transcribing, so silence never turns into text.
"""

from __future__ import annotations

import abc

import numpy as np


class Vad(abc.ABC):
    @abc.abstractmethod
    def is_speech(self, chunk: np.ndarray) -> bool:
        """Feed a chunk; return whether speech is currently present."""


class EnergyVad(Vad):
    def __init__(self, threshold: float = 0.01):
        self.threshold = threshold

    def is_speech(self, chunk: np.ndarray) -> bool:
        return float(np.sqrt(np.mean(chunk * chunk))) > self.threshold if chunk.size else False


def create_vad(energy_threshold: float) -> Vad:
    return EnergyVad(energy_threshold)
