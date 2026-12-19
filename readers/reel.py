"""Reel Cinemas (Emaar) reader.

Reel rebuilt reelcinemas.com in December 2026: the public Vista feed on Google Cloud Storage this reader
used to read (Cinemas/Films/Sessions.json) now answers 403, and the old booking backend
(apiuae.reelcinemas.com) is gone. The new site is a Next.js app over a Strapi GraphQL API, behind
Cloudflare (curl_cffi with a browser fingerprint; plain `requests` is refused).

Listings (no auth):
    POST https://api.reelcinemas.com/graphql   `filmsBySessionCount`, the showtimes page's own query:
    the films with sessions on one business day, each with its sessions (cinema, experience, screen,
    seats left). One request a day read (paged, 100 films a page). `showtime` is the Dubai wall clock
    written with a Z; a business day runs past midnight, so yesterday's is read too for tonight's
    late shows.

Prices (live, no seat hold, no order):
    GET  /api/auth/session/     sets the site's cookies
    POST /api/auth/guest/       the site's own «continue as guest» (no personal data)
    POST /api/seats/layout/     {"cinemaVistaId", "sessionVistaId"} -> the session's seat map with each
                                area's name and AED price — the call the seat-selection page makes on load.
Nothing is opened that needs cancelling. One sample per cinema x hall x day per run; any failure
leaves that hall's `prices` None and never fails the chain.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# imported at module load on purpose: a missing library must fail loudly here, not be swallowed
# into "prices: null" by the sampler.
from curl_cffi import requests as cr

from readers.common import (CACHE_MISS, CITIES, HALLS, arabic_title, cache_get, cache_set,
                            city_of, keep_layout, lang_key, slug, subs_keys, youtube_id, fmt3d as _fmt3d)

GRAPHQL = "https://api.reelcinemas.com/graphql"
SITE = "https://www.reelcinemas.com"
CHAIN = "reel"
DUBAI = ZoneInfo("Asia/Dubai")
PAGE = 100

# Address per Reel UAE cinema id. The API carries no address at all, so a cinema with live sessions
# but no entry here is an error (a new/reopened site, or another country's) — fetch() raises rather
# than dropping it or inventing an address.
_CINEMA_ADDR_HINTS = {
    "0001": "The Dubai Mall, Downtown Dubai, Dubai, UAE",
    "0002": "Dubai Marina Mall, Dubai Marina, Dubai, UAE",
    "0003": "Jebel Ali Recreation Club, Jebel Ali, Dubai, UAE",
    "0004": "The Pointe, Palm Jumeirah, Dubai, UAE",
    "0005": "Rove Downtown, Downtown Dubai, Dubai, UAE",
    "0006": "The Springs Souk, Dubai, UAE",
    "0007": "Al Ghurair Centre, Deira, Dubai, UAE",
}

# Reel "Experience" codes (sessionAttributes, upper-cased) -> our hall enum. Ruling 2026-09-26:
# MAX/GOLD are VOX brand names, so another chain's format screens (Dolby Cinema, Infinity Vision)
# are OTHER with the raw screen name kept; a recliner comfort tier (Reel Premium) is VIP.
_EXPERIENCE_HALL = {
    "STANDARD": "Standard",
    "PLATINUM": "SUITES",      # Reel Platinum Suites
    "PREMIUM": "VIP",           # Reel Premium (recliner tier)
    "DOLBY": "OTHER",           # Dolby Cinema — a format, not a service tier
    "SCREENX": "SCREENX",
    "IMAX": "IMAX",
    "REELJUNIOR": "KIDS",
    "INFINITY V": "OTHER",      # Infinity Vision large format (also tagged on Dolby screens)
}
_NAME_FALLBACK = (("IMAX", "IMAX", "IMAX"), ("SCREENX", "SCREENX", "SCREENX"),
                  ("PLATINUM", "SUITES", "PLATINUM"), ("DOLBY", "OTHER", "DOLBY"),
                  ("PREMIUM", "VIP", "PREMIUM"), ("JUNIOR", "KIDS", "REELJUNIOR"),
                  ("4DX", "4DX", "4DX"), ("MX4D", "4DX", "4DX"))

_FILMS_QUERY = """query ShowtimeFilms($locale: I18NLocaleCode, $filters: FilmFiltersInput, $pagination: PaginationArg, $upcomingOnly: Boolean, $start: DateTime!, $end: DateTime!) {
  filmsBySessionCount(filters: $filters, pagination: $pagination, locale: $locale, upcomingOnly: $upcomingOnly) {
    pageInfo { page pageCount total }
    nodes { vistaId title slug runtime rating language subtitle trailerUrl
      poster { url } genres { name } localizations { locale title }
      sessions(filters: {sessionBusinessDate: {gte: $start, lte: $end}}, pagination: {limit: 500}, sort: ["showtime:asc"]) {
        vistaId showtime sessionAttributes soldoutStatus seatsAvailable allowTicketSales screen
        cinema { vistaId name }
        experience { code }
      } } } }"""


class _SampleError(Exception):
    pass


class _Http:
    """One browser-fingerprinted session (curl_cffi: the site is behind Cloudflare), a politeness
    gap between calls."""

    def __init__(self):
        self._time = time
        self.s = cr.Session(impersonate="chrome")
        self.h = {"Origin": SITE, "Referer": SITE + "/en-ae/showtime/", "Accept": "application/json"}
        self._last = 0.0

    def _call(self, method: str, url: str, **kw):
        wait = 1.1 - (self._time.monotonic() - self._last)
        if wait > 0:
            self._time.sleep(wait)
        self._last = self._time.monotonic()
        return self.s.request(method, url, headers=self.h, timeout=30, **kw)


class _PriceClient(_Http):
    """Reads seat maps once login() has opened the guest session."""

    def __init__(self):
        super().__init__()
        self.ok = False
        self.on_layout = None   # seats.py: called with each seat-layout body read

    def login(self) -> str | None:
        """Open the anonymous guest session. Returns None on success, else an error string."""
        self._call("GET", f"{SITE}/api/auth/session/")
        r = self._call("POST", f"{SITE}/api/auth/guest/", json={})
        try:
            body = r.json() if r.status_code == 200 else {}
        except ValueError:
            body = {}
        self.ok = isinstance(body, dict) and bool(body.get("ok"))
        return None if self.ok else f"guest session failed: status={r.status_code}"

    def sample(self, cinema_id: str, session_id: str, experience: str = "", screen: str = "") -> list[dict] | None:
        """Read one session's area prices. Raises _SampleError with the step that failed."""
        r = self._call("POST", f"{SITE}/api/seats/layout/",
                       json={"cinemaVistaId": cinema_id, "sessionVistaId": session_id})
        if r.status_code != 200:
            raise _SampleError(f"seats/layout status={r.status_code}")
        try:
            body = r.json() or {}
        except ValueError:
            raise _SampleError("seats/layout: not JSON")
        layout = body.get("layout") if isinstance(body, dict) else None
        if not isinstance(layout, dict) or not layout.get("areas"):
            raise _SampleError("seats/layout: no areas")
        if self.on_layout:
            self.on_layout(body)
        return self._parse(layout)

    @staticmethod
    def _parse(layout: dict) -> list[dict] | None:
        out: dict[str, float] = {}
        for a in layout.get("areas") or []:
            seat, aed = (a.get("description") or "").strip(), a.get("price")
            if seat and isinstance(aed, (int, float)) and aed > 0 and seat not in out:
                out[seat] = float(aed)
        return [{"seat": k, "aed": v} for k, v in out.items()] or None


def _day_films(http, day: str) -> list[dict]:
    """The film nodes (with their sessions) of one business day, every page."""
    start, end = f"{day}T00:00:00.000Z", f"{day}T23:59:59.999Z"
    nodes, page = [], 1
    while True:
        variables = {"locale": "en", "pagination": {"page": page, "pageSize": PAGE}, "upcomingOnly": False,
                     "start": start, "end": end,
                     "filters": {"and": [{"sessions": {"sessionBusinessDate": {"gte": start, "lte": end}}}]}}
        r = http._call("POST", GRAPHQL, json={"operationName": "ShowtimeFilms", "query": _FILMS_QUERY,
                                              "variables": variables})
        try:
            body = r.json() if r.status_code == 200 else {}
        except ValueError:
            body = {}
        got = ((body or {}).get("data") or {}).get("filmsBySessionCount")
        if not isinstance(got, dict):
            err = "; ".join(str(e.get("message"))[:120] for e in (body or {}).get("errors") or [])
            raise RuntimeError(f"reel: showtimes query failed for {day} (status={r.status_code}) {err}".strip())
        nodes += got.get("nodes") or []
        if page >= ((got.get("pageInfo") or {}).get("pageCount") or 1):
            return nodes
        page += 1


def _hall_of(session: dict) -> tuple[str, str, str]:
    """Return (hall, hall_label, experience_code) for a session's attributes and screen name."""
    attrs = [a.upper() for a in (session.get("SessionAttributesNames") or [])]
    screen_name = (session.get("ScreenName") or "").strip()
    for attr in _EXPERIENCE_HALL:  # dict order = priority (Dolby beats Infinity Vision)
        if attr in attrs:
            return _EXPERIENCE_HALL[attr], screen_name or attr.title(), attr
    up = screen_name.upper()
    for needle, hall, code in _NAME_FALLBACK:
        if needle in up:
            return hall, screen_name or needle.title(), code
    # unrecognised screen: its own price key, never shared with real Standard screens
    return "OTHER", screen_name or "Standard", f"OTHER:{screen_name}"


def _slugify(title: str) -> str:
    """Reel's film-page slug, for a film the API gives none for."""
    s = title.lower().replace("&", "-and-")
    s = re.sub(r"[^a-z0-9-]+", "-", s)
    s = re.sub(r"-+", "-", s)
    return s.strip("-")


def _clean(s: str | None) -> str | None:
    if s is None:
        return None
    s = s.strip()
    return s or None


def _title_ar(film: dict) -> str | None:
    for loc in film.get("localizations") or []:
        if (loc.get("locale") or "") == "ar":
            return arabic_title(loc.get("title"))
    return None


def film_extras(film: dict) -> dict:
    """Poster, trailer, genres, language and subtitles one film node states."""
    out: dict = {}
    poster = (film.get("poster") or {}).get("url")
    if poster:
        out["film_poster"] = poster
    yt = youtube_id(film.get("trailerUrl"))
    if yt:
        out["film_trailer"] = yt
    genres = [g["name"].strip() for g in film.get("genres") or [] if (g.get("name") or "").strip()]
    if genres:
        out["film_genres"] = genres
    lang = lang_key(_clean(film.get("language")))
    if lang:
        out["lang"] = lang
    subs = subs_keys(_clean(film.get("subtitle")))
    if subs:
        out["subs"] = subs
    return out


def fetch(days: int = 2, prices: bool = True, cache: dict | None = None) -> dict:
    http = _Http()
    now = datetime.now(DUBAI)
    today = now.date()
    target_dates = {(today + timedelta(days=d)).isoformat() for d in range(max(days, 1))}

    # yesterday's business day carries tonight's after-midnight shows
    films, seen = [], set()
    for d in range(-1, max(days, 1)):
        films += _day_films(http, (today + timedelta(days=d)).isoformat())

    in_window = []
    for film in films:
        for s in film.get("sessions") or []:
            cid = (s.get("cinema") or {}).get("vistaId")
            showtime = s.get("showtime") or ""
            if not cid or not s.get("vistaId") or s["vistaId"] in seen or showtime[:10] not in target_dates:
                continue
            seen.add(s["vistaId"])
            in_window.append((film, s, cid))

    names = {cid: (s["cinema"].get("name") or "").strip() for _, s, cid in in_window}
    live_ids = sorted(names)
    missing = [cid for cid in live_ids if cid not in _CINEMA_ADDR_HINTS]
    if missing:
        raise ValueError(f"reel: cinema(s) with live sessions but no address hint: "
                         f"{[(m, names[m]) for m in missing]}")

    cinemas, cinema_id_of = [], {}
    for cid in live_ids:
        addr, name = _CINEMA_ADDR_HINTS[cid], names[cid]
        city = city_of(name, addr) or "dubai"
        if city not in CITIES:
            raise ValueError(f"reel: no city for {name!r}")
        cinema_id_of[cid] = f"{CHAIN}-{slug(name)}"
        cinemas.append({
            "id": cinema_id_of[cid],
            "chain": CHAIN,
            "name": f"Reel Cinemas {name}",
            "name_ar": None,
            "city": city,
            "mall": name,
            "address": addr,
            "maps": None,
            "lat": None,
            "lng": None,
        })

    shows, sample_for = [], {}
    for film, s, cid in in_window:
        showtime = s["showtime"]
        if "T" not in showtime:
            continue
        date_part, time_part = showtime.split("T", 1)
        title = _clean(film.get("title")) or ""
        screen = (s.get("screen") or "").strip()
        attrs = list(s.get("sessionAttributes") or [])
        exp = ((s.get("experience") or {}).get("code") or "").strip()
        if exp:
            attrs.append(exp)   # the experience the site files the session under, when no attribute says it
        hall, hall_label, code = _hall_of({"SessionAttributesNames": attrs, "ScreenName": screen})
        if hall not in HALLS:
            hall = "OTHER"
        # resolved hall in the key (no OTHER<->Standard sharing), and the show date: weekday/weekend
        # prices differ, so each cinema x hall is sampled once per day; a 3D title is its own key
        key = (cid, hall, code, date_part, _fmt3d(title))
        # sample a session that hasn't started (an hour's margin) and still sells seats
        start = datetime.fromisoformat(showtime[:19]).replace(tzinfo=DUBAI)
        sid_code = "STANDARD" if code.startswith("OTHER:") else code
        if (key not in sample_for and start > now + timedelta(hours=1) and (s.get("seatsAvailable") or 0) > 0
                and s.get("allowTicketSales", True) is not False and not s.get("soldoutStatus")):
            sample_for[key] = (cid, s["vistaId"], sid_code, screen)
        film_id = film.get("vistaId") or ""
        shows.append({
            "cinema": cinema_id_of[cid],
            "film_title": title,
            "film_title_ar": _title_ar(film),
            "film_lang": _clean(film.get("language")),
            "film_rating": _clean(film.get("rating")),
            "runtime": film.get("runtime"),
            "date": date_part,
            "time": time_part[:5],
            "hall": hall,
            "hall_label": hall_label,
            "prices": key,  # resolved below
            "book": f"{SITE}/en-ae/movie-details/{film_id}/{film.get('slug') or _slugify(title)}/",
            # the session, for seats.py's occupancy sample (stripped before publishing)
            "_sid": "|".join((cid, str(s["vistaId"]), sid_code, screen)),
            "_screen": screen or None,
            **film_extras(film),
        })

    if not shows:
        raise RuntimeError("reel: zero shows in the window — the showtimes query came back empty")

    price_of: dict = {}
    health = {"attempted": 0, "priced": 0, "error": None}
    if prices and sample_for:
        fresh_sample_for = {}
        for key, v in sample_for.items():
            hit = cache_get(cache, key)
            if hit is not CACHE_MISS:  # already sampled today -- reuse instead of another call
                price_of[key] = hit
                health["cached"] = health.get("cached", 0) + 1
            else:
                fresh_sample_for[key] = v
        sample_for = fresh_sample_for
    if prices and sample_for:
        try:  # constructing the curl_cffi session is part of the price path: it must not fail the chain
            pc = _PriceClient()
            err = pc.login()
        except Exception as e:  # session construction, network or Cloudflare failure
            err = f"price client/guest login raised {e!r}"
        if err:
            health["error"] = err
            print(f"[readers.reel] price sampling skipped: {err}", file=sys.stderr)
        else:
            errors = []
            for key, (cid, sid, code, screen) in sample_for.items():
                health["attempted"] += 1
                pc.on_layout = lambda raw, c=cinema_id_of[cid], h=screen or code, d=key[3], sc=screen: keep_layout(
                    CHAIN, c, h, d, raw, screen=sc or None)
                try:
                    price_of[key] = pc.sample(cid, sid, code, screen)
                except _SampleError as e:
                    price_of[key] = None
                    errors.append(f"{cid}/{sid}: {e}")
                except Exception as e:  # network error on one sample: that hall stays None
                    price_of[key] = None
                    errors.append(f"{cid}/{sid}: {e!r}")
                if price_of.get(key):
                    health["priced"] += 1
                cache_set(cache, key, price_of.get(key))
            for e in errors:
                print(f"[readers.reel] price sample failed: {e}", file=sys.stderr)
            if health["attempted"] and not health["priced"]:
                health["error"] = f"0/{health['attempted']} samples priced; first: {errors[0] if errors else 'empty areas'}"
    for sh in shows:
        sh["prices"] = price_of.get(sh["prices"])

    return {"cinemas": cinemas, "shows": shows, "price_health": health}


if __name__ == "__main__":
    data = fetch()
    json.dump(data, sys.stdout, ensure_ascii=False, indent=2)
