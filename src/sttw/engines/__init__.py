"""Engine registry: built-ins plus anything registered under the ``sttw.engines`` entry point."""

from __future__ import annotations

import importlib
from importlib.metadata import entry_points

from sttw.engines.base import (
    SAMPLE_RATE,
    EngineSettings,
    RetranscribeStream,
    SttEngine,
    TranscriptionStream,
)

__all__ = [
    "SAMPLE_RATE", "EngineSettings", "RetranscribeStream", "SttEngine",
    "TranscriptionStream", "available", "get_engine_class",
]

ENTRY_POINT_GROUP = "sttw.engines"

# Fallback for running from a source checkout without the package being installed.
_BUILTINS = {
    "speaches": "sttw.engines.speaches:SpeachesEngine",
}


def _load_ref(ref: str) -> type[SttEngine]:
    module, _, attr = ref.partition(":")
    return getattr(importlib.import_module(module), attr)


def _refs() -> dict[str, str]:
    refs = dict(_BUILTINS)
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        refs[ep.name] = ep.value
    return refs


def available() -> dict[str, type[SttEngine]]:
    out = {}
    for name, ref in sorted(_refs().items()):
        try:
            out[name] = _load_ref(ref)
        except Exception:  # a broken third-party plugin shouldn't break the app
            continue
    return out


def get_engine_class(name: str) -> type[SttEngine]:
    refs = _refs()
    if name not in refs:
        raise KeyError(f"unknown engine {name!r}; available: {', '.join(sorted(refs))}")
    return _load_ref(refs[name])
