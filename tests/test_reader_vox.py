"""Offline fixture test for the VOX Cinemas UAE reader.

Loads fixtures/vox.json (a real live run, saved to disk) and asserts every
show's shape matches the Show/Cinema contract in docs/superpowers/plans/2026-09-25-cinema.md.
No network access here — the reader itself (readers/vox.py) is exercised
separately and its output saved as the fixture.
"""
import json
import re
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from readers.common import CITIES, HALLS

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "vox.json"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")


@pytest.fixture(scope="module")
def data():
    assert FIXTURE.exists(), f"missing fixture: {FIXTURE}"
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def test_vox_fixture_shape(data):
    assert "cinemas" in data and "shows" in data
    cinemas = data["cinemas"]
    shows = data["shows"]
    assert len(cinemas) >= 1
    assert len(shows) >= 1
    assert len(shows) <= 400

    cinema_ids = {c["id"] for c in cinemas}
    assert len(cinema_ids) == len(cinemas), "duplicate cinema ids"

    for c in cinemas:
        assert c["id"].startswith("vox-")
        assert c["chain"] == "vox"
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


def test_vox_fixture_has_live_prices(data):
    priced = [s for s in data["shows"] if s["prices"]]
    assert priced, "no priced show: the seat-map legend sample failed for every hall"
    assert {c["id"] for c in data["cinemas"]} == {s["cinema"] for s in data["shows"]}, "a cinema lost its shows"


def test_vox_hall_label_has_no_tooltip_text(data):
    for s in data["shows"]:
        assert "customized" not in s["hall_label"], s["hall_label"]


def _day_page(sessions, exp=("STD", "STANDARD")):
    """A /showtimes?d= page as the site serves it: the day table inside the React flight stream."""
    table = {"region": "UAE", "date": sessions[0]["day"], "cities": [{"slug": "abu-dhabi", "name": "Abu Dhabi"}],
             "cinemas": [{"code": "0012", "slug": "yas-mall-abu-dhabi", "name": "Yas Mall - Abu Dhabi", "city": "abu-dhabi"}],
             "experiences": [{"code": exp[0], "name": exp[1]}],
             "movies": [{"code": "HO1", "slug": "x", "title": "X", "runtime": 100, "rating": "PG13", "language": "English"}],
             "sessions": sessions}
    chunk = '1f:["$","$L20",null,{"data":' + json.dumps(table, separators=(",", ":")) + '}]\n'
    return f"<html><script>self.__next_f.push([1,{json.dumps(chunk)}])</script></html>"


def _session(sid, day, hhmm="20:00"):
    return {"m": 0, "c": 0, "e": 0, "id": sid, "t": f"{day}T{hhmm}:00Z", "day": day, "status": "AVAILABLE"}


def _seatmap(aed):
    return [{"rowsDetail": []}, [], [{"label": "REGULAR", "price": aed}, {"label": "WHEELCHAIR", "price": 0}]]


def test_vox_seat_prices_parse():
    from readers.vox import _seat_prices

    payload = [{"rowsDetail": []}, [], [{"label": "REGULAR", "price": 50}, {"label": "PREFERRED VIEW", "price": 75.0},
                                        {"label": "WHEELCHAIR", "price": 0}, {"label": "REGULAR", "price": 99}]]
    assert _seat_prices(payload) == [{"seat": "Regular", "aed": 50.0}, {"seat": "Preferred View", "aed": 75.0}]
    assert _seat_prices({"error": "x"}) is None and _seat_prices([{}, [], []]) is None


def test_vox_raises_when_showtimes_blocked(monkeypatch):
    from readers import vox

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def get(self, url, **k):
            return _Resp(403, text="", url=url)

    monkeypatch.setattr(vox, "_Client", FakeClient)
    with pytest.raises(RuntimeError):
        vox.fetch(days=2)


def test_vox_raises_when_the_page_has_no_day_table(monkeypatch):
    """The December 2026 rebuild answered 200 with a page the old reader found nothing in: that must fail loudly."""
    from readers import vox

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def get(self, url, **k):
            return _Resp(200, text="<html><body>Showtimes</body></html>", url=url)

    monkeypatch.setattr(vox, "_Client", FakeClient)
    with pytest.raises(RuntimeError):
        vox.fetch(days=2)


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


def test_vox_price_health_from_mocked_seat_map(monkeypatch):
    import datetime as _dt
    from zoneinfo import ZoneInfo
    from readers import vox

    tmrw = (_dt.datetime.now(ZoneInfo("Asia/Dubai")) + _dt.timedelta(days=1)).date()
    visited = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def get(self, url, **k):
            visited.append(url)
            if "/showtimes?d=" in url:
                if f"d={tmrw:%Y%m%d}" in url:
                    return _Resp(200, text=_day_page([_session("7001", tmrw.isoformat())], exp=("PVT", "PRIVATE CINEMA")), url=url)
                return _Resp(200, text=_day_page([_session("6001", "2020-01-01")]), url=url)
            if "/booking/api/seatmap?" in url:
                return _Resp(200, payload=_seatmap(50), url=url)
            return _Resp(200, text="<html></html>", url=url)

    monkeypatch.setattr(vox, "_Client", FakeClient)
    out = vox.fetch(days=2)
    assert [c["id"] for c in out["cinemas"]] == ["vox-yas-mall-abu-dhabi"] and out["cinemas"][0]["city"] == "abu-dhabi"
    sh = out["shows"][0]
    assert len(out["shows"]) == 1 and (sh["date"], sh["time"]) == (tmrw.isoformat(), "20:00")
    assert sh["hall_label"] == "Private Cinema" and sh["film_rating"] == "PG13" and sh["runtime"] == 100
    assert sh["prices"] == [{"seat": "Regular", "aed": 50.0}]
    assert sh["book"] == (f"https://uae.voxcinemas.com/booking?movieId=HO1&cinemaId=0012&seatsNumber=&sessionDate={tmrw.isoformat()}"
                          "&sessionId=7001&sessionCode=PVT&step=seats")
    assert not any(k.startswith("_") for k in sh)
    seatmaps = [u for u in visited if "seatmap" in u]
    assert seatmaps == ["https://uae.voxcinemas.com/booking/api/seatmap?cinemaId=0012&sessionId=7001&region=UAE"]
    _assert_health(out, attempted=1, priced=1)


def test_vox_after_midnight_show_is_next_calendar_day():
    """VOX's ?d= page is a business day: a 00:45 session listed under the 27th starts on the 28th."""
    from readers.vox import _day_table, _parse_table

    table = _day_table(_day_page([_session("1", "2026-10-27", "23:15"),
                                  {**_session("2", "2026-10-27"), "t": "2026-10-28T00:45:00Z"}]))
    cinemas, shows = _parse_table(table)
    assert [(s["date"], s["time"]) for s in shows] == [("2026-10-27", "23:15"), ("2026-10-28", "00:45")]
    assert [c["mall"] for c in cinemas] == ["Yas Mall - Abu Dhabi"]
