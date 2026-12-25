"""Pictures of a show found by typed words, from TVmaze, by the IMDb id a verified subtitle file named.

A show no list holds has no AniList or ani.zip entry, so the art path (ids to pictures) has nothing to ask with. When
a subtitle file found by name passes the by-name gate for the played file (`extsubs.by_name_gate`: rule `cues` or
`moviehash`), the show the subtitle service files it under is this video's show, and its IMDb id is kept on the pack
(`loose.keep_identity`). This module turns that id into pictures: TVmaze's lookup by IMDb id, then the show's image
list. Nothing else names the show: never the typed words, a release name or a file that was only offered.

Pure: every function takes what it reads (a fetcher, the cached entry, the clock) and names no path; the caller
(`cli.loose_art_warm`) brings its own fetcher and store.

TVmaze's API page (read 2026-11-17, `tvmaze.com/api`):
  - `GET /lookup/shows?imdb=tt…` answers "a HTTP 301 redirect to the show's URL" when the id matches, else 404. The
    redirect is followed only to the same origin, and the show it lands on must name the asked id in
    `externals.imdb` (the lookup's own check: a redirect to another show, or a hostile body, gives nothing).
  - `GET /shows/<id>/images`: `[{id, type (poster|background|banner|typography), main, resolutions: {original:
    {url, width, height}, medium: {...}}}]`. Image URLs on `static.tvmaze.com` never change content.
  - "at least 20 calls every 10 seconds per IP"; a 429 is answered with "a small pause", never a retry storm.
  - Licence: "Use of the TVmaze API is licensed by CC BY-SA ... as long as TVmaze is properly credited as source
    and your usage complies with the ShareAlike provision. You can satisfy the attribution requirement by linking
    back to TVmaze". `CREDIT` is the line the plugin shows in Settings (and the README), with that link, never beside
    a picture; whether the images fall under the same terms the page does not say.
  - No key: nothing of the viewer's (no token, no typed words) is sent; TVmaze sees the IMDb id and the IP address.

Movies: TVmaze holds shows. An identity whose type is a movie's (`kind` "movie") asks nothing (`wants_art`).
"""
from __future__ import annotations

import re
import time
import urllib.parse

API = "https://api.tvmaze.com"
API_HOST = "api.tvmaze.com"
# The only hosts a picture is fetched from. A URL anywhere else in an answer is refused, never fetched.
IMAGE_HOSTS = frozenset({"static.tvmaze.com"})
# The show's own page (the credit's link) is kept only when it is on TVmaze's site.
SITE_HOSTS = frozenset({"www.tvmaze.com", "tvmaze.com"})
CREDIT = "Pictures of shows found by name: TVmaze (tvmaze.com), CC BY-SA"
# What the credit links to (the licence asks for a link back to TVmaze).
SITE = "https://www.tvmaze.com"

# Answer bounds: the recorded lookup is 1.2 KB, the recorded image list 7.2 KB with 28 images.
LOOKUP_MAX_BYTES = 64 * 1024
IMAGES_MAX_BYTES = 256 * 1024
IMAGES_MAX = 200                # images read from one list; the rest are not looked at
NAME_MAX = 200
# How long an answer is kept. Art changes rarely and an image URL never changes content, so a show's pictures are
# asked again monthly (two calls); TVmaze not holding the show is asked again weekly (a show added later); a failure
# (timeout, 429 after the back-off, 5xx, a hostile answer) is kept 15 minutes, doubled per failure in a row up to a
# day, so a host that is down is not asked on every warm.
OK_LIFE_S = 30 * 86400
NONE_LIFE_S = 7 * 86400
FAIL_LIFE_S = 15 * 60
FAIL_LIFE_MAX_S = 86400
# The entry's form: an entry of another form (the first one kept no sizes) is read as stale and asked again.
ENTRY_V = 2
# Candidates kept per kind, each `{url, width, height}`, so each screen asks for the size it draws (`cover_urls`,
# `backdrop_urls`): the cover poster in its two sizes (`medium` 210x295, `original`), and up to this many 16:9
# backgrounds (the recorded show has 10; a few sizes are enough to choose from).
BACKDROPS_KEPT = 8
COVERS_KEPT = 2
ASPECT_16_9 = 16 / 9


class Refused(Exception):
    """An answer this module does not read: its `why` is logged and the failure cached."""


def _pos_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


# The largest side a picture's size may state: larger (or not a whole positive number) reads as unknown.
SIZE_MAX = 20000


def _size(value) -> int | None:
    n = _pos_int(value)
    return n if n is not None and n <= SIZE_MAX else None


def imdb_tag(imdb: int) -> str:
    """`tt` and at least seven digits, as IMDb writes it."""
    return f"tt{int(imdb):07d}"


def imdb_number(value) -> int | None:
    """An IMDb id (`tt0123456`, `123456`, an int) as its number, else None."""
    if isinstance(value, bool):
        return None
    m = re.fullmatch(r"(?:tt)?(\d{1,10})", str(value if value is not None else "").strip())
    return (int(m.group(1)) or None) if m else None


def lookup_url(imdb: int) -> str:
    return f"{API}/lookup/shows?imdb={imdb_tag(imdb)}"


def images_url(show_id: int) -> str:
    return f"{API}/shows/{int(show_id)}/images"


def wants_art(identity: dict | None) -> bool:
    """May this kept identity ask TVmaze: an IMDb id of a show (`kind` "tv"). A movie, an unknown type, a conflict or
    no identity asks nothing."""
    return bool(identity and identity.get("state") == "ok" and imdb_number(identity.get("imdb"))
                and identity.get("kind") == "tv")


def url_ok(url, hosts=IMAGE_HOSTS) -> bool:
    """An https URL on one of `hosts`, with no user, password or port, at most 500 characters."""
    if not isinstance(url, str) or not url or len(url) > 500:
        return False
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        return False
    return (p.scheme == "https" and (p.hostname or "") in hosts and p.username is None and p.password is None
            and port is None and p.netloc == p.hostname)


def parse_show(body, imdb: int) -> dict:
    """The show of a lookup answer: `{id, name, url, premiered, thetvdb, image}` (`image` the show's own poster's
    `medium` and `original`, allow-listed). Raises `Refused` when the body is not a show, or names another IMDb id."""
    if not isinstance(body, dict):
        raise Refused(f"the lookup answered a {type(body).__name__}, not a show")
    show_id = _pos_int(body.get("id"))
    if show_id is None:
        raise Refused("the lookup's show has no id")
    ext = body.get("externals") if isinstance(body.get("externals"), dict) else {}
    named = imdb_number(ext.get("imdb"))
    if named != int(imdb):
        raise Refused(f"the show found names {imdb_tag(named) if named else 'no IMDb id'}, "
                      f"not the asked {imdb_tag(imdb)}")
    name = body.get("name")
    image = body.get("image") if isinstance(body.get("image"), dict) else {}
    premiered = body.get("premiered")
    return {"id": show_id, "name": name[:NAME_MAX] if isinstance(name, str) else "",
            "url": body.get("url") if url_ok(body.get("url"), SITE_HOSTS) else "",
            "premiered": premiered if isinstance(premiered, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", premiered)
            else None,
            "thetvdb": _pos_int(ext.get("thetvdb")),
            "image": {k: image.get(k) for k in ("medium", "original") if url_ok(image.get(k))}}


def parse_images(body) -> tuple[list[dict], dict]:
    """The image list as `[{type, main, url, width, height, medium}]`, each URL allow-listed, and counts of what was
    left out (`{read, refused, cut}`). Raises `Refused` when the body is not a list."""
    if not isinstance(body, list):
        raise Refused(f"the image list is a {type(body).__name__}, not a list")
    out, refused = [], 0
    for item in body[:IMAGES_MAX]:
        res = item.get("resolutions") if isinstance(item, dict) else None
        orig = res.get("original") if isinstance(res, dict) else None
        if not isinstance(orig, dict) or not isinstance(item.get("type"), str):
            refused += 1
            continue
        w, h, url = _size(orig.get("width")), _size(orig.get("height")), orig.get("url")
        if not url_ok(url):                     # a size that is not a whole number up to SIZE_MAX reads as unknown
            refused += 1
            continue
        medium = res.get("medium") if isinstance(res.get("medium"), dict) else {}
        small = ({"url": medium["url"], "width": _size(medium.get("width")),
                  "height": _size(medium.get("height"))} if url_ok(medium.get("url")) else None)
        out.append({"type": item["type"], "main": item.get("main") is True, "url": url, "width": w, "height": h,
                    "medium": small})
    return out, {"read": len(out), "refused": refused, "cut": max(0, len(body) - IMAGES_MAX)}


def _is_16_9(img: dict) -> bool:
    w, h = img.get("width"), img.get("height")
    return bool(w and h) and abs(w / h - ASPECT_16_9) <= ASPECT_16_9 * 0.02


def choose(show: dict, images: list[dict]) -> dict:
    """The candidates: `covers` (one poster, 2:3: the `main` one, else the first; its `medium` and its `original`, each
    `{url, width, height}`; else the show's own `image`, sizes unknown) and `backdrops` (16:9 `background`s, `main`
    first, then by width, up to `BACKDROPS_KEPT`), and `why`. A screen picks among them by the size it draws
    (`cover_urls`, `backdrop_urls`). No logo: TVmaze's `typography` is a JPEG with no transparency (measured: a 695x218
    JPEG), so the title stays as text. A background that is not 16:9 (within 2 %) is never a candidate."""
    posters = [i for i in images if i["type"] == "poster"]
    main = next((i for i in posters if i["main"]), None) or (posters[0] if posters else None)
    own = (show.get("image") or {})
    if main is not None:
        covers = [c for c in (main["medium"], {k: main[k] for k in ("url", "width", "height")}) if c]
        from_ = "main poster" if main["main"] else "first poster"
    elif own:
        covers = [{"url": own[k], "width": None, "height": None} for k in ("medium", "original") if own.get(k)]
        from_ = "the show's own image"
    else:
        covers, from_ = [], "no poster"
    backs = [i for i in images if i["type"] == "background" and _is_16_9(i)]
    ordered = [i for i in backs if i["main"]] + sorted((i for i in backs if not i["main"]), key=lambda i: i["width"])
    return {"covers": covers[:COVERS_KEPT],
            "backdrops": [{k: i[k] for k in ("url", "width", "height", "main")} for i in ordered[:BACKDROPS_KEPT]],
            "why": {"cover": from_, "backgrounds": len([i for i in images if i["type"] == "background"]),
                    "backgrounds_16_9": len(backs), "posters": len(posters)}}


def _candidates(entry, kind: str) -> list[dict]:
    """An entry's candidates of one kind, each `{url, width, height, main}` with an allow-listed URL and its sizes as
    whole numbers (None when unknown); anything else is left out."""
    held = entry.get(kind) if isinstance(entry, dict) else None
    out = []
    for c in held[:BACKDROPS_KEPT] if isinstance(held, list) else []:
        if isinstance(c, dict) and url_ok(c.get("url")):
            out.append({"url": c["url"], "width": _size(c.get("width")), "height": _size(c.get("height")),
                        "main": c.get("main") is True})
    return out


def _by_size(cands: list[dict], key: str, minimum: int) -> list[str]:
    """URLs in the order to try: the smallest at least `minimum` first (by `key`), then the larger; then those under
    it, largest first; a size not known last. The first is "the smallest that is at least that, else the largest"."""
    known = [c for c in cands if c[key]]
    up = sorted((c for c in known if c[key] >= minimum), key=lambda c: c[key])
    down = sorted((c for c in known if c[key] < minimum), key=lambda c: -c[key])
    return [c["url"] for c in up + down + [c for c in cands if not c[key]]]


def cover_urls(entry, min_height: int) -> list[str]:
    """The cover's URLs, in the order to try, for a screen drawing it `min_height` pixels high (the desktop's row and
    popout: 295, TVmaze's `medium`; a TV card: more, its `original`)."""
    return _by_size(_candidates(entry, "covers"), "height", int(min_height))


def backdrop_urls(entry, min_width: int) -> list[str]:
    """The 16:9 backdrop's URLs, in the order to try, for a screen drawing it `min_width` pixels wide (the desktop's
    blurred 960x540: 1280; a TV hero: 1920). A `main` background that is wide enough comes first."""
    cands = _candidates(entry, "backdrops")
    lead = [c for c in cands if c["main"] and c["width"] and c["width"] >= int(min_width)]
    return [c["url"] for c in lead] + _by_size([c for c in cands if c not in lead], "width", int(min_width))


def life(entry: dict) -> float:
    """How long an entry is kept, in seconds, by its state."""
    state = entry.get("state")
    if state == "ok":
        return OK_LIFE_S
    if state == "none":
        return NONE_LIFE_S
    return _fail_life(entry.get("fails"))


def _fail_life(fails) -> float:
    """A failure's life: `FAIL_LIFE_S`, doubled per failure in a row, at most `FAIL_LIFE_MAX_S`."""
    n = _pos_int(fails) or 1
    return min(FAIL_LIFE_MAX_S, FAIL_LIFE_S * 2 ** min(n - 1, 10))


def fresh(entry, imdb: int, now: float) -> bool:
    """Is a cached entry this id's and still within its life."""
    if not isinstance(entry, dict) or entry.get("v") != ENTRY_V or imdb_number(entry.get("imdb")) != int(imdb):
        return False
    def within(at, span) -> bool:
        return isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < span
    if within(entry.get("at"), life(entry)):
        return True
    # A picture past its life whose refresh failed stays as it is until that failure's life ends (`read`).
    refresh = entry.get("refresh") if entry.get("state") == "ok" and isinstance(entry.get("refresh"), dict) else {}
    return bool(refresh) and within(refresh.get("at"), _fail_life(refresh.get("fails")))


def read(get, log, imdb: int, *, now: float | None = None, held: dict | None = None) -> dict:
    """The entry for an IMDb id: `held` when fresh, else TVmaze asked (lookup, then images) and a new entry returned
    for the caller to store. Never raises.

    `get(what, url, max_bytes)` is the caller's fetcher: `(status, body)` or `(status, body, bytes)`, the body parsed
    JSON, a redirect followed only within the same origin, 429/5xx retried with a back-off of its own; any exception
    is a failure. One `tvmaze <what>` line per call (status,
    bytes as answered, ms) and one `tvmaze art` line for the outcome. The entry: `{v, imdb, state (ok|none|fail),
    at, fails, show, cover, backdrops, why, rate_limited}`."""
    now = time.time() if now is None else now
    imdb = int(imdb)
    if fresh(held, imdb, now):
        log.debug("tvmaze", "art", result="CACHED", imdb=imdb_tag(imdb), state=held.get("state"),
                  age_s=round(now - held["at"]), life_s=life(held))
        return held
    base = {"v": ENTRY_V, "imdb": imdb, "at": now, "fails": 0, "show": None, "covers": [], "backdrops": [],
            "rate_limited": False}

    def ask(what: str, url: str, cap: int):
        t0 = time.monotonic()
        try:
            got = get(what, url, cap)
        except Exception as exc:                        # noqa: BLE001 - the caller's fetcher; a failure entry
            log.warn("tvmaze", what, result="FAIL", url=url, ms=round((time.monotonic() - t0) * 1000, 1),
                     error=f"{type(exc).__name__}: {str(exc)[:200]}")
            raise
        status, body = got[0], got[1]
        size = got[2] if len(got) > 2 else None
        log.info("tvmaze", what, result="PASS" if status == 200 else "NONE" if status == 404 else "FAIL", url=url,
                 status=status, bytes=size, cap=cap, ms=round((time.monotonic() - t0) * 1000, 1))
        return status, body

    def failed(why: str, rate_limited: bool = False) -> dict:
        kept = held if (isinstance(held, dict) and held.get("v") == ENTRY_V and held.get("state") == "ok"
                        and imdb_number(held.get("imdb")) == imdb) else None
        if kept is not None:
            # A refresh that failed never blanks pictures that work: the held answer stays, marked with the failure,
            # and is asked again once that failure's life ends (`fresh`).
            prev = kept.get("refresh") if isinstance(kept.get("refresh"), dict) else {}
            fails = (_pos_int(prev.get("fails")) or 0) + 1
            entry = {**kept, "refresh": {"at": now, "fails": fails, "why": why}, "rate_limited": rate_limited}
            log.warn("tvmaze", "art", result="FAIL", imdb=imdb_tag(imdb), why=why, fails=fails, kept=True,
                     retry_in_s=_fail_life(fails), suggest="the pictures held stay drawn; the refresh is asked again "
                                                           "then (a 429 also stops the other shows of this warm)")
            return entry
        was = held if isinstance(held, dict) and held.get("state") == "fail" else {}
        fails = (_pos_int(was.get("fails")) or 0) + 1
        entry = {**base, "state": "fail", "fails": fails, "why": why, "rate_limited": rate_limited}
        log.warn("tvmaze", "art", result="FAIL", imdb=imdb_tag(imdb), why=why, fails=fails,
                 retry_in_s=life(entry), suggest="no picture for this show until then; the next warm after that asks "
                                                 "again (a 429 also stops the other shows of this warm)")
        return entry

    try:
        status, body = ask("lookup", lookup_url(imdb), LOOKUP_MAX_BYTES)
    except Exception as exc:                            # noqa: BLE001
        return failed(f"the lookup failed: {type(exc).__name__}")
    if status == 404:
        entry = {**base, "state": "none", "why": f"TVmaze holds no show with {imdb_tag(imdb)}"}
        log.info("tvmaze", "art", result="NONE", imdb=imdb_tag(imdb), why=entry["why"], retry_in_s=NONE_LIFE_S)
        return entry
    if status != 200:
        return failed(f"the lookup answered {status}", rate_limited=status == 429)
    try:
        show = parse_show(body, imdb)
    except Refused as exc:
        return failed(f"the lookup's answer is refused: {exc}")
    try:
        status, body = ask("images", images_url(show["id"]), IMAGES_MAX_BYTES)
    except Exception as exc:                            # noqa: BLE001
        return failed(f"the image list failed: {type(exc).__name__}")
    if status != 200:
        return failed(f"the image list answered {status}", rate_limited=status == 429)
    try:
        images, counts = parse_images(body)
    except Refused as exc:
        return failed(f"the image list is refused: {exc}")
    picked = choose(show, images)
    entry = {**base, "state": "ok", "show": {k: show[k] for k in ("id", "name", "url", "premiered", "thetvdb")},
             "covers": picked["covers"], "backdrops": picked["backdrops"],
             "why": {**picked["why"], **counts}}
    log.info("tvmaze", "art", result="PASS" if (entry["covers"] or entry["backdrops"]) else "EMPTY",
             imdb=imdb_tag(imdb), show=show["id"], name=show["name"], premiered=show["premiered"],
             covers=len(entry["covers"]), backdrops=len(entry["backdrops"]), why=entry["why"], life_s=OK_LIFE_S)
    return entry


def pictures(identity: dict | None, entry: dict | None, have, *, cover_min_height: int,
             backdrop_min_width: int) -> dict:
    """What a screen draws for a pack, from disk only: `{cover, coverUrl, backdrop, backdropUrl, credit, pending}`.
    `have(kind, url)` is the caller's "the local file of this URL, else ''" (`kind` "cover" or "backdrop"); the first
    candidate on disk, in the order `cover_urls`/`backdrop_urls` give for the caller's sizes, is drawn. `pending` is
    true when the identity may ask TVmaze and no entry of this form is held yet (or it is past its life): a warm is
    due. Nothing without an identity of a show, or with an entry for another id."""
    out = {"cover": "", "coverUrl": "", "backdrop": "", "backdropUrl": "", "credit": "", "pending": False}
    if not wants_art(identity):
        return out
    imdb = imdb_number(identity.get("imdb"))
    if not isinstance(entry, dict) or imdb_number(entry.get("imdb")) != imdb:
        return {**out, "pending": True}
    if entry.get("state") == "ok":
        for kind, urls in (("cover", cover_urls(entry, cover_min_height)),
                           ("backdrop", backdrop_urls(entry, backdrop_min_width))):
            for url in urls:
                path = have(kind, url)
                if path:
                    out[kind], out[kind + "Url"] = path, url
                    break
    out["credit"] = CREDIT if (out["cover"] or out["backdrop"]) else ""
    out["pending"] = not fresh(entry, imdb, time.time())
    return out
