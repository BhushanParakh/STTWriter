#!/usr/bin/env bash
# Build dist/sttw_<version>_<arch>.deb: the app in a self-contained venv under /opt/sttw,
# using the system Python (must match the target distro's python3, e.g. 3.12 on Ubuntu 24.04).
# Requires: uv, dpkg-deb. Transcription runs on a separate speaches server.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-/usr/bin/python3}"
PYVER="$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
VERSION="$(grep -m1 '^version' "$ROOT/pyproject.toml" | cut -d'"' -f2)"
ARCH="$(dpkg --print-architecture)"
BUILD="$ROOT/build/deb"
STAGE="$BUILD/sttw_${VERSION}_${ARCH}"
OUT="$ROOT/dist/sttw_${VERSION}_${ARCH}.deb"

rm -rf "$BUILD" && mkdir -p "$STAGE" "$ROOT/dist"

echo ">> building wheel"
uv build --wheel --out-dir "$BUILD/wheel" "$ROOT" >/dev/null

echo ">> creating relocatable venv for python$PYVER"
uv venv --quiet --relocatable --python "$PY" "$STAGE/opt/sttw"
uv pip install --quiet --python "$STAGE/opt/sttw/bin/python" "$BUILD"/wheel/*.whl
# Pin the interpreter to the exact version the venv was built for (matches Depends: pythonX.Y).
for link in python python3 "python$PYVER"; do
    ln -sfn "/usr/bin/python$PYVER" "$STAGE/opt/sttw/bin/$link"
done

# Trim things the app never uses (Qt Quick/QML/designer tooling, caches).
SP="$STAGE/opt/sttw/lib/python$PYVER/site-packages"
find "$STAGE/opt/sttw" -name __pycache__ -type d -prune -exec rm -rf {} +
rm -rf "$SP"/PySide6/{Qt/qml,qml,examples,glue,include,typesystems,scripts} \
       "$SP"/PySide6/{assistant,designer,linguist,lrelease,lupdate,qmlformat,qmllint,qmlls,qmlcachegen,qmltyperegistrar}* 2>/dev/null || true
for lib in Quick Qml QmlModels QmlMeta QmlWorkerScript Designer DesignerComponents Pdf PdfWidgets \
           QuickWidgets QuickControls2 QuickTemplates2 QuickShapes QuickTest Help Sql Test Concurrent \
           OpenGLWidgets Svg SvgWidgets UiTools Xml ShaderTools Pdf; do
    rm -f "$SP"/PySide6/Qt/lib/libQt6${lib}.so* "$SP"/PySide6/Qt${lib}.*.so "$SP"/PySide6/Qt${lib}.pyi
done
# Sanity check: the trimmed venv must still import everything the daemon needs.
"$STAGE/opt/sttw/bin/python" -c "import sttw.daemon, sttw.ui.overlay, sttw.inject.paste, PySide6.QtNetwork, sttw.engines.speaches, sttw.cleanup, sttw.cleanup_docker, Xlib, evdev"

echo ">> laying out package"
install -d "$STAGE/usr/bin" "$STAGE/usr/lib/systemd/user" "$STAGE/usr/share/applications" \
           "$STAGE/usr/share/doc/sttw" "$STAGE/DEBIAN"
ln -s /opt/sttw/bin/sttw "$STAGE/usr/bin/sttw"
install -m644 "$ROOT/packaging/debian/sttw.service" "$STAGE/usr/lib/systemd/user/sttw.service"
install -m644 "$ROOT/packaging/debian/sttw.desktop" "$STAGE/usr/share/applications/sttw.desktop"
install -m644 "$ROOT/README.md" "$STAGE/usr/share/doc/sttw/README.md"
install -m755 "$ROOT/packaging/debian/postinst" "$ROOT/packaging/debian/prerm" "$STAGE/DEBIAN/"

SIZE_KB="$(du -sk "$STAGE" | cut -f1)"
cat > "$STAGE/DEBIAN/control" <<CONTROL
Package: sttw
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Installed-Size: $SIZE_KB
Depends: python$PYVER, pulseaudio-utils | pipewire-bin, libxcb-cursor0, libxkbcommon-x11-0, libegl1, libgl1, libfontconfig1, libdbus-1-3, libnotify-bin
Recommends: wl-clipboard, ydotool
Maintainer: STT Writer maintainers <noreply@localhost>
Description: Local speech-to-text dictation into any application
 Press a global hotkey, speak, and the transcription is pasted where your
 cursor is. Shows live transcription in a small overlay. Transcription runs
 on a local speaches server (OpenAI-compatible Whisper API). Supports X11
 and Wayland (GNOME).
CONTROL

echo ">> building $OUT"
dpkg-deb --root-owner-group --build -Zxz "$STAGE" "$OUT" >/dev/null
ls -lh "$OUT"
