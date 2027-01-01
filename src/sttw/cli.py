"""Command-line interface. Keep top-level imports light: `sttw toggle` runs on every hotkey press."""

from __future__ import annotations

import argparse
import json
import sys

from sttw import __version__, config, paths
from sttw.hotkey.evdev_listener import accelerator_to_evdev as gnome_to_evdev

MODE_HELP = {
    "toggle": "press hotkey to start, press again to insert",
    "toggle_vad": "press hotkey to start; inserts after a pause (or press again)",
    "push_to_talk": "hold the hotkey while speaking, release to insert",
}

def _err(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


def _notify_daemon(cmd: str = "reload") -> None:
    from sttw import ipc

    try:
        reply = ipc.send(cmd)
    except OSError:
        return  # not running; it'll pick the config up on start
    if not reply.get("ok"):
        print(f"daemon: {reply.get('error')}", file=sys.stderr)
    else:
        print("daemon reloaded")


def _confirm(question: str, default: bool = False) -> bool:
    if not sys.stdin.isatty():
        return default
    suffix = " [Y/n] " if default else " [y/N] "
    answer = input(question + suffix).strip().lower()
    return default if not answer else answer in ("y", "yes")


# ---------------------------------------------------------------- commands
def cmd_daemon(args) -> int:
    from sttw import daemon

    return daemon.run(verbose=args.verbose)


def _stop_cleanup_container() -> None:
    from sttw import cleanup_docker as cd

    if cd.stop():
        print(f"stopped container {cd.CONTAINER!r}")


def cmd_quit(args) -> int:
    rc = cmd_ipc(args)
    _stop_cleanup_container()  # even if the daemon had already died
    return rc


def cmd_ipc(args) -> int:
    from sttw import ipc

    try:
        reply = ipc.send(args.command)
    except OSError:
        if args.command in ("toggle", "start"):
            # Hotkey pressed but daemon down: tell the user how to fix it.
            from sttw.daemon import notify

            notify("The STT Writer daemon isn't running. Start it with: sttw service install")
        return _err("daemon is not running (start it with `sttw daemon` or `sttw service install`)")
    if args.command == "status":
        for k, v in reply.items():
            if k != "ok":
                print(f"{k:15} {v}")
    elif not reply.get("ok"):
        return _err(reply.get("error", "failed"))
    return 0


def cmd_config(args) -> int:
    if args.action == "path":
        print(paths.config_file())
    elif args.action == "show":
        import tomli_w

        print(tomli_w.dumps(config.load()))
    elif args.action == "get":
        value = config.get(config.load(), args.key)
        print(json.dumps(value) if not isinstance(value, str) else value)
    elif args.action == "set":
        value = config.set_value(args.key, args.value)
        print(f"{args.key} = {json.dumps(value)}")
        _notify_daemon()
    elif args.action == "reset":
        user = config.load_user()
        node = user
        parts = args.key.split(".")
        for p in parts[:-1]:
            node = node.get(p, {})
        node.pop(parts[-1], None)
        config.save_user(user)
        print(f"{args.key} reset to default")
        _notify_daemon()
    elif args.action == "edit":
        import os
        import subprocess

        path = paths.config_file()
        if not path.exists():
            config.save_user({})
        subprocess.call([os.environ.get("EDITOR", "nano"), str(path)])
        config.load()  # validate
        _notify_daemon()
    return 0


def cmd_mode(args) -> int:
    if not args.mode:
        mode = config.load()["general"]["mode"]
        for m, desc in MODE_HELP.items():
            print(f"{'*' if m == mode else ' '} {m:13} {desc}")
        return 0
    config.set_value("general.mode", args.mode)
    print(f"mode = {args.mode}")
    cfg = config.load()
    from sttw.inject.keys import session_type

    if args.mode == "push_to_talk" and cfg["hotkey"]["backend"] == "gnome" and session_type() != "x11":
        from sttw.hotkey.evdev_listener import check_access

        if check_access():
            print("\nnote: on Wayland, push-to-talk detects the key release through /dev/input,\n"
                  "      which needs membership of the 'input' group. Until then the hotkey toggles.")
    _notify_daemon()
    return 0


def cmd_hotkey(args) -> int:
    from sttw.hotkey import gnome

    cfg = config.load()
    if args.action == "show":
        hk = cfg["hotkey"]
        print(f"backend   {hk['backend']}")
        print(f"binding   {hk['binding']}")
        if hk["backend"] == "evdev":
            print(f"evdev     {'+'.join(hk['evdev_keys'])}")
        if gnome.available():
            print(f"gnome     {gnome.current() or 'not installed'}")
        return 0

    if args.action == "remove":
        if gnome.available():
            gnome.uninstall()
            restored = gnome.restore() if args.restore else []
            for r in restored:
                print(f"restored {r}")
        print("GNOME shortcut removed")
        return 0

    # set
    binding = args.binding or cfg["hotkey"]["binding"]
    backend = args.backend or cfg["hotkey"]["backend"]
    if backend == "gnome":
        if not gnome.available():
            return _err("GNOME settings not found; use --backend x11 or evdev on other desktops")
        conflicts = gnome.find_conflicts(binding)
        if conflicts:
            print(f"{binding} is already used by:")
            for schema, key, value in conflicts:
                print(f"  {schema} {key} = {value}")
            if args.steal or _confirm("Remove it from those shortcuts? (undo with `sttw hotkey remove --restore`)"):
                gnome.steal(conflicts, binding)
                print("conflicting shortcuts updated")
            else:
                print("warning: keeping the conflict; GNOME may handle the key instead of sttw")
        gnome.install(binding)
        print(f"GNOME shortcut {binding} -> {gnome.toggle_command()}")
    else:
        if backend == "evdev":
            from sttw.hotkey.evdev_listener import typing_keys

            leaky = typing_keys(args.keys.split(",") if args.keys else gnome_to_evdev(binding))
            if leaky and gnome.available() and not args.force:
                return _err(f"with the evdev backend {', '.join(leaky)} would still reach the focused app "
                            "(holding it types/repeats).\n       On GNOME use `--backend gnome` (push-to-talk "
                            "works there too), pick non-typing keys, or pass --force.")
        if gnome.available():
            gnome.uninstall()  # avoid double triggering
            conflicts = gnome.find_conflicts(binding)
            if conflicts and (args.steal or _confirm(f"GNOME also uses {binding}; remove it there?")):
                gnome.steal(conflicts, binding)
        if backend == "x11":
            from sttw.hotkey.x11_grab import parse_accelerator

            if "super" in parse_accelerator(binding)[0] and gnome.available():
                print("warning: on GNOME, Mutter intercepts Super combos before X11 grabs see them,\n"
                      "         so the first key press leaks into the focused app. Prefer the gnome\n"
                      "         backend for <Super> shortcuts, or a combo without Super.")
            print(f"x11 hotkey: {binding}")
        else:
            from sttw.hotkey.evdev_listener import check_access, typing_keys

            keys = args.keys.split(",") if args.keys else gnome_to_evdev(binding)
            leaky = typing_keys(keys)
            config.set_value("hotkey.evdev_keys", ",".join(keys))
            print(f"evdev hotkey: {'+'.join(keys)}")
            if leaky:
                print(f"warning: evdev only listens, so {', '.join(leaky)} still reaches the focused app\n"
                      "         (holding it types/repeats). Prefer modifier-only combos or keys that don't\n"
                      "         type (e.g. KEY_RIGHTCTRL, KEY_F13..KEY_F24, KEY_PAUSE); on X11 use --backend gnome.")
            problem = check_access()
            if problem:
                print(f"warning: {problem}")
    config.set_value("hotkey.binding", binding)
    config.set_value("hotkey.backend", backend)
    _notify_daemon()
    return 0


def _speaches(cfg: dict):
    from sttw.engines import EngineSettings
    from sttw.engines.speaches import SpeachesEngine

    return SpeachesEngine(EngineSettings(config.engine_options(cfg, "speaches")))


def cmd_model(args) -> int:
    from sttw.engines.speaches import SpeachesError

    eng = _speaches(config.load())
    try:
        models = eng.list_models()
    except SpeachesError as exc:
        if args.action == "list":
            return _err(str(exc))
        models = None
    if args.action == "list":
        print(f"models on {eng.url} (* = in use):")
        for m in models:
            print(f"{'*' if m == eng.model else ' '} {m}")
        if not models:
            print("  none; install one through speaches, e.g. `curl -X POST <url>/v1/models/<model-id>`")
        return 0
    if models is not None and args.name not in models:
        print(f"warning: {args.name} is not installed on speaches yet")
    config.set_value("engines.speaches.model", args.name)
    print(f"model = {args.name}")
    _notify_daemon()
    return 0


def _read_wav(path: str):
    import wave

    import numpy as np

    from sttw.engines.base import SAMPLE_RATE

    with wave.open(path) as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV files are supported")
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
        data = data.reshape(-1, w.getnchannels()).mean(axis=1)
        rate = w.getframerate()
    if rate != SAMPLE_RATE:
        n = int(len(data) * SAMPLE_RATE / rate)
        data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data).astype(np.float32)
    return data


def cmd_transcribe(args) -> int:
    """Run an engine on a WAV file, simulating live dictation (for testing engines)."""
    import threading
    import time

    from sttw import engines
    from sttw.audio.vad import create_vad
    from sttw.core.session import DictationSession, SessionCallbacks, SessionOptions

    cfg = config.load()
    name = args.engine or cfg["engine"]["name"]
    cls = engines.get_engine_class(name)
    e = cfg["engine"]
    engine = cls(engines.EngineSettings(config.engine_options(cfg, name)))
    t0 = time.monotonic()
    engine.load()
    print(f"[{name}] loaded in {time.monotonic() - t0:.2f}s", file=sys.stderr)
    audio = _read_wav(args.wav)
    if not args.live:
        t0 = time.monotonic()
        text = engine.transcribe(audio)
        print(f"[{len(audio) / 16000:.1f}s audio in {time.monotonic() - t0:.2f}s]", file=sys.stderr)
        print(text)
        return 0

    class FileSource:
        """Plays the file into the session in real time."""

        def start(self, cb):
            def pump():
                step = 800
                for i in range(0, len(audio), step):
                    if stop.is_set():
                        return
                    cb(audio[i:i + step])
                    time.sleep(step / 16000)
                finished.set()

            threading.Thread(target=pump, daemon=True).start()

        def stop(self):
            stop.set()

    stop, finished = threading.Event(), threading.Event()
    ready = threading.Event()
    ready.set()
    result: list[str] = []
    errors: list[str] = []
    session = DictationSession(
        engine, ready, FileSource(),
        create_vad(cfg["audio"]["energy_threshold"]),
        SessionOptions(auto_stop=False, partial_interval=e["partial_interval"],
                       segment_pause=e["segment_pause"], max_segment=e["max_segment"]),
        SessionCallbacks(on_partial=lambda t: print(f"  … {t}", file=sys.stderr),
                         on_final=result.append, on_error=errors.append, on_done=finished.set),
    )
    session.start()
    # A failed session can stop playback before it reaches EOF. Wake on either event.
    finished.wait()
    session.stop()
    session.join()
    if errors:
        return _err(errors[0])
    print(result[0] if result else "")
    return 0


def _setup_speaches(args) -> int:
    """Create/reuse the speaches container, install the model, point sttw at it."""
    from sttw import speaches_docker as sd

    cfg = config.load()
    gpu = not args.speaches_cpu and sd.has_nvidia_gpu()
    model = cfg["engines"]["speaches"]["model"]
    try:
        port = sd.ensure_container(args.speaches_port, gpu)
        url = f"http://localhost:{port}"
        print("waiting for speaches to answer…")
        sd.wait_healthy(url)
        sd.ensure_model(url, model)
    except (sd.DockerSetupError, OSError) as exc:
        return _err(f"speaches setup failed: {exc}")
    if cfg["engines"]["speaches"]["url"].rstrip("/") != url:
        config.set_value("engines.speaches.url", url)
        print(f"engines.speaches.url = {url}")
    return 0


def cmd_cleanup(args) -> int:
    """Turn the optional LLM transcript cleanup on or off, or try it."""
    import time

    from sttw import cleanup_docker as cd
    from sttw.cleanup import Cleaner, CleanupError
    from sttw.docker import DockerSetupError, has_nvidia_gpu, wait_healthy

    c = config.load()["cleanup"]
    if args.action == "on":
        if args.url:
            url = args.url.rstrip("/")  # the user runs the server; leave Docker alone
        else:
            gpu = not args.cpu and has_nvidia_gpu()
            if not gpu and not args.cpu:
                print("no NVIDIA GPU found; using the CPU")
            try:
                port = cd.start(args.port, gpu, c["model"])
                url = f"http://localhost:{port}"
                print("waiting for the model (the first run downloads about 460 MB)…")
                wait_healthy(url, cd.CONTAINER, timeout=900)
            except (DockerSetupError, OSError) as exc:
                hint = "; try `sttw cleanup on --cpu`" if gpu else ""
                return _err(f"cleanup setup failed: {exc}{hint}")
        config.set_value("cleanup.url", url)
        config.set_value("cleanup.enabled", "true")
        print("cleanup on")
        _notify_daemon()
    elif args.action == "off":
        config.set_value("cleanup.enabled", "false")
        print("cleanup off")
        _notify_daemon()
        _stop_cleanup_container()
    elif args.action == "status":
        print(f"cleanup {'on' if c['enabled'] else 'off'}  {c['url']}  model={c['model']}  styling={c['styling']}")
        try:
            image = cd.current_image()
        except OSError:
            image = ""
        if image:
            print(f"container {cd.CONTAINER}: {'GPU' if 'cuda' in image else 'CPU'} ({image})")
    else:  # test
        t0 = time.monotonic()
        try:
            out = Cleaner(c).request(args.text)
        except CleanupError as exc:
            return _err(f"{exc}; is it running? `sttw cleanup on`")
        print(f"[{time.monotonic() - t0:.2f}s]", file=sys.stderr)
        print(out)
    return 0


def cmd_service(args) -> int:
    from sttw import service

    if args.action == "install":
        if args.with_speaches:
            rc = _setup_speaches(args)
            if rc:
                return rc
        where = service.install()
        print(f"service enabled and started ({where})")
    elif args.action == "uninstall":
        service.uninstall()
        _stop_cleanup_container()
        print("service disabled")
    elif args.action == "restart":
        service.restart()
        print("service restarted")
    else:
        print(service.status())
    return 0


def cmd_doctor(_args) -> int:
    import shutil

    from sttw import engines, ipc
    from sttw.audio.sources import BACKENDS
    from sttw.hotkey import gnome
    from sttw.hotkey.evdev_listener import check_access
    from sttw.inject.keys import create_key_sender, session_type

    cfg = config.load()
    ok = True

    def line(label: str, good: bool, detail: str) -> None:
        nonlocal ok
        ok &= good
        print(f"[{'ok' if good else '!!'}] {label:16} {detail}")

    print(f"sttw {__version__}  session={session_type()}")
    print(f"config: {paths.config_file()}  log: {paths.log_file()}\n")
    audio = [n for n, c in BACKENDS.items() if c.available()]
    line("audio", bool(audio), ", ".join(audio) or "install pulseaudio-utils or pipewire-bin")
    name = cfg["engine"]["name"]
    if name == "speaches":
        eng = _speaches(cfg)
        try:
            models = eng.list_models()
            line("speaches", True, eng.url)
            line("model", eng.model in models,
                 eng.model if eng.model in models else f"{eng.model} not installed — see `sttw model list`")
        except Exception as exc:
            line("speaches", False, f"{exc} — container down? `sttw service install --with-speaches`")
    else:
        try:
            engines.get_engine_class(name)
            line("engine", True, name)
        except KeyError as exc:
            line("engine", False, str(exc))
    if cfg["cleanup"]["enabled"]:
        from sttw.cleanup import Cleaner, CleanupError

        try:
            Cleaner(cfg["cleanup"]).request("hello there")
            line("cleanup", True, f"{cfg['cleanup']['model']} at {cfg['cleanup']['url']}")
        except CleanupError as exc:
            line("cleanup", False, f"{exc} — `sttw cleanup on`")
    try:
        sender = create_key_sender(cfg["inject"]["backend"])
        line("paste keys", True, sender.name if sender else "clipboard only")
        if sender:
            sender.close()
    except Exception as exc:
        line("paste keys", False, str(exc))
    if session_type() == "wayland" and not shutil.which("wl-copy") and not cfg["ui"]["force_xwayland"]:
        line("clipboard", False, "install wl-clipboard")
    hk = cfg["hotkey"]
    if hk["backend"] == "gnome":
        cur = gnome.current() if gnome.available() else None
        line("hotkey", bool(cur), f"GNOME {cur['binding']}" if cur else "not set — run `sttw hotkey set`")
        if cur and not cur["command"].endswith(" trigger"):
            line("hotkey cmd", False, "outdated GNOME shortcut; re-run `sttw hotkey set`")
        if cfg["general"]["mode"] == "push_to_talk" and session_type() != "x11":
            line("push-to-talk", False, "on Wayland needs `sttw hotkey set --backend evdev`")
    elif hk["backend"] == "x11":
        line("hotkey", session_type() == "x11", f"x11 grab {hk['binding']}")
    else:
        from sttw.hotkey.evdev_listener import typing_keys

        problem = check_access()
        line("hotkey", problem is None, problem or f"evdev {'+'.join(hk['evdev_keys'])}")
        leaky = typing_keys(hk["evdev_keys"])
        if leaky:
            line("hotkey leak", False, f"{', '.join(leaky)} also reaches apps (e.g. typed spaces); "
                 "on GNOME run `sttw hotkey set --backend gnome`")
    line("daemon", ipc.is_running(), "running" if ipc.is_running() else "not running — `sttw service install`")
    return 0 if ok else 1


def cmd_setup(args) -> int:
    """First-run: check speaches, register the hotkey, start the service."""
    from sttw import service

    print("1/3 speaches")
    if cmd_model(argparse.Namespace(action="list")):
        print("warning: dictation won't work until speaches is reachable; "
              "`sttw service install --with-speaches` can set it up in Docker")
    print("\n2/3 hotkey")
    rc = cmd_hotkey(argparse.Namespace(action="set", binding=args.binding, backend=None, keys=None,
                                       steal=args.steal))
    if rc:
        return rc
    print("\n3/3 service")
    print(f"service enabled ({service.install()})")
    print("\nDone. Press the hotkey and start talking. `sttw doctor` checks everything.")
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sttw", description="Local speech-to-text that types where your cursor is.")
    p.add_argument("--version", action="version", version=f"sttw {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("daemon", help="run the background daemon (normally via systemd)")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_daemon)

    for name, help_ in [("trigger", "hotkey pressed (what the GNOME shortcut runs)"),
                        ("toggle", "start dictation, or stop and insert"), ("start", "start dictation"),
                        ("stop", "stop and insert"), ("cancel", "stop and discard"),
                        ("status", "show daemon status"), ("reload", "re-read the config"),
                        ("quit", "stop the daemon and the cleanup container")]:
        s = sub.add_parser(name, help=help_)
        s.set_defaults(func=cmd_quit if name == "quit" else cmd_ipc, command=name)

    s = sub.add_parser("setup", help="first-run setup: check speaches, hotkey, autostart")
    s.add_argument("binding", nargs="?", default=None, help="GNOME accelerator, default <Super>space")
    s.add_argument("--steal", action="store_true", help="remove the key from conflicting shortcuts")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("config", help="view or change settings")
    cs = s.add_subparsers(dest="action", required=True)
    cs.add_parser("show")
    cs.add_parser("path")
    cs.add_parser("edit")
    g = cs.add_parser("get")
    g.add_argument("key")
    g = cs.add_parser("set", help="e.g. `sttw config set general.silence_timeout 1.5`")
    g.add_argument("key")
    g.add_argument("value")
    g = cs.add_parser("reset")
    g.add_argument("key")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("mode", help="show or set the activation mode")
    s.add_argument("mode", nargs="?", choices=config.MODES)
    s.set_defaults(func=cmd_mode)

    s = sub.add_parser("hotkey", help="configure the global shortcut")
    hs = s.add_subparsers(dest="action", required=True)
    hs.add_parser("show")
    h = hs.add_parser("set", help="e.g. `sttw hotkey set '<Super>space'`")
    h.add_argument("binding", nargs="?", help="GNOME accelerator, e.g. '<Super>space', '<Control><Alt>d'")
    h.add_argument("--backend", choices=list(config.HOTKEY_BACKENDS))
    h.add_argument("--keys", help="evdev key names, comma separated (default: derived from binding)")
    h.add_argument("--steal", action="store_true", help="remove the key from conflicting shortcuts")
    h.add_argument("--force", action="store_true", help="allow evdev combos containing typing keys")
    h = hs.add_parser("remove")
    h.add_argument("--restore", action="store_true", help="give back shortcuts sttw took over")
    s.set_defaults(func=cmd_hotkey)

    s = sub.add_parser("model", help="list the speaches models and choose one")
    ms = s.add_subparsers(dest="action", required=True)
    ms.add_parser("list")
    m = ms.add_parser("use")
    m.add_argument("name", help="model id from `sttw model list`")
    s.set_defaults(func=cmd_model)

    s = sub.add_parser("cleanup", help="optional LLM cleanup of transcripts (off by default)")
    us = s.add_subparsers(dest="action", required=True)
    u = us.add_parser("on", help="start the model in Docker (GPU if available) and enable cleanup")
    u.add_argument("--cpu", action="store_true", help="run the model on the CPU instead of the GPU")
    u.add_argument("--port", type=int, default=8011, help="host port for a new container (default 8011)")
    u.add_argument("--url", help="use a server you run yourself instead of the Docker container")
    us.add_parser("off", help="disable cleanup and stop its container")
    us.add_parser("status")
    u = us.add_parser("test", help='e.g. `sttw cleanup test "um so i think we should go"`')
    u.add_argument("text")
    s.set_defaults(func=cmd_cleanup)

    s = sub.add_parser("transcribe", help="transcribe a 16-bit WAV file")
    s.add_argument("wav")
    s.add_argument("--engine")
    s.add_argument("--live", action="store_true", help="simulate real-time dictation with partials")
    s.set_defaults(func=cmd_transcribe)

    s = sub.add_parser("service", help="manage the systemd user service")
    s.add_argument("action", choices=["install", "uninstall", "restart", "status"])
    s.add_argument("--with-speaches", action="store_true",
                   help="install: also create (or reuse) the speaches Docker container and its model")
    s.add_argument("--speaches-port", type=int, default=8000, metavar="PORT",
                   help="host port for a new speaches container (default 8000)")
    s.add_argument("--speaches-cpu", action="store_true",
                   help="use the CPU image even if an NVIDIA GPU is present")
    s.set_defaults(func=cmd_service)

    s = sub.add_parser("doctor", help="check the installation")
    s.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except config.ConfigError as exc:
        return _err(str(exc))
    except KeyboardInterrupt:
        return 130
