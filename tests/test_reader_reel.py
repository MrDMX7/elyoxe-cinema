"""Offline fixture test for the Reel Cinemas UAE reader.

Loads fixtures/reel.json (a real live run, saved to disk) and asserts every
show's shape matches the Show/Cinema contract in docs/superpowers/plans/2026-09-25-cinema.md.
No network access here — the reader itself (readers/reel.py) is exercised
separately and its output saved as the fixture.
"""
import json
import re
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from readers.common import CITIES, HALLS

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "reel.json"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")


@pytest.fixture(scope="module")
def data():
    assert FIXTURE.exists(), f"missing fixture: {FIXTURE}"
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def test_reel_fixture_shape(data):
    assert "cinemas" in data and "shows" in data
    cinemas = data["cinemas"]
    shows = data["shows"]
    assert len(cinemas) >= 1
    assert len(shows) >= 1
    assert len(shows) <= 400

    cinema_ids = {c["id"] for c in cinemas}
    assert len(cinema_ids) == len(cinemas), "duplicate cinema ids"

    for c in cinemas:
        assert c["id"].startswith("reel-")
        assert c["chain"] == "reel"
        assert c["name"]
        assert c["city"] in CITIES, f"unknown city {c['city']!r} for cinema {c['id']}"
        assert c["mall"]
        assert c["address"]

    for s in shows:
        assert s["cinema"] in cinema_ids, f"show references unknown cinema {s['cinema']!r}"
        assert s["film_title"]
        assert DATE_RE.match(s["date"]), f"bad date {s['date']!r}"
        assert TIME_RE.match(s["time"]), f"bad time {s['time']!r}"
        assert s["hall"] in HALLS, f"unknown hall {s['hall']!r}"
        assert s["hall_label"]

        prices = s["prices"]
        if prices is not None:
            assert isinstance(prices, list) and len(prices) >= 1
            for p in prices:
                assert p["seat"]
                assert isinstance(p["aed"], (int, float)) and p["aed"] > 0

        assert s["book"], "show has no booking link"
        assert s["book"].startswith("https://"), f"book link not https: {s['book']!r}"

        if s["film_rating"] is not None:
            assert isinstance(s["film_rating"], str) and s["film_rating"]
        if s["runtime"] is not None:
            assert isinstance(s["runtime"], int) and s["runtime"] > 0
        if s["film_lang"] is not None:
            assert isinstance(s["film_lang"], str) and s["film_lang"]


# --- Task 1c: live prices + failure paths -------------------------------------------------

class _Resp:
    def __init__(self, status=200, payload=None, text="", url=""):
        self.status_code, self._payload, self.text, self.url = status, payload, text, url

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_reel_fixture_has_live_prices(data):
    priced = [s for s in data["shows"] if s["prices"]]
    assert priced, "no priced show: the guest seat-layout sample failed for every hall"


def test_reel_no_vox_brands(data):
    assert not {s["hall"] for s in data["shows"]} & {"MAX", "GOLD"}


def test_reel_hall_mapping():
    from readers.reel import _hall_of

    assert _hall_of({"SessionAttributesNames": ["INFINITY V", "DOLBY"], "ScreenName": "Screen 2 Dolby"})[0] == "OTHER"
    assert _hall_of({"SessionAttributesNames": ["2D", "PREMIUM"], "ScreenName": "Premium 15"})[0] == "VIP"
    assert _hall_of({"SessionAttributesNames": ["2D", "PLATINUM"], "ScreenName": "Platinum 1"})[0] == "SUITES"


def _film(sessions, **kw):
    return {"vistaId": "F1", "title": "X", "slug": "x", "runtime": 100, "rating": "PG13", "language": "English",
            "sessions": sessions, **kw}


def _session(sid, when, cinema=("0001", "Dubai Mall"), attrs=("2D", "STANDARD"), screen="Screen 1", **kw):
    return {"vistaId": sid, "showtime": f"{when}.000Z", "sessionAttributes": list(attrs), "seatsAvailable": 50,
            "allowTicketSales": True, "soldoutStatus": None, "screen": screen,
            "cinema": {"vistaId": cinema[0], "name": cinema[1]}, "experience": {"code": "standard"}, **kw}


def _tomorrow():
    import datetime as _dt
    from zoneinfo import ZoneInfo
    return (_dt.datetime.now(ZoneInfo("Asia/Dubai")) + _dt.timedelta(days=1)).date().isoformat()


def test_reel_raises_on_zero_shows(monkeypatch):
    from readers import reel

    monkeypatch.setattr(reel, "_day_films", lambda http, day: [])
    with pytest.raises(RuntimeError):
        reel.fetch(days=2, prices=False)


def test_reel_reads_the_rebuilt_sites_showtimes(monkeypatch):
    """One session listed under two business days is one show; a late show is filed under its own date."""
    from readers import reel

    tmrw = _tomorrow()
    late = _session("0001-2", f"{tmrw}T00:30:00", attrs=("INFINITY V", "DOLBY"), screen="Dolby Screen 7",
                    experience={"code": "dolby"})
    films = [_film([_session("0001-1", f"{tmrw}T20:00:00"), late],
                   poster={"url": "https://storage.example/p.jpg"}, localizations=[{"locale": "ar", "title": "إكس"}]),
             _film([_session("0006-9", f"{tmrw}T21:15:00", cinema=("0006", "The Springs Souk"), attrs=("2D",),
                             screen="Reel Junior Screen 6", experience={"code": "reeljunior"})], vistaId="F2", title="Y", slug=None)]
    monkeypatch.setattr(reel, "_day_films", lambda http, day: films)      # every day read returns the same sessions
    out = reel.fetch(days=2, prices=False)
    assert [c["id"] for c in out["cinemas"]] == ["reel-dubai-mall", "reel-the-springs-souk"]
    assert out["cinemas"][0]["name"] == "Reel Cinemas Dubai Mall" and out["cinemas"][0]["city"] == "dubai"
    shows = {sh["_sid"].split("|")[1]: sh for sh in out["shows"]}
    assert sorted(shows) == ["0001-1", "0001-2", "0006-9"] and len(out["shows"]) == 3
    a, b, c = shows["0001-1"], shows["0001-2"], shows["0006-9"]
    assert (a["date"], a["time"], a["hall"], a["hall_label"]) == (tmrw, "20:00", "Standard", "Screen 1")
    assert a["film_title_ar"] == "إكس" and a["film_poster"] == "https://storage.example/p.jpg" and a["lang"] == "en"
    assert a["book"] == "https://www.reelcinemas.com/en-ae/movie-details/F1/x/"
    assert a["_sid"] == "0001|0001-1|STANDARD|Screen 1" and a["prices"] is None
    assert (b["time"], b["hall"], b["hall_label"]) == ("00:30", "OTHER", "Dolby Screen 7")
    assert (c["hall"], c["book"]) == ("KIDS", "https://www.reelcinemas.com/en-ae/movie-details/F2/y/")   # the experience, no attribute


def test_reel_unknown_cinema_is_an_error(monkeypatch):
    from readers import reel

    films = [_film([_session("0042-1", f"{_tomorrow()}T20:00:00", cinema=("0042", "New Mall"))])]
    monkeypatch.setattr(reel, "_day_films", lambda http, day: films)
    with pytest.raises(ValueError):
        reel.fetch(days=2, prices=False)


# --- Review round 2: price_health + behavioural tests ---------------------------------------

def _assert_health(out, attempted=None, priced=None, error_is_none=True):
    h = out["price_health"]
    assert set(h) == {"attempted", "priced", "error"}
    assert isinstance(h["attempted"], int) and isinstance(h["priced"], int)
    assert 0 <= h["priced"] <= h["attempted"]
    if attempted is not None:
        assert h["attempted"] == attempted
    if priced is not None:
        assert h["priced"] == priced
    if error_is_none:
        assert h["error"] is None
    else:
        assert isinstance(h["error"], str) and h["error"]


def test_reel_unknown_screen_has_its_own_price_key():
    from readers.reel import _hall_of

    hall, _, code = _hall_of({"SessionAttributesNames": ["2D"], "ScreenName": "Screen 99"})
    assert hall == "OTHER" and code != "STANDARD"


def test_reel_sample_reads_the_area_prices_and_opens_no_order(monkeypatch):
    from readers import reel

    pc = reel._PriceClient()
    calls, kept = [], []
    layout = {"layout": {"areas": [{"description": "Premium Front", "price": 65, "rows": []},
                                   {"description": "Premium", "price": 75, "rows": []},
                                   {"description": "Free", "price": 0, "rows": []}]}}

    def fake_call(method, url, **kw):
        calls.append((method, url.replace(reel.SITE, ""), kw.get("json")))
        if url.endswith("/api/auth/guest/"):
            return _Resp(200, {"ok": True, "guest": True})
        if url.endswith("/api/seats/layout/"):
            return _Resp(200, layout) if kw["json"]["sessionVistaId"] == "0001-1" else _Resp(401, {"error": "x"})
        return _Resp(200, {})

    monkeypatch.setattr(pc, "_call", fake_call)
    pc.on_layout = kept.append
    assert pc.login() is None
    assert pc.sample("0001", "0001-1", "PREMIUM", "Premium 17") == [{"seat": "Premium Front", "aed": 65.0},
                                                                    {"seat": "Premium", "aed": 75.0}]
    assert kept == [layout]
    with pytest.raises(reel._SampleError):
        pc.sample("0001", "0001-2", "PREMIUM", "Premium 17")
    assert calls == [("GET", "/api/auth/session/", None), ("POST", "/api/auth/guest/", {}),
                     ("POST", "/api/seats/layout/", {"cinemaVistaId": "0001", "sessionVistaId": "0001-1"}),
                     ("POST", "/api/seats/layout/", {"cinemaVistaId": "0001", "sessionVistaId": "0001-2"})]


def test_reel_price_health_login_failure_sets_error(monkeypatch, capsys):
    from readers import reel

    films = [_film([_session("0001-7", f"{_tomorrow()}T20:00:00")])]

    class FakeClient:
        def login(self):
            return "guest session failed: status=403"

    monkeypatch.setattr(reel, "_day_films", lambda http, day: films)
    monkeypatch.setattr(reel, "_PriceClient", FakeClient)
    out = reel.fetch(days=2)
    assert out["shows"][0]["prices"] is None
    _assert_health(out, attempted=0, priced=0, error_is_none=False)
    assert "guest session failed" in capsys.readouterr().err

    class BrokenClient:
        def __init__(self):
            raise OSError("curl_cffi session could not be created")

    monkeypatch.setattr(reel, "_PriceClient", BrokenClient)
    out = reel.fetch(days=2)
    assert out["shows"] and all(sh["prices"] is None for sh in out["shows"])
    _assert_health(out, attempted=0, priced=0, error_is_none=False)
    assert "curl_cffi session could not be created" in out["price_health"]["error"]

    class GoodClient:
        def login(self):
            return None

        def sample(self, *a):
            return [{"seat": "Standard", "aed": 44.0}]

    monkeypatch.setattr(reel, "_PriceClient", GoodClient)
    out = reel.fetch(days=2)
    assert out["shows"][0]["prices"] == [{"seat": "Standard", "aed": 44.0}]
    _assert_health(out, attempted=1, priced=1)
