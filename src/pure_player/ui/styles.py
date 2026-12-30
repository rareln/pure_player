"""Studio dark theme — palette identical to pure_gain/pure_ripper,
fixed 100% layout token spec + optional Bold Text visibility mode."""
from __future__ import annotations

import sys
from dataclasses import dataclass, replace

BASE = "#121316"
PANEL = "#181A1F"
SURFACE = "#1F2229"
# v1.5.1a: slightly lifted zebra-stripe rows for track/queue tables so
# alternating bands read cleanly while preserving the dark studio look.
ROW_EVEN = BASE        # "#121316"
ROW_ODD = "#1C2027"    # slightly brighter than PANEL (#181A1F)
ROW_LIT = "#262B35"    # hover / selection row (clear contrast over ROW_ODD)
BORDER = "#2A2E37"
TEXT = "#ECEEF2"
TEXT_MED = "#CDD3E0"   # middle weight line / table headers (v1.5.1 brightened)
TEXT_SUB = "#C0C7D6"   # secondary line on the capture signal path
TEXT_DIM = "#AEB6C8"   # dim metadata / captions (v1.5.1 brightened from #8E95A5)
ACCENT = "#D4A359"
ACCENT_TINT = "#1FD4A359"
SUCCESS_TINT = "#1F34D399"
SUCCESS = "#34D399"
ERROR = "#F87171"

# Mac Phase 1: macOS system fonts appended as FALLBACKS only — the
# Linux order (Noto/Inter first, JetBrains Mono first) is untouched;
# Qt picks the first family that exists on the host.
UI_FONT = ('"Noto Sans CJK JP", "Inter", "Segoe UI", '
           '"Hiragino Sans", "SF Pro Text", sans-serif')
MONO_FONT = ('"JetBrains Mono", "Hack", "Noto Sans Mono CJK JP", '
             '"SF Mono", "Menlo", monospace')
_MAC_UI_FONT = ('"Hiragino Sans", "SF Pro Text", '
                '"Noto Sans CJK JP", sans-serif')
_MAC_MONO_FONT = ('"SF Mono", "Menlo", "Monaco", '
                  '"JetBrains Mono", monospace')


def ui_font() -> str:
    """Active platform UI font stack (avoids macOS missing-family
    alias scan while keeping Linux order identical)."""
    return _MAC_UI_FONT if sys.platform == "darwin" else UI_FONT


def mono_font() -> str:
    """Active platform monospace CSS stack."""
    return _MAC_MONO_FONT if sys.platform == "darwin" else MONO_FONT


def mono_family() -> str:
    """Primary monospace family name for direct QFont() calls."""
    return "SF Mono" if sys.platform == "darwin" else "JetBrains Mono"


@dataclass
class ScaleSpec:
    mode: str
    factor: float          # always 1.0 (100% layout token spec)
    font: int              # base px
    font_sm: int
    font_lg: int
    row_h: int             # list row height
    cover: int             # grid card width
    sidebar_w: int
    header_h: int
    bar_h: int
    pad: int
    btn_h: int
    knob: int              # eq slider width
    bold_ui: bool = False  # Text Visibility: bold main UI typography

    def s(self, v: int) -> int:
        return int(v * self.factor)


SPECS = {
    # UI Scale is fixed at 100% across all environments (Kubuntu / iMac Pro /
    # Mac Studio + 55" TV). ScaleSpec remains the single layout-token table
    # (header 56px, footer 76px, uniform 34px control line).
    "100": ScaleSpec("100", 1.0, 13, 11, 16, 38, 190, 240, 56, 76,
                     8, 34, 34, False),
}


def page_margins(sp: ScaleSpec) -> tuple:
    """design-finish round 1: the CONTENT of all nine main pages
    (Artists/Albums/Recently Added/Radio/Capture/Audio CD/LIBRARY
    pages/COVER VIEW/EQUALIZER) starts at exactly the same line:
    top 16px, left/right 20px — one shared constant so switching
    views never shifts the top edge (user rule)."""
    return (sp.s(20), sp.s(16), sp.s(20), sp.s(12))



def auto_scale_for(diagonal_inch: float, platform: str) -> str:
    """UI Scale is fixed at 100% on all platforms and displays."""
    return "100"


# Phase 2B (user rule): the output-mode labels shown in the header
# combo and the Settings Audio Output tab follow the running OS.
# Linux keeps every legacy string VERBATIM; on macOS no PipeWire /
# ALSA wording may appear (CoreAudio instead).  Phase 2A-2: Pure
# Direct now runs through the CoreAudio bridge (hog mode) — the
# 準備中 placeholder is gone.  Only display strings change — the
# settings keys ("pure"/"desktop") and all Linux behaviour stay
# exactly as before.
_MODE_TEXTS = {
    "linux": {
        "short": ("Pure Direct (ALSA)",
                  "Desktop / DSP (PipeWire)"),
        "long": ("Pure Direct (ALSA 排他)",
                 "Desktop / DSP (PipeWire)"),
        "status": ("Pure Direct (ALSA exclusive)",
                   "Desktop / DSP (PipeWire)"),
    },
    # v1.5.1: English-only outside Settings; reflect actual CoreAudio
    # Hog/Exclusive vs shared mode cleanly on macOS.
    "other": {
        "short": ("Pure Direct (CoreAudio Exclusive)",
                  "Desktop / DSP (CoreAudio)"),
        "long": ("Pure Direct (CoreAudio Exclusive)",
                 "Desktop / DSP (CoreAudio)"),
        "status": ("Pure Direct (CoreAudio exclusive)",
                   "Desktop / DSP (CoreAudio)"),
    },
}


def mode_texts(kind: str = "short") -> tuple:
    """(Pure, Desktop) mode labels for the running OS.
    kind: "short" = header combo, "long" = Settings combo,
    "status" = status-bar message.  Resolved at CALL time so a
    monkeypatched sys.platform (tests) switches the wording."""
    key = "linux" if sys.platform == "linux" else "other"
    return _MODE_TEXTS[key][kind]


def resolve_scale(mode=None) -> str:
    """UI Scale is permanently fixed at 100% (legacy scale values are
    safely ignored)."""
    return "100"


def display_spec(bold_ui: bool = False) -> ScaleSpec:
    """Return the 100% layout token spec with the requested Bold UI flag."""
    base = SPECS["100"]
    return replace(base, bold_ui=True) if bold_ui else base


def spec_for(mode="100", *, bold_ui: bool = False) -> ScaleSpec:
    """Backward-compatible accessor: always returns the 100% spec."""
    return display_spec(bold_ui=bold_ui)


def ui_weight_css(bold_ui: bool, normal: int = 400,
                  emphasis: bool = False) -> int:
    """Return CSS font-weight for the current Text Visibility mode.

    - Standard (bold_ui=False): preserves the exact legacy weight (`normal`).
    - Bold Text (bold_ui=True, Plan A hierarchy): regular UI text is raised
      to 700 (Bold), while already-emphasized titles/headings/logos step up
      to 800 (ExtraBold) so visual hierarchy remains crisp.
    """
    if not bold_ui:
        return normal
    return 800 if (emphasis or normal >= 700) else 700


def apply_ui_weight(font, bold_ui: bool, *, emphasis: bool = False) -> None:
    """Apply consistent QFont weight for custom-painted widgets/delegates."""
    from PySide6.QtGui import QFont
    if bold_ui:
        font.setWeight(
            QFont.Weight.ExtraBold if emphasis else QFont.Weight.Bold)
    else:
        font.setWeight(
            QFont.Weight.Bold if emphasis else QFont.Weight.Normal)


def global_qss(sp: ScaleSpec, *, bold_ui: bool | None = None) -> str:
    f = sp.font
    fs = sp.font_sm
    fl = sp.font_lg
    h = sp.btn_h
    cb = max(16, int(f * 1.2))     # checkbox indicator edge px
    uf = ui_font()
    mf = mono_font()
    bold = sp.bold_ui if bold_ui is None else bool(bold_ui)
    base_weight_css = " font-weight: 700;" if bold else ""
    w_emph = 800 if bold else 700
    w_semi = 800 if bold else 600
    w_opt = 700 if bold else 600
    cover_guard = (
        "\n/* COVER VIEW stays design-preserved even when Bold Text is ON */\n"
        "QWidget#coverView, QWidget#coverView * { font-weight: 400; }\n"
    ) if bold else ""
    return f"""
* {{ font-family: {uf}; font-size: {f}px;{base_weight_css} color: {TEXT};
     outline: none; }}
QWidget {{ background: {BASE}; }}
QLabel {{ background: transparent; }}
QLabel[cls="dim"] {{ color: {TEXT_DIM}; font-size: {fs}px; }}
/* sidebar section heads (LIBRARY/SOURCES are tree top-level rows
   with the same base font; PLAYLISTS uses this exact spec — three
   identical heads, user rule round 36) */
QLabel#sectionCap {{ color: {TEXT_DIM}; font-size: {int(round(f * 1.1))}px;
    padding-left: {int(f * 0.35)}px; }}
QLabel[cls="mono"] {{ font-family: {mf}; }}
QLabel[cls="logo"] {{ color: {ACCENT}; font-size: {fl}px;
     font-weight: 800; letter-spacing: 3px; }}
QLabel[cls="big"] {{ font-size: {fl}px; font-weight: {w_emph}; }}
QLabel[cls="accent"] {{ color: {ACCENT}; }}
QLabel[cls="ok"] {{ color: {SUCCESS}; }}
QLabel[cls="err"] {{ color: {ERROR}; }}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {SURFACE}; border: 1px solid {BORDER};
    border-radius: {int(f * 0.45)}px; padding: 0px
    {int(f * 0.7)}px; min-height: {h - 2}px;
    /* design-finish round 1: the header/footer share ONE 34px
       control line — vertical padding is zeroed so the 1px border
       plus min-height add up to exactly h for the combos there */
    selection-background-color: {ACCENT};
    selection-color: {BASE}; }}
QLineEdit:focus {{ border: 1px solid {ACCENT}; }}
QComboBox:hover {{ border: 1px solid {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: {int(f)}px; }}
QComboBox::down-arrow {{ image: none; width: 0; height: 0;
    border-left: {max(3, f // 4)}px solid transparent;
    border-right: {max(3, f // 4)}px solid transparent;
    border-top: {max(4, f // 3)}px solid {TEXT_DIM}; }}
QComboBox QAbstractItemView {{ background: {PANEL};
    border: 1px solid {BORDER};
    selection-background-color: {SURFACE};
    selection-color: {ACCENT}; }}

QPushButton {{ background: {SURFACE}; border: 1px solid {BORDER};
    border-radius: {int(f * 0.45)}px; padding: {int(f * 0.35)}px
    {int(f * 0.9)}px; min-height: {h}px; color: {TEXT}; }}
QPushButton:hover {{ border-color: {ACCENT}; }}
QPushButton:pressed {{ background: {PANEL}; }}
QPushButton[cls="seg"] {{ background: {SURFACE};
    border: 1px solid {BORDER}; padding: 0px {int(f * 0.9)}px;
    min-height: {h - 2}px; }}
    /* design-finish round 1: every header control box is exactly
       btn_h tall (border 1px included) — one uniform row */
QPushButton[cls="seg"]:hover {{ border-color: {ACCENT}; }}
QPushButton[cls="seg"]:checked {{ background: {SURFACE};
    border: 1px solid {ACCENT}; color: {ACCENT}; }}
QPushButton[cls="pill"] {{ border-radius: {h // 2}px; }}
QPushButton[cls="pill"]:checked {{ color: {ACCENT};
    background: {ACCENT_TINT}; border-color: {ACCENT}; }}
/* design-finish round 1 (user spec): SysOptimizer badge = dark
   metallic gradient pill (LED dot painted by SysOptBadge) */
QPushButton#btnSysOpt {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #1E222B, stop:1 #161920);
    border: 1px solid #323846; border-radius: {h // 2}px;
    padding: 0px {int(f)}px 0px {int(f * 2.15)}px;
    min-height: {h - 2}px; color: {TEXT}; font-weight: {w_opt};
    letter-spacing: 1px; }}
QPushButton#btnSysOpt:hover {{ border-color: {ACCENT}; }}
QPushButton[cls="tbtn"] {{ background: {PANEL};
    border: 1px solid {BORDER}; border-radius: {h // 2}px;
    padding: 0px; min-width: {h}px; max-width: {h * 2}px;
    min-height: {h - 2}px; }}
QPushButton[cls="tbtn"]:checked {{ color: {ACCENT};
    background: {ACCENT_TINT}; border-color: {ACCENT}; }}
QPushButton[cls="gear"] {{ background: transparent;
    border: 1px solid transparent; border-radius: {h // 2}px;
    padding: 0px; min-width: {h}px; min-height: {h - 2}px; }}
QPushButton[cls="gear"][updateGlow="bright"] {{
    background: rgba(212, 163, 89, 54);
    border: 1px solid #F4C26B; }}
QPushButton[cls="gear"][updateGlow="dim"] {{
    background: rgba(212, 163, 89, 18);
    border: 1px solid rgba(212, 163, 89, 130); }}
QPushButton[cls="gear"]:checked,
QPushButton[cls="gear"]:hover {{ border-color: {BORDER};
    background: {SURFACE}; }}
QPushButton[cls="icon"] {{ background: transparent; border: none;
    padding: 0px; min-height: {h}px;
    font-size: {int(f * 1.35)}px; }}
QPushButton[cls="icon"]:hover {{ background: {SURFACE}; }}
QPushButton[cls="icon"]:checked {{ color: {ACCENT}; }}
QPushButton[cls="danger"]:hover {{ border-color: {ERROR};
    color: {ERROR}; }}

QSlider::groove:horizontal {{ height: {max(4, f // 3)}px;
    background: {SURFACE}; border-radius: {max(2, f // 6)}px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT};
    border-radius: {max(2, f // 6)}px; }}
QSlider::handle:horizontal {{ background: {TEXT};
    width: {max(7, int(f * 0.6))}px;
    margin: -{max(3, int(f * 0.32))}px 0;
    border-radius: {max(4, int(f * 0.44))}px; }}
QSlider::groove:vertical {{ width: {max(4, f // 3)}px;
    background: {SURFACE}; border-radius: {max(2, f // 6)}px; }}
QSlider::sub-page:vertical {{ background: {ACCENT}; }}
QSlider::handle:vertical {{ background: {TEXT};
    height: {int(f * 1.1)}px; margin: 0 -{int(f * 0.35)}px;
    border-radius: {int(f * 0.5)}px; }}

QListWidget, QListView, QTreeWidget, QTableView {{
    background: {BASE}; border: none;
    font-size: {f}px; }}
QTreeWidget#navTree, QListWidget#playlistList {{
    font-size: {int(round(f * 1.1))}px; }}
QListWidget::item, QTreeView::item {{ padding: {int(f * 0.35)}px;
    min-height: {sp.row_h}px; border: none; }}
QListWidget::item:selected, QTreeView::item:selected {{
    background: {SURFACE}; color: {ACCENT}; }}
QListWidget::item:hover:!selected {{ background: {ACCENT_TINT}; }}

QTableWidget, QTableView {{ background: {BASE};
    alternate-background-color: {ROW_ODD};
    gridline-color: transparent; }}
/* QTableView item rules intentionally omitted: any `::item` rule
makes QStyleSheetStyle take over item painting and silently kill
per-item background colors (alternating rows / whole-row hover /
selection were not rendered — measured on real xcb). Row heights
and colors are handled in TrackTable (palette + item roles). */

/* Phase 2B (user rule): the song-list tables (TrackTable — albums
inline / Artists lower half / Playlists / Audio CD) read +2px
larger for legibility on BOTH OSes at 100% base.  Matched by a
property set inside TrackTable.__init__: every page renames its
instance via setObjectName, so no ID selector can cover them all,
and a bare class selector would also enlarge the radio / queue /
EQ-preset tables (out of scope).  TrackTable sizes its rows and
column widths from the SAME bumped px — nothing clips or wraps. */
QTableView[trackFont="up"] {{ font-size: {f + 2}px; }}

/* Artists page (round 15): all panes on SURFACE; banner uses the
   table-header palette; artist list keeps its own darker selection
   (SURFACE-on-SURFACE would be invisible); track table rows are
   painted manually (row0 dark / row1 gray), so the widget surface
   and alternate color both stay SURFACE */
QWidget#artistsPage {{ background: {SURFACE}; }}
QListWidget#artistList {{ background: {SURFACE}; }}
QLabel#artistChooseHint {{ color: {TEXT_DIM};
    background: transparent;
    font-size: {int(f * 1.4)}px; font-weight: {w_semi}; }}
QListWidget#artistList::item:selected {{ background: {PANEL};
    color: {ACCENT}; }}
QListView#artistGrid {{ background: {SURFACE}; }}
QTableWidget#artistTracks {{ background: {SURFACE};
    alternate-background-color: {SURFACE}; }}
QWidget[cls="hsec"] {{ background: {PANEL};
    border: 1px solid {BORDER};
    border-radius: {int(f * 0.4)}px; }}
QLabel#artistBannerTitle, QLabel#artistLeftBannerTitle {{
    color: {ACCENT}; font-weight: {w_emph}; font-size: {f}px; }}
QHeaderView {{ background: {PANEL}; }}
QHeaderView::section {{ background: {PANEL}; color: {TEXT_MED};
    border: none; border-bottom: 1px solid {BORDER};
    padding: {int(f * 0.45)}px {int(f * 0.8)}px;
    font-size: {f + 1}px; font-weight: {w_semi}; }}

/* Play Queue drawer (round 38): a right-side overlay panel over
   the page area — the table rows are painted manually (zebra via
   item BackgroundRole + RowBgDelegate), so no ::item rules here */
QFrame#queuePanel {{ background: {SURFACE};
    border-left: 1px solid {BORDER}; }}
QLabel#queueCap {{ color: {TEXT}; font-weight: {w_emph};
    font-size: {int(f * 1.15)}px;
    letter-spacing: {max(1, int(f * 0.1))}px; }}
QLabel#queueInfo {{ color: {TEXT_DIM}; font-size: {f}px; }}
QTableWidget#queueTable {{ background: {SURFACE};
    alternate-background-color: {SURFACE};
    font-size: {f + 2}px; }}
QFrame#queueDropLine {{ background: {ACCENT}; border: none; }}

QLabel[cls="pathchip"] {{ background: {BASE};
    border: 1px solid {BORDER}; font-family: {mf};
    border-radius: {int(f * 0.5)}px; padding: {int(f * 0.55)}px
    {int(f * 0.9)}px; }}

QScrollBar:vertical {{ background: transparent; width:
    {int(f * 1.1)}px; }}
QScrollBar::handle:vertical {{ background: {BORDER};
    border-radius: {int(f * 0.5)}px; min-height: {int(f * 6)}px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height:
    {int(f * 1.1)}px; }}
QScrollBar::handle:horizontal {{ background: {BORDER};
    border-radius: {int(f * 0.5)}px; }}

QSplitter::handle {{ background: transparent; border: none; image: none; }}
QSplitter::handle:vertical {{ height: 6px; }}
QSplitter::handle:horizontal {{ width: 6px; }}

QMenuBar {{ background: {PANEL}; color: {TEXT};
    border-bottom: 1px solid {BORDER}; }}
QMenuBar::item {{ padding: 4px 10px; background: transparent; }}
QMenuBar::item:selected {{ background: {SURFACE}; color: {ACCENT}; }}

QMenu {{ background: {PANEL}; border: 1px solid {BORDER};
    padding: {int(f * 0.4)}px; }}
QMenu::item {{ padding: {int(f * 0.4)}px {int(f * 2)}px;
    border-radius: {int(f * 0.4)}px; }}
QMenu::item:selected {{ background: {SURFACE}; color: {ACCENT}; }}

QFrame[cls="card"] {{ background: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: {int(f * 0.6)}px; }}
/* Card-surface buttons: lift clearly above SURFACE (#1F2229) so buttons
   inside cards never blend into the card background (checked pill/toggle
   buttons keep their amber accent via :!checked guard). */
QFrame[cls="card"] QPushButton:!checked {{
    background: #292E38; border: 1px solid #3E4656; color: {TEXT}; }}
QFrame[cls="card"] QPushButton:!checked:hover {{
    background: #333946; border-color: {ACCENT}; }}
QFrame[cls="card"] QPushButton:!checked:pressed {{
    background: #222630; }}
QFrame[cls="card"] QPushButton:disabled {{
    background: #22262E; border-color: #2E333E; color: #6E7687; }}
QPushButton#btnCdPlayAll {{
    background: #2D3340; border: 1px solid #4E586B;
    color: #F3F5F9; font-weight: {w_emph}; }}
QPushButton#btnCdPlayAll:hover {{
    background: #373E4D; border-color: {ACCENT}; color: #FFFFFF; }}
QPushButton#btnCdPlayAll:pressed {{ background: #242934; }}
QPushButton#btnCdPlayAll:disabled {{
    background: #232730; border-color: #313744; color: #6E7687; }}
QFrame[cls="panel"] {{ background: {PANEL}; }}
/* batch7 + round58 fix: button-less numeric entry boxes ARE the
 * parametric readouts (the duplicate label was removed). Measured
 * root cause of "empty box": a QAbstractSpinBox styled by QSS loses
 * its whole text area unless the up/down button sub-controls are
 * declared — with NoButtons they must be given zero size, else the
 * style reserves the native button region and renders nothing.
 * User spec: #151820 field / #E2E8F0 text / #2D3342 border, amber
 * focus, padding 1px 4px, centered. */
QDoubleSpinBox[cls="eq"] {{ background: #151820; color: #E2E8F0;
    border: 1px solid #2D3342;
    border-radius: {int(f * 0.3)}px; padding: 1px 4px;
    font-family: {mf}; font-size: {f}px; }}
QDoubleSpinBox[cls="eq"]::up-button,
QDoubleSpinBox[cls="eq"]::down-button {{ width: 0px;
    height: 0px; subcontrol-origin: margin; }}
QDoubleSpinBox[cls="eq"]:focus {{ border: 1px solid {ACCENT}; }}
QDoubleSpinBox[cls="eq"]:hover {{ border: 1px solid {ACCENT}; }}
QDoubleSpinBox[cls="eq"]:disabled {{ background: #12141A; color: #5A6273;
    border: 1px solid #222630; }}
/* the signal-path cluster in the header center (user rules rounds
 * 25/27/28): NO framed boxes — plain text in SUCCESS #34D399,
 * slightly larger (×1.2) than the LIBRARY/CONSOLE/PURE DIRECT
 * segment text per round 28; the separating arrows are painted
 * amber (#D4A359) widgets, not QSS.
 * (The old QWidget[cls="chip"]/#lblSignal rules under the progress
 * bar are gone: the bar shows no signal text anymore.) */
QLabel[cls="sigchip"] {{ background: transparent; border: none;
    padding: 0px;
    color: {SUCCESS}; font-family: {mf};
    font-size: {f}px; }}
QWidget#signalPath, QWidget#signalArrow {{ background: transparent;
    border: none; }}

/* System Capture studio console (rounds 44/45): card captions + the
 * signal-path step labels.  Round 45: the step text is enlarged via
 * inline HTML (14px bold main / 12px sub); this rule is only the
 * plain-text fallback base. */
QLabel[cls="cap"] {{ color: {TEXT_DIM}; font-weight: {w_emph};
    font-size: {f}px; letter-spacing: 1px; }}
QLabel[cls="pathstep"] {{ color: {TEXT};
    font-family: {mf}; font-size: {int(f * 1.1)}px;
    background: transparent; border: none; }}

QGroupBox {{ border: 1px solid {BORDER};
    border-radius: {int(f * 0.6)}px; margin-top: {int(f * 1.8)}px;
    padding: {int(f * 0.8)}px; font-weight: {w_emph}; }}
QGroupBox::title {{ subcontrol-origin: margin; left:
    {int(f * 0.8)}px; color: {ACCENT}; }}

/* v1.1.0 release audit (user report): the theme never styled
   QCheckBox::indicator, so the Audio CD "Share Drive on Network"
   box rendered as a native light-on-light frame over #121316 —
   effectively invisible. Unchecked = SURFACE field with a
   TEXT_DIM 1px frame (clear edge on ANY dark background),
   hover = amber frame like every other control, checked =
   solid amber fill (highest-contrast colour of the palette),
   disabled = recessed. Indicator size scales with UI Scale
   like all other controls (16px floor → ~29px at 200%). */
QCheckBox {{ background: transparent;
    spacing: {int(f * 0.7)}px; }}
QCheckBox::indicator {{ width: {cb}px; height: {cb}px;
    background: {SURFACE}; border: 1px solid {TEXT_DIM};
    border-radius: {max(3, int(f * 0.3))}px; }}
QCheckBox::indicator:hover {{ border: 1px solid {ACCENT}; }}
QCheckBox::indicator:checked {{ background: {ACCENT};
    border: 1px solid {ACCENT}; }}
QCheckBox::indicator:disabled {{ background: {PANEL};
    border: 1px solid {BORDER}; }}

QTabBar::tab {{ background: transparent; padding:
    {int(f * 0.5)}px {int(f * 1.4)}px; border-bottom:
    2px solid transparent; }}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom:
    2px solid {ACCENT}; }}

QToolTip {{ background: {PANEL}; color: {TEXT}; border: 1px solid
    {ACCENT}; padding: {int(f * 0.3)}px; }}
/* design-finish round 2: COVER VIEW must show NO rectangular
   panel/frame anywhere — the jacket and the text block float
   directly on the page's ambient gradient background */
QLabel#coverArt {{ background: transparent; border: none; }}
QWidget#coverTextPanel {{ background: transparent; border: none; }}
QWidget#coverView {{ background: transparent; border: none; }}

/* v1.6.8 seamless COVER VIEW backdrop: let the organic ambient canvas
   extend edge-to-edge behind HeaderBar, PlayerBar and QStatusBar while
   keeping gentle top/bottom scrims so every control stays crisp. */
QWidget#centralRoot[coverSeamless="true"],
QStackedWidget#mainStack[coverSeamless="true"] {{
    background: transparent; border: none; }}
QWidget#header[coverSeamless="true"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 rgba(8, 9, 13, 138), stop:1 rgba(8, 9, 13, 0));
    border: none; }}
QWidget#header[coverSeamless="true"] QPushButton[cls="seg"] {{
    background: rgba(18, 21, 28, 135);
    border: 1px solid rgba(255, 255, 255, 28); }}
QWidget#header[coverSeamless="true"] QPushButton[cls="seg"]:checked {{
    background: rgba(28, 32, 42, 185);
    border: 1px solid {ACCENT}; color: {ACCENT}; }}
QWidget#header[coverSeamless="true"] QComboBox {{
    background: rgba(18, 21, 28, 145);
    border: 1px solid rgba(255, 255, 255, 28); }}
QWidget#header[coverSeamless="true"] QPushButton#btnSysOpt {{
    background: rgba(18, 21, 28, 145);
    border: 1px solid rgba(255, 255, 255, 28); }}
QWidget#playerBar[coverSeamless="true"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 rgba(8, 9, 13, 0), stop:1 rgba(8, 9, 13, 152));
    border: none; }}
QWidget#playerBar[coverSeamless="true"] QWidget#barLeftWrap,
QWidget#playerBar[coverSeamless="true"] QWidget#barMidWrap,
QWidget#playerBar[coverSeamless="true"] QStackedWidget#volStack,
QWidget#playerBar[coverSeamless="true"] QWidget#volPage,
QWidget#playerBar[coverSeamless="true"] QWidget#lockPage {{
    background: transparent; border: none; }}
QWidget#playerBar[coverSeamless="true"] QComboBox {{
    background: rgba(18, 21, 28, 145);
    border: 1px solid rgba(255, 255, 255, 28); }}
QStatusBar[coverSeamless="true"] {{
    background: rgba(8, 9, 13, 152); border: none; }}
/* design-finish round 2 (user rule): the status strip is a FIXED
   band that never enters/leaves the layout (no vertical jitter) and
   is visually part of the player bar — identical dark background,
   NO border / separator / size-grip anywhere on it; text only, in
   a restrained dark gray, cleared after 4 s by the app */
QStatusBar {{ background: {BASE}; border: none; color: #A2ABC0;
    font-size: {fs}px; }}
QStatusBar::item {{ border: none; background: transparent; }}
QStatusBar::sizeGrip {{ width: 0px; height: 0px;
    background: transparent; }}
QStatusBar QLabel {{ background: transparent; color: #A2ABC0;
    font-size: {fs}px; border: none; }}
{cover_guard}"""
