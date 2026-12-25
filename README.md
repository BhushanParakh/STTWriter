# STT Writer (`sttw`)

Dictation for Linux. Press a global hotkey, speak, and the text is pasted wherever
your cursor is. While you talk, a glowing blob at the bottom of the screen moves with
your voice, and the transcription appears live in a bubble beneath it.

- **Transcription:** sent to a [speaches](https://github.com/speaches-ai/speaches)
  server on this machine (OpenAI-compatible Whisper API, e.g. the
  `ghcr.io/speaches-ai/speaches` Docker image on `localhost:8000`). Default model:
  `Systran/faster-distil-whisper-large-v3`.
- **Pluggable engines:** the speaches client sits behind a small interface, so another
  backend can be added (see [Adding a new engine](#adding-a-new-engine)).
- **Optional cleanup:** a tiny local LLM can fix punctuation and casing and drop fillers
  before the text is pasted. Off by default (see [Transcript cleanup](#transcript-cleanup-optional)).
- **Modes:** toggle, toggle with auto-stop on silence, or push-to-talk.
- **Desktop:** X11 and Wayland (GNOME first).

## Install

```bash
sudo apt install ./dist/sttw_0.3.0_amd64.deb
sttw setup          # as your user: checks speaches, sets <Super>space, enables autostart
sttw service install --with-speaches   # optional: run speaches in Docker for you (see below)
sttw doctor         # verifies audio, speaches + model, paste method, hotkey, daemon
```

speaches must be running and have the model installed (`sttw model list` shows what
it has). If the daemon starts before the container is up, the first hotkey press
reports the error and retries; press again once speaches is ready.

### Setting up speaches in Docker

`sttw service install --with-speaches` enables the sttw service and also makes sure a
speaches container is running:

- If a container named `speaches` already exists, it's reused (and started if stopped),
  whatever port it publishes.
- Otherwise it pulls and starts `ghcr.io/speaches-ai/speaches:latest-cuda` with
  `--gpus all` when `nvidia-smi` is present, else `:latest-cpu`. The container is named
  `speaches`, keeps downloaded models in the `speaches-cache` volume, restarts with
  Docker (`--restart unless-stopped`), and publishes its API on **127.0.0.1 only**.
- It waits for the server, downloads the configured model (`engines.speaches.model`) if
  it isn't installed yet, and sets `engines.speaches.url` to match the port.

| Flag | |
|---|---|
| `--speaches-port PORT` | Host port for a new container (default 8000). |
| `--speaches-cpu` | Use the CPU image even if an NVIDIA GPU is present. |

You need Docker access (the `docker` group) and, for the GPU image, the NVIDIA Container
Toolkit. `sttw service uninstall` leaves the container alone, since other tools may use
it; remove it with `docker rm -f speaches`.

### Configuring speaches

All speaches settings live in the `[engines.speaches]` table of the config. Change them
with `sttw config set engines.speaches.<key> <value>`; the running daemon picks them up.

| Key | Default | |
|---|---|---|
| `url` | `http://localhost:8000` | The speaches endpoint. Point it at another port or another machine. |
| `model` | `Systran/faster-distil-whisper-large-v3` | Any model from `sttw model list` (`sttw model use <id>` sets this). |
| `language` | `""` | ISO code such as `en`. Empty lets Whisper detect the language. |
| `timeout` | `30` | Seconds per request. |

### Transcript cleanup (optional)

With cleanup on, the final transcript goes through **S1-mini** by **Superwhisper**, a 0.6B
model that only does this job: it adds punctuation and casing, removes fillers and false
starts, and writes out numbers and dates. It is off by default.

```bash
sttw cleanup on            # NVIDIA GPU if there is one, otherwise the CPU
sttw cleanup on --cpu      # keep it off the GPU
sttw cleanup test "um so i think we should uh meet at three pm"
sttw cleanup status
sttw cleanup off           # also stops the container, freeing its memory
```

`sttw cleanup on` runs the model with llama.cpp in a container named `sttw-cleanup`,
published on 127.0.0.1 only. Run it again with or without `--cpu` to switch device.
`sttw quit` and `sttw service uninstall` stop the container too, and the daemon starts it
again when it next runs with cleanup on. The speaches container is always left running.

| Measured on an RTX 2050 / Core Ultra 7 165H | 20 words | 100 words | Memory |
|---|---|---|---|
| GPU | 0.13 s | 0.7 s | about 700 MiB VRAM |
| CPU | 0.4 s | 2.0 s | about 1 GB RAM |

The GPU also has to hold the Whisper model (about 2 GB). If other programs fill the VRAM,
use `--cpu` or stop them. `docker pause` does not release a container's VRAM; `docker stop` does.

| Key (`sttw config set cleanup.<key>`) | Default | |
|---|---|---|
| `styling` | `semi-formal` | `casual`, `semi-casual`, `semi-formal` or `formal`. |
| `timeout` | `8` | Seconds to wait before inserting the raw text instead. |
| `max_words` | `200` | Longer dictations are inserted without cleanup. |
| `url` | `http://localhost:8011` | Set by `sttw cleanup on`; `--url` uses your own server running S1-mini. |

- If cleanup fails, times out or returns something implausible, the raw transcript is inserted.
- Spoken corrections are resolved ("this Saturday? No, Sunday." becomes "this Sunday?"). This is
  a judgement call, so a short real answer such as "Tea? No, coffee." is also treated as one.
- The model only sees text, so it can't recover words Whisper misheard, and it can
  occasionally change wording. The live preview always shows the raw transcript.
- English only; leave it off when dictating in other languages.
- The [S1-mini licence](https://huggingface.co/superwhisper/s1-mini/blob/main/LICENSE) is
  Apache 2.0 plus a term requiring its name to be kept.

The default hotkey `<Super>space` is GNOME's "switch input source" shortcut. `sttw setup`
offers to remove it from there. Use `sttw hotkey remove --restore` to give it back.

### From source (development)

```bash
uv venv -p /usr/bin/python3.12 .venv && uv pip install -p .venv/bin/python -e '.[dev]'
.venv/bin/sttw daemon -v            # in one terminal
.venv/bin/sttw toggle               # in another (or bind it to a key)
make test                           # unit tests
make deb                            # build dist/sttw_<ver>_<arch>.deb
```

## Usage

| Command | |
|---|---|
| `sttw toggle` / `start` / `stop` / `cancel` | Control dictation from scripts. |
| `sttw trigger` | What the GNOME shortcut runs. It ignores key auto-repeat and follows the current mode. |
| `sttw mode [toggle\|toggle_vad\|push_to_talk]` | Show or set the activation mode. |
| `sttw hotkey set '<Control><Alt>d' [--steal]` | Change the shortcut (GNOME accelerator syntax). |
| `sttw hotkey set '<Super>space' --backend gnome\|x11\|evdev` | Choose a hotkey backend (see below). |
| `sttw model list` / `use <model-id>` | Show the models on the speaches server and pick one. |
| `sttw cleanup on [--cpu]` / `off` / `status` / `test <text>` | Manage the optional LLM cleanup. |
| `sttw config show` / `get` / `set <key> <value>` / `reset <key>` / `edit` | Change settings. The running daemon reloads automatically. |
| `sttw service install [--with-speaches]` / `uninstall` / `restart` / `status` | Manage the systemd user service; `--with-speaches` also sets up the speaches container. |
| `sttw transcribe file.wav [--live]` | Transcribe a 16-bit WAV file. `--live` simulates dictation with partial results. |
| `sttw status`, `sttw doctor` | Show daemon state and run health checks. |

### Modes

- **`toggle_vad`** (default): press the hotkey and speak. The text is inserted after
  `general.silence_timeout` seconds of silence, or sooner if you press the hotkey again.
  If you say nothing for `general.no_speech_timeout` seconds, the session cancels.
- **`toggle`**: press to start, press again to insert.
- **`push_to_talk`**: hold the hotkey while speaking and release it to insert.

If you'd rather insert only when you say so, use `toggle`. You can also lengthen the
auto-stop pause with `sttw config set general.silence_timeout 5`.

### Hotkey backends

| Backend | Sessions | Push-to-talk | Notes |
|---|---|---|---|
| `gnome` (default) | X11 + Wayland | yes (on Wayland the release is read from `/dev/input`, so you need to be in the `input` group) | A GNOME custom shortcut runs `sttw trigger`. GNOME fires the shortcut again on every key auto-repeat (about every 30 ms while held), so the daemon ignores those repeats. On X11 it detects the release by polling the physical key state. The daemon installs and repairs the shortcut itself. |
| `x11` | X11 | yes | An X server key grab. Avoid `<Super>` combos on GNOME: Mutter intercepts Super first, so the first key press leaks into the app. |
| `evdev` | any | yes | Reads `/dev/input`, so you need to be in the `input` group. It only listens and doesn't block the keys, so a key that types (like Space) still reaches the app and repeats while held. Use modifier-only combos or keys that don't type (`KEY_RIGHTCTRL`, `KEY_F13`…). Mainly for push-to-talk on Wayland. |

You can also click **Insert** or **✕** (cancel) on the panel. The panel never takes
keyboard focus, so the text always goes to the window you were typing in.

### Useful settings

```bash
sttw config set general.silence_timeout 1.5
sttw config set engines.speaches.url http://localhost:8000
sttw config set engines.speaches.language en     # skip Whisper's language detection
sttw config set engine.partial_interval 1.5      # fewer live-preview requests
sttw config set audio.device <pulse-source-name> # from `pactl list short sources`
sttw config set inject.append_space false
sttw config set inject.terminal_paste_keys ctrl+shift+v
sttw config set ui.blob.colors '#22d3ff,#ff3fa4,#6a5cff'   # the blob's layer colours
sttw config set ui.blob.size 72                  # also: layers, gain, wobble, speed, glow
sttw config set ui.width 720                     # text bubble width in px
```

## How it works

```
 hotkey (GNOME shortcut → `sttw toggle`, or evdev listener)
        │  JSON over $XDG_RUNTIME_DIR/sttw.sock
        ▼
 daemon (Qt main thread) ──► Overlay (frameless, always-on-top, never focused)
        │
        ▼
 DictationSession (thread):  AudioSource ─► VAD ─► engine.open_stream()
        │                    parec/pw-record   energy   .accept() .partial() .endpoint() .finish()
        │                                                  └─► HTTP POST /v1/audio/transcriptions (speaches)
        ▼
 Paster: save clipboard → set text → send Ctrl+V (or Ctrl+Shift+V in terminals) → restore clipboard
```

| Package | Responsibility |
|---|---|
| `sttw/engines/` | The engine interface (`base.py`), registry, and the speaches client (`speaches.py`). |
| `sttw/core/session.py` | Session state machine: VAD segmentation, partial results, auto-stop, cancel. No UI or desktop code. |
| `sttw/cleanup.py`, `sttw/cleanup_docker.py` | The optional LLM cleanup client and its container. |
| `sttw/audio/` | Mic capture (`parec`, `pw-record`, optional `sounddevice`) and an energy VAD that splits segments. |
| `sttw/inject/` | Keystroke senders (X11 XTest, uinput, ydotool) and the clipboard paste flow. |
| `sttw/hotkey/` | GNOME custom-shortcut management and the evdev listener. |
| `sttw/ui/overlay.py` | The popup: an animated voice blob above the live-transcript bubble. |
| `sttw/daemon.py`, `sttw/cli.py` | The background process and the command line. |

**Live text with non-streaming models.** Whisper transcribes whole utterances rather
than streaming. The core therefore splits audio at short pauses (`engine.segment_pause`).
Each finished segment is transcribed once and kept. The segment still in progress is
re-transcribed every `engine.partial_interval` seconds to update the live text. This
bounds the cost of each refresh, so long dictations stay responsive. Engines that stream
natively provide their own stream and skip this step.

**Silence.** Whisper tends to invent text ("Thank you.") from silence, so every request
sets speaches' `vad_filter=true` and the server drops non-speech audio first.

### Wayland

- **Paste keys:** sent through a uinput virtual keyboard (needs write access to
  `/dev/uinput`, for example via the `input` group with a udev rule), with `ydotool` as
  the fallback.
- **Overlay and clipboard:** run through XWayland (`ui.force_xwayland = true`) so the
  panel can position itself and own the clipboard. If that's turned off, the panel is
  placed by the compositor and the clipboard goes through `wl-copy`.
- **Hotkey:** the GNOME shortcut works the same on Wayland.

If no way of sending keys is available, the text is left on the clipboard and a
notification tells you to paste it.

## Adding a new engine

Implement two methods and register the class:

```python
# mypkg/my_engine.py
import numpy as np
from sttw.engines import SttEngine

class MyEngine(SttEngine):
    name = "my-engine"

    def load(self) -> None:          # called once, in a background thread
        self.client = ...            # options from [engines.my-engine] are in self.settings.options

    def transcribe(self, samples: np.ndarray) -> str:   # float32 mono 16 kHz
        return self.client.run(samples)
```

```toml
# mypkg/pyproject.toml
[project.entry-points."sttw.engines"]
"my-engine" = "mypkg.my_engine:MyEngine"
```

Then run `sttw config set engine.name my-engine`. Engines that stream natively
override `open_stream()` to return their own `TranscriptionStream`.

## Files

- Config: `~/.config/sttw/config.toml`
- Log: `~/.local/state/sttw/sttw.log`, plus `journalctl --user -u sttw`
