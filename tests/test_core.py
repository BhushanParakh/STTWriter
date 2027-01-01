import threading
import time

import numpy as np
import pytest

from sttw import config
from sttw.audio.vad import EnergyVad
from sttw.cli import gnome_to_evdev
from sttw.core.session import DictationSession, SessionCallbacks, SessionOptions
from sttw.engines.base import SAMPLE_RATE, EngineSettings, RetranscribeStream, SttEngine
from sttw.hotkey.gnome import _normalize

SPEECH = np.full(800, 0.2, dtype=np.float32)  # 50 ms "loud" chunk
SILENCE = np.zeros(800, dtype=np.float32)


class FakeEngine(SttEngine):
    """Transcribes audio as one word per 100 ms of loud signal."""

    name = "fake"

    def load(self):
        pass

    def transcribe(self, samples):
        self.calls = getattr(self, "calls", 0) + 1
        loud = int(np.sum(np.abs(samples) > 0.1) // (SAMPLE_RATE // 10))
        return " ".join(["word"] * loud)


class ScriptedSource:
    def __init__(self, chunks, then_silence=True):
        self.chunks = chunks
        self.then_silence = then_silence
        self._go = threading.Event()

    def start(self, cb):
        self._go.set()

        def pump():
            for c in self.chunks:
                if not self._go.is_set():
                    return
                cb(c)
                time.sleep(0.002)
            while self.then_silence and self._go.is_set():
                cb(SILENCE)
                time.sleep(0.002)

        threading.Thread(target=pump, daemon=True).start()

    def stop(self):
        self._go.clear()


def engine():
    return FakeEngine(EngineSettings())


def run_session(source, opts, stop_after=None):
    ready = threading.Event()
    ready.set()
    out = {"final": None, "partials": [], "states": []}
    cbs = SessionCallbacks(
        on_state=out["states"].append,
        on_partial=out["partials"].append,
        on_final=lambda t: out.__setitem__("final", t),
    )
    s = DictationSession(engine(), ready, source, EnergyVad(0.05), opts, cbs)
    s.start()
    if stop_after is not None:
        time.sleep(stop_after)
        s.stop()
    s.join(timeout=10)
    assert not s.is_alive()
    return s, out


# ---------------------------------------------------------------- stream
def test_retranscribe_commits_segments_and_drops_silence():
    eng = engine()
    st = RetranscribeStream(eng)
    for _ in range(4):
        st.accept(SPEECH)  # 200 ms -> "word word"
    assert st.partial() == "word word"
    st.endpoint(had_speech=True)
    assert st.committed == ["word word"]
    for _ in range(10):
        st.accept(SILENCE)
    st.endpoint(had_speech=False)
    assert st._n == int(RetranscribeStream.KEEP_TAIL_S * SAMPLE_RATE)  # only the tail is kept
    st.accept(SPEECH)
    st.accept(SPEECH)
    assert st.finish() == "word word word"


def test_retranscribe_forces_commit_on_long_segment():
    st = RetranscribeStream(engine(), max_segment=0.5)
    for _ in range(12):  # 600 ms
        st.accept(SPEECH)
    assert st.committed, "segment longer than max_segment should be committed"


# ---------------------------------------------------------------- session
FAST = dict(partial_interval=0.0, segment_pause=0.1)


def test_toggle_vad_stops_after_silence():
    src = ScriptedSource([SPEECH] * 6)
    _, out = run_session(src, SessionOptions(auto_stop=True, silence_timeout=0.2, **FAST))
    assert out["final"] == "word word word"
    assert out["partials"]
    assert out["states"][-1] == "finalizing"


def test_toggle_waits_for_manual_stop():
    src = ScriptedSource([SPEECH] * 4)
    s, out = run_session(src, SessionOptions(auto_stop=False, **FAST), stop_after=0.5)
    assert out["final"] == "word word"


def test_cancel_discards():
    src = ScriptedSource([SPEECH] * 4)
    ready = threading.Event()
    ready.set()
    finals = []
    s = DictationSession(engine(), ready, src, EnergyVad(0.05), SessionOptions(auto_stop=False, **FAST),
                         SessionCallbacks(on_final=finals.append))
    s.start()
    time.sleep(0.2)
    s.cancel()
    s.join(5)
    assert finals == [] and s.cancelled


def test_no_speech_cancels_in_vad_mode():
    src = ScriptedSource([])
    s, out = run_session(src, SessionOptions(auto_stop=True, no_speech_timeout=0.2, **FAST))
    assert out["final"] is None and s.cancelled


def test_audio_captured_while_model_loads_is_kept():
    ready = threading.Event()
    finals = []
    src = ScriptedSource([SPEECH] * 4)
    s = DictationSession(engine(), ready, src, EnergyVad(0.05),
                         SessionOptions(auto_stop=True, silence_timeout=0.2, **FAST),
                         SessionCallbacks(on_final=finals.append))
    s.start()
    time.sleep(0.2)  # source already running, engine not ready
    ready.set()
    s.join(5)
    assert finals == ["word word"]


# ---------------------------------------------------------------- config
def test_config_set_and_coerce(tmp_path):
    path = tmp_path / "c.toml"
    assert config.set_value("general.silence_timeout", "1.5", path) == 1.5
    assert config.set_value("inject.append_space", "no", path) is False
    assert config.set_value("hotkey.evdev_keys", "KEY_LEFTCTRL, KEY_SPACE", path) == ["KEY_LEFTCTRL", "KEY_SPACE"]
    assert config.set_value("engines.my-engine.beam", "4", path) == "4"
    cfg = config.load(path)
    assert cfg["general"]["silence_timeout"] == 1.5
    assert cfg["engine"]["name"] == "speaches"  # defaults preserved
    assert cfg["engines"]["speaches"]["url"] == "http://localhost:8000"
    assert config.set_value("engines.speaches.timeout", "5", path) == 5.0
    with pytest.raises(config.ConfigError):
        config.set_value("general.mode", "bogus", path)
    with pytest.raises(config.ConfigError):
        config.set_value("nope.key", "1", path)


def test_hotkey_helpers():
    assert gnome_to_evdev("<Super>space") == ["KEY_LEFTMETA", "KEY_SPACE"]
    assert gnome_to_evdev("<Control><Alt>d") == ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_D"]
    assert _normalize("<Super>space") == _normalize("<super>Space")
    assert _normalize("<Shift><Super>space") == _normalize("<Super><Shift>space")
    assert _normalize("<Primary>x") == _normalize("<Control>x")


def test_registry_lists_builtins():
    from sttw import engines

    names = set(engines.available())
    assert "speaches" in names


def test_accelerator_parsing_and_leaky_keys():
    from sttw.hotkey.evdev_listener import typing_keys
    from sttw.hotkey.x11_grab import parse_accelerator

    assert parse_accelerator("<Super>space") == (["super"], "space")
    assert parse_accelerator("<Control><Alt>d") == (["control", "alt"], "d")
    assert typing_keys(["KEY_LEFTMETA", "KEY_SPACE"]) == ["KEY_SPACE"]
    assert typing_keys(["KEY_RIGHTCTRL"]) == []
    assert typing_keys(["KEY_F13"]) == []


# ---------------------------------------------------------------- speaches engine
@pytest.fixture
def stub_speaches():
    """A fake speaches server on a random port that records the last transcription request."""
    import email.parser
    import json
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {"models": ["test-model"], "transcription_posts": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._json("OK")
            else:
                self._json({"data": [{"id": m} for m in seen["models"]]})

        def do_POST(self):
            if self.path.startswith("/v1/models/"):  # model install
                seen["models"].append(self.path[len("/v1/models/"):])
                self._json({})
                return
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            # Parse multipart with the email parser: prepend the Content-Type header.
            msg = email.parser.BytesParser().parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + raw)
            parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                     for p in msg.get_payload()}
            seen.update(path=self.path, parts=parts)
            seen["transcription_posts"] += 1
            if seen.get("fail_after") is not None and seen["transcription_posts"] > seen["fail_after"]:
                self._json({"error": "transcription failed"}, code=503)
                return
            self._json({"text": " hello world "})

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    srv.shutdown()


def test_speaches_engine_posts_wav_and_parses_text(stub_speaches):
    import io
    import wave

    from sttw.engines.speaches import SpeachesEngine

    url, seen = stub_speaches
    eng = SpeachesEngine(EngineSettings({"url": url + "/", "model": "test-model", "language": "en"}))
    eng.load()  # model check + warm-up request
    assert eng.transcribe(SPEECH) == "hello world"
    assert seen["path"] == "/v1/audio/transcriptions"
    parts = seen["parts"]
    assert parts["model"] == b"test-model" and parts["language"] == b"en"
    assert parts["vad_filter"] == b"true"
    with wave.open(io.BytesIO(parts["file"])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (SAMPLE_RATE, 1, 2)
        assert w.getnframes() == SPEECH.size


def test_speaches_engine_errors(stub_speaches):
    from sttw.engines.speaches import SpeachesEngine, SpeachesError

    url, _ = stub_speaches
    with pytest.raises(SpeachesError, match="not available"):
        SpeachesEngine(EngineSettings({"url": url, "model": "missing"})).load()
    with pytest.raises(SpeachesError, match="cannot reach"):
        SpeachesEngine(EngineSettings({"url": "http://127.0.0.1:9", "timeout": 2})).transcribe(SPEECH)


@pytest.mark.parametrize("duration, fail, returncode", [(2, True, 1), (0.05, True, 1), (0.2, False, 0)])
def test_live_transcribe_exits_after_engine_failure_or_success(stub_speaches, tmp_path, monkeypatch,
                                                               duration, fail, returncode):
    import subprocess
    import sys
    import wave

    url, seen = stub_speaches
    if fail:
        seen["fail_after"] = 1  # model warm-up works; transcription fails
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config.save_user({"engines": {"speaches": {"url": url, "model": "test-model"}},
                      "engine": {"partial_interval": 0.0}})
    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        samples = np.full(int(SAMPLE_RATE * duration), 8192, dtype="<i2")
        w.writeframes(samples.tobytes())

    result = subprocess.run([sys.executable, "-m", "sttw", "transcribe", str(wav), "--live"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == returncode, result.stderr
    assert seen["transcription_posts"] >= 2
    if fail:
        assert "HTTP 503" in result.stderr
        assert not result.stdout.strip()
    else:
        assert result.stdout.strip() == "hello world"


# ---------------------------------------------------------------- speaches docker setup
class FakeDocker:
    """Records docker invocations and answers `inspect` from a canned state."""

    def __init__(self, existing=None, info_ok=True):
        self.calls = []
        self.existing = existing  # None or "true {json bindings}" / "false {...}"
        self.info_ok = info_ok

    def __call__(self, argv, **kw):
        import subprocess

        self.calls.append(argv[1:])
        cmd = argv[1]
        if cmd == "info":
            return subprocess.CompletedProcess(argv, 0 if self.info_ok else 1, "27.0", "permission denied")
        if cmd == "inspect":
            if self.existing is None:
                return subprocess.CompletedProcess(argv, 1, "", "No such object")
            return subprocess.CompletedProcess(argv, 0, self.existing, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_docker_creates_gpu_container_on_localhost():
    from sttw import speaches_docker as sd

    fake = FakeDocker()
    assert sd.ensure_container(8011, gpu=True, log=lambda m: None, run=fake) == 8011
    run = next(c for c in fake.calls if c[0] == "run")
    assert ["--gpus", "all"] == run[run.index("--gpus"):run.index("--gpus") + 2]
    assert "127.0.0.1:8011:8000" in run and "speaches-cache:/home/ubuntu/.cache/huggingface" in run
    assert run[-1].endswith(":latest-cuda")
    assert ["pull", run[-1]] in fake.calls
    cpu = sd.run_args(8000, gpu=False)
    assert "--gpus" not in cpu and cpu[-1].endswith(":latest-cpu")


def test_docker_reuses_or_starts_existing_container():
    from sttw import speaches_docker as sd

    bindings = '{"8000/tcp":[{"HostIp":"","HostPort":"8123"}]}'
    running = FakeDocker(existing=f"true {bindings}")
    assert sd.ensure_container(8000, gpu=True, log=lambda m: None, run=running) == 8123
    assert not any(c[0] in ("run", "start", "pull") for c in running.calls)
    stopped = FakeDocker(existing=f"false {bindings}")
    sd.ensure_container(8000, gpu=True, log=lambda m: None, run=stopped)
    assert ["start", "speaches"] in stopped.calls


def test_docker_unreachable_is_reported():
    from sttw import speaches_docker as sd

    with pytest.raises(sd.DockerSetupError, match="docker"):
        sd.ensure_container(8000, gpu=False, log=lambda m: None, run=FakeDocker(info_ok=False))


def test_docker_wait_and_install_model(stub_speaches):
    from sttw import speaches_docker as sd

    url, seen = stub_speaches
    sd.wait_healthy(url, timeout=5)
    sd.ensure_model(url, "test-model", log=lambda m: None)  # already there: no POST
    assert seen["models"] == ["test-model"]
    sd.ensure_model(url, "Systran/other-model", log=lambda m: None)
    assert seen["models"][-1] == "Systran/other-model"
