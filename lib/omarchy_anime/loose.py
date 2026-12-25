"""A show no list holds: releases the viewer found by their own words, played under a **loose id**.

The id is in `core.LOOSE_BASE <= id < core.LOOSE_END` and stands for one set of words. Its record is one private file,
`CACHE_DIR/loose/<id>.json` (mode 0o600, like every cache file): the words as typed, the normalized words that are its
identity (`key`), the title shown, when it was made, each listed pack's ordered episode files (`packs`), the pack
last played (`played`), and per pack the show a gate-passed subtitle file named (`identities`: its IMDb id, for the
pictures; `keep_identity`). Nothing in it leaves the computer, except that IMDb id, asked of TVmaze (`tvmaze.py`).

**The same words** are the same after Unicode NFKC, case folding and runs of whitespace read as one space, with the
ends trimmed: "Lumen", " lumen " and "LUMEN" are one show; "Lumen:" and "Lumen S1" are others. The id is
`LOOSE_BASE + sha256(key) mod the band's size`; a different key already holding that id (a collision, about one in
147 million per pair) moves the new key to the next free id, probed in order and wrapping in the band, so two word sets
never share a record. A record is claimed with `O_EXCL`, so two processes making the same words' record cannot both
write a different one.

**An episode** of a pack is its position `n` (1-based) in `ordered_files`: the pack's video files that a pack's file
pick reads (`score.VIDEO_EXT`, not `score._EXTRA_FILE`'s extras), ordered by the season a code states (`S02E05`: 2;
no code: 0), then the lowest episode number the name states (`score.episode_reading`, none last), then the name.
Stored per pack once known (`packs`), so `n` means the same file on every later run.

**The next episode** of file `n` is file n+1 of the same pack (`next_of`), the one rule now-playing and the tick
read."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import time
import unicodedata
from pathlib import Path

from .core import (CACHE_DIR, LOOSE_BASE, LOOSE_END, Log, StageError, cached_json, flocked, is_loose, private_temp,
                   write_cache)
# The extras rule a pack's file pick reads (`pick_episode_file`'s `read_files`), read here by its own name: score has no
# public helper for it, and a second copy of the pattern could drift from the pick's.
from .score import _EXTRA_FILE, VIDEO_EXT, episode_reading

LOOSE_DIR = CACHE_DIR / "loose"
BAND = LOOSE_END - LOOSE_BASE
# Typed words longer than this are refused: a show's name, not a paste (the shell's search field caps its own text).
WORDS_MAX = 200
# Ids probed past a taken one before giving up (a full band would need 147 million records).
PROBE_MAX = 64
# Files listed per pack at most (the longest recorded pack holds about 1 200).
FILES_MAX = 2000


def normalize(words) -> str:
    """The identity of the viewer's words: NFKC, case-folded, whitespace runs as one space, trimmed."""
    text = unicodedata.normalize("NFKC", str(words or ""))
    return re.sub(r"\s+", " ", text.casefold()).strip()


def shown_words(words) -> str:
    """The words as the viewer typed them, whitespace runs as one space: the title a loose show is shown under."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(words or ""))).strip()


def first_id(key: str) -> int:
    """Where the key's probe starts: a stable hash of it in the band (never Python's `hash`, salted per process)."""
    return LOOSE_BASE + int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big") % BAND


def path(media_id) -> Path:
    """The record's file: `LOOSE_DIR/<id>.json`."""
    return LOOSE_DIR / f"{int(media_id)}.json"


def lock_path(media_id) -> Path:
    """The record's lock file, held around every read-modify-write of it (`update`)."""
    return LOOSE_DIR / f"{int(media_id)}.lock"


def load(media_id) -> dict | None:
    """The record of a loose id, or None (not loose, no record, or not a record of this id)."""
    if not is_loose(media_id):
        return None
    data = cached_json(path(media_id), None)
    if not isinstance(data, dict) or data.get("id") != int(media_id) or not isinstance(data.get("key"), str):
        return None
    return data


def save(record: dict) -> None:
    """Write the whole record atomically (`write_cache`). Callers change a record through `update`, which holds its
    lock and reads it fresh first, so a write made meanwhile by another process is not lost."""
    record["updated"] = time.time()
    write_cache(path(record["id"]), record)


def update(media_id, log: Log, what: str, change) -> dict | None:
    """Read-modify-write one record under its lock (`core.flocked`, as pins and searches do): the record is read
    fresh, `change(record)` edits it and says whether it changed, and a changed one is written atomically and read back.
    One `loose write` line names `what` changed. None when there is no record."""
    with flocked(lock_path(media_id), log, "loose", "the loose record's"):
        record = load(media_id)
        if record is None:
            return None
        if not change(record):
            return record
        save(record)
        back = load(media_id)
    ok = back is not None and back.get("updated") == record.get("updated")
    log.emit("info" if ok else "warn", "loose", "write", result="PASS" if ok else "FAIL", id=int(media_id), what=what,
             played=record.get("played"), packs=len(record.get("packs") or {}),
             suggest="" if ok else "the record did not read back as written; the next list or play writes it again")
    return back if ok else record


# `os.link`'s refusals that mean "no hard links here", not "the file is there": a security policy (SELinux)
# answers EACCES; a filesystem without links EPERM or ENOTSUP.
_NO_LINKS = (errno.EACCES, errno.EPERM, errno.ENOTSUP)
_said_no_links: list = []                # the fallback's one WARN per process


def _claim(p: Path, record: dict, log: Log | None = None) -> bool:
    """Create `p` holding the whole `record` only if no file is there: written to a private temp file, then
    hard-linked to `p`, which fails when `p` exists. So a reader never sees a claimed file still empty (two processes
    making the same words' record at once agree on one id). False when one is there. Where hard links are refused
    (a security policy, a filesystem without them) the claim is made under the record's lock: a file there is another
    claim, else the complete temp file is moved into place."""
    fd, tmp = private_temp(p)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False)
        try:
            os.link(tmp, p)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in _NO_LINKS:
                raise
            if log is not None and not _said_no_links:
                _said_no_links.append(True)
                log.warn("loose", "claim", result="FALLBACK", error=f"{type(exc).__name__}: {exc.strerror}",
                         reason="hard links are refused here (a security policy or the filesystem): the record is "
                                "claimed under its lock instead", suggest="")
            with flocked(lock_path(int(record["id"])), log or Log("loose-claim"), "loose", "the loose record's"):
                if os.path.lexists(p):
                    return False
                os.replace(tmp, p)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def allocate(words, log: Log) -> dict:
    """The record of these words: the one already made, else a new one at the first free id of the key's probe.
    Logged once (`loose allocate`): the key's first id, the id taken, how many ids were probed and why."""
    title = shown_words(words)
    key = normalize(words)
    if not key:
        raise StageError("loose.words", "Type the name of the show to search for.", "type a few words of its name")
    if len(key) > WORDS_MAX:
        raise StageError("loose.words", f"That is too long to search for (over {WORDS_MAX} characters).",
                         "type the show's name only")
    start = first_id(key)
    taken = []
    for step in range(PROBE_MAX):
        media_id = LOOSE_BASE + (start - LOOSE_BASE + step) % BAND
        p = path(media_id)
        now = time.time()
        fresh = {"id": media_id, "key": key, "words": title, "title": title, "created": now, "updated": now,
                 "packs": {}, "played": None}
        if _claim(p, fresh, log):
            log.info("loose", "allocate", result="PASS", id=media_id, first_id=start, probed=step + 1, new=True,
                     collisions=taken, reason="a new record for these words" + (
                         f": {len(taken)} id(s) before it belong to other words" if taken else ""))
            return fresh
        held = load(media_id)
        if held is not None and held.get("key") == key:
            log.info("loose", "allocate", result="PASS", id=media_id, first_id=start, probed=step + 1, new=False,
                     collisions=taken, reason="these words already have a record")
            return held
        # Other words (a collision), or a file that is not a record of this id: never shared, never overwritten.
        taken.append(media_id)
    log.warn("loose", "allocate", result="FAIL", first_id=start, probed=PROBE_MAX, collisions=len(taken),
             suggest=f"{PROBE_MAX} ids in a row are taken in {LOOSE_DIR}; remove old records there")
    raise StageError("loose.allocate", "This search could not be kept on this computer.",
                     f"{PROBE_MAX} ids in a row are taken; remove old records in {LOOSE_DIR}")


def played_index_path() -> Path:
    """The ids of the records a file of has loaded in the player (`{"v": 1, "ids": [...]}`): Continue Watching reads
    only these records, not every search ever made (a search's record is kept for good)."""
    return LOOSE_DIR / "played.json"


def note_played(media_id, log: Log) -> None:
    """Add a record to the played index (`played_index_path`), under its lock; read back. One `loose played-index` line
    when it changed or failed. A record the index misses is found again by the next rebuild (`played_ids`)."""
    path = played_index_path()
    with flocked(LOOSE_DIR / "played.lock", log, "loose", "the played index's"):
        held = cached_json(path, None)
        ids = list(held["ids"]) if isinstance(held, dict) and isinstance(held.get("ids"), list) else None
        if ids is None:
            # No index yet: the rebuild (`played_ids`) runs under this lock and reads every record, this one's `last`
            # included (written before this call), so leaving it out here loses nothing.
            return
        if int(media_id) in ids:
            return
        write_cache(path, {"v": 1, "ids": sorted(ids + [int(media_id)])})
        back = cached_json(path, None)
    ok = isinstance(back, dict) and int(media_id) in (back.get("ids") or [])
    log.emit("info" if ok else "warn", "loose", "played-index", result="PASS" if ok else "FAIL", id=int(media_id),
             count=len(ids) + 1, suggest="" if ok else f"remove {path} so the next Continue Watching read rebuilds it")


def played_ids(log: Log) -> tuple[list[int], str]:
    """The played index's ids and how they were had: "index", or "rebuilt" when the file was missing or unreadable
    (every record is read once and the index written: an install from before it, or a lost file). Never raises.

    The rebuild holds the index's lock from its re-read to its write, as `note_played` does, so a play in another
    process either wrote its `last` before the scan (the scan sees it) or adds itself once the index exists."""
    path = played_index_path()
    held = cached_json(path, None)
    if isinstance(held, dict) and isinstance(held.get("ids"), list):
        return [int(i) for i in held["ids"] if is_loose(i)], "index"
    ids, names, how = [], [], "rebuilt"
    try:
        with flocked(LOOSE_DIR / "played.lock", log, "loose", "the played index's"):
            held = cached_json(path, None)          # another process may have built it while this one waited
            if isinstance(held, dict) and isinstance(held.get("ids"), list):
                return [int(i) for i in held["ids"] if is_loose(i)], "index"
            try:
                names = sorted(p.stem for p in LOOSE_DIR.glob("*.json") if p.stem.isdigit())
            except OSError:
                names = []
            for stem in names:
                record = load(int(stem))
                if record is not None and isinstance(record.get("last"), dict):
                    ids.append(int(stem))
            write_cache(path, {"v": 1, "ids": ids})
        log.info("loose", "played-index", result="REBUILT", count=len(ids), records=len(names),
                 reason="no readable index: every record was read once and the index written")
    except OSError as exc:
        log.warn("loose", "played-index", result="FAIL", error=str(exc), count=len(ids),
                 suggest="the index could not be written; the next read rebuilds it again")
    return ids, how


def take_off(media_id, log: Log) -> dict | None:
    """"Take off this list": the record's `off` is now, so Continue Watching leaves it out until a file of it loads
    again (`last.at` later than `off`). The record, its packs, marks and resume positions stay. None when there is no
    record."""
    def off(r: dict) -> bool:
        r["off"] = time.time()
        return True
    return update(media_id, log, "off", off)


def identity_of(record: dict | None, info_hash) -> dict | None:
    """The show a pack's verified subtitle file named (`keep_identity`), when one is kept and not in conflict; None
    otherwise. Per pack, never per record: one set of typed words can have played packs of two shows."""
    ids = (record or {}).get("identities") if isinstance(record, dict) else None
    held = ids.get(str(info_hash or "").lower()) if isinstance(ids, dict) else None
    return held if isinstance(held, dict) and held.get("state") == "ok" else None


def keep_identity(media_id, info_hash, found: dict | None, log: Log) -> dict | None:
    """Keep on the record the show a gate-passed file of this pack named (`extsubs.verified_identity`), under the
    record's lock (a second play or the prefetch may write it meanwhile). One `loose.identity` line: KEPT (the first),
    SAME (the same IMDb id again: nothing written), CONFLICT (another id than the one kept, or two in one play: the
    pack's identity becomes a conflict, which is kept for good, so its picture goes and never comes back from either
    id), SKIP (nothing passed or named an id: nothing written). Kept in `identities[<hash>]`, beside `packs` (which
    `remember_pack` replaces whole). Returns the pack's identity entry as written, or None."""
    h = str(info_hash or "").lower()
    if not found or not h:
        log.info("loose.identity", "keep", result="SKIP", id=int(media_id), info_hash=h or None,
                 reason="no file of this play passed the by-name gate with an IMDb id" if h else "no pack is named")
        return None
    said: dict = {}

    def change(record: dict) -> bool:
        if not isinstance(record.get("identities"), dict):
            record["identities"] = {}                   # a damaged map is replaced, never a reason to fail the play
        ids = record["identities"]
        held = ids.get(h) if isinstance(ids.get(h), dict) else None
        now = time.time()
        if found.get("state") == "conflict" or (held and held.get("state") == "conflict") or \
                (held and held.get("imdb") != found.get("imdb")):
            imdbs = sorted({*(held or {}).get("imdbs", []), *([held["imdb"]] if held and held.get("imdb") else []),
                            *found.get("imdbs", []), *([found["imdb"]] if found.get("imdb") else [])})
            changed = not held or held.get("state") != "conflict" or held.get("imdbs") != imdbs
            ids[h] = {"state": "conflict", "imdbs": imdbs, "at": now if changed else held.get("at")}
            said.update(result="CONFLICT", imdbs=imdbs, was=(held or {}).get("imdb"))
            return changed
        if held:
            said.update(result="SAME", imdb=held["imdb"])
            return False
        ids[h] = {**{k: found.get(k) for k in ("state", "imdb", "tmdb", "type", "kind", "title", "service",
                                                "file_id", "rule", "name")}, "at": now}
        said.update(result="KEPT", imdb=found["imdb"])
        return True

    record = update(media_id, log, "identity", change)
    if record is None:
        log.warn("loose.identity", "keep", result="FAIL", id=int(media_id), info_hash=h,
                 suggest="the loose record is gone; nothing is kept")
        return None
    entry = (record.get("identities") or {}).get(h)
    tag = {k: found.get(k) for k in ("service", "file_id", "rule", "kind", "title")}
    if said.get("result") == "CONFLICT":
        log.warn("loose.identity", "keep", result="CONFLICT", id=int(media_id), info_hash=h, imdbs=said["imdbs"],
                 kept_before=said.get("was"), file=tag,
                 reason="verified files of this pack name different shows: no picture is shown for it, now or later",
                 suggest="compare the shows' IMDb pages; the pack plays as before, only without a picture")
    else:
        log.info("loose.identity", "keep", result=said.get("result"), id=int(media_id), info_hash=h,
                 imdb=said.get("imdb"), file=tag,
                 reason="the first verified file of this pack names its show" if said.get("result") == "KEPT" else
                        "a verified file names the show already kept")
    return entry


def ordered_files(files: list[dict], log: Log | None = None, about: dict | None = None) -> list[dict]:
    """A pack's episodes in their order: `[{n, name, size, episode}]` (see the module docstring). `episode` is the
    number the name states (None when it states none). When the extras rule leaves no video file (a film whose own
    name says `Movie`), every video file is listed, and said."""
    video = []
    for f in (files or [])[:FILES_MAX]:
        name = str(f.get("name") or f.get("path") or f.get("filename") or f.get("short_name") or "")
        base = name.rsplit("/", 1)[-1]
        if base.lower().endswith(VIDEO_EXT):
            video.append((name, base.rsplit(".", 1)[0], f.get("size")))
    kept = [v for v in video if not _EXTRA_FILE.search(v[1])]
    extras_rule = True
    if video and not kept:
        kept, extras_rule = video, False
    rows = []
    for name, stem, size in kept:
        reading = episode_reading(stem)
        seasons = [s for s, _ in reading.codes if s is not None]
        number = min(reading.numbers) if reading.numbers else None
        # The file's own name, not its folder, breaks a tie: the same pack listed with its folder (TorBox) or without
        # (an add-on's list) is ordered alike.
        rows.append(((min(seasons) if seasons else 0, number if number is not None else 10 ** 9,
                      name.rsplit("/", 1)[-1], name),
                     {"name": name, "size": size, "episode": number}))
    rows.sort(key=lambda r: r[0])
    out = [{"n": i, **row} for i, (_, row) in enumerate(rows, 1)]
    if log is not None:
        log.info("loose", "episodes", result="PASS" if out else "EMPTY", **(about or {}), files=len(files or []),
                 video=len(video), listed=len(out), extras=len(video) - len(kept), extras_rule=extras_rule,
                 cut=max(0, len(files or []) - FILES_MAX),
                 reason="video files, extras left out, ordered by season code, episode number, name" if extras_rule
                 else "every video file reads as an extra (a film's own name): all of them are listed")
    return out


def remember_pack(record: dict, info_hash: str, title: str, episodes: list[dict], source: str = "provider") -> bool:
    """Keep a pack's order, made from a **complete** file list only (the caller's test): the first one known, and the
    provider's (TorBox has the torrent: `source` "provider") in place of an add-on's (`source` "indexer"). The order's
    key ignores folders (`ordered_files`), so the same files give the same N either way. A provider's order is never
    replaced (the same infohash is the same files). True when the record changed."""
    h = str(info_hash or "").lower()
    packs = record.setdefault("packs", {})
    held = packs.get(h) or {}
    if not h or not episodes or (held.get("episodes") and (held.get("source", "provider") == "provider"
                                                            or source != "provider")):
        return False
    packs[h] = {"title": title, "episodes": episodes, "at": time.time(), "source": source}
    return True


def find_file(files: list[dict], name: str) -> tuple[int, dict] | None:
    """`(index, file)` of the stored episode file `name` in a provider's or an add-on's list: by its whole path, by a
    path that ends with it or that it ends with (one list names the pack's folder, the other not), else by its own name
    when exactly one file has it. None otherwise."""
    base = name.rsplit("/", 1)[-1]

    def full(f):
        return str(f.get("name") or f.get("path") or "")
    for test in (lambda f: full(f) == name,
                 lambda f: full(f).endswith("/" + name) or name.endswith("/" + full(f)),
                 lambda f: full(f).rsplit("/", 1)[-1] == base):
        hits = [(i, f) for i, f in enumerate(files or []) if full(f) and test(f)]
        if len(hits) == 1:
            return hits[0]
    return None


def episode_of(record: dict, info_hash: str, n: int) -> dict | None:
    """File `n` of the pack, from the stored order; None when the order is not known."""
    eps = ((record.get("packs") or {}).get(str(info_hash or "").lower()) or {}).get("episodes") or []
    return eps[n - 1] if 0 < n <= len(eps) else None


def episode_count(record: dict, info_hash: str) -> int | None:
    """How many episode files the pack's stored order holds; None when it is not known."""
    eps = ((record.get("packs") or {}).get(str(info_hash or "").lower()) or {}).get("episodes")
    return len(eps) if eps else None



def next_of(record: dict, info_hash: str, n: int) -> dict:
    """The episode after file `n` of this pack: now-playing's and the tick's `next` (what auto-next plays), by one rule.
    (The menu's ▶ and the Continue Watching row are the episode the viewer is on: `cli.loose_next_episode`.) `{episode,
    aired, airsAt, rewatch, release}` in now-playing's shape (`anilist.next_episode`), plus the pack's hash, which every
    play of it carries (`--release`): n+1 of the same pack's stored order, aired (the file is in the pack); none after
    its last file, and none while no order is stored (a pack TorBox has not listed yet: the next file is unknown, never
    guessed). `why` says which, for the log."""
    h = str(info_hash or "").lower()
    count = episode_count(record or {}, h) if h else None
    out = {"episode": None, "aired": False, "airsAt": None, "rewatch": None, "release": h or None}
    if not h:
        return {**out, "why": "nothing names the pack on screen: no next episode is guessed"}
    if count is None:
        return {**out, "why": "the pack's episode order is not known yet: no next episode is guessed"}
    if int(n) >= count:
        return {**out, "why": f"episode {int(n)} is the pack's last ({count})"}
    return {**out, "episode": int(n) + 1, "aired": True, "why": f"file {int(n) + 1} of the pack's {count}"}


_SEPARATORS = " ._-[]()"


def distinct_names(stems: list[str]) -> list[str]:
    """Each file's own name less what every file of the pack shares at its start and its end, cut at a separator
    (`_SEPARATORS`), so a menu row cut to the panel's width still shows what tells the files apart: "S01E03" of
    `Lantern.Hollow.S01E03.2021.1080p.WEB-QUILL`. A name the cut would empty, or a pack of one file, keeps its
    whole name. No two titles are equal: a bracket trim that would make two equal is not made, and names still equal
    come back whole."""
    if len(stems) < 2:
        return list(stems)
    head = os.path.commonprefix(stems)
    tail = os.path.commonprefix([s[::-1] for s in stems])[::-1]
    cut = max((head.rfind(c) for c in _SEPARATORS), default=-1) + 1      # just past the shared start's last separator
    end = min((i for i in (tail.find(c) for c in _SEPARATORS) if i >= 0), default=len(tail))
    keep_tail = len(tail) - end                                             # the shared end from its first separator
    mids = [s[cut:len(s) - keep_tail] if keep_tail else s[cut:] for s in stems]
    for trim in (_trim_unbalanced, lambda m: m):
        out = [m if m.strip(_SEPARATORS) else s for m, s in zip(map(trim, mids), stems)]
        if len(set(out)) == len(out):
            return out                  # the trim, unless it makes two rows equal; then the untrimmed parts
    return list(stems)                  # files of one name (two folders): whole names; the caller adds the folder


def _trim_unbalanced(text: str) -> str:
    """A bracket the cut left open loses itself and what follows it ("01 (1080p) [ABCD1234" → "01 (1080p)"); a closing
    bracket with no opening before it loses itself and what precedes it ("Arc] 01" → "01"). The ends lose spaces,
    dots, dashes and underscores."""
    for opening, closing in (("[", "]"), ("(", ")")):
        i = text.rfind(opening)
        if i >= 0 and closing not in text[i:]:
            text = text[:i]
        j = text.find(closing)
        if j >= 0 and opening not in text[:j]:
            text = text[j + 1:]
    return text.strip(" ._-")
