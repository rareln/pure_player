"""フェーズ1: アルバムジャケット一括取得エンジン（Settings → Library）。

ライブラリDBからジャケット未設定のアルバムを拾い、アルバムフォルダに
既存画像・埋め込みジャケットが無い場合のみ、3段階（iTunes Search →
MusicBrainz/Cover Art Archive → Discogs）で高解像度画像を取得する。

設計上の安全条件（実測・仕様由来）:
- 既存画像（cover.* / folder.* / front.* / album.* × jpg/jpeg/png/webp,
  大小文字非区別）と音声埋め込みジャケットは絶対に上書きしない。
  front.* を広く守るのは実測ライブラリの "front cover.jpg" を含むため。
- 検索時のみアルバム名から [Disc 1] / (Remastered) / Deluxe Edition 等の
  付加表記を除去してヒット率を上げる（DB側の保存名は変更しない）。
- 正規化後 (artist, album) ペアで結果をキャッシュし、別フォルダの
  多枚組（Disc 1 / Disc 2）で同じ API を二度叩かない。
- 一致度は clean+normalize した文字列の SequenceMatcher。総合スコア
  （album 0.6 + artist 0.4）が 0.85 未満の候補は自動採用しない。
- 画像は PySide6.QtGui.QImage（ワーカースレッド安全・新規依存なし）で
  デコード検証。短辺<600px / アスペクト比0.9〜1.1外は不採用、長辺
  >1200px のみ Smooth 縮小。600〜1200px は原寸維持。
- 保存は .cover.jpg.tmp → JPEG(品質92) → os.replace() で cover.jpg へ
  アトミックに配置（Rescan の fingerprint は画像も含むので即反映される）。
- HTTP は requests（既存依存）。429 は指数バックオフ、タイムアウト10秒。
  provider 別レート下限（iTunes 約3秒, MB/CAA 1秒, Discogs 1秒）は
  monotonic の最終コールから逆算して待機し、待機中も cancel を見る。
- レポート cover_fetch_report.html（保存済みグリッド）と
  cover_fetch_unmatched.csv（未一致・既存スキップ理由）を out_dir へ。
"""
from __future__ import annotations

import csv
import html
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from urllib.parse import quote

import requests
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from pure_player.core import tagging

# ---------------- 仕様値（変更禁止の定数） ----------------
HTTP_TIMEOUT = 10.0          # 全 HTTP GET の上限秒
RETRY_429 = 3                # 429 再試行回数（指数バックオフ）
RETRY_BASE = 1.0             # 1秒 → 2秒 → 4秒（上限8秒）
GAP_ITUNES = 3.0             # iTunes 連続コールの間隔（礼儀）
GAP_MB = 1.0                 # MusicBrainz / CAA 規約
GAP_DISCOGS = 1.0            # Discogs 規約
MIN_SIDE = 600               # 短辺これ未満は不採用
MAX_SIDE = 1200              # 長辺これ超のみ縮小
ASPECT_MIN, ASPECT_MAX = 0.9, 1.1
JPEG_QUALITY = 92
ALBUM_SIM_MIN = 0.85         # アルバム一致度の下限
ARTIST_SIM_MIN = 0.70        # アーティスト一致度の下限（表記揺れ吸収）
# round 64 (fix 4): 429 だけでなく 5xx・接続異常も同じ上限で再試行
# する（実測: 同一集合の再実行で35件増＝一過性障害がそのまま
# 未一致になっていた）。Retry-After ヘッダーはバックオフより長く
# 待つ（上限30秒）。
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_AFTER_MAX = 30.0
OVERALL_MIN = 0.85           # 総合スコアの自動採用基準
MB_TRIES = 3                 # 2・3段階目で評価する上位候補数
REPORT_HTML = "cover_fetch_report.html"
REPORT_CSV = "cover_fetch_unmatched.csv"
TMP_NAME = ".cover.jpg.tmp"
FINAL_NAME = "cover.jpg"

APP_USER_AGENT = ("PurePlayer/1.0 (+https://github.com/pure-player; "
                  "album-artwork-batch-fetch; contact=user)")
ITUNES_URL = "https://itunes.apple.com/search"
MB_URL = "https://musicbrainz.org/ws/2/release"
# round 64 (fix 4): 仕様フォールバック — 厳密 release 検索で見つから
# ない albums 型は release-group 検索 + CAA の group アートが有効
# （CAA は release-group/<rgid>/front-1200 を持つ）。
MB_RG_URL = "https://musicbrainz.org/ws/2/release-group"
CAA_URL = "https://coverartarchive.org"
DISCOGS_SEARCH_URL = "https://api.discogs.com/database/search"

IMG_STEMS = ("cover", "folder", "front", "album")
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp")
AUDIO_EXT = (".wav", ".flac", ".dsf", ".dff", ".mp3", ".m4a")

# 検索クエリ専用: アルバム名からよく付く正規化不能な付加表記。
# 大文字小文字・全角半角（NFKC後）を無視して削除する。
_NOISE_PAREN = re.compile(
    r"[\[(]([^\]()]*(?:"
    r"disc\s*[-–]?\s*\d+|cd\s*[-–]?\d+|\d+\s*[cd]d|"
    r"remaster\w*| deluxe| bonus| special\s*\w*| limited\s*\w*|"
    r"reissue\w*| anniversary| mono| stereo|"
    r"\d{4}\s*(version|edition)|version|edition|us|uk|japan|jp|"
    r"日本|国内|限定|初回|仕様|盤|remix\w*|single|album|version|"
    # round 64 (fix 4): 日本盤高音質プレス/紙盤等の盤質表記も付加表記。
    # ※ "(Live)" は意図的に除去しない — ローカル非ライブ盤に対して
    # ライブ盤ジャケットを拾う誤爆を増やさないため（仕様：誤爆は
    # 増やさない）。ライブ⇔ライブの同名は従来どおり両側クリーンで
    # 等価に一致する。
    r"shm[\s-]?cd|blu[\s-]?spec|紙ジャケ|紙盤|"
    r"(?:dvd|bluray|blu[\s-]?ray)(?:[\s-]?(?:audio|video))?|"
    r"super\s*audio|2\s*(?:cd|disc)\s*(set|pack)?|2枚組"
    r")[^\]()]*)[\])]", re.IGNORECASE)
_NOISE_PHRASE = re.compile(
    r"(?:\b(?:bonus\s+tracks?|deluxe\s+edition|deluxe|"
    r"remastered(?:\s+edition)?|expanded(?:\s+edition|\s+version)?|"
    r"remaster(?:ed)?|20?\d{2}\s+remaster\w*|"
    r"digital\s+remaster\w*|single\s+(?:version|edit)|"
    r"radio\s+edit|alternate\s+(?:take|version))\b"
    r"|\[disc\s*\d+\]|\(disc\s*\d+\)|紙ジャケ)", re.IGNORECASE)
_TRAIL_JUNK = re.compile(r"[\s\-–—~,;:]+$")


def clean_query(text: str) -> str:
    """API検索のためだけに付加表記を落とす（保存値は変えない）。"""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    prev = None
    while prev != t:                       # 多重括弧 ["[Disc 1]"] 対策
        prev = t
        t = _NOISE_PAREN.sub(" ", t)
        t = _NOISE_PHRASE.sub(" ", t)
    t = re.sub(r"[\[(]\s*[\])]", " ", t)   # 中身の抜けた括号の残骸
    t = _TRAIL_JUNK.sub(" ", t)
    t = re.sub(r"^[\s\-–—~,;:]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_key(text: str) -> str:
    """比較専用の正規化: NFKC・casefold・全カタカナ→ひらがな・
    英数字と空白以外を空白化（'Abbey-Road.' と 'Abbey Road' を同一視）。
    round 64 (fix 4): "&"→" and "（'Black & Blue' ⇔ 'Black and Blue'）
    と、先頭 "The "（残りが有る場合のみ — バンド "The The" は保護）の
    両側正規化を追加。"""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = t.replace("&", " and ")
    t = t.casefold()
    t = "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6"
                else c for c in t)
    t = "".join(c if (c.isalnum() or c.isspace()) else " "
                for c in t)
    t = re.sub(r"\s+", " ", t).strip()
    # 先頭 The 除去は「残りが The で始まらない」場合のみ（バンド
    # "The The" や "The The …" を壊さない）
    m = re.match(r"^the\s+(\S.*)$", t)
    if m and not m.group(1).startswith(("the ", "the$")) \
            and m.group(1) != "the":
        t = m.group(1)
    return t


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


# ---------------- 言語横断（カタカナ ⇔ 欧文）照合・round 64 --------
# 実測された未一致339件の最多パターンは「ローカル=カタカナ芸人名、
# API=欧文名」の低スコア拒否（例: Aquarian Dream ⇔ アクエリアン・
# ドリーム、Average White Band ⇔ アヴェレイジ・ホワイト・バンド、
# Prefab Sprout ⇔ プリファブ・スプラウト）。pure_ripper は Discogs
# の q= フリーテキスト検索で同じ盤を見つけていたが、pure_player 側
# は一致度ガードが言語の壁を越えられず捨てていた。
# → 翻音（ヘボン式簡略）＋子音骨格（母音除去）比較を artist 一致
# の別経路として追加する。総合0.85・album 強一致要求は下げない
# ため、別人（どの経路でも類似ゼロ）は従来どおり絶対に不採用。
_KANA_TABLE = {
    "あ": "a", "い": "i", "う": "u", "え": "e", "お": "o",
    "か": "ka", "き": "ki", "く": "ku", "け": "ke", "こ": "ko",
    "さ": "sa", "し": "shi", "す": "s", "せ": "se", "そ": "so",
    "た": "ta", "ち": "chi", "つ": "tsu", "て": "te", "と": "to",
    "な": "na", "に": "ni", "ぬ": "nu", "ね": "ne", "の": "no",
    "は": "ha", "ひ": "hi", "ふ": "fu", "へ": "he", "ほ": "ho",
    "ま": "ma", "み": "mi", "む": "mu", "め": "me", "も": "mo",
    "ゃ": "ya", "ゅ": "yu", "ょ": "yo",
    "や": "ya", "ゆ": "yu", "よ": "yo",
    "ら": "ra", "り": "ri", "る": "ru", "れ": "re", "ろ": "ro",
    "わ": "wa", "ゐ": "i", "ゑ": "e", "を": "o", "ん": "n",
    "ぁ": "a", "ぃ": "i", "ぅ": "u", "ぇ": "e", "ぉ": "o",
    "が": "ga", "ぎ": "gi", "ぐ": "gu", "げ": "ge", "ご": "go",
    "ざ": "za", "じ": "ji", "ず": "z", "ぜ": "ze", "ぞ": "z",
    "だ": "da", "ぢ": "ji", "づ": "zu", "で": "d", "ど": "do",
    "ば": "ba", "び": "bi", "ぶ": "bu", "べ": "be", "ぼ": "bo",
    "ぱ": "pa", "ぴ": "pi", "ぷ": "pu", "ぺ": "pe", "ぽ": "po",
    "ゔ": "va",
}
# 翻音では語義が壊れる頻出外来語は、辞書側綴りに直接寄せる。
_LOANWORDS = {
    "ヴァリアスアーティスト": "various artists",
    "ヴァリアス": "various",
    "アーティスト": "artists",
    "アーチスト": "artists",
}
_LOAN_KEYS = sorted(_LOANWORDS, key=len, reverse=True)


def kana_to_romaji(text: str) -> str:
    """仮名部分だけヘボン式風のアルファベットへ（仮名が無ければ
    ''）。語境界（中黒・空白）は保つ。"""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = t.replace("\u309a", "")
    if not any("\u3041" <= c <= "\u30fa" for c in t):
        return ""
    for ph in _LOAN_KEYS:
        t = t.replace(ph, " " + _LOANWORDS[ph] + " ")
    # Only convert katakana (U+30A1..U+30F6) to hiragana — never shift
    # existing hiragana (U+3041..U+3096) down into CJK radicals.
    t = "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6"
                else c for c in t)
    t = t.replace("・", " ")
    out: list = []
    i, n = 0, len(t)
    while i < n:
        c = t[i]
        nxt = t[i + 1] if i + 1 < n else ""
        if c == "っ":                      # 促音（ひらがな化後）=
            m = _KANA_TABLE.get(nxt, "")   # 次音節の子音を重複
            if m:
                out.append(m[0])
            i += 1
            continue
        m = _KANA_TABLE.get(c)
        if m:
            # 拗音 kya 等: 直音の子音部 + y + 拗母音（"ya"[1:]）
            if nxt and nxt in "ゃゅょ" and m[-1] in "aiueo":
                m = m[:-1] + "y" + _KANA_TABLE[nxt][1:]
                i += 1
            out.append(m)
            i += 1
            continue
        if c == "ー":                     # 長音 = 直母音の重複綴り
            if out and out[-1][-1] in "aeiou":
                out[-1] = out[-1] + out[-1][-1]
            i += 1
            continue
        if c.isascii() and c.isalnum():
            out.append(c.lower())
            i += 1
            continue
        # 空白・未知の文字（漢字等）は全て語境界として保つ。
        i += 1
        if out:
            out.append(" ")
    s = "".join(out)
    return re.sub(r"\s+", " ", s).strip()


_VOWEL_RUN = re.compile(r"[aeiou]+")


def _skeleton(word: str) -> str:
    """子音骨格（母音連を除去）。翻音と欧文実綴りの開き（burusu
    vs bruce）を母音側ではなく子音側で吸収するための比較形。"""
    return _VOWEL_RUN.sub("", word)


def _x_sim(local: str, api: str) -> float:
    """片側が仮名・反対側が欧文のときの言語横断 artist 類似度。
    翻音→子音骨格→token ごとに最良一致の平均。両側欧文/両側仮名
    は 0（既存の _sim 経路が既に高い）。"""
    rl = kana_to_romaji(local)
    ra = kana_to_romaji(api)
    if rl and not ra:
        t_a = [x for x in (_skeleton(w) for w in rl.split()) if x]
        t_b = [x for x in (_skeleton(w)
                           for w in normalize_key(api).split()) if x]
    elif ra and not rl:
        t_a = [x for x in (_skeleton(w) for w in ra.split()) if x]
        t_b = [x for x in (_skeleton(w)
                           for w in normalize_key(local).split()) if x]
    else:
        return 0.0
    if not t_a or not t_b:
        return 0.0
    scores = [max((SequenceMatcher(None, a, b).ratio()
                   for b in t_b), default=0.0) for a in t_a]
    return sum(scores) / len(scores)


def match_scores(local_artist: str, local_album: str,
                 api_artist: str, api_album: str) -> tuple:
    """(総合, artist一致, album一致)。検索クエリと同じ clean+normalize
    を API 側にも適用するため "… (Remastered)" 表記は減点されない。
    round 64: artist 一致は言語横断経路（カタカナ翻音）の最大値も
    採用する。album 側は誤爆防止のため翻音を経由させない
    （別言語の同名アルバムは別盤の危険が高い）。"""
    la = normalize_key(clean_query(local_artist) or
                       normalize_key(local_artist))
    lb = normalize_key(clean_query(local_album))
    aa = normalize_key(clean_query(api_artist))
    ab = normalize_key(clean_query(api_album))
    album_sim = _sim(lb, ab)
    artist_sim = max(_sim(la, aa),
                     _x_sim(local_artist, api_artist))
    overall = round(0.60 * album_sim + 0.40 * artist_sim, 4)
    return overall, artist_sim, album_sim


def scores_ok(triple) -> bool:
    overall, artist_sim, album_sim = triple
    return (album_sim >= ALBUM_SIM_MIN and
            artist_sim >= ARTIST_SIM_MIN and
            overall >= OVERALL_MIN)


# ---------------- 画像検証・保存（QImage: ワーカースレッド安全） ----

def validate_image(data: bytes):
    """デコード検証→(QImage, "")。条件を満たさなければ (None, 理由)。
    短辺<600px・アスペクト比0.9〜1.1外は不採用、長辺>1200pxのみ縮小。
    """
    if not data:
        return None, "空バイト"
    img = QImage.fromData(data)
    if img.isNull():
        return None, "デコード失敗"
    w, h = int(img.width()), int(img.height())
    if min(w, h) < MIN_SIDE:
        return None, f"短辺{min(w, h)}px < {MIN_SIDE}px"
    if h == 0:
        return None, "高さ0"
    ratio = w / float(h)
    if not (ASPECT_MIN <= ratio <= ASPECT_MAX):
        return None, f"アスペクト比{ratio:.2f}が範囲外"
    if max(w, h) > MAX_SIDE:
        img = img.scaled(
            MAX_SIDE, MAX_SIDE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
    return img, ""


def store_cover(folder: str, image: QImage) -> tuple:
    """tmp → JPEG(92) → os.replace で cover.jpg を原子的に配置。
    直前に既存画像を再検証し TOCTOU 上書きを防ぐ。"""
    if existing_image_file(folder):
        raise OSError("既存ジャケットが存在するため保存を中止")
    tmp = os.path.join(
        folder, f".cover.{os.getpid()}.{threading.get_ident()}.jpg.tmp")
    try:
        if not image.save(tmp, "JPG", JPEG_QUALITY):  # type: ignore
            raise OSError("QImage.save が失敗")
        final = os.path.join(folder, FINAL_NAME)
        if os.path.exists(final):
            raise OSError("既存 cover.jpg が存在するため保存を中止")
        os.replace(tmp, final)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return final, int(image.width()), int(image.height())


def existing_image_file(folder: str) -> str:
    """フォルダ内の既存ジャケット画像パス（無ければ ""）。
    仕様パターン: stem = cover/folder/front/album、拡張 jpg/jpeg/
    png/webp（大小文字非区別）。front* は "front cover.jpg" を含む。
    """
    try:
        names = os.listdir(folder)
    except OSError:
        return ""
    hits = {}
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in IMG_EXTS:
            continue
        low = stem.lower()
        if low in IMG_STEMS or low.startswith("front"):
            hits.setdefault(low, []).append(name)
    if not hits:
        return ""
    for want in IMG_STEMS:                 # 決定的な優先順位
        if want in hits:
            return os.path.join(folder, sorted(hits[want])[0])
    first = sorted(hits)[0]
    return os.path.join(folder, sorted(hits[first])[0])


# ---------------- データ構造 ---------------------------------------

@dataclass
class Target:
    folder: str
    artist: str
    album: str
    album_id: int


@dataclass
class Candidate:
    artist: str
    album: str
    image_url: str = ""
    source: str = ""
    alt_url: str = ""        # CAA: /front-1200 が 404 時の原寸 /front
    detail_url: str = ""     # Discogs: release detail（API URI）


@dataclass
class CoverResult:
    image: QImage
    width: int
    height: int
    source: str
    score: float
    api_artist: str
    api_album: str
    image_url: str


@dataclass
class Record:
    artist: str
    album: str
    folder: str
    reason: str = ""
    path: str = ""
    width: int = 0
    height: int = 0
    source: str = ""
    score: float = 0.0


@dataclass
class BatchResult:
    total: int = 0
    saved: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    unmatched: list = field(default_factory=list)
    cancelled: bool = False
    html_path: str = ""
    csv_path: str = ""


def default_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": APP_USER_AGENT})
    return s


def collect_targets(db) -> list:
    """ジャケット未設定（DB cover_path 空）のアルバムをフォルダ単位
    で1回だけ対象化する（同一フォルダの複数Disc cue行は重複処理しない）。"""
    out, seen = [], set()
    for row in db.albums():
        if str(row["cover_path"] or "").strip():
            continue
        d = os.path.normpath(str(row["dir"] or ""))
        if not d or d in seen or not os.path.isdir(d):
            continue
        seen.add(d)
        out.append(Target(d, str(row["artist"] or ""),
                          str(row["title"] or ""),
                          int(row["id"])))
    return out


def embedded_audio_cover(db, target: Target) -> bool:
    """代表音声（track番号順の先頭実ファイル、無ければフォルダ走査）
    に埋め込みジャケットがあれば True。"""
    paths: list[str] = []
    try:
        for trow in db.album_tracks(target.album_id):
            p = str(trow["file_path"] or "")
            if p and os.path.isfile(p):
                paths.append(p)
    except Exception:
        pass
    if not paths:
        try:
            for name in sorted(os.listdir(target.folder)):
                if name.lower().endswith(AUDIO_EXT):
                    p = os.path.join(target.folder, name)
                    if os.path.isfile(p):
                        paths.append(p)
        except OSError:
            pass
    if not paths:
        return False
    try:
        return bool(tagging.embedded_cover(sorted(paths)[0]))
    except Exception:
        return False


# ---------------- 3段階ハイブリッド取得 ----------------------------

def _split_discogs_title(title: str) -> tuple:
    for sep in (" – ", " - ", " — "):
        if sep in title:
            a, b = title.split(sep, 1)
            return a.strip(), b.strip()
    return "", title.strip()


class CoverFetcher:
    """1バッチ（1セッション）ぶんの取得器。cancel_event を随时检查。"""

    def __init__(self, discogs_token: str = "", *, session=None,
                 sleep=None, itunes_gap=None, mb_gap=None,
                 discogs_gap=None):
        self.token = str(discogs_token or "").strip()
        self._session = session or default_session()
        self._sleep = sleep or time.sleep
        # ギャップは実行時のモジュール定数を参照（テストは monkeypatch
        # で 0 にできる — def-time の既定値束縛では間に合わないため）
        self.gaps = {"itunes": float(GAP_ITUNES if itunes_gap is None
                                     else itunes_gap),
                     "mb": float(GAP_MB if mb_gap is None else mb_gap),
                     "discogs": float(GAP_DISCOGS if discogs_gap is None
                                      else discogs_gap)}
        self._last: dict = {}
        self._cache: dict = {}       # (artist, album)正規化 -> Result|None
        self.cancel_event = threading.Event()
        self.calls: list = []        # 実際のリクエストURL列（検品用）

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    # --- 速率・再試行の土台 ---------------------------------------
    def _sleep_for(self, seconds: float) -> bool:
        """分刻みで眠り、各分割で cancel を見る。中断なら False。"""
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self.cancelled:
                return False
            left = end - time.monotonic()
            if left <= 0:
                return True
            self._sleep(min(0.05, left))

    def _gate(self, kind: str) -> bool:
        """provider別レート下限を最終コールから逆算して保証する
        （1件目の初回は待たない）。中断なら False。"""
        wait = (self._last.get(kind, 0.0) + self.gaps[kind]
                - time.monotonic())
        if wait > 0 and not self._sleep_for(wait):
            return False
        self._last[kind] = time.monotonic()
        return True

    def _retry_after(self, resp) -> float:
        """Retry-After ヘッダー（秒）を上限30秒で読む。無ければ 0。"""
        try:
            hdrs = getattr(resp, "headers", None)
            if not hdrs:
                return 0.0
            raw = None
            getter = getattr(hdrs, "get", None)
            if getter is not None:
                raw = getter("Retry-After")
            if raw is None:
                getall = getattr(hdrs, "getall", None)
                if getall is not None:
                    vals = getall("Retry-After") or []
                    raw = vals[0] if vals else None
            if raw is None:
                return 0.0
            return max(0.0, min(RETRY_AFTER_MAX, float(raw)))
        except (TypeError, ValueError):
            return 0.0

    def _get(self, url: str, params=None, headers=None):
        """ラウンド64: 429 だけでなく 500/502/503/504 と接続例外も
        指数バックオフ（最大3再試行）で再試行し、Retry-After を尊重
        する。pure_ripper の実装（503 burst + Retry-After）を実測で
        踏襲 — 「再実行で35件増」は一過性障害の取りこぼしだった。"""
        attempt = 0
        while True:
            if self.cancelled:
                return None
            try:
                r = self._session.get(url, params=params,
                                      headers=headers,
                                      timeout=HTTP_TIMEOUT)
            except Exception:
                attempt += 1
                if attempt > RETRY_429:
                    return None
                if not self._sleep_for(
                        min(8.0, RETRY_BASE * (2 ** (attempt - 1)))):
                    return None
                continue
            self.calls.append(url)
            code = getattr(r, "status_code", 0)
            if code in RETRY_STATUS and attempt < RETRY_429:
                attempt += 1
                wait = min(8.0, RETRY_BASE * (2 ** (attempt - 1)))
                wait = max(wait, self._retry_after(r))
                if not self._sleep_for(wait):
                    return None
                continue
            return r

    def _json(self, resp):
        if resp is None or getattr(resp, "status_code", 0) != 200:
            return None
        try:
            return resp.json()
        except (ValueError, AttributeError):
            return None

    def _pair(self, artist: str, album: str) -> str:
        ca = clean_query(artist) or normalize_key(artist)
        cb = clean_query(album)
        return f"{ca} {cb}".strip()

    # --- 1. iTunes Search API --------------------------------------
    def _itunes_candidates(self, artist: str, album: str,
                          country: str) -> list:
        term = self._pair(artist, album)
        out: list[Candidate] = []
        if self.cancelled or not self._gate("itunes"):
            return out
        js = self._json(self._get(
            ITUNES_URL,
            params={"term": term, "media": "music",
                    "entity": "album", "limit": "10",
                    "country": country}))
        for e in (js or {}).get("results", []) or []:
            small = str(e.get("artworkUrl100") or "")
            if not small:
                continue
            big = small.replace("100x100bb", "1200x1200bb")
            out.append(Candidate(
                str(e.get("artistName") or ""),
                str(e.get("collectionName") or ""),
                big, "itunes"))
        return out

    # --- 2. MusicBrainz + Cover Art Archive ------------------------
    def _mb_candidates(self, artist: str, album: str) -> list:
        if not self._gate("mb"):
            return []
        ca = clean_query(artist) or normalize_key(artist)
        cb = clean_query(album)
        js = self._json(self._get(
            MB_URL,
            params={"query": f'release:"{cb}" AND artist:"{ca}"',
                    "limit": "5", "fmt": "json"},
            headers={"User-Agent": APP_USER_AGENT}))
        out: list[Candidate] = []
        for rel in ((js or {}).get("releases", []) or [])[:MB_TRIES]:
            mbid = str(rel.get("id") or "")
            if not mbid:
                continue
            names = [str(c.get("name") or "")
                     for c in (rel.get("artist-credit") or [])
                     if c.get("name")]
            out.append(Candidate(
                " ".join(names), str(rel.get("title") or ""),
                f"{CAA_URL}/release/{mbid}/front-1200",
                "musicbrainz",
                alt_url=f"{CAA_URL}/release/{mbid}/front"))
        return out

    # --- 2b. MusicBrainz release-group + CAA group アート ---------
    # round 64 (fix 4): 厳密 release 検索で見つからない盤（再発で
    # release 群が分かれている等）は release-group 検索と CAA の
    # group front-1200 が有効。仕様指定のフォールバック。
    def _mb_rg_candidates(self, artist: str, album: str) -> list:
        if not self._gate("mb"):
            return []
        ca = clean_query(artist) or normalize_key(artist)
        cb = clean_query(album)
        js = self._json(self._get(
            MB_RG_URL,
            params={"query": f'release-group:"{cb}" AND artist:"{ca}"',
                    "primary_type": "album",
                    "limit": "5", "fmt": "json"},
            headers={"User-Agent": APP_USER_AGENT}))
        out: list[Candidate] = []
        for rg in ((js or {}).get("release-groups", []) or [])[:MB_TRIES]:
            rgid = str(rg.get("id") or "")
            if not rgid:
                continue
            names = [str(c.get("name") or "")
                     for c in (rg.get("artist-credit") or [])
                     if c.get("name")]
            out.append(Candidate(
                " ".join(names), str(rg.get("title") or ""),
                f"{CAA_URL}/release-group/{rgid}/front-1200",
                "musicbrainz",
                alt_url=f"{CAA_URL}/release-group/{rgid}/front"))
        return out

    # --- 3. Discogs（トークン設定時のみ） --------------------------
    def _discogs_headers(self) -> dict:
        return {"User-Agent": APP_USER_AGENT,
                "Authorization": f"Discogs token={self.token}"}

    def _discogs_candidates(self, artist: str, album: str) -> list:
        if not self.token or not self._gate("discogs"):
            return []
        ca = clean_query(artist) or normalize_key(artist)
        cb = clean_query(album)
        # round 64 (fix 4): 実測バグ修正 — 従来の "query=" は
        # Discogs API の実パラメータ名でなく（正しくは q= /
        # release_title= / artist=）、実質クエリ無しの応答を返して
        # 低スコアノイズの温床になっていた。pure_ripper の
        # 実装（q= + type=release）に合わせ、①フィールド指定
        # release → ②フィールド指定 master → ③ q= フリーテキスト
        # の順にフォールバックし、結果 Title("Artist – Album"形式)は
        # 分割して双方の一致度検証にかける（下方の match_scores）。
        plans: list[dict] = []
        if ca and cb:
            plans.append({"artist": ca, "release_title": cb,
                          "type": "release", "per_page": "5"})
            plans.append({"artist": ca, "release_title": cb,
                          "type": "master", "per_page": "5"})
        q = self._pair(artist, album)
        if q:
            plans.append({"q": q, "type": "release", "per_page": "5"})
        results: list = []
        for idx, params in enumerate(plans):
            if idx > 0 and not self._gate("discogs"):
                break
            js = self._json(self._get(DISCOGS_SEARCH_URL,
                                      params=params,
                                      headers=self._discogs_headers()))
            results = ((js or {}).get("results", []) or [])
            if results:
                break
        out: list[Candidate] = []
        for res in results[:MB_TRIES]:
            uri = str(res.get("resource_url") or res.get("uri") or "")
            if uri.startswith("/"):
                uri = "https://api.discogs.com" + uri
            art, alb = _split_discogs_title(
                str(res.get("title") or ""))
            out.append(Candidate(art, alb, "", "discogs",
                                 detail_url=uri))
        return out

    def _discogs_image_url(self, cand: Candidate) -> str:
        if not cand.detail_url or not self._gate("discogs"):
            return ""
        js = self._json(self._get(cand.detail_url,
                                  headers=self._discogs_headers()))
        pick = {"primary": "", "secondary": ""}
        for im in ((js or {}).get("images", []) or []):
            kind = str(im.get("type") or "")
            url = str(im.get("uri") or im.get("image_url") or "")
            if url and kind in pick and not pick[kind]:
                pick[kind] = url
        return pick["primary"] or pick["secondary"]

    def _image_bytes(self, cand: Candidate):
        url = cand.image_url
        headers = None
        if cand.source == "discogs":
            url = self._discogs_image_url(cand)
        elif cand.source == "musicbrainz":
            headers = {"User-Agent": APP_USER_AGENT}
        if not url:
            return None
        r = self._get(url, headers=headers)
        code = getattr(r, "status_code", 0) if r is not None else 0
        if code == 404 and cand.alt_url:      # CAA front-1200 → front
            r = self._get(cand.alt_url, headers=headers)
            code = getattr(r, "status_code", 0) if r is not None else 0
        if code != 200:
            return None
        data = getattr(r, "content", b"")
        if not data or len(data) > 20 * 1024 * 1024:
            return None
        return data

    # --- 評価・取得（結果は (artist, album) でキャッシュ） --------
    def _try_all(self, cands: list, artist: str, album: str,
                 reasons: list):
        for c in cands:
            if self.cancelled:
                return None
            overall, a_sim, b_sim = match_scores(
                artist, album, c.artist, c.album)
            if not scores_ok((overall, a_sim, b_sim)):
                if len(reasons) < 3:
                    reasons.append(
                        f"低スコア{overall:.2f}"
                        f"({c.artist} / {c.album})")
                continue
            data = self._image_bytes(c)
            if data is None:
                if len(reasons) < 3:
                    reasons.append("画像取得失敗")
                continue
            img, why = validate_image(data)
            if img is None:
                if len(reasons) < 3:
                    reasons.append(f"画質条件({why})")
                continue
            return CoverResult(
                image=img, width=img.width(), height=img.height(),
                source=c.source, score=overall,
                api_artist=c.artist, api_album=c.album,
                image_url=c.image_url or c.detail_url)
        return None

    def fetch(self, artist: str, album: str):
        """(CoverResult|None, 理由リスト)。正規化ペアで結果を
        キャッシュし、別フォルダ多枚組の重複API通信を防ぐ。"""
        key = (normalize_key(clean_query(artist)
                             or normalize_key(artist)),
               normalize_key(clean_query(album)))
        if key in self._cache:
            return self._cache[key], []
        reasons: list[str] = []
        res = None
        # 1. iTunes: jp → ヒットしなければ us の順（仕様どおり逐次）
        if not self.cancelled:
            res = self._try_all(
                self._itunes_candidates(artist, album, "jp"),
                artist, album, reasons)
        if res is None and not self.cancelled:
            res = self._try_all(
                self._itunes_candidates(artist, album, "us"),
                artist, album, reasons)
        # 1b. round 64 (fix 4): artist+album 語で見つからない場合の
        # 仕様フォールバック = クレンジング済みアルバム語だけで検索。
        # 採用ガードは一切緩めない: match_scores/scores_ok の
        # artist 強一致（別芸人名は低スコアで必ず拒否）が返却候補
        # にそのまま効く。
        if (res is None and not self.cancelled
                and clean_query(album) and clean_query(artist)):
            for country in ("jp", "us"):
                res = self._try_all(
                    self._itunes_candidates("", album, country),
                    artist, album, reasons)
                if res is not None:
                    break
        if res is None and not self.cancelled:
            res = self._try_all(
                self._mb_candidates(artist, album),
                artist, album, reasons)
        # 2b. round 64: release 検索で空なら release-group + CAA
        # group アート（primary_type=album 限定で singles 誤爆防止）。
        if res is None and not self.cancelled:
            res = self._try_all(
                self._mb_rg_candidates(artist, album),
                artist, album, reasons)
        if res is None and self.token and not self.cancelled:
            res = self._try_all(
                self._discogs_candidates(artist, album),
                artist, album, reasons)
        self._cache[key] = res
        return res, reasons


# ---------------- レポート出力 --------------------------------------

def _write_csv(res: BatchResult, path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["Artist", "Album", "Folder", "理由"])
        for rec in list(res.unmatched) + list(res.skipped):
            w.writerow([rec.artist, rec.album, rec.folder,
                        rec.reason])


def _card(rec: Record) -> str:
    img = ""
    if rec.path and os.path.isfile(rec.path):
        src = "file://" + quote(os.path.abspath(rec.path))
        img = f'<img src="{src}" alt="cover">'
    return (
        '<div class="card">' + (img or '<div class="noimg">'
                                '画像なし</div>') +
        f'<div class="t">{html.escape(rec.album)}</div>'
        f'<div class="a">{html.escape(rec.artist)}</div>'
        f'<div class="m">{rec.width}×{rec.height}px ・ '
        f'{html.escape(rec.source)} ・ スコア {rec.score:.2f}</div>'
        f'<div class="p">{html.escape(rec.path)}</div></div>')


def _write_html(res: BatchResult, path: str) -> None:
    head = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Album Artwork Batch Fetch レポート</title><style>"
        "body{background:#121316;color:#ECEEF2;"
        "font-family:'Noto Sans CJK JP',sans-serif;padding:28px}"
        "h1{font-size:20px;color:#D4A359;margin:0 0 6px}"
        ".sum{color:#8E95A5;font-size:13px;margin-bottom:22px}"
        ".grid{display:grid;grid-template-columns:"
        "repeat(auto-fill,minmax(240px,1fr));gap:18px}"
        ".card{background:#181A1F;border:1px solid #2A2E37;"
        "border-radius:10px;padding:14px}"
        ".card img{width:100%;aspect-ratio:1;object-fit:cover;"
        "border-radius:8px}"
        ".noimg{width:100%;aspect-ratio:1;background:#1F2229;"
        "border-radius:8px;color:#8E95A5;display:flex;"
        "align-items:center;justify-content:center}"
        ".t{font-weight:700;margin-top:10px;font-size:14px}"
        ".a{color:#8E95A5;font-size:12px}"
        ".m{color:#34D399;font-size:11px;margin-top:6px}"
        ".p{color:#8E95A5;font-size:10px;word-break:break-all;"
        "margin-top:4px}"
        "</style></head><body>")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    body = (
        f"<h1>Album Artwork Batch Fetch レポート</h1>"
        f"<div class='sum'>{ts} ・ 保存 {len(res.saved)} 件 / "
        f"既存スキップ {len(res.skipped)} / 未一致 "
        f"{len(res.unmatched)} / 対象 {res.total}"
        + (" ・ 途中でキャンセル" if res.cancelled else "")
        + "</div><div class='grid'>")
    cards = "".join(_card(rec) for rec in res.saved)
    tail = "</div></body></html>"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(head + body + cards + tail)


def write_reports(res: BatchResult, out_dir: str) -> tuple:
    os.makedirs(out_dir, exist_ok=True)
    html_path = os.path.join(out_dir, REPORT_HTML)
    csv_path = os.path.join(out_dir, REPORT_CSV)
    _write_html(res, html_path)
    _write_csv(res, csv_path)
    return html_path, csv_path


# ---------------- バッチ本体（ワーカースレッドで呼ぶ） -------------

def run_batch(db, out_dir: str, *, discogs_token: str = "",
              on_progress=None, cancel=None, fetcher=None,
              write_report: bool = True) -> BatchResult:
    """db の LibraryDB 接続は呼び出し側（ワーカースレッド専用）のこと。
    on_progress(done,total,saved,skipped,unmatched,label) は現在中の
    アルバム名付きで毎回呼ばれる。終了・中止を問わずレポートを書き出す。
    """
    owned_fetcher = fetcher is None
    fetcher = fetcher or CoverFetcher(discogs_token)
    if cancel is not None:
        fetcher.cancel_event = cancel
    else:
        cancel = fetcher.cancel_event
    res = BatchResult()
    targets = collect_targets(db)
    res.total = len(targets)
    done = saved = skipped = unmatched = 0
    try:
        for tgt in targets:
            if cancel.is_set():
                res.cancelled = True
                break
            if on_progress:
                on_progress(done, res.total, saved, skipped, unmatched,
                            f"{tgt.artist} — {tgt.album}")
            why = ""
            hit = existing_image_file(tgt.folder)
            if hit:
                why = f"既存の画像 ({os.path.basename(hit)})"
            elif embedded_audio_cover(db, tgt):
                why = "音声に埋め込みジャケット"
            if why:
                res.skipped.append(Record(tgt.artist, tgt.album,
                                          tgt.folder, why))
                skipped += 1
                done += 1
                continue
            cover, reasons = fetcher.fetch(tgt.artist, tgt.album)
            if cancel.is_set() and cover is None:
                res.cancelled = True
                break
            if cover is None:
                reason = ("一致候補なし" +
                          ("（" + "; ".join(reasons) + "）"
                           if reasons else ""))
                res.unmatched.append(Record(tgt.artist, tgt.album,
                                            tgt.folder, reason))
                unmatched += 1
            else:
                try:
                    path, w, h = store_cover(tgt.folder, cover.image)
                except OSError as exc:
                    res.unmatched.append(Record(
                        tgt.artist, tgt.album, tgt.folder,
                        f"保存失敗 ({exc})"))
                    unmatched += 1
                else:
                    res.saved.append(Record(
                        tgt.artist, tgt.album, tgt.folder, "",
                        path, w, h, cover.source, cover.score))
                    saved += 1
            done += 1
    finally:
        if owned_fetcher:
            sess = getattr(fetcher, "_session", None)
            if sess is not None and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass
    if on_progress:
        on_progress(done, res.total, saved, skipped, unmatched, "")
    if write_report:
        res.html_path, res.csv_path = write_reports(res, out_dir)
    return res
