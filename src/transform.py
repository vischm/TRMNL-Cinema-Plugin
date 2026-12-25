"""
TRMNL Cinema: serverless transform.

TRMNL runs `run(input)` on its own servers on every refresh (Python 3.12 with
`requests` and the standard library, 5 s and 128 MB per run). It scrapes the
programme of one city from cinema.de, ranks the films by their Letterboxd rating,
optionally hides films the user watched recently according to Letterboxd, and
returns the merge variables for the Liquid views.

Letterboxd results are cached in TRMNL's Saved State (8 KB per install), so a run
only looks up films that are new in the programme and checks whether the user
watched a film once a day.
"""
import json
import queue
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock
from html.parser import HTMLParser

import requests

CINEMA_URL = "https://www.cinema.de/kino/kinoprogramm/{city}"
LETTERBOXD_SEARCH_URL = "https://api.letterboxd.com/api/v0/search"
LETTERBOXD_RSS_URL = "https://letterboxd.com/{username}/rss/"
LETTERBOXD_MEMBER_FILM_URL = "https://letterboxd.com/{username}/film/{slug}/"
HEADERS = {"User-Agent": "Mozilla/5.0"}

TIME_BUDGET_S = 2.5       # TRMNL stops a run after 5 s, Python's start-up included
REQUEST_TIMEOUT = (2, 3)  # seconds to connect, seconds between received bytes
LOOKUP_WORKERS = 10
MAX_MOVIES = 4             # TRMNL X shows 4, TRMNL OG 3
POSTER_MIN_WIDTH = 300
DEFAULT_RECENT_DAYS = 180
ORIGINAL_TAGS = {"OV", "OmeU"}
MAX_WATCH_CHECKS = 12     # Letterboxd film pages fetched per run at most
CACHE_MAX_AGE_DAYS = 3    # ratings of new releases still move, so refresh them now and then
STATE_LIMIT_BYTES = 7500  # Saved State holds at most 8192 bytes
STATE_VERSION = 2         # 2: film entries carry the Letterboxd slug, watch checks are cached

# Recurring events and special screenings that aren't films
MOVIES_TO_IGNORE = {
    "Sneak Preview", "CineSneak", "Sonderveranstaltung", "Dokumentarfilm(e)",
    "Shorts Attack - Kurzfilme", "Sondervorstellung",
}

# Parts of the tag groups cinema.de appends to titles, e.g. "(OmU)", "(Deutsch/MXP 2D)",
# "(OV/70 mm)" or a trailing "3D", mapped to the short tags shown on screen
TAG_ALIASES = {
    "OmU": "OmU", "OmeU": "OmeU", "OF": "OV", "OV": "OV", "3D": "3D", "HFR": "HFR", "IMAX": "IMAX",
    "MXP": "MXP", "PLF": "PLF", "70 mm": "70mm", "70mm": "70mm",
    "Türkische Sprachfassung": "TUR", "Tükische Sprachfassung": "TUR", "Ukrainische Sprachfassung": "UKR",
}
IGNORED_TAG_PARTS = {"Deutsch", "2D", "deutsche Dialoge, englische Songs"}
TRAILING_TAG_GROUP = re.compile(r"\s*(\([^()]*\)|\b3D)\s*$")
SHOWTIME = re.compile(r"\d\d:\d\d")
PAGE_TITLE = re.compile(r"Kinoprogramm für (.+?) - ")

DATE_PUBLISHED = re.compile(r'"datePublished"\s*:\s*"(\d{4}-\d\d-\d\d)')

VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class CinemaError(Exception):
    """A problem worth showing on the screen instead of the programme."""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run(input):
    trmnl = input.get("trmnl") or {}
    fields = (trmnl.get("plugin_settings") or {}).get("custom_fields_values") or {}
    state = trmnl.get("state") or {}
    previous = trmnl.get("previous_merge_variables") or {}
    now = german_now()
    try:
        result = build_screen(fields, state, now, time.monotonic() + TIME_BUDGET_S)
    except Exception as e:
        message = str(e) if isinstance(e, CinemaError) else "Something went wrong: %s" % type(e).__name__
        result = reuse_previous(previous, now) or {"city": fields.get("city", ""), "movies": []}
        result.update(error=message, trmnl_state=state)
    # city_setting isn't shown on screen; it makes the city TRMNL passed in visible in the plugin's logs,
    # which keep only the start of the output, so it goes first
    return {"city_setting": str(fields.get("city", "")), "today": now.date().isoformat(), **result}


def build_screen(fields, state, now, deadline):
    slug = city_slug(fields.get("city", ""))
    if not slug:
        raise CinemaError("Set your city in the plugin settings.")
    username = letterboxd_username(fields.get("letterboxd_username", ""))
    # Installs from before the "Hide Films I've Watched" switch only have a username
    hide_watched = to_bool(fields.get("hide_watched"), default=bool(username))
    recent_days = to_int(fields.get("recent_days"), DEFAULT_RECENT_DAYS)
    preferred = cinema_names(fields.get("preferred_cinemas"))
    excluded = cinema_names(fields.get("excluded_cinemas"))

    original_only = to_bool(fields.get("original_only"))

    check_watched = bool(username and hide_watched)
    watched_job = Background(fetch_recent_watches, username, now.date(), recent_days) if check_watched else None

    day = "today"
    city, films = fetch_programme_by(deadline, slug)
    films = without_cinemas(films, excluded)
    if original_only:
        films = only_original(films)
    films = only_upcoming(films, now.strftime("%H:%M"))
    if not films:
        # Today's last screening has started: show tomorrow's programme instead
        day = "tomorrow"
        city, films = fetch_programme_by(deadline, slug, now.date() + timedelta(days=1))
        films = without_cinemas(films, excluded)
        if original_only:
            films = only_original(films)

    cache = load_cache(state)
    today = now.date().toordinal()
    by_popularity = sorted(films, key=lambda title: -screening_count(films[title]))
    stale = [t for t in by_popularity if t not in cache or today - cache[t][3] > CACHE_MAX_AGE_DAYS]
    cache.update(look_up_films(stale, deadline, today))

    watched, watch, letterboxd_status = set(), {}, "off"
    if check_watched:
        try:
            watched, feed = watched_job.result(deadline), "ok"
        except Exception:  # the programme is still worth showing without the Letterboxd diary
            feed = "failed"
    ranked = rank(films, cache, watched)
    if check_watched:
        watch = load_watch(state, username)
        ranked, pages_ok, pages_failed = without_watched_films(
            ranked, cache, watch, username, today, recent_days, deadline)
        letterboxd_status = "feed %s, pages %d ok %d failed" % (feed, pages_ok, pages_failed)
    top = ranked[:MAX_MOVIES]
    # Posters of films outside the top are dropped from the cache when it runs full
    missing_posters = [t for t in top if cache.get(t) and cache[t][0] is not None and not cache[t][2]]
    cache.update(look_up_films(missing_posters, deadline, today))

    return {
        # Not shown on screen: tells in TRMNL's logs, which keep only the start of the output,
        # whether letterboxd.com answers TRMNL's servers
        "letterboxd": letterboxd_status,
        "city": city,
        "day": day,
        "date": (now.date() + timedelta(days=1 if day == "tomorrow" else 0)).isoformat(),
        "updated_at": now.strftime("%H:%M"),
        "movies": [movie_view(title, films[title], cache.get(title), preferred) for title in top],
        "error": "",
        "trmnl_state": build_state(cache, set(films), set(top), watch, username if check_watched else None),
    }


# ---------------------------------------------------------------------------
# Input handling
# ---------------------------------------------------------------------------

def german_now(utc_now=None):
    """Current local time in Germany.

    TRMNL's runtime has no time zone database, so the EU rule is applied by hand:
    summer time runs from the last Sunday of March to the last Sunday of October,
    switching at 01:00 UTC.
    """
    utc_now = utc_now or datetime.now(timezone.utc)

    def last_sunday(month):
        last_day = date(utc_now.year, month, 31)  # March and October both have 31 days
        return last_day - timedelta(days=(last_day.weekday() + 1) % 7)

    summer_start = datetime.combine(last_sunday(3), clock(1), tzinfo=timezone.utc)
    summer_end = datetime.combine(last_sunday(10), clock(1), tzinfo=timezone.utc)
    offset = 2 if summer_start <= utc_now < summer_end else 1
    return (utc_now + timedelta(hours=offset)).replace(tzinfo=None)


def city_slug(city):
    """Turn "München", "Frankfurt am Main" or a cinema.de URL into cinema.de's URL slug."""
    city = str(city or "").strip()
    url = re.search(r"cinema\.de/kino/kinoprogramm/([A-Za-z0-9-]+)", city)
    if url:
        return url.group(1).lower()
    slug = city.lower()
    for umlaut, spelled in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        slug = slug.replace(umlaut, spelled)
    return re.sub(r"[^a-z0-9]+", "-", slug).strip("-")


def letterboxd_username(value):
    """Accept "name", "@name" or a letterboxd.com profile URL."""
    value = str(value or "").strip()
    url = re.search(r"letterboxd\.com/([A-Za-z0-9_]+)", value)
    return url.group(1) if url else value.lstrip("@")


def cinema_names(value):
    """Lower-cased parts of cinema names from a multi_string field, which arrives as "Schauburg,Passage"."""
    parts = value if isinstance(value, list) else str(value or "").replace("\n", ",").split(",")
    return [str(part).strip().lower() for part in parts if str(part).strip()]


def to_bool(value, default=False):
    """A boolean field, which TRMNL saves as "true" or "false"."""
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def to_int(value, default):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# cinema.de
# ---------------------------------------------------------------------------

# Work runs on daemon threads instead of a ThreadPoolExecutor: Python waits for an executor's
# threads when it exits, so a request still running at the deadline would keep the run alive
# past TRMNL's time limit.

def run_parallel(function, items, deadline):
    """Call function(item) for each item, LOOKUP_WORKERS at a time, until the deadline.

    Returns {item: result} for the calls that finished without raising.
    """
    work = queue.Queue()
    for item in items:
        work.put(item)
    results = {}
    lock = threading.Lock()

    def worker():
        while time.monotonic() < deadline:
            try:
                item = work.get_nowait()
            except queue.Empty:
                return
            try:
                result = function(item)
            except Exception:
                continue
            with lock:
                results[item] = result

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(LOOKUP_WORKERS, len(items)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    with lock:
        return dict(results)


class Background:
    """Runs one call on a daemon thread while the run goes on."""

    def __init__(self, function, *args):
        self._value = self._error = None
        self._thread = threading.Thread(target=self._run, args=(function, args), daemon=True)
        self._thread.start()

    def _run(self, function, args):
        try:
            self._value = function(*args)
        except Exception as e:
            self._error = e

    def result(self, deadline):
        """The call's result. Raises its exception, or TimeoutError if it is still running at the deadline."""
        self._thread.join(max(0, deadline - time.monotonic()))
        if self._thread.is_alive():
            raise TimeoutError()
        if self._error:
            raise self._error
        return self._value


# One connection pool for all lookups, so a run needs a TLS handshake per worker instead of per film
SESSION = requests.Session()
SESSION.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=LOOKUP_WORKERS))


def http_get(url, params=None):
    return SESSION.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)


def fetch_programme_by(deadline, slug, day=None):
    """fetch_programme, but never waiting past the deadline: requests' timeouts only bound each step."""
    try:
        return Background(fetch_programme, slug, day).result(deadline)
    except TimeoutError:
        raise CinemaError("cinema.de is not reachable right now.")


def fetch_programme(slug, day=None):
    """Return (city display name, {title: {cinema: [screening, ...]}}) for one day."""
    try:
        response = http_get(CINEMA_URL.format(city=slug), {"day": day.isoformat()} if day else None)
    except requests.RequestException:
        raise CinemaError("cinema.de is not reachable right now.")
    if response.status_code == 404:
        raise CinemaError(unknown_city_message(slug))
    if response.status_code != 200:
        raise CinemaError("cinema.de answered with error %s." % response.status_code)
    city, cinema_count, films = parse_programme(response.text)
    if not cinema_count:
        raise CinemaError(unknown_city_message(slug))
    return city or slug, films


def unknown_city_message(slug):
    return ("cinema.de has no cinemas for '%s'. Use the city as it appears in the cinema.de URL, "
            "e.g. 'halle-saale' or 'freiburg-im-breisgau'." % slug)


class ProgrammeParser(HTMLParser):
    """Collects [cinema, title, [times]] rows from a cinema.de city page by CSS class."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.page_title = ""
        self.cinemas = []
        self.rows = []
        self._row = None
        self._field = None
        self._depth = 0
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if self._field:
            if tag not in VOID_TAGS:
                self._depth += 1
            return
        classes = (dict(attrs).get("class") or "").split()
        if tag == "title" and not self.page_title:  # inline SVG icons have <title>s too
            self._start("page_title")
        elif tag == "a" and "heading-he" in classes:
            self._start("cinema")
        elif tag == "div" and "movie" in classes:
            self._start("title")
        elif tag == "span" and "cinde-tag" in classes:
            self._start("time")

    def _start(self, field):
        self._field, self._depth, self._buf = field, 1, []

    def handle_data(self, data):
        if self._field:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if not self._field or tag in VOID_TAGS:
            return
        self._depth -= 1
        if self._depth:
            return
        text = " ".join("".join(self._buf).split())
        field, self._field = self._field, None
        if field == "page_title":
            self.page_title = text
        elif field == "cinema":
            self.cinemas.append(text)
        elif field == "title":
            self._row = [self.cinemas[-1] if self.cinemas else "", text, []]
            self.rows.append(self._row)
        elif field == "time" and self._row is not None:
            self._row[2].append(text)


def parse_programme(html):
    """Return (city display name, number of cinemas, {title: {cinema: [screening, ...]}})."""
    parser = ProgrammeParser()
    parser.feed(html)
    parser.close()

    films = {}
    for cinema, raw_title, times in parser.rows:
        title, tags = split_title_tags(raw_title)
        times = [t for t in times if SHOWTIME.fullmatch(t)]
        if not cinema or not title or not times or title in MOVIES_TO_IGNORE:
            continue
        screenings = films.setdefault(title, {}).setdefault(cinema, [])
        screenings.extend({"time": t, "tags": tags} for t in times)
    for cinemas in films.values():
        for screenings in cinemas.values():
            screenings.sort(key=lambda s: s["time"])

    city = PAGE_TITLE.search(parser.page_title)
    return (city.group(1) if city else ""), len(parser.cinemas), films


def split_title_tags(raw_title):
    """Split "Avatar (Deutsch/HFR 3D)" into ("Avatar", ["HFR", "3D"])."""
    title, tags = raw_title.strip(), []
    while True:
        match = TRAILING_TAG_GROUP.search(title)
        group_tags = parse_tag_group(match.group(1).strip("()")) if match else None
        if group_tags is None:
            break
        tags = group_tags + tags
        title = title[:match.start()].rstrip()
    return title, list(dict.fromkeys(tags))


def parse_tag_group(group):
    """Tags in one bracket group, or None if it is part of the title like "(The Doll)"."""
    tags = []
    for part in group.split("/"):
        part = part.strip()
        if part in TAG_ALIASES:
            tags.append(TAG_ALIASES[part])
        elif part not in IGNORED_TAG_PARTS:
            words = part.split()
            if not words or not all(w in TAG_ALIASES or w in IGNORED_TAG_PARTS for w in words):
                return None
            tags.extend(TAG_ALIASES[w] for w in words if w in TAG_ALIASES)
    return tags


def without_cinemas(films, excluded):
    """Drop the cinemas whose names contain an excluded part, and films only they show."""
    if not excluded:
        return films
    kept = {}
    for title, cinemas in films.items():
        remaining = {c: s for c, s in cinemas.items() if not any(part in c.lower() for part in excluded)}
        if remaining:
            kept[title] = remaining
    return kept


def only_original(films):
    """Keep only OV and OmeU screenings, and the films that have one."""
    kept = {}
    for title, cinemas in films.items():
        original = {c: [s for s in screenings if ORIGINAL_TAGS.intersection(s["tags"])]
                    for c, screenings in cinemas.items()}
        original = {c: s for c, s in original.items() if s}
        if original:
            kept[title] = original
    return kept


def preference(cinema, preferred):
    """Position of the first preferred name part the cinema contains; other cinemas come after all of them."""
    return next((i for i, part in enumerate(preferred) if part in cinema.lower()), len(preferred))


def only_upcoming(films, now_hhmm):
    kept = {}
    for title, cinemas in films.items():
        upcoming = {c: [s for s in screenings if s["time"] >= now_hhmm] for c, screenings in cinemas.items()}
        upcoming = {c: s for c, s in upcoming.items() if s}
        if upcoming:
            kept[title] = upcoming
    return kept


def screening_count(cinemas):
    return sum(len(screenings) for screenings in cinemas.values())


# ---------------------------------------------------------------------------
# Letterboxd
# ---------------------------------------------------------------------------

def look_up_films(titles, deadline, today):
    """Search Letterboxd for several films in parallel until the deadline.

    Returns {title: [rating, tmdb_id, poster_url, day, slug]} for every lookup that finished;
    films Letterboxd doesn't know are cached as [None, None, None, day, None] too.
    """
    return {
        title: [
            round(film["rating"], 2) if film.get("rating") is not None else None,
            film.get("tmdb_id"),
            film.get("poster_url"),
            today,
            film.get("slug"),
        ] if film else [None, None, None, today, None]
        for title, film in run_parallel(search_letterboxd, titles, deadline).items()
    }


def search_letterboxd(title):
    response = http_get(LETTERBOXD_SEARCH_URL, {"input": title, "include": "FilmSearchItem"})
    response.raise_for_status()
    film = select_search_result(response.json())
    if not film:
        return None
    return {"rating": film.get("rating"), "tmdb_id": extract_tmdb_id(film), "poster_url": extract_poster_url(film),
            "slug": extract_slug(film)}


def select_search_result(response):
    items = [item for item in response.get("items") or [] if item.get("film")]
    if not items:
        return None
    # Drop weak matches, then prefer the newest of the top three: that's the one in cinemas
    best_score = max(item.get("score") or 0 for item in items)
    candidates = [item["film"] for item in items if (item.get("score") or 0) >= 0.5 * best_score][:3]
    return max(candidates, key=lambda film: film.get("releaseYear") or 0)


def extract_poster_url(film):
    """Smallest poster that is still sharp on TRMNL X."""
    try:
        sizes = sorted(film["poster"]["sizes"], key=lambda size: size.get("width") or 0)
    except (KeyError, TypeError, AttributeError):
        return None
    for size in sizes:
        if (size.get("width") or 0) >= POSTER_MIN_WIDTH:
            return size.get("url")
    return sizes[-1].get("url") if sizes else None


def extract_tmdb_id(film):
    for link in film.get("links") or []:
        if link.get("type") == "tmdb":
            try:
                return int(link["id"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def extract_slug(film):
    """The film's name in letterboxd.com URLs, e.g. "wild-horse-nine"."""
    urls = [link.get("url") for link in film.get("links") or [] if link.get("type") == "letterboxd"]
    for url in urls + [film.get("link")]:
        match = re.search(r"/film/([^/?#]+)", str(url or ""))
        if match:
            return match.group(1)
    return None


def fetch_recent_watches(username, today, days):
    """TMDB ids of the films the user logged on Letterboxd within the last `days` days."""
    response = http_get(LETTERBOXD_RSS_URL.format(username=username))
    response.raise_for_status()
    return parse_recent_watches(response.content, today, days)


def parse_recent_watches(xml, today, days):
    watched = set()
    for item in ET.fromstring(xml).iter("item"):
        values = {child.tag.split("}")[-1]: (child.text or "").strip() for child in item}
        # TV shows carry "tvId" instead of "movieId"; they aren't in cinemas
        if not values.get("movieId") or not values.get("watchedDate"):
            continue
        try:
            watched_on = date.fromisoformat(values["watchedDate"])
            if (today - watched_on).days <= days:
                watched.add(int(values["movieId"]))
        except ValueError:
            continue
    return watched


# The feed above holds only the last 10 diary entries, so films the user logged before those, or only
# marked as watched, are found on the user's page for the film instead: letterboxd.com/<user>/film/<slug>/
# exists (200) once they watched it and is missing (404) otherwise. Letterboxd's API needs a login for
# this, and the user's diary and film lists are behind a bot check; the film page isn't.

def fetch_watched_on(username, slug):
    """Day (ordinal) the user logged the film, 0 if they watched it without a date, None if they didn't."""
    response = http_get(LETTERBOXD_MEMBER_FILM_URL.format(username=username.lower(), slug=slug))
    if response.status_code == 404:
        return None
    response.raise_for_status()
    # With several diary entries the page shows one of them, not always the latest; the feed has the
    # latest date of films logged recently
    published = DATE_PUBLISHED.search(response.text)
    return date.fromisoformat(published.group(1)).toordinal() if published else 0


def watched_recently(entry, today, days):
    """Whether a cached watch check [watched_on, checked_day] hides the film."""
    if not entry or entry[0] is None:
        return False
    return entry[0] == 0 or today - entry[0] <= days


def without_watched_films(ranked, cache, watch, username, today, days, deadline):
    """Drop the films the user watched, checking their Letterboxd pages from the best-ranked film down.

    `watch` ({title: [watched_on, checked_day]}) is updated in place. A film that would be shown is
    checked again once a day; one found watched stays hidden until its date leaves the window.
    Films that can't be checked stay in. Returns (titles, pages checked, failed checks).
    """
    failed = set()
    checked = 0

    def slug(title):
        entry = cache.get(title)
        return entry[4] if entry else None

    while True:
        visible = [t for t in ranked if not watched_recently(watch.get(t), today, days)]
        due = [t for t in visible[:MAX_MOVIES]
               if slug(t) and t not in failed and (watch.get(t) or [None, None])[1] != today]
        budget = MAX_WATCH_CHECKS - checked - len(failed)
        if not due or budget <= 0 or time.monotonic() >= deadline:
            return visible, checked, len(failed)
        due = due[:budget]
        results = run_parallel(lambda title: fetch_watched_on(username, slug(title)), due, deadline)
        for title in due:
            if title in results:
                watch[title] = [results[title], today]
                checked += 1
            else:
                failed.add(title)


# ---------------------------------------------------------------------------
# Ranking and output
# ---------------------------------------------------------------------------

def rank(films, cache, watched):
    """Titles by Letterboxd rating; unrated films last, ties broken by number of screenings."""
    def info(title):
        return cache.get(title) or [None, None, None, None]

    titles = [t for t in films if info(t)[1] is None or info(t)[1] not in watched]
    return sorted(titles, key=lambda t: (info(t)[0] is not None, info(t)[0] or 0, screening_count(films[t])),
                  reverse=True)


def movie_view(title, cinemas, cached, preferred=()):
    """A film for the views: preferred cinemas first, in their order, then the others by next showtime."""
    rating, poster_url = (cached[0], cached[2]) if cached else (None, None)
    ordered = sorted(cinemas.items(), key=lambda kv: (preference(kv[0], preferred), kv[1][0]["time"]))
    return {
        "title": title,
        "rating": round(rating, 1) if rating is not None else None,
        "poster_url": poster_url,
        "cinemas": [{"cinema": cinema, "screenings": screenings} for cinema, screenings in ordered],
    }


def reuse_previous(previous, now):
    """Last good screen, if it still shows today's or tomorrow's programme."""
    movies = previous.get("movies")
    if not movies or previous.get("date") not in (now.date().isoformat(), (now.date() + timedelta(days=1)).isoformat()):
        return None
    return {key: previous.get(key) for key in ("city", "day", "date", "updated_at", "movies")}


# ---------------------------------------------------------------------------
# Saved State
# ---------------------------------------------------------------------------

def load_cache(state):
    if state.get("v") != STATE_VERSION:
        return {}
    return {title: entry for title, entry in (state.get("films") or {}).items()
            if isinstance(entry, list) and len(entry) == 5}


def load_watch(state, username):
    """Cached watch checks {title: [watched_on, checked_day]}, if they were made for this user."""
    if state.get("v") != STATE_VERSION or state.get("user") != username.lower():
        return {}
    return {title: entry for title, entry in (state.get("watched") or {}).items()
            if isinstance(entry, list) and len(entry) == 2}


def build_state(cache, programme, top, watch=None, username=None):
    """Cache of the current programme, trimmed to fit into Saved State."""
    films = {title: list(entry) for title, entry in cache.items() if title in programme}
    watched = {title: list(entry) for title, entry in (watch or {}).items() if title in programme}

    def state():
        extra = {"user": username.lower(), "watched": watched} if username else {}
        return {"v": STATE_VERSION, "films": films, **extra}

    def size():
        return len(json.dumps(state(), separators=(",", ":")))

    if size() > STATE_LIMIT_BYTES:
        for title, entry in films.items():
            if title not in top:
                entry[2] = None
    # Still too big: forget the lowest-rated films first, they'd be looked up and checked again next time
    for title in sorted((t for t in films if t not in top), key=lambda t: films[t][0] or 0):
        if size() <= STATE_LIMIT_BYTES:
            break
        del films[title]
        watched.pop(title, None)
    return state()
