"""フェーズ1: core/cover_fetcher の単体テスト。

外部HTTPはすべて FakeSession でモックし、ファイルは tmp_path のみ
（実ネットワーク・実音楽ライブラリには絶対に触れない）。
"""
from __future__ import annotations

import csv
import os
import tempfile
import time
import wave

import pytest
from PySide6.QtGui import QImage

from pure_player.core import cover_fetcher as CF
from pure_player.core import tagging

# ---------------- helpers（UI側テスト test_cover_fetch_ui からも
# import される共有fixture群） ----------------

def jpeg_bytes(w, h, color=0xFF2222):
    """実JPEGバイトを生成（品質検証テストの実測素材）。"""
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(color)
    fd, p = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        assert img.save(p, "JPG", 90)
        with open(p, "rb") as fh:
            return fh.read()
    finally:
        os.remove(p)


class FakeResp:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeSession:
    """URL部分一致でルーティング。handler は (url, params, headers)。
    全コールを記録するので「Discogsを呼んでいない」等を検証できる。"""

    def __init__(self, routes, handler_sleep=0.0):
        self.routes = list(routes)
        self.calls = []
        self._sleep = handler_sleep

    def get(self, url, params=None, headers=None, timeout=None):
        assert timeout == CF.HTTP_TIMEOUT          # 10秒指定の実使用
        if self._sleep:
            time.sleep(self._sleep)
        self.calls.append({"url": url, "params": params,
                           "headers": headers})
        for sub, resp in self.routes:
            if sub in url:
                return (resp(url, params, headers)
                        if callable(resp) else resp)
        return FakeResp(404)

    def urls(self):
        return [c["url"] for c in self.calls]


def album_row(aid, folder, artist, title, cover_path=""):
    return {"id": aid, "dir": folder, "artist": artist,
            "title": title, "cover_path": cover_path}


class FakeDB:
    """run_batch が使うのは albums()/album_tracks() だけ。"""

    def __init__(self, albums, tracks=None):
        self._albums = albums
        self._tracks = tracks or {}

    def albums(self):
        return list(self._albums)

    def album_tracks(self, aid):
        return list(self._tracks.get(aid, []))


def make_wav(path):
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00" * 4410)


def embed_apic(path, img_data):
    """test_e2e の .REC 実測と同じ形（ID3 APIC type=3）で注入。"""
    from _tag_helpers import write_wav_id3
    write_wav_id3(path, apic=img_data, apic_mime="image/jpeg", apic_type=3)


def itunes_payload(pairs):
    results = [{"artistName": a, "collectionName": b,
                "artworkUrl100":
                    "https://is1-ssl.mzstatic.com/x/100x100bb.jpg"}
               for a, b in pairs]
    return {"resultCount": len(results), "results": results}


def make_fetcher(routes, token="", sleep=None):
    return CF.CoverFetcher(token, session=FakeSession(routes),
                           sleep=sleep or (lambda s: None),
                           itunes_gap=0.0, mb_gap=0.0,
                           discogs_gap=0.0)


def make_fetcher_with_session(routes, token="", sleep=None):
    f = make_fetcher(routes, token=token, sleep=sleep)
    return f, f._session


IMG_OK = None  # 700x700 実JPEG（モジュール生成は遅延させる）


def ok_image():
    global IMG_OK
    if IMG_OK is None:
        IMG_OK = jpeg_bytes(700, 700)
    return IMG_OK


# ---------------- 1. 既存画像・埋め込みの完全保護 ----------------

def test_existing_images_and_embedded_never_touched(tmp_path):
    a = tmp_path / "a"          # 外側 cover.jpg あり
    b = tmp_path / "b"          # 外側 Folder.PNG あり（大文字・png）
    c = tmp_path / "c"          # 音声に埋め込み APIC
    d = tmp_path / "d"          # 対照群（画像なし → 未取得でunmatched）
    for p in (a, b, c, d):
        p.mkdir()
    (a / "cover.jpg").write_bytes(ok_image())
    (b / "Folder.PNG").write_bytes(jpeg_bytes(900, 900, 0x22FF22))
    make_wav(str(c / "01 track.wav"))
    embed_apic(str(c / "01 track.wav"), ok_image())
    make_wav(str(d / "01 track.wav"))
    assert tagging.embedded_cover(str(c / "01 track.wav"))  # 前提確認

    db = FakeDB([album_row(1, str(a), "A", "A"),
                 album_row(2, str(b), "B", "B"),
                 album_row(3, str(c), "C", "C"),
                 album_row(4, str(d), "D", "D")])
    before_a = (a / "cover.jpg").read_bytes()
    before_b = (b / "Folder.PNG").read_bytes()
    fetcher, sess = make_fetcher_with_session([])   # 全API 404
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)

    assert res.total == 4
    assert len(res.skipped) == 3 and len(res.unmatched) == 1
    assert len(res.saved) == 0
    # 既存は絶対に上書き・追加されない
    assert (a / "cover.jpg").read_bytes() == before_a
    assert not (a / ".cover.jpg.tmp").exists()
    assert (b / "Folder.PNG").read_bytes() == before_b
    assert sorted(os.listdir(b)) == ["Folder.PNG"]
    assert sorted(x for x in os.listdir(c)
                  if x.endswith(".jpg")) == []
    reasons = " / ".join(r.reason for r in res.skipped)
    assert "既存の画像" in reasons and "埋め込みジャケット" in reasons
    assert res.unmatched[0].reason == "一致候補なし"
    # APIを叩いたのは対照群だけ（404のitunes系のみ、discogsは無い）
    assert all("discogs" not in u for u in sess.urls())


def test_multi_disc_same_folder_processed_once(tmp_path):
    d = tmp_path / "multi"
    d.mkdir()
    make_wav(str(d / "disc1.wav"))
    db = FakeDB([album_row(1, str(d), "X", "Album [Disc 1]"),
                 album_row(2, str(d), "X", "Album [Disc 2]")])
    targets = CF.collect_targets(db)
    assert len(targets) == 1
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher([]),
                       write_report=False)
    assert res.total == 1


# ---------------- 2. クエリ正規化と一致度ガード ----------------

@pytest.mark.parametrize("raw,expected", [
    ("Abbey Road [US]", "Abbey Road"),
    ("Greatest Hits (DISC 2)", "Greatest Hits"),
    ("Songs [Disc 1]", "Songs"),
    ("Sgt. Pepper's (Remastered)", "Sgt. Pepper's"),
    ("Best Of Deluxe Edition", "Best Of"),
    ("Anthology Bonus Track", "Anthology"),
    ("X [Anniversary Edition]", "X"),
    ("Turn Us on, Dead", "Turn Us on, Dead"),      # 誤除去しない
    ("What You're Missing", "What You're Missing"),  # 無変化
])
def test_clean_query_strips_noise_only(raw, expected):
    assert CF.clean_query(raw) == expected


def test_match_scores_accept_reject():
    ok = CF.match_scores("The Beatles", "Abbey Road",
                         "The Beatles", "Abbey Road")
    assert CF.scores_ok(ok) and ok[0] >= 0.85
    # API側の "(Remastered)" は clean 後に一致 → 減点されない
    ok2 = CF.match_scores("The Beatles", "Abbey Road [US]",
                          "The Beatles", "Abbey Road (Remastered)")
    assert CF.scores_ok(ok2)
    # 別アルバム誤爆ガード: アーティスト一致でも総合が足りない
    bad = CF.match_scores("The Beatles", "Let It Be... Naked",
                          "The Beatles", "Abbey Road")
    assert not CF.scores_ok(bad) and bad[0] < 0.85
    bad2 = CF.match_scores("Radiohead", "Pablo Honey",
                           "Adaptive Signal", "Yellow Submarine")
    assert not CF.scores_ok(bad2)
    # 正規化の吸収力（全角/記号/空白揺れ）
    assert CF.scores_ok(CF.match_scores("ＵＫＡ", "Ｔｅｓｔ-1",
                                        "uka", "test 1"))


def test_request_uses_cleaned_term_and_rejects_wrong_album(tmp_path):
    """検索送信語は正規化後、一致度の低い候補は保存しない。"""
    d = tmp_path / "beatles"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "The Beatles",
                           "Abbey Road [US]")])
    sess_routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload(
             [("The Beatles", "Let It Be... Naked")]))),
        ("mzstatic", FakeResp(200, content=ok_image())),
    ]
    fetcher, sess = make_fetcher_with_session(sess_routes)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    terms = [c["params"]["term"] for c in sess.calls
             if "itunes" in c["url"]]
    # 第1段階: artist+album をクレンジングした語（仕様）
    assert terms[:2] == ["The Beatles Abbey Road"] * 2
    # 第1段階でmiss → 第1b段階: クレンジング済みアルバム語のみ
    # （round 64 fix 4 のフォールバック。ガードは緩めない = 下の
    # 低スコア拒否がそのまま効く）
    assert terms[2:] == ["Abbey Road"] * 2, \
        "album単独フォールバックが album クレンジング語で無い"
    assert len(res.unmatched) == 1
    assert "低スコア" in res.unmatched[0].reason
    assert not (d / "cover.jpg").exists()


# ---------------- 3. 3段階フォールバック ----------------

def test_fallback_itunes_miss_then_musicbrainz(tmp_path):
    d = tmp_path / "mb"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    mb_front = "coverartarchive.org/release/m-b-1/front-1200"
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload([]))),
        ("musicbrainz.org",
         lambda u, p, h: FakeResp(200, {"releases": [{
             "id": "m-b-1", "title": "Test Album",
             "artist-credit": [{"name": "Sample Artist"}]}]})),
        (mb_front, FakeResp(404)),                     # 1200版は無し
        ("coverartarchive.org",
         FakeResp(200, content=ok_image())),           # /front 原寸
    ]
    fetcher, sess = make_fetcher_with_session(routes)  # token 無し
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    assert len(res.saved) == 1 and res.saved[0].source == \
        "musicbrainz"
    final = QImage.fromData((d / "cover.jpg").read_bytes())
    assert (final.width(), final.height()) == (700, 700)
    urls = sess.urls()
    assert any("itunes.apple.com" in u for u in urls)
    assert any("musicbrainz.org" in u for u in urls)
    assert any(mb_front in u for u in urls)
    assert any(u.endswith("front") for u in urls)
    assert not any("discogs" in u for u in urls)      # token無し
    mb_call = [c for c in sess.calls
               if "musicbrainz.org" in c["url"]][0]
    assert "PurePlayer" in (mb_call["headers"] or {})[
        "User-Agent"]


def test_discogs_only_when_token_and_prefers_primary(tmp_path):
    d = tmp_path / "dg"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload([]))),
        ("musicbrainz.org",
         lambda u, p, h: FakeResp(200, {"releases": []})),
        ("api.discogs.com/database/search",
         lambda u, p, h: FakeResp(200, {"results": [{
             "uri": "/releases/77",
             "title": "Sample Artist – Test Album",
             "type": "release"}]})),
        ("api.discogs.com/releases/77",
         lambda u, p, h: FakeResp(200, {"images": [
             {"type": "secondary",
              "image_url": "https://i.discogs/sec.jpg"},
             {"type": "primary",
              "image_url": "https://i.discogs/pri.jpg"}]})),
        ("pri.jpg", FakeResp(200, content=jpeg_bytes(800, 800))),
        ("sec.jpg", FakeResp(200, content=jpeg_bytes(700, 700))),
    ]
    fetcher, sess = make_fetcher_with_session(routes, token="t-1")
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    assert len(res.saved) == 1 and res.saved[0].source == "discogs"
    imgs = [u for u in sess.urls() if u.startswith(
        "https://i.discogs")]
    assert imgs == ["https://i.discogs/pri.jpg"]       # primary優先
    dg = [c for c in sess.calls if "api.discogs.com" in c["url"]]
    assert dg and all(
        (c["headers"] or {}).get("Authorization") ==
        "Discogs token=t-1" for c in dg)

    # トークン無しでは Discogs を呼ばない（同一ループの再実行）
    d2 = tmp_path / "dg2"
    d2.mkdir()
    make_wav(str(d2 / "01.wav"))
    db2 = FakeDB([album_row(2, str(d2), "Sample Artist",
                            "Test Album")])
    f2, s2 = make_fetcher_with_session(routes)
    res2 = CF.run_batch(db2, str(tmp_path / "out2"), fetcher=f2,
                        write_report=False)
    assert len(res2.unmatched) == 1
    assert not any("discogs" in u for u in s2.urls())


def test_itunes_success_short_circuits_later_stages(tmp_path):
    d = tmp_path / "sc"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload(
             [("Sample Artist", "Test Album")]))),
        ("mzstatic", FakeResp(200, content=ok_image())),
    ]
    fetcher, sess = make_fetcher_with_session(routes, token="t")
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    assert len(res.saved) == 1 and res.saved[0].source == "itunes"
    assert all("musicbrainz" not in u and "discogs" not in u
               for u in sess.urls())
    # jp ヒットで us は呼ばない（仕様: ヒットしなければ us）
    assert len([u for u in sess.urls() if "itunes" in u]) == 1


def test_session_cache_prevents_repeat_api(tmp_path):
    """別フォルダ多枚組: 正規化 (artist, album) で1回だけAPI。"""
    d1, d2 = tmp_path / "g1", tmp_path / "g2"
    for p in (d1, d2):
        p.mkdir()
        make_wav(str(p / "01.wav"))
    db = FakeDB([album_row(1, str(d1), "X Artist",
                           "Greatest Hits [Disc 1]"),
                 album_row(2, str(d2), "X Artist",
                           "Greatest Hits [Disc 2]")])
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload(
             [("X Artist", "Greatest Hits")]))),
        ("mzstatic", FakeResp(200, content=ok_image())),
    ]
    fetcher, sess = make_fetcher_with_session(routes)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    assert len(res.saved) == 2
    # 本体検: 正規化 (artist, album) が同一なので API は1回だけ
    itunes_calls = [u for u in sess.urls() if "itunes" in u]
    img_calls = [u for u in sess.urls() if "mzstatic" in u]
    assert len(itunes_calls) == 1 and len(img_calls) == 1
    # 両フォルダへ同じ画像が保存されている（JPEG再エンコードの字节差は
    # 許容し、実寸・色の実一致で検証）
    for p in (d1, d2):
        got = QImage.fromData((p / "cover.jpg").read_bytes())
        assert (got.width(), got.height()) == (700, 700)


def test_429_retries_with_backoff(tmp_path):
    d = tmp_path / "r429"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "S", "Album Retry")])
    state = {"n": 0}

    def itunes(url, params, headers):
        state["n"] += 1
        if state["n"] == 1:
            return FakeResp(429)
        return FakeResp(200, itunes_payload([("S", "Album Retry")]))

    slept = []
    fetcher = CF.CoverFetcher(
        session=FakeSession([("itunes.apple.com", itunes),
                             ("mzstatic",
                              FakeResp(200, content=ok_image()))]),
        sleep=lambda s: slept.append(s),
        itunes_gap=0.0, mb_gap=0.0, discogs_gap=0.0)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       write_report=False)
    assert len(res.saved) == 1
    # 指数バックオフ: 0.05秒チャンクで眠る合計が 1.0秒以上（1回目）
    assert state["n"] == 2 and sum(slept) >= 1.0


# ---------------- 4. 画像品質ゲート ----------------

@pytest.mark.parametrize("side_w,side_h,expect", [
    (500, 500, None),           # 短辺<600 → 不採用
    (1000, 600, None),          # アスペクト比1.67 → 不採用
    (2000, 2000, 1200),         # 長辺>1200 → 1200へ縮小
    (800, 800, 800),            # 600〜1200 → 原寸維持
])
def test_image_quality_gates(tmp_path, side_w, side_h, expect):
    d = tmp_path / f"q{side_w}_{side_h}"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Q", "Quality Album")])
    img = jpeg_bytes(side_w, side_h)
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload(
             [("Q", "Quality Album")]))),
        ("mzstatic", FakeResp(200, content=img)),
    ]
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher(routes),
                       write_report=False)
    final = d / "cover.jpg"
    if expect is None:
        assert len(res.unmatched) == 1
        assert not final.exists()
    else:
        assert len(res.saved) == 1
        got = QImage.fromData(final.read_bytes())
        assert (got.width(), got.height()) == (expect, expect)
        assert not (d / ".cover.jpg.tmp").exists()


# ---------------- 5. レポート（HTML/CSV） ----------------

def test_reports_written_with_reasons(tmp_path):
    a = tmp_path / "ok"
    b = tmp_path / "miss"
    c = tmp_path / "has"
    for p in (a, b, c):
        p.mkdir()
        make_wav(str(p / "01.wav"))
    (c / "folder.jpg").write_bytes(ok_image())
    db = FakeDB([album_row(1, str(a), "SaveMe", "Good Album"),
                 album_row(2, str(b), "Miss", "Let It Be... Naked"),
                 album_row(3, str(c), "Has", "Covered Album")])
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload(
             [("SaveMe", "Good Album"),
              ("Other One", "Abbey Road")]))),
        ("mzstatic", FakeResp(200, content=ok_image())),
    ]
    out = tmp_path / "cfg"
    res = CF.run_batch(db, str(out), fetcher=make_fetcher(routes))
    assert (out / CF.REPORT_HTML).is_file()
    assert (out / CF.REPORT_CSV).is_file()
    assert res.html_path == str(out / CF.REPORT_HTML)
    assert res.csv_path == str(out / CF.REPORT_CSV)

    with open(res.csv_path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0].keys() == {"Artist", "Album", "Folder", "理由"}
    joined = "\n".join(r["理由"] for r in rows)
    assert "一致候補なし" in joined            # 低スコアで弾いた方
    assert "既存の画像" in joined              # folder.jpg の群
    miss = [r for r in rows if r["Artist"] == "Miss"]
    assert miss and str(miss[0]["Folder"]) == str(b)

    html = (out / CF.REPORT_HTML).read_text(encoding="utf-8")
    assert "Good Album" in html and "itunes" in html
    assert "#121316" in html                    # ダークテーマ
    assert "cover.jpg" in html                  # 保存先パス

    # キャンセル時にもレポートが出る
    fetcher = make_fetcher([])
    fetcher.cancel()
    res2 = CF.run_batch(db, str(out / "c2"), fetcher=fetcher)
    assert res2.cancelled and not res2.saved
    assert (out / "c2" / CF.REPORT_HTML).is_file()
    assert (out / "c2" / CF.REPORT_CSV).is_file()


def test_progress_callback_shape_and_cancel(tmp_path):
    a, b = tmp_path / "p1", tmp_path / "p2"
    for p in (a, b):
        p.mkdir()
        make_wav(str(p / "01.wav"))
    db = FakeDB([album_row(1, str(a), "P", "One"),
                 album_row(2, str(b), "P", "Two")])
    routes = [
        ("itunes.apple.com",
         lambda u, p_, h: FakeResp(200, itunes_payload(
             [("P", "One"), ("P", "Two")]))),
        ("mzstatic", FakeResp(200, content=ok_image())),
    ]
    fetcher = make_fetcher(routes)
    seen = []

    def prog(done, total, saved, skipped, unmatched, label):
        seen.append((done, total, saved, skipped, unmatched, label))
        if done >= 1:
            fetcher.cancel()          # 2件目の直前に中止

    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=fetcher,
                       on_progress=prog)
    assert res.cancelled and res.total == 2
    assert len(res.saved) == 1        # 1件目だけ処理
    first = seen[0]
    assert first[1] == 2 and first[5] == "P — One"
    running = [s for s in seen if s[5]]
    assert running and all(isinstance(s[0], int) for s in running)


# ---------------- round 64 (修正4): 再試行・言語横断・フォールバック ----

def test_retry_after_header_respected(tmp_path):
    """429 の Retry-After は指数バックオフより長く待つ（全経路共通）。"""
    d = tmp_path / "ra"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "S", "Album RA")])
    state = {"n": 0, "slept": []}

    def itunes(url, params, headers):
        state["n"] += 1
        if state["n"] == 1:
            r = FakeResp(429)
            r.headers = {"Retry-After": "2"}
            return r
        return FakeResp(200, itunes_payload([("S", "Album RA")]))

    routes = [("itunes.apple.com", itunes),
              ("mzstatic", FakeResp(200, content=ok_image()))]
    f = CF.CoverFetcher(session=FakeSession(routes),
                       sleep=lambda s: state["slept"].append(s),
                       itunes_gap=0.0, mb_gap=0.0, discogs_gap=0.0)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=f,
                       write_report=False)
    assert len(res.saved) == 1
    # backoff(1s) では 2s より短い → Retry-After を尊重して計2s以上
    # 待ったことになる（スリープは分割されるので合計で見る）
    assert sum(state["slept"]) >= 2.0


def test_502_transient_retry_then_success(tmp_path):
    """5xx（一過性障害）も指数バックオフで再試行 → 保存。
    実測の「再実行で35件増」を自動リトライで解消する。"""
    d = tmp_path / "e5"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "S", "Album 5xx")])
    state = {"n": 0}

    def itunes(url, params, headers):
        state["n"] += 1
        if state["n"] <= 2:
            return FakeResp(503)
        return FakeResp(200, itunes_payload([("S", "Album 5xx")]))

    routes = [("itunes.apple.com", itunes),
              ("mzstatic", FakeResp(200, content=ok_image()))]
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher(routes),
                       write_report=False)
    assert len(res.saved) == 1 and state["n"] == 3


def test_persistent_failure_gives_up_after_max_retries(tmp_path):
    """障害が続く場合は最大3再試行（計4コール）で諦め、全APIを
    試して未一致になる（無限リトライにしない）。"""
    d = tmp_path / "ex"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "S", "Album Gone")])
    n = {"i": 0}

    def boom(url, params, headers):
        n["i"] += 1
        return FakeResp(500)

    routes = [("itunes.apple.com", boom)]
    f = make_fetcher(routes)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=f,
                       write_report=False)
    assert len(res.unmatched) == 1
    # 各エンドポイント試行は必ず 初回+3再試行=4 で打ち切り。
    # 現チェーン（itunes jp/us × artist+album / album単独 = 4組合
    # せ）すべてで有限 = 無限リトライになっていない実証。
    assert n["i"] == 4 * (1 + CF.RETRY_429)


class _FlakySession(FakeSession):
    """最初の2回は接続例外、3回目からルーティング。"""

    def __init__(self, routes, fails=2):
        super().__init__(routes)
        self._fails = fails

    def get(self, url, params=None, headers=None, timeout=None):
        if self._fails > 0:
            self._fails -= 1
            raise ConnectionError("temporary network failure")
        return super().get(url, params=params, headers=headers,
                           timeout=timeout)


def test_connection_error_retry_then_success(tmp_path):
    d = tmp_path / "ce"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "S", "Album Net")])
    sess = _FlakySession([("itunes.apple.com", lambda u, p, h:
                           FakeResp(200, itunes_payload(
                               [("S", "Album Net")]))),
                          ("mzstatic",
                           FakeResp(200, content=ok_image()))])
    f = CF.CoverFetcher(session=sess, sleep=lambda s: None,
                        itunes_gap=0.0, mb_gap=0.0, discogs_gap=0.0)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=f,
                       write_report=False)
    assert len(res.saved) == 1


# --- 言語横断一致（カタカナ ⇔ 欧文）: 実測された最多の取りこぼし ---

def test_kana_romaji_skeleton_matching():
    def skel(w):
        return CF._skeleton(w)
    r = CF.kana_to_romaji("ブルース・スプリングスティーン")
    toks = r.split()
    assert toks, "翻音が空"
    best = max(CF._sim(skel(t), skel("springsteen")) for t in toks)
    assert best >= 0.8, f"骨格一致が低い: {r}"
    assert CF.kana_to_romaji("The Beatles") == ""   # 仮名無しは空


def test_xlang_artist_match_accepts_same_album():
    # 実測CSVの実例（欧文API名 + 同一アルバム = 採用すべき例）
    ok = CF.match_scores("アクエリアン・ドリーム", "Fantasy",
                         "Aquarian Dream", "Fantasy")
    assert CF.scores_ok(ok), ok
    ok2 = CF.match_scores("アヴェレイジ・ホワイト・バンド",
                          "The Average White Band",
                          "Average White Band",
                          "The Average White Band")
    assert CF.scores_ok(ok2), ok2
    ok3 = CF.match_scores("プリファブ・スプラウト",
                          "Andromeda Heights",
                          "Prefab Sprout", "Andromeda Heights")
    assert CF.scores_ok(ok3), ok3


def test_xlang_never_bridges_different_artists():
    # 誤爆ガード: 別芸人名は翻音経路でも絶対に繋がらない
    bad = CF.match_scores("アクエリアン・ドリーム", "Fantasy",
                          " completely different person name", "Fantasy")
    assert not CF.scores_ok(bad), bad
    bad2 = CF.match_scores("中島 美嘉", "BEST",
                           "中島 みか子", "BEST")
    # 日本語同士は翻音せず、既存の表記近接ガードのみ。別人は落ちる
    assert bad2[1] < 1.0


def test_english_only_matches_unaffected_by_xlang():
    # 両側欧文は従来の _sim 経路のまま（翻音は発火しない）
    s = CF._x_sim("The Beatles", "The Beatles")
    assert s == 0.0


def test_mb_release_group_fallback(tmp_path):
    """release 検索が空 → release-group 検索 + CAA group アート。"""
    d = tmp_path / "rg"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    rg_front = "coverartarchive.org/release-group/rg-1/front-1200"
    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload([]))),
        ("musicbrainz.org/ws/2/release-group",
         lambda u, p, h: FakeResp(200, {"release-groups": [
             {"id": "rg-1", "title": "Test Album",
              "artist-credit": [{"name": "Sample Artist"}]}]})),
        ("musicbrainz.org",
         lambda u, p, h: FakeResp(200, {"releases": []})),
        (rg_front, FakeResp(200, content=ok_image())),
    ]
    f = make_fetcher(routes)
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=f,
                       write_report=False)
    assert len(res.saved) == 1
    urls = f._session.urls()
    assert any("/ws/2/release?" in u or u.endswith("/ws/2/release")
               for u in urls)                    # ① release が先
    assert any("/release-group/rg-1/front-1200" in u
               for u in urls)                   # ② group アート


def test_discogs_field_query_then_master_then_q(tmp_path):
    """Discogs は ①artist=/release_title= release → ②master →
    ③q= フリーテキストの順。master でヒットすればそこで採用。"""
    d = tmp_path / "dg2"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    seen = []

    def search(url, params, headers):
        p = params or {}
        seen.append(dict(p))
        if p.get("type") == "master":
            return FakeResp(200, {"results": [{
                "uri": "/masters/900",
                "title": "Sample Artist – Test Album",
                "type": "master"}]})
        return FakeResp(200, {"results": []})

    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload([]))),
        ("musicbrainz.org",
         lambda u, p, h: FakeResp(200, {"releases": [],
                                        "release-groups": []})),
        ("api.discogs.com/database/search", search),
        ("api.discogs.com/masters/900",
         FakeResp(200, {"images": [
             {"type": "primary",
              "image_url": "https://i.discogs/pri2.jpg"}]})),
        ("pri2.jpg", FakeResp(200, content=ok_image())),
    ]
    f = make_fetcher(routes, token="t-9")
    res = CF.run_batch(db, str(tmp_path / "out"), fetcher=f,
                       write_report=False)
    assert len(res.saved) == 1 and res.saved[0].source == "discogs"
    searches = [p for p in seen]
    assert searches[0].get("artist") == "Sample Artist"
    assert searches[0].get("release_title") == "Test Album"
    assert searches[0].get("type") == "release"
    assert searches[1].get("type") == "master"   # ②でヒット → ③は不要
    assert len(searches) == 2


def test_discogs_q_fallback_when_fields_empty(tmp_path):
    d = tmp_path / "dg3"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist", "Test Album")])
    seen = []

    def search(url, params, headers):
        p = params or {}
        seen.append(dict(p))
        if "q" in p:
            return FakeResp(200, {"results": [{
                "uri": "/releases/901",
                "title": "Sample Artist – Test Album",
                "type": "release"}]})
        return FakeResp(200, {"results": []})

    routes = [
        ("itunes.apple.com",
         lambda u, p, h: FakeResp(200, itunes_payload([]))),
        ("musicbrainz.org",
         lambda u, p, h: FakeResp(200, {"releases": [],
                                        "release-groups": []})),
        ("api.discogs.com/database/search", search),
        ("api.discogs.com/releases/901",
         FakeResp(200, {"images": [
             {"type": "primary",
              "image_url": "https://i.discogs/pri3.jpg"}]})),
        ("pri3.jpg", FakeResp(200, content=ok_image())),
    ]
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher(routes, token="t-9"),
                       write_report=False)
    assert len(res.saved) == 1
    assert [p.get("type") for p in seen[:3]] == ["release", "master",
                                                 "release"]
    assert "q" in seen[2]


def test_itunes_album_only_adopts_strong_artist_match(tmp_path):
    """artist+album 語ではmiss → album単独語でヒット、芸名が
    強一致の候補だけ採用（ガード不変）。"""
    d = tmp_path / "ao"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Sample Artist",
                           "Long Strange Album Name")])

    def itunes(url, params, headers):
        term = (params or {}).get("term", "")
        if term == "Long Strange Album Name":
            return FakeResp(200, itunes_payload(
                [("Sample Artist", "Long Strange Album Name")]))
        return FakeResp(200, itunes_payload([]))

    routes = [("itunes.apple.com", itunes),
              ("mzstatic", FakeResp(200, content=ok_image()))]
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher(routes),
                       write_report=False)
    assert len(res.saved) == 1


def test_album_only_fallback_rejects_different_artist(tmp_path):
    """album単独フォールバックでも別芸名は絶対に採用しない。"""
    d = tmp_path / "ao2"
    d.mkdir()
    make_wav(str(d / "01.wav"))
    db = FakeDB([album_row(1, str(d), "Local Artist",
                           "Long Strange Album Name")])

    def itunes(url, params, headers):
        term = (params or {}).get("term", "")
        if term == "Long Strange Album Name":
            return FakeResp(200, itunes_payload(
                [("Someone Completely Different",
                  "Long Strange Album Name")]))
        return FakeResp(200, itunes_payload([]))

    routes = [("itunes.apple.com", itunes),
              ("mzstatic", FakeResp(200, content=ok_image()))]
    res = CF.run_batch(db, str(tmp_path / "out"),
                       fetcher=make_fetcher(routes),
                       write_report=False)
    assert len(res.unmatched) == 1
    assert "低スコア" in res.unmatched[0].reason
    assert not (d / "cover.jpg").exists()


def test_clean_query_new_noise_terms(tmp_path):
    """付加表記クレンジング拡張（SHM-CD/Blu-spec/紙ジャケ/2枚組…）。
    ※ (Live) は誤爆防止で除去しない（設計判断を仕様条項と併記）。"""
    for raw, expected in [
        ("名盤 [SHM-CD]", "名盤"),
        ("Greatest Hits (Blu-spec CD)", "Greatest Hits"),
        ("クラシック ザ・ベスト (紙ジャケ)", "クラシック ザ・ベスト"),
        ("Anthology [2枚組]", "Anthology"),
        ("Greatest Hits (Expanded Edition)", "Greatest Hits"),
        ("Greatest Hits Expanded", "Greatest Hits"),
    ]:
        assert CF.clean_query(raw) == expected, raw
    # (Live) は除去しない = ライブ盤誤爆を増やさない
    assert CF.clean_query("Live at Tokyo (Live)") == "Live at Tokyo (Live)".replace(" (Live)", " (Live)")


def test_query_normalization_amp_and_the():
    assert CF.normalize_key("Black & Blue") == CF.normalize_key(
        "Black and Blue")
    # 先頭 The 正規化（残りがある場合のみ）
    assert CF.normalize_key("The Beatles") == CF.normalize_key(
        "Beatles")
    assert CF.normalize_key("The The") == "the the"  # 単独バンドは保護
