"""Smoke tests for the popup, rendered offscreen (no display needed)."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from sttw import config  # noqa: E402
from sttw.ui.overlay import Overlay  # noqa: E402


@pytest.fixture(scope="module")
def overlay():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    ov = Overlay(config.DEFAULTS["ui"], on_cancel=lambda: None, on_stop=lambda: None)
    yield ov
    ov.hide()
    app.processEvents()


def test_bubble_grows_with_text_and_shrinks_back(overlay):
    overlay.begin("release to insert")
    one_line = overlay.height()
    overlay.set_text("word " * 120)
    overlay._reposition()
    assert overlay.height() > one_line
    overlay.begin("release to insert")  # next session starts compact again
    assert overlay.height() == one_line


def test_error_hides_insert_and_blob_paints(overlay):
    overlay.flash_error("boom")
    assert overlay.done_btn.isHidden()
    img = overlay.blob.grab().toImage()
    centre = img.pixelColor(img.width() // 2, img.height() // 2)
    assert centre.alpha() > 0  # something was drawn where the blob sits
    overlay.set_state("listening")
    assert not overlay.done_btn.isHidden()
