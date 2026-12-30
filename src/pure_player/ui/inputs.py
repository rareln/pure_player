"""Shared text-entry dialogs.

Measured (round 29): the default QInputDialog shown by + New
Playlist / Rename is only ~190 px wide — far too narrow to read a
name (user: make it about twice as wide).  setMinimumWidth() before
show is ignored by the dialog (measured: min. 560 stayed ~200 px),
so the resize must happen in showEvent; the line edit is Expanding
and follows the dialog width."""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QInputDialog, QPushButton


def reset_button_hover(btn: QPushButton | None) -> None:
    """Clear stale focus / ``WA_UnderMouse`` hover styling left on a button
    after a modal dialog (``exec()``) steals pointer events and closes."""
    if btn is None:
        return

    def _sync() -> None:
        try:
            btn.clearFocus()
            pos = btn.mapFromGlobal(QCursor.pos())
            if not btn.rect().contains(pos):
                btn.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
                QCoreApplication.sendEvent(
                    btn, QEvent(QEvent.Type.Leave))
            btn.update()
        except RuntimeError:
            pass

    _sync()
    QTimer.singleShot(0, _sync)


class WideInputDialog(QInputDialog):
    def __init__(self, parent, width: int):
        super().__init__(parent)
        self._w = max(300, int(width))

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        if self.width() < self._w:
            self.resize(self._w, self.height())


def ask_text(parent, font_px: int, title: str, label: str,
             initial: str = "") -> tuple[str, bool]:
    """QInputDialog.getText replacement with a ~2.5× default width
    that scales with the current UI scale (same scale math as all
    other controls)."""
    f = max(10, int(font_px))
    dlg = WideInputDialog(parent, max(420, int(f * 34)))
    dlg.setWindowTitle(title)
    dlg.setLabelText(label)
    dlg.setTextValue(initial)
    ok = dlg.exec() == QInputDialog.Accepted
    return (dlg.textValue() if ok else ""), bool(ok)
