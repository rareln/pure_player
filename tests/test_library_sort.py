"""LIBRARY sort order: case-insensitive + leading "The " ignored.

Covers the shared keys (sort_key_text / sort_key_artist) and the
real query APIs: albums() artist/title orders, artists() listing,
search_albums().  Guarded regressions: Recently Added (sort="added")
and artist_albums() year order must stay untouched.
"""
from __future__ import annotations

import time

from pure_player.core.library_db import (
    LibraryDB,
    sort_key_artist,
    sort_key_text,
)


def _norm(text):
    return sort_key_text(text)[0]


def _make_db(tmp_path):
    return LibraryDB(str(tmp_path / "library.db"))


def _add_album(db, artist, title, year="", added_ts=0.0):
    db.db.execute(
        "INSERT INTO albums(dir,artist,title,year,added_ts,has_cue)"
        " VALUES(?,?,?,?,?,0)",
        (f"/m/{artist}/{year}-{title}", artist, title, year, added_ts))
    db.db.commit()


# ------------------------------------------------------------------
# pure sort keys
# ------------------------------------------------------------------

def test_key_is_case_insensitive_casefold():
    assert _norm("ALLCAPS") == "allcaps"
    assert _norm("  Apple ") == "apple"
    assert _norm("alpha") == "alpha"
    # same folded key -> the raw string is the deterministic second key
    assert sort_key_text("BETA") == ("beta", "BETA")
    assert sort_key_text(None) == ("", "")


def test_mixed_case_and_script_order():
    names = ["あいう", "亜", "BETA", "1984", "Apple", "beta",
             "ALLCAPS", "アイウ", "alpha"]
    got = sorted(names, key=sort_key_text)
    # digits -> latin (A-Z ignoring case) -> hiragana -> katakana
    # -> kanji; BETA/beta tie on the folded key, raw string breaks it
    assert got == ["1984", "ALLCAPS", "alpha", "Apple", "BETA",
                   "beta", "あいう", "アイウ", "亜"]


def test_the_prefix_edge_cases():
    assert _norm("The Rolling Stones") == "rolling stones"
    assert _norm("THE BEATLES") == "beatles"
    assert _norm("the doors") == "doors"
    assert _norm("The Dark Side of the Moon") == "dark side of the moon"
    # "The" without trailing whitespace is NOT ignored
    assert _norm("Thelonious Monk") == "thelonious monk"
    assert _norm("Therapy?") == "therapy?"
    # only ONE leading "The " is ignored...
    assert _norm("The The") == "the"
    # ...and a bare "The" never becomes empty
    assert _norm("The") == "the"
    # leading/trailing whitespace is stripped before matching
    assert _norm("  the \tRolling Stones  ") == "rolling stones"
    # a mid-string " the " is kept
    assert _norm("God Save the Queen") == "god save the queen"


def test_artist_key_ignores_the_and_case():
    names = ["Therapy?", "the doors", "The Rolling Stones",
             "Thelonious Monk", "THE BEATLES", "The The", "The"]
    got = sorted(names, key=sort_key_artist)
    # bare "The" and "The The" both fold to "the"; the raw second
    # key keeps "The" before "The The" deterministically
    assert got == ["THE BEATLES", "the doors", "The Rolling Stones",
                   "The", "The The", "Thelonious Monk", "Therapy?"]


# ------------------------------------------------------------------
# Albums grid (albums() / search_albums)
# ------------------------------------------------------------------

def test_albums_artist_order_uses_shared_keys(tmp_path):
    db = _make_db(tmp_path)
    for artist, title in [
        ("Zeta Sound", "Zinc"),
        ("THE BEATLES", "The White Album"),   # title "The" ignored too
        ("the rolling stones", "Black and Blue"),
        ("Alpha Trio", "Early Tapes"),
        ("THE BEATLES", "Abbey Road"),
    ]:
        _add_album(db, artist, title)
    got = [(r["artist"], r["title"]) for r in db.albums()]
    assert got == [
        ("Alpha Trio", "Early Tapes"),
        ("THE BEATLES", "Abbey Road"),
        ("THE BEATLES", "The White Album"),
        ("the rolling stones", "Black and Blue"),
        ("Zeta Sound", "Zinc"),
    ]


def test_albums_title_order_uses_shared_keys(tmp_path):
    db = _make_db(tmp_path)
    for artist, title in [
        ("Someone", "The Dark Side of the Moon"),
        ("Anyone", "Abbey Road"),
        ("Everyone", "1984"),
        ("Nobody", "the Doors of Perception"),
    ]:
        _add_album(db, artist, title)
    titles = [r["title"] for r in db.albums(sort="title")]
    # "the Doors..." sorts under D, "The Dark Side..." under D
    # ("dark" < "doors"), "Abbey Road" under A
    assert titles == ["1984", "Abbey Road",
                      "The Dark Side of the Moon",
                      "the Doors of Perception"]


def test_recent_added_order_untouched(tmp_path):
    db = _make_db(tmp_path)
    now = time.time()
    for i, title in enumerate(["Zebra", "Alpha", "Mid"]):
        _add_album(db, "Some Artist", title, added_ts=now - (i + 1) * 10)
    titles = [r["title"] for r in db.albums(recent_days=90,
                                            sort="added")]
    # added_ts DESC — name order must NOT leak into Recently Added
    assert titles == ["Zebra", "Alpha", "Mid"]


def test_search_albums_order_uses_artist_key(tmp_path):
    db = _make_db(tmp_path)
    # all match "needle" through the title
    for artist, year in [("the rolling stones", "1994"),
                         ("ALPHA", "1970"),
                         ("the rolling stones", "1972")]:
        _add_album(db, artist, "Needle and Book", year=year)
    got = [(r["artist"], r["year"]) for r in db.search_albums("needle")]
    # same artist-key order as the Albums grid; year stays secondary
    assert got == [("ALPHA", "1970"),
                   ("the rolling stones", "1972"),
                   ("the rolling stones", "1994")]


# ------------------------------------------------------------------
# Artists listing (artists() / artist_albums)
# ------------------------------------------------------------------

def test_artists_listing_uses_shared_keys(tmp_path):
    db = _make_db(tmp_path)
    for artist in ["Thelonious Monk", "THE BEATLES", "alpha",
                   "Apple", "The Rolling Stones", "the The"]:
        _add_album(db, artist, "One Album")
    got = [r["artist"] for r in db.artists()]
    assert got == ["alpha", "Apple", "THE BEATLES",
                   "The Rolling Stones", "the The",
                   "Thelonious Monk"]


def test_artists_listing_tie_is_deterministic(tmp_path):
    db = _make_db(tmp_path)
    for artist in ["beta", "BETA"]:
        _add_album(db, artist, "One Album")
    got = [r["artist"] for r in db.artists()]
    # same folded key twice: raw-string second key keeps it stable
    assert got == ["BETA", "beta"]


def test_artist_albums_year_order_kept(tmp_path):
    db = _make_db(tmp_path)
    _add_album(db, "Pure Demo Artist", "The Dark Side", year="1973")
    _add_album(db, "Pure Demo Artist", "Abbey Road", year="1969")
    _add_album(db, "Pure Demo Artist", "Zodiac", year="1980")
    titles = [r["title"] for r in db.artist_albums("Pure Demo Artist")]
    # existing spec: year order, unchanged by this task
    assert titles == ["Abbey Road", "The Dark Side", "Zodiac"]
