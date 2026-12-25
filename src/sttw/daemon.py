"""The background daemon: owns the model, the overlay, the IPC socket and sessions."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from sttw import config, paths
from sttw.inject.keys import session_type

log = logging.getLogger("sttw")


def setup_logging(verbose: bool = False) -> None:
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(paths.log_file(), maxBytes=1_000_000, backupCount=2)
    file_handler.setFormatter(fmt)
    stderr = logging.StreamHandler()
    stderr.setFormatter(fmt)
    root = logging.getLogger()
    root.handlers[:] = [file_handler, stderr]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def notify(message: str) -> None:
    log.info("notify: %s", message)
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "STT Writer", "-i", "audio-input-microphone",
                          "STT Writer", message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run(verbose: bool = False) -> int:
    setup_logging(verbose)
    cfg = config.load()

    # On Wayland, Qt-native windows can't position themselves or own the clipboard
    # without focus; XWayland can. Must be decided before QApplication exists.
    if session_type() == "wayland" and cfg["ui"]["force_xwayland"] and os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

    from PySide6.QtCore import QObject, QTimer, Signal
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication

    from sttw import cleanup_docker, engines
    from sttw.audio.sources import create_source
    from sttw.audio.vad import create_vad
    from sttw.cleanup import Cleaner
    from sttw.core.session import DictationSession, SessionCallbacks, SessionOptions
    from sttw.inject.paste import Paster
    from sttw.ui.overlay import Overlay

    sock_path = str(paths.socket_path())
    if _ping(sock_path):
        print("sttw daemon is already running", file=sys.stderr)
        return 1

    app = QApplication(sys.argv[:1])
    app.setApplicationName("sttw")
    app.setQuitOnLastWindowClosed(False)

    class Bridge(QObject):
        """Marshals session-thread callbacks onto the Qt main thread."""

        state = Signal(str)
        level = Signal(float)
        partial = Signal(str)
        final = Signal(str)
        error = Signal(str)
        done = Signal()
        hotkey_press = Signal()
        hotkey_release = Signal()
        engine_failed = Signal(str)
        cleanup_failed = Signal(str)

    class Daemon:
        def __init__(self) -> None:
            self.cfg = cfg
            self.bridge = Bridge()
            self.session: DictationSession | None = None
            self.state = "idle"
            self.engine: engines.SttEngine | None = None
            self.engine_ready = threading.Event()
            self.engine_error = ""
            self.cleaner: Cleaner | None = None  # None when cleanup is off
            self.listener = None  # evdev / x11 hotkey thread
            self.key_watcher = None  # X11 key-state poller for the GNOME backend
            self._trigger_held = False
            self._last_trigger = 0.0
            self._released_at = 0.0
            self._start_when_idle = False
            self._release_poll = QTimer()
            self._release_poll.setInterval(20)
            self._release_poll.timeout.connect(self._poll_release)
            self.overlay = Overlay(cfg["ui"], on_cancel=self.cancel, on_stop=self.stop)
            self.paster = Paster(cfg, notify)

            b = self.bridge
            b.state.connect(self._on_state)
            b.level.connect(self.overlay.set_level)
            b.partial.connect(self.overlay.set_text)
            b.final.connect(self._on_final)
            b.error.connect(self._on_error)
            b.done.connect(self._on_done)
            b.hotkey_press.connect(self._on_hotkey_press)
            b.hotkey_release.connect(self._on_hotkey_release)
            b.engine_failed.connect(lambda msg: notify(f"Could not load the speech model: {msg}"))
            b.cleanup_failed.connect(lambda msg: notify(f"Transcript cleanup isn't working, inserting raw text: {msg}"))

            self._load_engine()
            self._load_cleaner()
            self._setup_hotkey()

        # -- engine --------------------------------------------------------
        def _engine_key(self, c: dict[str, Any]) -> tuple:
            e = c["engine"]
            return (e["name"], json.dumps(config.engine_options(c, e["name"])))

        def _load_engine(self) -> None:
            e = self.cfg["engine"]
            self.engine_ready = threading.Event()
            self.engine_error = ""
            ready = self.engine_ready
            try:
                cls = engines.get_engine_class(e["name"])
            except Exception as exc:
                self.engine = None
                self.engine_error = str(exc)
                notify(str(exc))
                return
            settings = engines.EngineSettings(options=config.engine_options(self.cfg, e["name"]))
            self.engine = engine = cls(settings)

            def load() -> None:
                try:
                    log.info("loading engine %s", cls.name)
                    engine.load()
                    log.info("engine %s ready", cls.name)
                    ready.set()
                except Exception as exc:
                    log.exception("engine load failed")
                    self.engine_error = str(exc)
                    self.bridge.engine_failed.emit(str(exc))

            threading.Thread(target=load, name="sttw-engine-load", daemon=True).start()

        def _load_cleaner(self) -> None:
            """(Re)create the optional cleanup client and warm its model up."""
            c = self.cfg["cleanup"]
            self.cleaner = cleaner = Cleaner(c) if c["enabled"] else None
            if cleaner is None:
                return

            def load() -> None:
                try:
                    if cleanup_docker.resume(cleaner.url):  # `sttw quit` stops it
                        log.info("started the cleanup container")
                    cleaner.load()
                    log.info("transcript cleanup ready (%s)", cleaner.model)
                except Exception as exc:
                    log.warning("cleanup warm-up failed: %s", exc)
                    if self.cleaner is cleaner:  # not disabled or replaced meanwhile
                        self.bridge.cleanup_failed.emit(str(exc))

            threading.Thread(target=load, name="sttw-cleanup-load", daemon=True).start()

        # -- hotkey --------------------------------------------------------
        # Every backend ends up calling _on_hotkey_press / _on_hotkey_release exactly
        # once per physical press/release:
        #   evdev, x11: the listener thread reports real presses and releases.
        #   gnome:      GNOME runs `sttw trigger` on press *and on every auto-repeat*
        #               (~every 30 ms while held) and never reports the release. On X11
        #               we poll the physical key state to find the release and ignore
        #               repeats; elsewhere we debounce repeats by time.
        TRIGGER_DEBOUNCE_S = 0.6  # > the usual 500 ms auto-repeat delay
        # GNOME spawns a `sttw trigger` process per auto-repeat; the slowest of them can
        # reach us shortly after the key was released. Ignore those stragglers.
        RELEASE_GRACE_S = 0.5

        def _setup_hotkey(self) -> None:
            if self.listener:
                self.listener.stop()
                self.listener = None
            if self.key_watcher:
                self.key_watcher.close()
                self.key_watcher = None
            hk, mode = self.cfg["hotkey"], self.cfg["general"]["mode"]
            backend = hk["backend"]
            press, release = self.bridge.hotkey_press.emit, self.bridge.hotkey_release.emit
            if backend == "gnome":
                self._ensure_gnome_shortcut()
                self.key_watcher = self._make_key_watcher(hk["binding"])
                if mode == "push_to_talk" and not self.key_watcher:
                    notify("Push-to-talk can't see key releases here (Wayland without access to "
                           "/dev/input: join the 'input' group). Acting as toggle for now.")
            elif backend == "x11":
                from sttw.hotkey.x11_grab import X11GrabHotkey

                try:
                    self.listener = X11GrabHotkey(hk["binding"], press, release)
                except Exception as exc:
                    notify(f"x11 hotkey unavailable: {exc}")
                    return
                self.listener.start()
            elif backend == "evdev":
                from sttw.hotkey.evdev_listener import EvdevHotkey, check_access

                problem = check_access()
                if problem:
                    notify(f"evdev hotkey unavailable: {problem}")
                    return
                self.listener = EvdevHotkey(hk["evdev_keys"], press, release)
                self.listener.start()

        def _ensure_gnome_shortcut(self) -> None:
            """Keep GNOME's shortcut in sync with the config (install/repair it)."""
            from sttw.hotkey import gnome

            hk = self.cfg["hotkey"]
            if not hk.get("manage_gnome_shortcut", True) or not gnome.available():
                return
            try:
                cur = gnome.current()
                want = gnome.toggle_command()
                if cur and cur["binding"] == hk["binding"] and cur["command"] == want:
                    return
                gnome.install(hk["binding"], want)
                log.info("installed GNOME shortcut %s -> %s", hk["binding"], want)
                if gnome.find_conflicts(hk["binding"]):
                    notify(f"{hk['binding']} is also bound to another GNOME shortcut; "
                           "run `sttw hotkey set` to resolve it")
            except Exception:
                log.exception("could not install the GNOME shortcut")

        def _make_key_watcher(self, binding: str):
            """Something that can tell when the hotkey's main key is released."""
            if session_type() == "x11":
                from sttw.hotkey.x11_grab import KeyStateWatcher

                try:
                    return KeyStateWatcher(binding)
                except Exception as exc:
                    log.warning("cannot watch hotkey state via X11: %s", exc)
            from sttw.hotkey.evdev_listener import EvdevKeyState, accelerator_to_evdev

            try:
                return EvdevKeyState(accelerator_to_evdev(binding)[-1])
            except Exception as exc:
                log.warning("cannot watch hotkey state via evdev: %s", exc)
            return None

        def trigger(self) -> dict[str, Any]:
            """A press reported by the GNOME shortcut (possibly an auto-repeat)."""
            now = time.monotonic()
            if self.key_watcher:
                if self._trigger_held or now - self._released_at < self.RELEASE_GRACE_S:
                    return {"ok": True, "note": "ignored auto-repeat"}
                self._trigger_held = True
                self._release_poll.start()
            else:
                last, self._last_trigger = self._last_trigger, now
                if now - last < self.TRIGGER_DEBOUNCE_S:  # sliding: holding keeps extending it
                    return {"ok": True, "note": "ignored auto-repeat"}
                if self.cfg["general"]["mode"] == "push_to_talk":  # no release info: toggle
                    return self.toggle()
            self._on_hotkey_press()
            return {"ok": True, "state": self.state}

        def _poll_release(self) -> None:
            try:
                held = self.key_watcher is not None and self.key_watcher.is_held()
            except Exception:
                log.exception("key state poll failed")
                held = False
            if not held:
                self._release_poll.stop()
                self._trigger_held = False
                self._released_at = time.monotonic()
                self._on_hotkey_release()

        def _on_hotkey_press(self) -> None:
            if self.cfg["general"]["mode"] == "push_to_talk":
                if self.session:  # previous one still finishing: start right after it
                    self._start_when_idle = True
                else:
                    self.start()
            elif self.session and self.state in ("finalizing", "cleaning"):
                self._start_when_idle = True  # pressed again while inserting: queue a new one
            else:
                self.toggle()

        def _on_hotkey_release(self) -> None:
            if self.cfg["general"]["mode"] == "push_to_talk":
                self._start_when_idle = False
                self.stop()

        # -- session control ----------------------------------------------
        def start(self) -> dict[str, Any]:
            if self.session:
                return {"ok": True, "state": self.state, "note": "already running"}
            if self.engine is None or (self.engine_error and not self.engine_ready.is_set()):
                msg = self.engine_error or "no engine configured"
                if self.engine is not None:
                    # e.g. the daemon started before the speaches container was up:
                    # retry in the background so the next press works.
                    self._load_engine()
                    msg += " — retrying, press again in a moment"
                self.overlay.flash_error(msg)
                return {"ok": False, "error": msg}
            g, e, a = self.cfg["general"], self.cfg["engine"], self.cfg["audio"]
            mode = g["mode"]
            opts = SessionOptions(
                auto_stop=mode == "toggle_vad",
                silence_timeout=float(g["silence_timeout"]),
                no_speech_timeout=float(g["no_speech_timeout"]),
                max_duration=float(g["max_duration"]),
                partial_interval=float(e["partial_interval"]),
                segment_pause=float(e["segment_pause"]),
                max_segment=float(e["max_segment"]),
            )
            try:
                source = create_source(a["backend"], a["device"])
                vad = create_vad(float(a["energy_threshold"]))
            except Exception as exc:
                self.overlay.flash_error(str(exc))
                return {"ok": False, "error": str(exc)}
            b = self.bridge
            cbs = SessionCallbacks(
                on_state=b.state.emit, on_level=b.level.emit, on_partial=b.partial.emit,
                on_final=b.final.emit, on_error=b.error.emit, on_done=b.done.emit,
            )
            self.session = DictationSession(self.engine, self.engine_ready, source, vad, opts, cbs,
                                            cleaner=self.cleaner)
            hint = {"toggle": "press hotkey to insert", "toggle_vad": "pause to insert",
                    "push_to_talk": "release to insert"}[mode]
            self.overlay.begin(hint)
            self.state = "listening"
            self.session.start()
            return {"ok": True, "state": "listening"}

        def stop(self) -> dict[str, Any]:
            if self.session:
                self.session.stop()
            return {"ok": True}

        def cancel(self) -> dict[str, Any]:
            if self.session:
                self.session.cancel()
                self.overlay.hide()
            return {"ok": True}

        def toggle(self) -> dict[str, Any]:
            return self.stop() if self.session else self.start()

        def _on_state(self, state: str) -> None:
            self.state = state
            self.overlay.set_state(state)

        def _on_final(self, text: str) -> None:
            log.info("final transcript: %d chars", len(text))
            self.overlay.hide()
            self.paster.insert(text)

        def _on_error(self, message: str) -> None:
            self.overlay.flash_error(message)

        def _on_done(self) -> None:
            self.session = None
            self.state = "idle"
            if self.overlay.status.text() != "Error":  # keep errors visible until they time out
                self.overlay.hide()
            if self._start_when_idle:
                self._start_when_idle = False
                QTimer.singleShot(0, self.start)

        # -- admin ---------------------------------------------------------
        def status(self) -> dict[str, Any]:
            e = self.cfg["engine"]
            return {
                "ok": True, "state": self.state, "mode": self.cfg["general"]["mode"],
                "engine": e["name"], "engine_ready": self.engine_ready.is_set(),
                "engine_error": self.engine_error, "cleanup": "on" if self.cleaner else "off",
                "hotkey_backend": self.cfg["hotkey"]["backend"],
                "pid": os.getpid(), "session_type": session_type(),
                "qt_platform": QApplication.platformName(),
            }

        def reload(self) -> dict[str, Any]:
            try:
                new = config.load()
            except Exception as exc:
                return {"ok": False, "error": f"invalid config: {exc}"}
            old_engine_key = self._engine_key(self.cfg)
            old_cleanup = self.cfg["cleanup"]
            self.cfg = new
            self.overlay.cfg = new["ui"]
            self.paster.close()
            self.paster = Paster(new, notify)
            self._setup_hotkey()
            if new["cleanup"] != old_cleanup:
                self._load_cleaner()
            if self._engine_key(new) != old_engine_key or (self.engine_error and not self.engine_ready.is_set()):
                if self.session:
                    return {"ok": False, "error": "busy; engine change applies after this session"}
                self._load_engine()
            return {"ok": True}

        def handle(self, cmd: str) -> dict[str, Any]:
            handlers = {
                "trigger": self.trigger, "toggle": self.toggle, "start": self.start, "stop": self.stop,
                "cancel": self.cancel, "status": self.status, "reload": self.reload,
            }
            if cmd == "quit":
                app.quit()
                return {"ok": True}
            if cmd not in handlers:
                return {"ok": False, "error": f"unknown command {cmd!r}"}
            return handlers[cmd]()

    daemon = Daemon()

    # -- IPC: newline-delimited JSON over a Unix socket ----------------------
    QLocalServer.removeServer(sock_path)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(sock_path):
        log.error("cannot listen on %s: %s", sock_path, server.errorString())
        return 1

    def on_connection() -> None:
        while server.hasPendingConnections():
            conn: QLocalSocket = server.nextPendingConnection()

            def on_ready(conn=conn) -> None:
                if not conn.canReadLine():
                    return
                line = bytes(conn.readLine().data()).decode(errors="replace").strip()
                try:
                    cmd = json.loads(line).get("cmd", "")
                    reply = daemon.handle(cmd)
                except Exception as exc:
                    log.exception("IPC command failed")
                    reply = {"ok": False, "error": str(exc)}
                conn.write((json.dumps(reply) + "\n").encode())
                conn.flush()
                conn.disconnectFromServer()

            conn.readyRead.connect(on_ready)
            conn.disconnected.connect(conn.deleteLater)
            on_ready()  # the request may have arrived before readyRead was connected

    server.newConnection.connect(on_connection)

    # Let Ctrl+C / SIGTERM stop the Qt loop cleanly.
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    heartbeat = QTimer()
    heartbeat.start(250)
    heartbeat.timeout.connect(lambda: None)  # lets Python handle signals

    log.info("sttw daemon listening on %s (Qt platform %s)", sock_path, QApplication.platformName())
    rc = app.exec()
    if daemon.session:
        daemon.session.cancel()
    if daemon.listener:
        daemon.listener.stop()
    daemon.paster.close()
    server.close()
    log.info("sttw daemon exiting")
    logging.shutdown()
    # Skip interpreter teardown: native libraries (onnxruntime thread pools, Qt) can
    # abort with "terminate called without an active exception" while being destroyed
    # in arbitrary order, which systemd would then treat as a crash.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(rc)


def _ping(sock_path: str) -> bool:
    from sttw.ipc import send

    try:
        return bool(send("status", timeout=0.5).get("ok"))
    except OSError:
        return False
