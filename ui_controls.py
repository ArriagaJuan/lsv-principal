"""Qt controls that avoid changing settings while users scroll the form."""
from PySide6 import QtCore, QtGui, QtWidgets


def _scroll_parent_area(control, event):
    parent = control.parentWidget()
    while parent is not None and not isinstance(parent, QtWidgets.QAbstractScrollArea):
        parent = parent.parentWidget()
    if parent is None:
        event.ignore()
        return

    viewport = parent.viewport()
    forwarded = QtGui.QWheelEvent(
        QtCore.QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint())),
        event.globalPosition(),
        event.pixelDelta(),
        event.angleDelta(),
        event.buttons(),
        event.modifiers(),
        event.phase(),
        event.inverted(),
        event.source(),
    )
    QtWidgets.QApplication.sendEvent(viewport, forwarded)
    event.accept()


class WheelSafeComboBox(QtWidgets.QComboBox):
    """Only scrolls choices while its popup is open."""

    def wheelEvent(self, event):
        if self.view().isVisible():
            super().wheelEvent(event)
        else:
            _scroll_parent_area(self, event)


class WheelSafeSpinBox(QtWidgets.QSpinBox):
    """Lets wheel events bubble to the surrounding scroll area."""

    def wheelEvent(self, event):
        _scroll_parent_area(self, event)


class WheelSafeDoubleSpinBox(QtWidgets.QDoubleSpinBox):
    """Lets wheel events bubble to the surrounding scroll area."""

    def wheelEvent(self, event):
        _scroll_parent_area(self, event)
