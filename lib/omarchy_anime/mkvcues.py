"""The timing reference of a played Matroska file, read from the stream itself.

A show found by typed words has no show ids, so a subtitle file found by name may be another show's. The gate that
tells (`extsubs.by_name_gate`) aligns the file's cues with the played file's own text track, and an indexer's track
records list none for many such files (a recorded file: 0 listed, two SRT tracks in it). Matroska keeps
an index, the `Cues`: a muxer that indexes subtitle blocks writes one cue point per subtitle cue, with its start time
(measured on that file: 460 cue points for its 460-cue SRT track, ratio 1.000 at 0.00 s against a BluRay English
file). So two range reads give the reference: the file's head (the `SeekHead` names where the `Cues` sit, the
`Tracks` name the tracks), then the `Cues` element. The head and the file's last 64 KiB also give OpenSubtitles'
moviehash.

Pure parsing apart from `read_range`; every read is capped in bytes and bounded by a deadline. Malformed or truncated
input is "no reference" with its reason, never an exception into the caller (`reference` never raises).

Element ids, defaults and layout: RFC 9559 (Matroska), sections 5.1.1 SeekHead, 5.1.2 Info, 5.1.4 Tracks, 5.1.5 Cues."""
from __future__ import annotations

import struct
import time
import urllib.error
import urllib.request

from . import core
from .core import Log

HEAD_BYTES = 65536                 # the head read: the measured files keep SeekHead, Info and Tracks in it
TAIL_BYTES = 65536                 # OpenSubtitles' hash reads the last 64 KiB
MAX_CUES_BYTES = 2 * 2**20         # measured: 41,694 bytes (2 SRT tracks), about 290 KB (34 ASS tracks)
READ_TIMEOUT_S = 8.0               # one read
DEADLINE_S = 20.0                  # all of `reference`'s reads together
MIN_CUES = 20                      # as a downloaded file must have (`extsubs._download`)
# A Cues element is read to at most this many cue points, and its parse stops at the reference's deadline: 2 MiB of
# empty cue points is about 230,000 of them and took 1.2 s of CPU. Measured: 1,662 on the SWHA file (2 text tracks and
# the video); a typeset-dense fansub track adds one per distinct start (about 1,900 an episode at most measured).
MAX_CUE_POINTS = 60_000
READ_CHUNK = 16384                 # one socket read at most (`read1`), so the clock is checked between them

ID_EBML = 0x1A45DFA3
ID_SEGMENT = 0x18538067
ID_SEEKHEAD = 0x114D9B74
ID_SEEK, ID_SEEK_ID, ID_SEEK_POS = 0x4DBB, 0x53AB, 0x53AC
ID_INFO, ID_SCALE = 0x1549A966, 0x2AD7B1
ID_TRACKS, ID_TRACK = 0x1654AE6B, 0xAE
ID_NUMBER, ID_TYPE, ID_CODEC, ID_LANG, ID_LANG_BCP47, ID_NAME = 0xD7, 0x83, 0x86, 0x22B59C, 0x22B59D, 0x536E
ID_FORCED, ID_DEFAULT = 0x55AA, 0x88
ID_CUES, ID_CUE_POINT, ID_CUE_TIME, ID_CUE_POS, ID_CUE_TRACK = 0x1C53BB6B, 0xBB, 0xB3, 0xB7, 0xF7
ID_CLUSTER = 0x1F43B675
TYPE_SUBTITLE = 17
TEXT_CODECS = ("S_TEXT/UTF8", "S_TEXT/ASS", "S_TEXT/SSA", "S_TEXT/WEBVTT")
UNKNOWN = -1                       # an element of unknown size runs to the end of what was read


class Malformed(ValueError):
    """The bytes are not the Matroska this reader expects; the message says where."""


def _vint(b: bytes, i: int, marker: bool) -> tuple[int, int]:
    """An EBML variable-size integer at `i`: (value, length). `marker` keeps the length bit (element ids)."""
    if i >= len(b):
        raise Malformed(f"a number at byte {i} is past the {len(b)} bytes read")
    first = b[i]
    n = 1
    while n <= 8 and not first & (0x80 >> (n - 1)):
        n += 1
    if n > 8:
        raise Malformed(f"no length bit in byte {i}")
    if i + n > len(b):
        raise Malformed(f"a {n}-byte number at byte {i} is cut off")
    value = first if marker else first & (0xFF >> n)
    for k in range(1, n):
        value = (value << 8) | b[i + k]
    if not marker and value == (1 << (7 * n)) - 1:
        return UNKNOWN, n
    return value, n


def _children(b: bytes, start: int, end: int):
    """(id, data start, size) of each element in `b[start:end]`; an element running past `end` ends the walk after
    it is given (its size is still its own)."""
    i = start
    while i < end:
        eid, n = _vint(b, i, True)
        size, m = _vint(b, i + n, False)
        data = i + n + m
        size = (end - data) if size == UNKNOWN else size
        yield eid, data, size
        i = data + size


def _uint(b: bytes, start: int, size: int) -> int:
    if size > 8 or start + size > len(b):
        raise Malformed(f"an integer of {size} bytes at byte {start} does not fit")
    return int.from_bytes(b[start:start + size], "big")


def _text(b: bytes, start: int, size: int) -> str:
    return b[start:start + size].split(b"\0", 1)[0].decode("utf-8", "replace")


def parse_head(head: bytes) -> dict:
    """`{segment, cues_at, scale, tracks}` from a file's first bytes: where the `Cues` element sits (absolute, from the
    `SeekHead`, or None), the timestamp scale in nanoseconds, and the tracks (`number`, `type`, `codec`, `lang`,
    `name`, `forced`, `default`). Raises `Malformed`."""
    if head[:4] != ID_EBML.to_bytes(4, "big"):
        raise Malformed("not a Matroska file (no EBML header)")
    eid, n = _vint(head, 0, True)
    size, m = _vint(head, n, False)
    i = n + m + (0 if size == UNKNOWN else size)
    eid, n = _vint(head, i, True)
    if eid != ID_SEGMENT:
        raise Malformed("no Segment after the EBML header")
    _, m = _vint(head, i + n, False)
    segment = i + n + m
    seeks: dict[int, int] = {}
    found: dict[int, tuple[int, int]] = {}
    for eid, data, size in _children(head, segment, len(head)):
        if eid in (ID_SEEKHEAD, ID_INFO, ID_TRACKS) and eid not in found:
            found[eid] = (data, size)
        if eid == ID_SEEKHEAD:
            for sid, sdata, ssize in _children(head, data, min(len(head), data + size)):
                if sid != ID_SEEK:
                    continue
                kids = {k: (d, z) for k, d, z in _children(head, sdata, min(len(head), sdata + ssize))}
                if ID_SEEK_ID in kids and ID_SEEK_POS in kids:
                    target = _uint(head, *kids[ID_SEEK_ID])
                    seeks.setdefault(target, segment + _uint(head, *kids[ID_SEEK_POS]))
        if eid == ID_CLUSTER or data + size >= len(head):
            break
    for eid in (ID_INFO, ID_TRACKS):                    # placed past an attachment: found by the SeekHead
        if eid not in found and eid in seeks and seeks[eid] < len(head):
            at = seeks[eid]
            tid, n = _vint(head, at, True)
            tsize, m = _vint(head, at + n, False)
            if tid == eid:
                found[eid] = (at + n + m, tsize)
    scale = 1_000_000
    if ID_INFO in found:
        data, size = found[ID_INFO]
        for k, d, z in _children(head, data, min(len(head), data + size)):
            if k == ID_SCALE:
                scale = _uint(head, d, z) or scale
    if ID_TRACKS not in found:
        raise Malformed("no Tracks element in the head")
    data, size = found[ID_TRACKS]
    if data + size > len(head):
        raise Malformed(f"the Tracks element ({size} bytes at {data}) runs past the {len(head)} bytes read")
    tracks = []
    for tid, tdata, tsize in _children(head, data, data + size):
        if tid != ID_TRACK:
            continue
        t = {"number": None, "type": None, "codec": "", "lang": "eng", "name": "", "forced": False, "default": True}
        bcp47 = ""
        for k, d, z in _children(head, tdata, tdata + tsize):
            if k == ID_NUMBER:
                t["number"] = _uint(head, d, z)
            elif k == ID_TYPE:
                t["type"] = _uint(head, d, z)
            elif k == ID_CODEC:
                t["codec"] = _text(head, d, z)
            elif k == ID_LANG:
                t["lang"] = _text(head, d, z) or t["lang"]
            elif k == ID_LANG_BCP47:
                bcp47 = _text(head, d, z)
            elif k == ID_NAME:
                t["name"] = _text(head, d, z)
            elif k == ID_FORCED:
                t["forced"] = bool(_uint(head, d, z))
            elif k == ID_DEFAULT:
                t["default"] = bool(_uint(head, d, z))
        if bcp47:                                       # RFC 9559 5.1.4.1.20: it wins over Language when present
            t["lang"] = bcp47
        tracks.append(t)
    return {"segment": segment, "cues_at": seeks.get(ID_CUES), "scale": scale, "tracks": tracks}


def parse_cues(blob: bytes, scale: int, deadline: float | None = None) -> dict[int, list[float]]:
    """`{track number: sorted cue times in seconds}` from bytes that start at the `Cues` element. Raises `Malformed`,
    also when the element runs past the bytes given (a truncated read), holds more than `MAX_CUE_POINTS` cue points, one
    of its parts claims bytes past the element it is in (each would walk the same bytes again: the parse's cost is one
    pass over the element, whatever it claims), or the parse passes `deadline` (a `time.monotonic()` value, read every
    1,000 elements of any kind)."""
    eid, n = _vint(blob, 0, True)
    if eid != ID_CUES:
        raise Malformed("the bytes at the SeekHead's Cues position are not a Cues element")
    size, m = _vint(blob, n, False)
    start = n + m
    if size == UNKNOWN or start + size > len(blob):
        raise Malformed(f"the Cues element ({size if size != UNKNOWN else 'unknown'} bytes) runs past the "
                        f"{len(blob) - start} bytes read")
    per: dict[int, set[float]] = {}
    points = seen = 0

    def inside(first: int, end: int, what: str):
        """`_children`, each element within `end`, the clock read every 1,000 elements of the whole parse."""
        nonlocal seen
        for eid, data, length in _children(blob, first, end):
            seen += 1
            if deadline is not None and seen % 1000 == 0 and time.monotonic() > deadline:
                raise Malformed(f"the Cues' parse passed the reference's deadline after {points} cue points")
            if data + length > end:
                raise Malformed(f"an element of {length} bytes at byte {data} runs past {what}")
            yield eid, data, length
    for pid, pdata, psize in inside(start, start + size, "the Cues element"):
        if pid != ID_CUE_POINT:
            continue
        points += 1
        if points > MAX_CUE_POINTS:
            raise Malformed(f"the Cues hold more than {MAX_CUE_POINTS} cue points")
        when, tracks = None, []
        for k, d, z in inside(pdata, pdata + psize, "its cue point"):
            if k == ID_CUE_TIME:
                when = _uint(blob, d, z)
            elif k == ID_CUE_POS:
                for kk, dd, zz in inside(d, d + z, "its cue point's position"):
                    if kk == ID_CUE_TRACK:
                        tracks.append(_uint(blob, dd, zz))
        if when is None:
            continue
        for tr in tracks:
            per.setdefault(tr, set()).add(round(when * scale / 1e9, 3))
    return {tr: sorted(v) for tr, v in per.items()}


def text_tracks(tracks: list[dict]) -> list[dict]:
    """The tracks a reference may come from: subtitle tracks in a text codec, never a forced or signs one."""
    named = [{**t, "title": t.get("name"), "forced": t.get("forced")} for t in tracks]
    return [t for t in named if t.get("type") == TYPE_SUBTITLE and str(t.get("codec") or "").upper() in TEXT_CODECS
            and not core.signs_track(t, named)]


def pick(tracks: list[dict], cues: dict[int, list[float]], order: tuple = ()) -> tuple[dict | None, list[float], str]:
    """The reference track and its cue starts, as `extsubs.reference_from_releases` picks one: text tracks in
    `order`'s language order, the first two, the one with the most cue points. `(None, [], why)` when none has
    `MIN_CUES` of them."""
    usable = text_tracks(tracks)
    if not usable:
        kinds = sorted({str(t.get("codec")) for t in tracks if t.get("type") == TYPE_SUBTITLE})
        return None, [], ("no subtitle track" if not kinds else f"no text subtitle track (only {', '.join(kinds)})")

    def rank(t):
        lang = core.track_language(t)
        return order.index(lang) if lang in order else len(order)
    usable.sort(key=rank)
    best, best_cues = None, []
    for t in usable[:2]:
        times = cues.get(t["number"]) or []
        if len(times) > len(best_cues):
            best, best_cues = t, times
    if best is None or len(best_cues) < MIN_CUES:
        return None, [], (f"the Cues index {len(best_cues)} cue points of the text track (need {MIN_CUES}): the "
                          f"muxer did not index its subtitle blocks")
    return best, best_cues, ""


def moviehash(size: int, head: bytes, tail: bytes) -> str | None:
    """OpenSubtitles' hash: the size plus the 64-bit little-endian words of the first and last 64 KiB, mod 2**64
    (subliminal `refiners/hash.py`, checked against it on two files). None when the reads are short."""
    if size < 2 * 65536 or len(head) < 65536 or len(tail) < 65536:
        return None
    h = size
    for blob in (head[:65536], tail[-65536:]):
        for (v,) in struct.iter_unpack("<q", blob):
            h = (h + v) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


class ReadFailed(Exception):
    """A range read that did not give the bytes asked for; the message says why (never the link)."""


def read_range(url: str, start: int, length: int, timeout: float) -> tuple[bytes, int | None]:
    """`length` bytes from `start` (a `Range` request, answered 206) and the file's total size from `Content-Range`.
    `timeout` is the read's whole wall-clock budget, not one socket operation's: the body is read a socket read at a
    time (`read1`), the clock checked between them and the socket's own timeout shrunk to the time left, so a host that
    answers 206 and then drips bytes ends the read on time. The body is capped at `length` while reading. No redirect
    is followed (`oma_no_redirect`): the link is the one the player opened, the address `providers.range_check` ended
    at, and it may carry the account key. The host must resolve to a public address and the connection goes to that
    address (`oma_public`, `core._connect_public`). urllib verifies the certificate. Raises ReadFailed."""
    if timeout <= 0:
        raise ReadFailed("the reference's deadline has passed")
    deadline = time.monotonic() + timeout
    req = urllib.request.Request(url, headers={"User-Agent": core.USER_AGENT,
                                               "Range": f"bytes={start}-{start + length - 1}"})
    req.oma_cap, req.oma_no_redirect, req.oma_public = length, True, True
    try:
        with core.guarded_urlopen()(req, timeout=timeout) as resp:
            if resp.status != 206:
                raise ReadFailed(f"answered {resp.status}, not 206: the host ignores Range")
            declared = str(resp.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > length:
                raise ReadFailed(f"TooLarge: {declared} bytes declared for {length} asked")
            sock = getattr(getattr(resp.fp, "raw", None), "_sock", None)
            want = int(declared) if declared.isdigit() else length + 1      # past `length` only to see it is too long
            body = bytearray()
            while len(body) < want:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ReadFailed(f"the read passed its {timeout:.1f} s after {len(body)} of {length} bytes")
                if sock is not None:
                    try:
                        sock.settimeout(left)
                    except OSError:                     # http.client closed it: the answer is complete
                        sock = None
                try:
                    chunk = resp.read1(min(READ_CHUNK, want - len(body)))
                except TimeoutError:
                    raise ReadFailed(f"the read passed its {timeout:.1f} s after {len(body)} of {length} bytes") \
                        from None
                if not chunk:
                    break
                body += chunk
            if len(body) > length:
                raise ReadFailed(f"TooLarge: more than the {length} bytes asked")
            if declared.isdigit() and len(body) < int(declared):
                raise ReadFailed(f"the answer ended after {len(body)} of {declared} bytes")
            total = str(resp.headers.get("Content-Range") or "").rpartition("/")[2]
    except ReadFailed:
        raise
    except urllib.error.HTTPError as exc:
        raise ReadFailed(f"answered {exc.code}") from None
    except Exception as exc:                            # noqa: BLE001 - redirects refused, URLError, timeouts: no read
        errors = core._http_errors()
        if isinstance(exc, (errors.RedirectRefused, errors.TooLarge, errors.NotPublic)):
            # Their text names an origin (scheme, host, port), a host's addresses or a byte count, never a path.
            raise ReadFailed(f"{type(exc).__name__}: {exc}"[:200]) from None
        # Any other error's text may quote the link (`http.client.InvalidURL` quotes its path and query, and a key can
        # sit in a path segment): its type only.
        raise ReadFailed(f"{type(exc).__name__} (its text is not logged: it may quote the stream link)") from None
    return bytes(body), int(total) if total.isdigit() else None


def reference(log: Log, url: str, *, size: int | None = None, order: tuple = (), reader=None) -> dict:
    """The played file's own text track's cue starts, and its moviehash. Never raises.

    Returns `{cues: [...] or None, reason, track, bytes, ms, reads, size, moviehash}`; one `extsubs.reference stream`
    line says what was read and why there is or is not a reference. `reader(url, start, length, timeout)` is
    `read_range` (tests give their own)."""
    t0 = time.monotonic()
    reader = reader or read_range
    out = {"cues": None, "reason": "", "track": None, "bytes": 0, "ms": 0, "reads": 0, "size": size,
           "moviehash": None, "cues_at": None}

    def left() -> float:
        return min(READ_TIMEOUT_S, DEADLINE_S - (time.monotonic() - t0))

    def read(which: str, start: int, length: int) -> bytes:
        timeout = left()
        if timeout <= 0:
            raise ReadFailed(f"the reference's {DEADLINE_S:g} s deadline passed before the {which} read")
        try:
            blob, total = reader(url, start, length, timeout)
        except ReadFailed as exc:
            raise ReadFailed(f"the {which} read: {exc}") from None
        out["reads"] += 1
        out["bytes"] += len(blob)
        if total and not out["size"]:
            out["size"] = total
        return blob

    head = tail = b""
    try:
        refused = core.public_https_refusal(url)
        if refused:
            raise ReadFailed(f"the stream link is not https to a public host ({refused})")
        head = read("head", 0, HEAD_BYTES)
        if not out["size"]:
            raise ReadFailed("the head read named no file size")
        file_size = out["size"]
        tail_at = max(0, file_size - TAIL_BYTES)
        tail = read("tail", tail_at, file_size - tail_at)
        out["moviehash"] = moviehash(file_size, head, tail)
        info = parse_head(head)
        out["cues_at"] = info["cues_at"]
        if info["cues_at"] is None:
            raise Malformed("the head's SeekHead names no Cues element")
        if info["cues_at"] >= file_size:
            raise Malformed(f"the SeekHead's Cues position {info['cues_at']} is past the file's {file_size} bytes")
        if info["cues_at"] >= tail_at:
            blob = tail[info["cues_at"] - tail_at:]
        else:
            blob = read("Cues", info["cues_at"], min(MAX_CUES_BYTES, file_size - info["cues_at"]))
        per = parse_cues(blob, info["scale"], deadline=t0 + DEADLINE_S)
        track, cues, why = pick(info["tracks"], per, order)
        if track is None:
            out["reason"] = why
        else:
            out.update(cues=cues, track={k: track.get(k) for k in ("number", "codec", "lang", "name")})
    except (ReadFailed, Malformed) as exc:
        out["reason"] = str(exc)
    except Exception as exc:                            # noqa: BLE001 - the docstring's "never raises"
        out["reason"] = f"{type(exc).__name__}: {exc}"[:200]
    out["ms"] = round((time.monotonic() - t0) * 1000)
    emit = log.info if out["cues"] else log.warn
    emit("extsubs.reference", "stream", result="PASS" if out["cues"] else "EMPTY", cues=len(out["cues"] or []),
         track=out["track"], bytes=out["bytes"], reads=out["reads"], ms=out["ms"], size=out["size"],
         cues_at=out["cues_at"], moviehash=bool(out["moviehash"]), reason=out["reason"] or None,
         suggest=None if out["cues"] else "no timing reference from the file: files found by name are offered, "
                                           "not turned on")
    return out
