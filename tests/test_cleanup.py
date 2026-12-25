import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sttw import cleanup_docker as cd
from sttw import config
from sttw.audio.vad import EnergyVad
from sttw.cleanup import SYSTEM_PROMPT, Cleaner, CleanupError, clarify_corrections, plausible
from sttw.core.session import DictationSession, SessionCallbacks, SessionOptions
from test_core import FAST, SPEECH, ScriptedSource, engine

LONG = "one two three four five six seven eight nine ten"


@pytest.fixture
def llm():
    """A fake chat-completions server whose reply is set through the yielded dict."""
    state = {"reply": "Hello.", "reason": "stop", "code": 200, "delay": 0.0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            state["requests"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            time.sleep(state["delay"])
            body = state.get("raw") or json.dumps({"choices": [
                {"message": {"content": state["reply"]}, "finish_reason": state["reason"]}]}).encode()
            try:
                self.send_response(state["code"])
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # the client gave up (timeout test)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


def cleaner(llm, **overrides):
    return Cleaner({**config.DEFAULTS["cleanup"], "url": llm["url"], **overrides})


def test_off_by_default_and_styling_validated(tmp_path):
    path = tmp_path / "c.toml"
    assert config.load(path)["cleanup"]["enabled"] is False
    assert config.set_value("cleanup.enabled", "on", path) is True
    with pytest.raises(config.ConfigError):
        config.set_value("cleanup.styling", "fancy", path)


def test_request_format(llm):
    assert cleaner(llm, styling="formal").clean("um hello") == "Hello."
    req = llm["requests"][0]
    assert req["messages"] == [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "[Styling: formal] [Structure: prose] [Context: general]\num hello"}]
    assert req["temperature"] == 0
    assert req["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.parametrize("change", [
    {"code": 500}, {"reason": "length"}, {"raw": b"not json"}, {"raw": b"{}"}, {"reply": None},
    {"reply": ""}, {"reply": "word " * 40}, {"delay": 0.6},
])
def test_falls_back_to_raw_text(llm, change):
    llm.update(change)
    assert cleaner(llm, timeout=0.3).clean(LONG) == LONG


def test_unreachable_server(llm):
    c = cleaner(llm, url="http://127.0.0.1:9")
    assert c.clean(LONG) == LONG
    with pytest.raises(CleanupError, match="cannot reach"):
        c.load(wait=0)


def test_long_text_is_skipped_without_a_request(llm):
    assert cleaner(llm, max_words=5).clean(LONG) == LONG
    assert llm["requests"] == []


def test_paragraph_breaks_are_flattened(llm):
    """A pasted newline could run a command in a terminal or send a chat message."""
    llm["reply"] = "One two three four five.\n\nSix seven eight\nnine ten."
    assert cleaner(llm).clean(LONG) == "One two three four five. Six seven eight nine ten."


def test_filler_only_becomes_empty(llm):
    llm["reply"] = ""
    assert cleaner(llm).clean("um") == ""
    assert plausible(16, 7) and not plausible(16, 3) and not plausible(10, 30)


@pytest.mark.parametrize("text, expected", [
    ("Should we go out for dinner this Saturday? No, Sunday.", "Should we go out for dinner this Saturday, I mean Sunday?"),
    ("Dinner this Saturday, no, Sunday?", "Dinner this Sunday?"),
    ("So yesterday, I mean Tuesday, I did some work.", "So Tuesday, I did some work."),
    ("Yesterday, I mean, today I did it.", "Today I did it."),
    ("See you on Monday, sorry, tomorrow.", "See you tomorrow."),
    ("Can you call Anna? No, Maria. Thanks.", "Can you call Anna, I mean Maria? Thanks."),
])
def test_corrections_are_clarified(text, expected):
    assert clarify_corrections(text) == expected


@pytest.mark.parametrize("text", [
    "Do you want tea? No, thanks.", "Is it raining? No, it's sunny.", "Is he coming? No, sadly.",
    "Is it done? No, not yet.", "Free on Saturday? No, Sunday is better for me.",
    "Not Saturday, no, Sunday.", "Open Saturday, Sunday and Monday.", "I mean what I say.",
])
def test_real_answers_are_left_alone(text):
    assert clarify_corrections(text) == text


# ---------------------------------------------------------------- session
def start_session(cleaner_):
    ready = threading.Event()
    ready.set()
    out = {"finals": [], "states": []}
    s = DictationSession(engine(), ready, ScriptedSource([SPEECH] * 4), EnergyVad(0.05),
                         SessionOptions(auto_stop=True, silence_timeout=0.2, **FAST),
                         SessionCallbacks(on_state=out["states"].append, on_final=out["finals"].append),
                         cleaner=cleaner_)
    s.start()
    return s, out


def test_session_cleans_final_text():
    class Upper:
        def clean(self, text):
            return text.upper()

    s, out = start_session(Upper())
    s.join(5)
    assert out["finals"] == ["WORD WORD"]
    assert out["states"][-2:] == ["finalizing", "cleaning"]


def test_cancel_while_cleaning_discards():
    entered, release = threading.Event(), threading.Event()

    class Slow:
        def clean(self, text):
            entered.set()
            release.wait(5)
            return text

    s, out = start_session(Slow())
    assert entered.wait(5)
    s.cancel()
    release.set()
    s.join(5)
    assert not s.is_alive() and out["finals"] == []


# ---------------------------------------------------------------- container
class FakeDocker:
    def __init__(self, image="", running=True):
        self.image, self.running, self.calls = image, running, []

    def __call__(self, argv, **kw):
        args = argv[1:]
        self.calls.append(args)
        if args[0] == "inspect":
            if not self.image:
                return subprocess.CompletedProcess(argv, 1, "", "No such object")
            ports = str(self.running).lower() + ' {"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"8011"}]}'
            return subprocess.CompletedProcess(argv, 0, self.image if ".Config.Image" in args[2] else ports, "")
        if args[0] == "rm":
            self.image = ""
        return subprocess.CompletedProcess(argv, 0, "", "")

    def ran(self, cmd):
        return [c for c in self.calls if c[0] == cmd]


def test_container_gpu_and_cpu_args():
    fake = FakeDocker()
    assert cd.start(8011, gpu=True, log=lambda m: None, run=fake) == 8011
    run = fake.ran("run")[0]
    assert "127.0.0.1:8011:8080" in run and "--gpus" in run and "-ngl" in run
    fake = FakeDocker()
    cd.start(8011, gpu=False, log=lambda m: None, run=fake)
    run = fake.ran("run")[0]
    assert "--gpus" not in run and "-ngl" not in run and "cuda" not in " ".join(run)


def test_container_reused_or_replaced_on_device_switch():
    fake = FakeDocker(image=cd.spec(gpu=True).image)
    cd.start(8011, gpu=True, log=lambda m: None, run=fake)
    assert not fake.ran("rm") and not fake.ran("run")
    cd.start(8011, gpu=False, log=lambda m: None, run=fake)
    assert fake.ran("rm") and fake.ran("run")
    assert not fake.ran("pull")  # pinned image already present


def test_stop_and_resume():
    image, url = cd.spec(gpu=True).image, "http://localhost:8011"
    up = FakeDocker(image)
    assert cd.stop(run=up) and up.ran("stop")
    assert not cd.resume(url, run=up)  # already running

    down = FakeDocker(image, running=False)
    assert not cd.stop(run=down)
    assert not cd.resume("http://localhost:9000", run=down)  # someone else's server
    assert not cd.resume("http://gpu-box:8011", run=down)
    assert not down.ran("start")
    assert cd.resume(url, run=down) and down.ran("start")

    assert not cd.stop(run=FakeDocker()) and not cd.resume(url, run=FakeDocker())  # no container

    def no_docker(argv, **kw):
        raise FileNotFoundError("docker")

    assert not cd.stop(run=no_docker) and not cd.resume(url, run=no_docker)


def test_quit_and_uninstall_stop_the_container(monkeypatch):
    from sttw import cli, ipc, service

    stopped = []
    monkeypatch.setattr(cd, "stop", lambda: stopped.append(1) or True)
    monkeypatch.setattr(service, "uninstall", lambda: None)
    monkeypatch.setattr(ipc, "send", lambda cmd: {"ok": True})
    assert cli.main(["quit"]) == 0 and len(stopped) == 1
    assert cli.main(["service", "uninstall"]) == 0 and len(stopped) == 2
    assert cli.main(["stop"]) == 0 and len(stopped) == 2  # ends a dictation, not the app
