"""VOX Cinemas UAE reader.

fetch(days=2) -> {"cinemas": [Cinema], "shows": [Show]}  (shapes: readers/common.py docstring)

VOX rebuilt its site in December 2026 (Next.js App Router); the old server-rendered markup
(article.cinema-summary, article.movie-compare, the guest-order seat page) is gone. What the new site
serves:
  - GET https://uae.voxcinemas.com/showtimes?d=YYYYMMDD -> one page for the whole country and one
    business day. Its data rides in the `self.__next_f.push([1,"..."])` flight chunks as one object
    {"region","date","cities","cinemas","experiences","movies","timings","sessions"}; a session is
    {"m","c","e"} indexes into those lists + {"id","t","day","status",...}. `t` is the Dubai wall clock
    written with a Z (an after-midnight show already carries the next calendar date; `day` stays the
    business day).
  - GET /movies/<slug> -> the film page; its flight carries trailers, genre, languages, subtitles.
  - GET /booking/api/seatmap?cinemaId=<code>&sessionId=<id>&region=UAE -> JSON [layout, [], categories]:
    the seat map and every seat class with its price. A plain read: no order is opened, nothing to
    abandon, no seat is selected or held.
  - the booking link the site itself builds for a showtime:
    /booking?movieId=&cinemaId=&seatsNumber=&sessionDate=&sessionId=&sessionCode=&step=seats

Akamai Bot Manager blocks plain `requests`/`curl` at the TLS-fingerprint level (the connection hangs
until timeout). `curl_cffi` with `impersonate="chrome"` matches Chrome's TLS fingerprint and gets a
normal 200, so this reader uses that instead of readers.common.Polite. CITIES, HALLS and city_of()
are still reused from readers.common.

Prices: one seat-map read per cinema x hall x show date per run. Any failure leaves that hall's prices
None; a 403/429 there stops price sampling for the rest of the run.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from curl_cffi import requests as cr

from readers.common import (CACHE_MISS, CITIES, cache_get, cache_set, city_of, keep_layout, lang_key,
                             subs_keys, youtube_id, fmt3d as _fmt3d)

BASE = "https://uae.voxcinemas.com"
UA_IMPERSONATE = "chrome"
GAP = 1.1  # seconds between requests, stays under ~1 req/s
DUBAI = ZoneInfo("Asia/Dubai")

# Cinemas whose name/address don't carry a recognisable city word for common.city_of()
# (the day table names each cinema's city itself; this is the fallback when it does not).
MANUAL_CITY = {
    "burjuman": "dubai",
    "city-centre-meaisem": "dubai",
    "city-centre-shindagha": "dubai",
    "kempinski-mall-of-emirates": "dubai",
    "megaplex-cineplex-grand-hyatt": "dubai",
    "mall-of-the-emirates": "dubai",
    "galleria-mall-dubai-moonlight": "dubai",
}

# The day table has no address; these are the ones the old /cinemas listing gave (the cinema's own name
# stands in for a cinema that is not here).
ADDRESS = {
    "abu-dhabi-mall-abu-dhabi": "10th Street, Tourist Club Area, Al Zahiya",
    "al-hamra-mall-ras-al-khaimah": "E11, Sheikh Mohammad Bin Salem",
    "al-jimi-mall": "Hamdan Bin Mohammed Street",
    "burjuman": "Khalid Bin Al Waleed Rd, Dubai",
    "city-centre-ajman": "Al Ettehad St, Al Jurf, Ajman",
    "city-centre-al-zahia": "University City Road - Sharjah",
    "city-centre-deira": "Port Saeed Road, Deira, Dubai",
    "city-centre-fujairah": "City Centre Fujairah",
    "city-centre-meaisem": "Production City",
    "city-centre-mirdif": "Sheikh Mohammed Bin Zayed Rd",
    "city-centre-sharjah": "City Centre Sharjah",
    "city-centre-shindagha": "Al Ghubaiba Rd, Al Shindagha",
    "dubai-festival-city-mall": "Dubai Festival City Mall",
    "galleria-mall-dubai-moonlight": "The Galleria Mall rooftop, Al Wasl Road, Dubai",
    "kempinski-mall-of-emirates": "Level 2 Mall Of Emirates",
    "megaplex-cineplex-grand-hyatt": "Grand Hyatt, Umm Hurair 2, Dubai",
    "mall-of-the-emirates": "Level 2 Mall Of Emirates",
    "mercato": "Jumeirah Beach Rd, Jumeirah, Dubai",
    "nation-towers-abu-dhabi": "Nation Towers, Corniche Road",
    "palm-jumeirah-mall": "Level 2, Nakheel Mall, Palm Jumeirah",
    "reem-mall-abu-dhabi": "Reem Mall, Abu Dhabi",
    "the-galleria-al-maryah-island": "The Galleria, Al Maryah Island ADGM Square, 4th Level VOX Cinema",
    "wafi-mall-at-wafi-city": "Wafi Mall, Dubai",
    "yas-mall-abu-dhabi": "Yas Island, Abu Dhabi",
}

# VOX "experience" labels -> our HALLS enum (exact match, case-insensitive). Anything not listed here
# (e.g. "THEATRE PODS in IMAX", "Couch - 2 Seater") -> OTHER, raw text kept in hall_label.
HALL_MAP = {
    "standard": "Standard",
    "max": "MAX",
    "imax": "IMAX",
    "4dx": "4DX",
    "gold": "GOLD",
    "theatre": "THEATRE",
    "kids": "KIDS",
    "screenx": "SCREENX",
    "vip": "VIP",
    "suites": "SUITES",
}

# experience code -> the hall label the old site printed, so a hall keeps its name (and with it its price
# history and seat map) across the rebuild. An unknown code keeps the site's own name.
EXPERIENCE_LABEL = {
    "STD": "Standard",
    "PMR": "Premier",
    "PRE": "Premium",
    "KIDS": "Kids",
    "PVT": "Private Cinema",
    "IMAXPOD": "THEATRE PODS in IMAX",
    "ONYX": "SAMSUNG ONYX",
    "COUCH": "Couch - 2 Seater",
    "MOON": "Moonlight",
    "LIMAX": "IMAX",
}

_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_TRAILERS_RE = re.compile(r'"trailers":\[([^\]]*)\]')


class _Client:
    """Minimal polite wrapper around curl_cffi (Polite in common.py uses plain requests, which
    Akamai blocks here — see module docstring)."""

    def __init__(self, gap: float = GAP):
        self.s = cr.Session()
        self.gap = gap
        self._last = 0.0

    def get(self, url: str, **kw):
        wait = self.gap - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(3):
            self._last = time.monotonic()
            try:
                r = self.s.get(url, impersonate=UA_IMPERSONATE, timeout=30, **kw)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                return r
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))


def _hall_of(raw: str) -> tuple[str, str]:
    key = raw.strip().lower()
    return HALL_MAP.get(key, "OTHER"), raw.strip()


def _flight(html: str) -> str:
    """The page's React flight stream: every self.__next_f.push([1,"..."]) chunk, unescaped and joined."""
    out = []
    for chunk in _FLIGHT_RE.findall(html or ""):
        try:
            out.append(json.loads('"' + chunk + '"'))
        except ValueError:
            continue
    return "".join(out)


def _object_around(flight: str, marker: str, opener: str):
    """The JSON object that starts at the last `opener` before `marker`, or None."""
    at = flight.find(marker)
    if at < 0:
        return None
    start = flight.rfind(opener, 0, at)
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(flight, start)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _day_table(html: str) -> dict | None:
    """The showtimes page's data object (cinemas, experiences, movies, sessions), or None."""
    table = _object_around(_flight(html), '"sessions":[', '{"region":')
    if not table or not isinstance(table.get("sessions"), list):
        return None
    return table


def _book_url(movie: dict, cinema: dict, exp: dict, session: dict) -> str:
    return f"{BASE}/booking?" + urlencode({
        "movieId": movie.get("code") or "", "cinemaId": cinema.get("code") or "", "seatsNumber": "",
        "sessionDate": session.get("day") or (session.get("t") or "")[:10], "sessionId": session.get("id") or "",
        "sessionCode": exp.get("code") or "", "step": "seats"})


def _parse_table(table: dict) -> tuple[list[dict], list[dict]]:
    """(cinemas, shows) of one day table. A cinema is listed only when it has a session that day."""
    t_cinemas, t_exps, t_movies = (table.get(k) or [] for k in ("cinemas", "experiences", "movies"))
    cinemas: dict[str, dict] = {}
    shows = []
    for s in table.get("sessions") or []:
        try:
            movie, cinema, exp = t_movies[s["m"]], t_cinemas[s["c"]], t_exps[s["e"]]
        except (KeyError, IndexError, TypeError):
            continue
        t = s.get("t") or ""
        cslug, title = cinema.get("slug"), movie.get("title")
        if not cslug or not title or not s.get("id") or not re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", t):
            continue
        cid = f"vox-{cslug}"
        if cid not in cinemas:
            name = cinema.get("name") or cslug
            address = ADDRESS.get(cslug) or name
            city = cinema.get("city") if cinema.get("city") in CITIES else None
            city = city or MANUAL_CITY.get(cslug) or city_of(name, address)
            if city not in CITIES:
                # Should not happen for a real UAE VOX cinema; fail loudly rather than ship a bad row.
                raise ValueError(f"vox: could not determine city for cinema '{name}' ({cslug!r})")
            cinemas[cid] = {"id": cid, "chain": "vox", "name": f"VOX Cinemas {name}", "name_ar": None, "city": city,
                            "mall": name, "address": address, "maps": None, "lat": None, "lng": None}
        raw_hall = EXPERIENCE_LABEL.get(exp.get("code")) or exp.get("name") or "Standard"
        hall, hall_label = _hall_of(raw_hall)
        runtime = movie.get("runtime")
        show = {
            "film_title": title,
            "film_lang": movie.get("language") or None,
            "film_rating": movie.get("rating") or None,
            "runtime": runtime if isinstance(runtime, int) and runtime > 0 else None,
            "date": t[:10],
            "time": t[11:16],
            "hall": hall,
            "hall_label": hall_label,
            "prices": None,
            "book": _book_url(movie, cinema, exp, s),
            "cinema": cid,
            "_movie": movie.get("slug") or "",
            "_sid": f"{cinema.get('code')}|{s['id']}",
        }
        if str(movie.get("poster") or "").startswith("http"):
            show["film_poster"] = movie["poster"]
        shows.append(show)
    return list(cinemas.values()), shows


def movie_extras(html: str, slug: str | None = None) -> dict:
    """What a VOX film page (/movies/<slug>) states about the film: the YouTube trailer, its genres,
    language and subtitles. Only what is there."""
    flight = _flight(html)
    out: dict = {}
    for m in _TRAILERS_RE.finditer(flight):
        yt = next((y for y in (youtube_id(u) for u in re.findall(r'"([^"]+)"', m.group(1))) if y), None)
        if yt:
            out["film_trailer"] = yt
            break
    # the film's facts sit mid-object, just before its "urlDetails": read the three keys where they stand
    film: dict = {}
    at = flight.find(f'"urlDetails":"{slug}"') if slug else -1
    if at < 0:
        at = flight.find('"urlDetails":')
    near = flight[max(0, at - 600):at] if at >= 0 else ""
    for key in ("genre", "languages", "subtitles"):
        m = re.search(rf'"{key}":(\[[^\]]*\]|"[^"]*")', near)
        if m:
            try:
                film[key] = json.loads(m.group(1))
            except ValueError:
                pass
    genres = film.get("genre")
    genres = [genres] if isinstance(genres, str) else genres or []
    genres = [g.strip() for g in genres if isinstance(g, str) and g.strip()]
    if genres:
        out["film_genres"] = genres
    langs = film.get("languages")
    lang = lang_key(langs[0] if isinstance(langs, list) and langs else langs if isinstance(langs, str) else None)
    if lang:
        out["lang"] = lang
    subs = film.get("subtitles")
    subs = subs_keys(", ".join(subs) if isinstance(subs, list) else subs if isinstance(subs, str) else None)
    if subs:
        out["subs"] = subs
    return out


def _seat_label(raw: str) -> str:
    """"PREFERRED VIEW" -> "Preferred View": the seat-class names the old site printed."""
    return " ".join(w.capitalize() for w in str(raw or "").split())


def _seat_prices(payload) -> list[dict] | None:
    """Seat classes + prices from a seat-map response: its last list is the price categories."""
    if not isinstance(payload, list) or not payload or not isinstance(payload[-1], list):
        return None
    out: dict[str, float] = {}
    for cat in payload[-1]:
        if not isinstance(cat, dict):
            continue
        label, price = _seat_label(cat.get("label")), cat.get("price")
        if label and isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0 and label not in out:
            out[label] = float(price)
    return [{"seat": k, "aed": v} for k, v in out.items()] or None


class _Blocked(Exception):
    pass


def _sample_prices(client: _Client, book_url: str, on_layout=None) -> list[dict] | None:
    """One read of this session's seat map: its price categories, and the map itself for on_layout."""
    q = parse_qs(urlsplit(book_url).query)
    cinema_id, session_id = (q.get("cinemaId") or [""])[0], (q.get("sessionId") or [""])[0]
    if not cinema_id or not session_id:
        return None
    url = f"{BASE}/booking/api/seatmap?" + urlencode({"cinemaId": cinema_id, "sessionId": session_id, "region": "UAE"})
    r = client.get(url)
    if r is None or r.status_code in (403, 429):
        raise _Blocked(f"seatmap {cinema_id}/{session_id}: {getattr(r, 'status_code', None)}")
    if r.status_code != 200:
        return None
    try:
        payload = r.json()
    except ValueError:
        return None
    prices = _seat_prices(payload)
    if on_layout and isinstance(payload, list) and payload and isinstance(payload[0], dict) \
            and payload[0].get("rowsDetail"):
        on_layout(payload)
    return prices


def fetch(days: int = 2, prices: bool = True, cache: dict | None = None) -> dict:
    client = _Client()

    cinemas: dict[str, dict] = {}
    shows, seen = [], set()
    now = datetime.now(DUBAI)
    today = now.date()
    window = {(today + timedelta(days=i)).isoformat() for i in range(days)}
    # before 06:00 the night's remaining shows sit on yesterday's page; past that hour they're all over
    first = -1 if now.hour < 6 else 0
    calls = failed = 0

    for offset in range(first, days):
        d = today + timedelta(days=offset)
        calls += 1
        r = client.get(f"{BASE}/showtimes?d={d:%Y%m%d}")
        table = _day_table(r.text) if r is not None and r.status_code == 200 else None
        if table is None:
            failed += 1
            continue
        day_cinemas, day_shows = _parse_table(table)
        for c in day_cinemas:
            cinemas.setdefault(c["id"], c)
        for show in day_shows:
            sid = show.pop("_sid")
            if show["date"] not in window or sid in seen:
                continue
            seen.add(sid)
            shows.append(show)

    if calls and failed * 2 > calls:
        raise RuntimeError(f"vox: {failed}/{calls} showtime pages failed -- Akamai block or site change")
    if not shows:
        raise RuntimeError("vox: zero shows parsed -- showtime markup changed")

    # one film page per film: trailer, genres, language + subtitles (never fails the chain)
    extras: dict[str, dict] = {}
    for movie_slug in sorted({sh.get("_movie") for sh in shows if sh.get("_movie")}):
        try:
            r = client.get(f"{BASE}/movies/{movie_slug}")
            extras[movie_slug] = movie_extras(r.text, movie_slug) if r is not None and r.status_code == 200 else {}
        except Exception:
            extras[movie_slug] = {}
    for sh in shows:
        sh.update(extras.get(sh.pop("_movie", None) or "", {}))

    # prices: one seat-map read per cinema x hall_label x show date (weekday/weekend prices differ; a
    # 3D title is its own key), on a session at least an hour away
    def pkey(sh):
        return (sh["cinema"], sh["hall_label"], sh["date"], _fmt3d(sh.get("film_title")))
    price_of: dict[tuple, list[dict] | None] = {}
    health = {"attempted": 0, "priced": 0, "error": None}
    if prices:
        tries: dict[tuple, int] = {}
        for sh in sorted(shows, key=lambda x: (x["date"], x["time"])):
            key = pkey(sh)
            if key not in price_of:
                hit = cache_get(cache, key)
                if hit is not CACHE_MISS:  # already sampled today (this run or an earlier one) -- reuse
                    price_of[key] = hit
                    tries[key] = 2
                    health["cached"] = health.get("cached", 0) + 1
            if price_of.get(key) or tries.get(key, 0) >= 2:
                continue
            start = datetime.strptime(f"{sh['date']} {sh['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=DUBAI)
            if start < now + timedelta(hours=1):
                continue
            tries[key] = tries.get(key, 0) + 1
            health["attempted"] += 1
            try:
                price_of[key] = _sample_prices(client, sh["book"], on_layout=lambda raw, s=sh: keep_layout(
                    "vox", s["cinema"], s["hall_label"], s["date"], raw))
                cache_set(cache, key, price_of[key])
            except _Blocked as e:
                health["error"] = f"price sampling stopped on a block: {e}"
                print(f"[readers.vox] {health['error']}", file=sys.stderr)
                break
            except Exception:
                price_of[key] = None
                cache_set(cache, key, None)
    for sh in shows:
        sh["prices"] = price_of.get(pkey(sh))
    health["priced"] = sum(1 for v in price_of.values() if v)
    if health["attempted"] and not health["priced"] and not health["error"]:
        health["error"] = f"0/{health['attempted']} seat-map samples priced"
    cinema_ids = {sh["cinema"] for sh in shows}
    return {"cinemas": [c for c in cinemas.values() if c["id"] in cinema_ids], "shows": shows,
            "price_health": health}


if __name__ == "__main__":
    result = fetch(days=int(sys.argv[1]) if len(sys.argv) > 1 else 2)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
