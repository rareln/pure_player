"""MainWindow responsibility-sliced controller mixins."""
from __future__ import annotations

from pure_player.ui.controllers.capture_ctrl import CaptureControllerMixin
from pure_player.ui.controllers.cd_ctrl import CdControllerMixin
from pure_player.ui.controllers.cover_import import ImportCoverControllerMixin
from pure_player.ui.controllers.media_chrome import MediaChromeControllerMixin

__all__ = [
    "CaptureControllerMixin",
    "CdControllerMixin",
    "ImportCoverControllerMixin",
    "MediaChromeControllerMixin",
]
