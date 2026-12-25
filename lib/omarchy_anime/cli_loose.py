"""The commands' part for a show found by the viewer's own words (`core.is_loose`): its play, release list, Continue
Watching row, pictures, player menu, subtitles by name, and the gate of the commands that need an AniList entry.

Kept apart from `cli.py`, which imports these names and calls them, so that each file stays under the 512 KiB the
marketplace's scanner reads. What belongs to `cli` (its helpers, and the clients a test
stands in for there) is read through the module at call time: the two import each other, `cli` first.
"""
from __future__ import annotations

import functools
import math
import random
import time
from pathlib import Path

from . import cli
from . import core
from . import covers
from . import extsubs
from . import loose as loosemod
from . import mkvcues
from . import player as playermod
from . import say as saymod
from . import searches
from . import subs as subsmod
from . import thumbs as thumbsmod
from . import tvmaze as tvmazemod
from .core import CACHE_DIR, LANGUAGE_TABLE, Http, Log, StageError, is_loose
from .mpv import Mpv

# What a loose show's play (`resolve_loose`) does without, each with what the viewer loses: logged once per resolve
# (`resolve.loose skip`), so a trace says why a step never ran.
LOOSE_SKIPPED = {
    "anizip": "no episode ids or episode titles: the file played is the pack's file n in the list's order",
    "titles": "no AniList titles, season, franchise or show test: the viewer chose the release",
    "pins": "no pin read or written: the show's record keeps the pack played",
    "prefetch": "the next episode is not downloaded ahead: a TorBox play adds the pack's whole torrent at once",
    "require": "subtitlePolicy=require does not refuse: a chosen release plays under prefer",
    "sideload": "no subtitles borrowed from other releases: with no show test they may be another show's",
    "subtitle_databases": "asked by name, in the background: a file found by name is turned on only when its cues "
                          "align with the played file's own track or OpenSubtitles matches the video's hash",
    "dubs": "no dub rule: the show's country of origin is unknown",
    "anilist": "no cover, episode titles or progress written: nothing is asked of AniList",
}


def loose_record(media_id) -> dict:
    """The loose show's record, or the viewer's refusal when this computer no longer has it."""
    record = loosemod.load(media_id)
    if record is None:
        raise StageError("loose.unknown", "This search is no longer known on this computer. Search for the show again.",
                         "search for it again from the Search tab", anilist_id=int(media_id))
    return record


def loose_unseeded(log: Log, torbox, rel: dict, pick: str, settings: dict) -> None:
    """A release nobody shares (0 seeders) plays only when TorBox says it has it. Anything else is refused before any
    add, which would start a download that never finishes: TorBox says it lacks it; TorBox could not be asked (its
    check failed); or it is not asked at all (no token, not a provider, or it refused the account recently). One
    `resolve.loose unseeded` line either way; a release with seeders (or an unknown count) passes with a SKIP line."""
    if rel.get("seeders") != 0:
        log.info("resolve.loose", "unseeded", result="SKIP", info_hash=pick, seeders=rel.get("seeders"),
                 reason="the release has seeders, or the index gave no count: the play's own rules decide")
        return
    cached, how = None, "not_asked"
    if torbox is None or cli.BlockGuard(log, settings).remembered("torbox") is not None:
        why = "TorBox is not asked in this play (no token, not one of the providers, or it refused the account)"
    else:
        try:
            cached = pick in torbox.check_cached([pick])
            how, why = "answered", "TorBox has it" if cached else "TorBox does not have it"
        except StageError as exc:
            how, why = "failed", f"TorBox's cache could not be read ({exc})"
    log.info("resolve.loose", "unseeded", result="PASS" if cached else "FAIL", info_hash=pick, seeders=0,
             cached=cached, asked=how, reason=f"nobody is sharing it; {why}")
    if cached:
        return
    if how == "failed":
        raise StageError("loose.unseeded", "Nobody is sharing this release, and TorBox could not be asked whether it "
                         "has it. Try again in a moment.", "play it again in a moment", info_hash=pick, asked=how)
    if how == "answered":
        raise StageError("loose.unseeded", "Nobody is sharing this release and TorBox does not have it, so it cannot "
                         "play. Choose another release.", "choose another release", info_hash=pick, asked=how)
    raise StageError("loose.unseeded", "Nobody is sharing this release, so it cannot play. Choose another release.",
                     "choose another release", info_hash=pick, asked=how)


def loose_pick_files(ranked: list[dict], log: Log, settings: dict, lang: str, rejected_sink: list | None = None, *,
                     record: dict, info_hash: str, n: int, dry_run: bool) -> list[dict]:
    """`resolve_ranked`'s file pick for a loose show: file `n` of the pack in its stored order (`loose.ordered_files`),
    found by name in the list this play has (`loose.find_file`: path, else its own name). A complete list known now
    orders the pack when no order is stored, and TorBox's list replaces an add-on's (`loose.remember_pack`); an
    add-on's partial list (its first names only) orders nothing. With no stored order and no complete list, the
    provider picks the file numbered `n` once it has the files, as for any pack."""
    cand = ranked[0]
    files = cand.get("files") or []
    complete = bool(files) and cand.get("files_complete", True) is not False
    source = "indexer" if cand.get("files_from") in ("indexer", "torrentinfo") else "provider"
    if complete:
        episodes = loosemod.ordered_files(files, log, {"info_hash": info_hash, "source": source})
        if loosemod.remember_pack(record, info_hash, cand.get("title") or "", episodes, source) and not dry_run:
            loosemod.update(record["id"], log, "pack order",
                            lambda r: loosemod.remember_pack(r, info_hash, cand.get("title") or "", episodes, source))
    stored = loosemod.episode_of(record, info_hash, n)

    def set_aside(why: str, **facts) -> list[dict]:
        log.warn("score.file_pick", "loose", result="FAIL", id=cand.get("id"), episode=n, **facts, suggest=why)
        cand["files_set_aside"] = []
        if rejected_sink is not None:
            rejected_sink.append(cand)
        return []
    if stored is None and complete:
        return set_aside("the pack has fewer episode files than this number; choose one from its list",
                         listed=loosemod.episode_count(record, info_hash))
    if stored is None:
        log.info("score.file_pick", "loose", result="SKIP", id=cand.get("id"), episode=n, files=len(files),
                 complete=complete, reason="the pack's whole file list is not known until the provider has it: it "
                                           f"picks the file numbered {n}, as for any pack")
        return cli.pick_pack_files(ranked, log, settings, lang, rejected_sink=rejected_sink)
    name = stored["name"]
    found = loosemod.find_file(files, name) if files else None
    if files and found is None and complete:
        return set_aside("the pack's files no longer hold the stored episode file; choose another release", file=name,
                         files=len(files))
    idx, f = found if found else (None, {})
    name = str(f.get("name") or name)        # the name in this list (a provider's carries the pack's folder)
    cand["file"] = {"id": f.get("id"), "name": name, "basename": name.rsplit("/", 1)[-1],
                    "size": f.get("size", stored.get("size")), "index": idx, "matched": "loose"}
    log.info("score.file_pick", "loose", result="PASS", id=cand.get("id"), episode=n, file=cand["file"]["basename"],
             number=stored.get("episode"), listed=loosemod.episode_count(record, info_hash), files_known=bool(files),
             order=((record.get("packs") or {}).get(info_hash) or {}).get("source", "provider"),
             reason=f"file {n} of the pack in its stored order")
    return [cand]


def loose_mark_chosen(log: Log, media_id, info_hash: str) -> dict | None:
    """`played`: the pack the viewer last chose to play, the default of a `play` with no `--release` (typed by hand, or
    the player's resume of a show it no longer has). Written by `resolve_loose` once the pick has passed the refusals
    and the provider loop takes it, so a refused pick leaves it as it was. A play that later waits for TorBox carries
    its own release (the hold, the ready notification, `player resume --release`): nothing reads this to guess it."""
    h = str(info_hash or "").lower()

    def chosen(r: dict) -> bool:
        if r.get("played") == h:
            return False
        r["played"] = h
        return True
    out = loosemod.update(media_id, log, "chosen", chosen)
    loose_drop_menu(log, media_id, h)
    return out


def loose_drop_menu(log: Log, media_id, info_hash: str) -> None:
    """The menu's file lists one pack: once a play settles on another (it passed the refusals), the file goes, so a
    menu opened while that play waits, fails or is held lists nothing rather than the pack loaded before; the play's
    load writes the new pack's (`refresh_loose_panel`). One `episodes drop` line when a file goes. Never raises."""
    h = str(info_hash or "").lower()
    try:
        held = playermod.read_episodes(media_id)
        if not isinstance(held, dict) or held.get("release") == h:
            return
        playermod.episodes_path(media_id).unlink(missing_ok=True)
        gone = not playermod.episodes_path(media_id).exists()
        log.emit("info" if gone else "warn", "episodes", "drop", result="PASS" if gone else "FAIL",
                 mediaId=int(media_id), loose=True, listed=held.get("release"), info_hash=h,
                 reason="a play settled on another pack: the menu never lists a pack that is not the one played",
                 suggest="" if gone else "the file could not be removed; the player's stamp still keeps it unlisted "
                                         "while a file of another pack is loaded")
    except Exception as exc:                   # noqa: BLE001 - the play goes on; the stamp check still holds
        log.warn("episodes", "drop", result="FAIL", mediaId=int(media_id), loose=True,
                 error=f"{type(exc).__name__}: {exc}", suggest="the menu may list the pack loaded before")


def loose_mark_played(log: Log, media_id, n: int, info_hash: str) -> dict | None:
    """`last`: the episode played last (`{hash, n}`), for the list's marks (`releases_loose`). Written by `play_stream`
    once the player has loaded the file, where a play records itself (now-playing): a play that failed or was refused
    before leaves it as it was. One `loose write` line."""
    h = str(info_hash or "").lower()

    def played(r: dict) -> bool:
        r["last"] = {"hash": h, "n": int(n), "at": time.time()}
        return True
    out = loosemod.update(media_id, log, "played", played)
    if out is not None:
        try:
            loosemod.note_played(media_id, log)    # Continue Watching reads only the records a play has loaded
        except Exception as exc:                   # noqa: BLE001 - the index is a speed-up; the play goes on
            # A full disk or an unreadable index: the next Continue Watching read rebuilds it from the records.
            try:
                loosemod.played_index_path().unlink(missing_ok=True)
            except OSError:
                pass
            log.warn("loose", "played-index", result="FAIL", id=int(media_id), error=f"{type(exc).__name__}: {exc}",
                     suggest="the index was removed: the next Continue Watching read rebuilds it from the records")
    return out


def ready_play_args(media_id, episode, info_hash) -> list[str]:
    """The ready notification's Play (`player resume`): for a loose show it names the release the play waited for, so
    a resume that has to start the play again plays that pack, never the record's default. A real id's is as before."""
    out = ["player", "resume", str(media_id), str(episode)]
    if is_loose(media_id) and info_hash:
        out += ["--release", str(info_hash).lower()]
    return out


def resolve_loose(args, log: Log, settings: dict, dry_run: bool, ranked_sink: list | None,
                  status: "playstate.PlayStatus | None", search: "searches.Search") -> dict:
    """A loose show's play (`core.is_loose`): file `args.episode` (its position in the pack's stored order) of the
    release picked (`--release`), else of the pack played last, through `resolve_ranked`, the provider loop every play
    shares. Nothing an AniList entry would give is read (`LOOSE_SKIPPED`); the list is never rewritten by a play."""
    record = loose_record(args.anilist_id)
    pick = search.pick or (str(record.get("played") or "").lower() or None)
    if pick is None:
        raise StageError("loose.release", "Choose a release of this show first.", "open its list of releases")
    how = "picked" if search.pick else "the pack played last"
    search.pick = pick                  # a failure marks this row of the show's list; the list itself is kept
    settings = {**settings, "subtitlePolicy": "prefer"}
    http = cli.Http(log, settings["httpTimeout"])
    say = status.stage if status is not None else (lambda *a, **k: None)
    t_all = time.monotonic()
    n = int(args.episode)
    log.info("resolve.loose", "skip", result="PASS", anilist=args.anilist_id, episode=n, title=record.get("title"),
             info_hash=pick, how=how, skipped=LOOSE_SKIPPED,
             reason="a show found by the viewer's own words has no AniList entry: these steps do not run")
    say("search", saymod.stage("search"))
    rel = searches.find_release(args.anilist_id, n, pick)
    log.info("play.release", "lookup", result="PASS" if rel else "FAIL", info_hash=pick, how="stored search",
             title=(rel or {}).get("title"), source=(rel or {}).get("source"),
             trackers=str((rel or {}).get("magnet") or (rel or {}).get("magnet_uri") or "").count("&tr="))
    if rel is None:
        raise StageError("release.gone", "The release you picked is no longer listed by any index.",
                         "choose another release", info_hash=pick)
    count = loosemod.episode_count(record, pick)
    if count is not None and n > count:
        raise StageError("loose.episode", f"This release has {count} episode{'s' if count != 1 else ''}; there is no "
                         f"episode {n}.", "choose an episode from its list", episodes=count)
    stored = loosemod.episode_of(record, pick, n)
    # The number the file's name states: what a provider picks by when the stored file cannot be handed over.
    number = (stored or {}).get("episode") or n
    torbox_client = getattr(args, "torbox_client", None)
    if torbox_client is None and cli.torbox_usable(settings):
        torbox_client = cli.TorBox(http, log, cli.read_token("torbox"))
    loose_unseeded(log, torbox_client, rel, pick, settings)
    say("rank", saymod.stage("rank"), releases=1)
    dropped: dict = {}
    ranked = cli.rank_candidates(http, log, [rel], settings, dropped_sink=dropped, episode=number, alt=[],
                             rejected_sink=[], keep_all=True, track_source=args.track_source)
    for cand in ranked:
        cand["episode"], cand["alt"], cand["entry"] = number, [], None
    if ranked_sink is not None:
        ranked_sink[:] = ranked[:1]         # no donors: nothing is side-loaded for a loose show
    if not dry_run:
        loose_mark_chosen(log, args.anilist_id, pick)          # past every refusal: the provider loop takes it now
    return cli.resolve_ranked(args, log, settings, dry_run, ranked_sink, status, search,
                          http=http, say=say, t_all=t_all, picked=pick,
                          keep_waiting=bool(getattr(args, "wait", False)), reused=None, ids={},
                          series_title=str(record.get("title") or ""), lang=settings["subtitleLanguage"], alt=[],
                          ranked=ranked, releases=[rel], donor_releases=[rel], dropped=dropped, sideload_info=None,
                          precheck_key=None, require_cover=lambda target: (None, 0), pin_dropped=False, movie=False,
                          single_episode=False, own_titles=(), torbox_client=torbox_client,
                          pick_files=functools.partial(loose_pick_files, record=record, info_hash=pick, n=n,
                                                       dry_run=dry_run))


def loose_empty_words(words: str, names: list[str]) -> dict:
    """What an empty loose list says, all of it true: nothing was found, and only anime releases are searched (every
    text search asks the anime category: Torznab's is 5070; the app is for anime, the release search is the way to an
    anime AniList does not list), naming the indexers asked. No stage names, no categories."""
    them = ", ".join(names) if names else "none"
    return {"headline": f"Nothing found for “{words}”.", "hint": f"Only anime releases are searched ({them})."}


def loose_playable(row: dict, cached: bool | None) -> tuple[str, bool, str]:
    """(status, playable, why) of one row of a loose list, as the play's own rules would treat it: TorBox's cache first
    (a cached release plays whatever its seeders say), then the seeders a play needs to start a download (a pack TorBox
    has not cached needs `PACK_MIN_SEEDERS`, as in `resolve_ranked`; a count the index did not give is unknown, and a
    pick of it is tried), else nobody is sharing it and nothing can fetch it (`loose_unseeded` refuses its play)."""
    seeders = row.get("seeders")
    if cached:
        return "cached", True, "TorBox has it: it plays now"
    if seeders is None:
        return "seeded", True, "the index gave no count of who shares it; TorBox downloads it first"
    if seeders <= 0:
        return "unseeded", False, ("nobody is sharing it and TorBox does not have it" if cached is False else
                                   "nobody is sharing it")
    if row.get("pack") and seeders < cli.PACK_MIN_SEEDERS:
        return "seeded", False, (f"only {seeders} sharing this pack and TorBox does not have it (a pack needs "
                                 f"{cli.PACK_MIN_SEEDERS})")
    return "seeded", True, f"{seeders} sharing it; TorBox downloads it first"


def loose_episode_marks(entry: dict | None, info_hash: str) -> dict:
    """What the resume store says of file n of this pack: `watched`, and `position` (seconds into it, when a play
    stopped part way). The store is keyed by the show and n, and n is a position in one pack, so an entry counts for
    this pack only when it was played from it (its `info_hash`) or names none (written before it kept one)."""
    entry = entry or {}
    mine = entry.get("info_hash") in (None, "", str(info_hash).lower())
    watched = bool(mine and entry.get("watched"))
    pos = float(entry.get("pos") or 0) if mine else 0.0
    return {"watched": watched, "position": round(pos, 1) if pos > 0 and not watched else None}


def loose_pack_marks(episodes: list[dict], info_hash: str, resume: dict[int, dict]) -> dict[int, dict]:
    """`{n: loose_episode_marks}` of every file of one pack's stored order, from the show's resume entries."""
    return {int(e["n"]): loose_episode_marks(resume.get(int(e["n"])), info_hash) for e in episodes}


def loose_progress(marks: dict[int, dict]) -> int:
    """The highest file of the pack watched (0 when none): the player menu's ▶ row and the Continue Watching row both
    name the one after it, as a normal show's list progress + 1 does."""
    return max((n for n, m in marks.items() if m["watched"]), default=0)


def loose_next_episode(count: int, marks: dict[int, dict], last_n: int | None) -> int | None:
    """The episode of one pack the viewer is on, by one rule for the Continue Watching row, the player menu's ▶ and
    the release list's episode step (`BrowseModel.looseNextEpisode`; `fixtures/loose_next_cases.json` holds them
    equal): the episode played last from this pack when it is beyond the pack's highest watched one and not watched
    (it stopped part way: it resumes), else the one after the highest watched (`loose_progress`); None when every file
    up to the last is watched. A rewatch of an earlier episode does not move it back; a skip ahead moves it on."""
    progress = loose_progress(marks)
    if last_n is not None and progress < int(last_n) <= count and not (marks.get(int(last_n)) or {}).get("watched"):
        return int(last_n)
    return progress + 1 if progress < count else None


def loose_last(record: dict) -> dict | None:
    """The pack and episode played last (`{hash, n}`), from the record, or None."""
    last = record.get("last") if isinstance(record.get("last"), dict) else None
    if not last or not last.get("hash") or not isinstance(last.get("n"), int):
        return None
    return {"hash": str(last["hash"]).lower(), "n": int(last["n"])}


TVMAZE_DIR = CACHE_DIR / "tvmaze"
# The warm's own bound for a show found by typed words: its pictures are never needed for a frame to render.
LOOSE_ART_BUDGET_S = 8.0
# The sizes the desktop draws a loose show's pictures at, asked of `tvmaze.cover_urls`/`backdrop_urls`: the row and the
# popout draw the cover at most 2x their own height, under TVmaze's `medium` poster (295 px high); the loading screen
# blurs the backdrop into 960x540, for which a 1280-wide picture is enough (a 3840-wide one is several times the bytes).
LOOSE_COVER_MIN_H = 295
# The loading screen's backdrop conversion for a loose play: one local ffmpeg run on a file already on disk (about
# 140 ms measured, `thumbs`); bounded like `loading_art`'s, whose whole art step has 1.5 s, so a stalled conversion
# never holds the play's start long.
LOOSE_LOADING_BACKDROP_S = 1.5
LOOSE_BACKDROP_MIN_W = 1280


def tvmaze_on() -> bool:
    """The `tvmazePictures` setting, off by default. The one switch for TVmaze: off, `loose_art_warm` asks it nothing
    and `loose_pack_art` gives no picture, one already on this computer included (it stays there, and is drawn again
    without a request once the setting is on). Settings that cannot be read are off."""
    try:
        return core.as_bool(cli.load_settings().get("tvmazePictures"), False) is True
    except Exception:                          # noqa: BLE001 - never a request, nor a lost row or play, for a bad file
        return False


def tvmaze_entry_path(imdb) -> Path:
    """The cached TVmaze answer for one IMDb id (`tvmaze.read`'s entry), shared by every pack that names it."""
    return cli.TVMAZE_DIR / f"{tvmazemod.imdb_tag(int(imdb))}.json"


def _have_picture(kind: str, url: str) -> str:
    """The local file of a TVmaze picture: the cover as `covers` keeps it, the backdrop as its blurred JPEG (kept by
    the picture's URL, `thumbs.url_blur_path`, never by the loose id: a pack that loses its identity draws nothing)."""
    if kind == "cover":
        return covers.have(url)
    p = thumbsmod.url_blur_path(url)
    try:
        return str(p) if p.stat().st_size > 0 else ""
    except OSError:
        return ""


def loose_pack_art(record: dict | None, info_hash, log: Log | None = None) -> dict:
    """The pictures of a loose show's pack, from disk only (no request): `{cover, backdrop, credit, pending, coverUrl,
    imdb}` (`tvmaze.pictures`), from the pack's kept identity (`loose.identity_of`) and the cached TVmaze entry. Empty
    for a pack with no identity, a conflict, a movie, or before the warm (`loose_art_warm`) has fetched them, and for
    every pack while the pictures are off in Settings (`tvmaze_on`; `pending` is false too: no warm is asked for). Never
    raises: a damaged record or entry gives no picture (one warn line when a `log` is given), never a lost row or
    play."""
    empty = {"cover": "", "coverUrl": "", "backdrop": "", "backdropUrl": "", "credit": "", "pending": False,
             "imdb": None}
    try:
        identity = loosemod.identity_of(record, info_hash)
        if identity is None or not tvmaze_on():
            return empty
        entry = None
        if tvmazemod.wants_art(identity):
            entry = cli.cached_json(tvmaze_entry_path(identity["imdb"]), None)
        out = tvmazemod.pictures(identity, entry, _have_picture, cover_min_height=LOOSE_COVER_MIN_H,
                                 backdrop_min_width=LOOSE_BACKDROP_MIN_W)
        out["imdb"] = (identity or {}).get("imdb")
        return out
    except Exception as exc:                   # noqa: BLE001 - a picture never costs a row or a play
        if log is not None:
            log.warn("loose.art", "read", result="FAIL", info_hash=str(info_hash or "")[:40] or None,
                     error=f"{type(exc).__name__}: {exc}"[:200],
                     suggest="no picture for this pack; the next warm writes the TVmaze answer again")
        return empty


# A TVmaze answer is deleted when no played record's verified show names its IMDb id any more, or when it is older
# than this (an answer still in use is rewritten at least every `tvmaze.OK_LIFE_S`, 30 days; one this old is not used).
TVMAZE_ENTRY_MAX_AGE_S = 90 * 86400
# A write's temp file (`tt….json.tmp.*`) older than this is one a killed warm left (a write takes milliseconds).
TVMAZE_TEMP_MAX_AGE_S = 3600


def tvmaze_prune(log: Log, named: set[int], now: float | None = None) -> dict:
    """Delete the cached TVmaze answers no kept identity names (`named`: the IMDb ids of the played records' packs)
    and those older than `TVMAZE_ENTRY_MAX_AGE_S`, and a write's temp file left by a warm killed mid-write (older than
    `TVMAZE_TEMP_MAX_AGE_S`). Never raises; one `loose.art prune` line when it deleted any."""
    now = time.time() if now is None else now
    out = {"kept": 0, "removed": 0, "unnamed": 0, "old": 0, "temp": 0}
    try:
        temps = list(cli.TVMAZE_DIR.glob("tt*.json.tmp.*"))
    except OSError:
        temps = []
    for p in temps:
        try:
            if now - p.stat().st_mtime > TVMAZE_TEMP_MAX_AGE_S:
                p.unlink()
                out["temp"] += 1
        except OSError:
            continue
    try:
        paths = sorted(cli.TVMAZE_DIR.glob("tt*.json"))
    except OSError:
        paths = []
    for p in paths:
        imdb = tvmazemod.imdb_number(p.stem)
        try:
            old = now - p.stat().st_mtime > TVMAZE_ENTRY_MAX_AGE_S
            if imdb in named and not old:
                out["kept"] += 1
                continue
            p.unlink()
            out["removed"] += 1
            out["old" if old else "unnamed"] += 1
        except OSError:
            continue
    if out["removed"] or out["temp"]:
        log.info("loose.art", "prune", result="PASS", **out, max_age_days=TVMAZE_ENTRY_MAX_AGE_S // 86400,
                 reason="TVmaze answers no played show found by name uses, or past their age, are deleted")
    return out


# The shortest attempt the TVmaze fetcher makes: a socket timeout under this is not a request worth sending.
TVMAZE_MIN_ATTEMPT_S = 0.5


def _tvmaze_get(http: Http, deadline: float | None = None):
    """`tvmaze.read`'s fetcher on the desktop: a GET through `Http` (a redirect followed only within api.tvmaze.com;
    https on a public host only), at most two attempts, made here so each answers to `deadline` (a `time.monotonic`
    value): an attempt's socket timeout is the viewer's `httpTimeout` or what is left, whichever is less (at least
    `TVMAZE_MIN_ATTEMPT_S`); a second attempt (after a 429, a 5xx, no answer) waits its `Retry-After` or 1.5 s, plus up
    to 0.5 s of jitter, and is made only when that wait and one attempt still fit. A 429 whose wait does not fit is
    answered as it came: `tvmaze.read` marks it rate-limited and the warm stops for now. One `tvmaze retry` line per
    decision."""
    def get(what: str, url: str, cap: int):
        result, error = None, None
        for attempt in (1, 2):
            left = math.inf if deadline is None else deadline - time.monotonic()
            timeout = max(TVMAZE_MIN_ATTEMPT_S, min(float(http.timeout), left))
            wait = None
            try:
                status, body, headers = http.request("tvmaze", "GET", url, retries=1, max_bytes=cap,
                                                     same_origin=True, public_only=True, expected=(404,),
                                                     timeout=timeout)
            except StageError as exc:
                # Sent again only when nothing arrived or the answer was lost (a GET: safe); never a refusal.
                if exc.data.get("reason") not in (None, "answer_lost"):
                    raise
                result, error = None, exc
            else:
                size = next((v for k, v in (headers or {}).items() if k.lower() == "content-length"), None)
                result, error = (status, body, int(size) if str(size or "").isdigit() else None), None
                if status not in (429, 500, 502, 503, 504):
                    return result
                after = next((str(v) for k, v in (headers or {}).items() if k.lower() == "retry-after"), "")
                wait = float(after) if after.isascii() and after.isdigit() else None
            if attempt == 2:
                break
            wait = (1.5 if wait is None else wait) + random.uniform(0, 0.5)
            left = math.inf if deadline is None else deadline - time.monotonic()
            if wait + TVMAZE_MIN_ATTEMPT_S > left:
                http.log.info("tvmaze", "retry", result="SKIP", url=url, attempt=attempt, wait_s=round(wait, 2),
                              left_s=round(left, 2), reason="no time left in this warm for another attempt")
                break
            http.log.info("tvmaze", "retry", result="RETRY", url=url, attempt=attempt, wait_s=round(wait, 2),
                          left_s=round(left, 2), reason=f"status {result[0]}" if result else "no answer")
            time.sleep(wait)
        if error is not None:
            raise error
        return result
    return get


def loose_art_warm(log: Log, http: Http, budget_s: float = LOOSE_ART_BUDGET_S) -> dict:
    """`covers warm`'s part for the shows found by typed words: for each one Continue Watching lists
    (`loose_watching_row`: played, its pack played last in progress, not taken off) whose pack has a kept identity of a
    show (`tvmaze.wants_art`), the TVmaze entry (asked only when the cached one
    is past its life), then its cover (`covers`, 512 KiB cap) and one backdrop (the first of its candidates that
    downloads under `thumbs.SHOW_ART_MAX_BYTES`, blurred to `thumbs.url_blur_path`). Off the play's path: only `covers
    warm` calls it. A 429 that survived the back-off stops the rest of this warm. Never raises. One `loose.art warm`
    line with the counts."""
    t0 = time.monotonic()
    deadline = t0 + max(0.5, float(budget_s))
    out = {"shows": 0, "asked": 0, "downloaded": 0, "skipped": 0, "stopped": None, "pruned": 0}
    try:
        ids, _how = loosemod.played_ids(log)
        get = _tvmaze_get(http, deadline)
        records = [(media_id, loosemod.load(media_id)) for media_id in ids]
        named = {tvmazemod.imdb_number(i.get("imdb")) for _, r in records if isinstance(r, dict)
                 for i in ((r.get("identities") if isinstance(r.get("identities"), dict) else {}) or {}).values()
                 if isinstance(i, dict) and i.get("state") == "ok"}
        out["pruned"] = tvmaze_prune(log, named - {None})["removed"]
        if not tvmaze_on():
            out["stopped"] = "off"
            log.info("loose.art", "warm", result="SKIP", **out,
                     reason="pictures from TVmaze are off in Settings (`tvmazePictures`): nothing is asked of it")
            return out
        table = playermod.read_resume_table()
        for media_id, record in records:
            # Only a show Continue Watching lists (its pack played last, in progress, not taken off): a finished or
            # taken-off show draws no picture, so nothing about it is asked; it is asked again once it is listed again.
            row = loose_watching_row(record, playermod.resume_entries(record["id"], table))[0] \
                if isinstance(record, dict) else None
            identity = loosemod.identity_of(record, row["next"]["release"]) if row else None
            if not tvmazemod.wants_art(identity):
                continue
            out["shows"] += 1
            if out["stopped"] or time.monotonic() >= deadline:
                out["skipped"] += 1
                out["stopped"] = out["stopped"] or "budget"
                continue
            path = tvmaze_entry_path(identity["imdb"])
            held = cli.cached_json(path, None)
            entry = tvmazemod.read(get, log, identity["imdb"], held=held)
            if entry is not held:
                out["asked"] += 1
                cli.write_cache(path, entry)
                if (cli.cached_json(path, None) or {}).get("at") != entry.get("at"):
                    log.warn("loose.art", "entry", result="FAIL", path=str(path),
                             suggest="the TVmaze answer did not read back as written; the next warm asks again")
            if entry.get("rate_limited") and entry is not held:
                out["stopped"] = "429"                  # answered 429 just now, after the back-off: ask no other show
                continue
            if entry.get("state") != "ok":
                continue
            left = max(0.1, deadline - time.monotonic())
            # `cover_urls`/`backdrop_urls` give only URLs on `tvmaze.IMAGE_HOSTS` (`tvmaze.url_ok`).
            for cover in tvmazemod.cover_urls(entry, LOOSE_COVER_MIN_H)[:1]:
                if not covers.have(cover):
                    if covers.fetch_many(http, log, [cover], budget_s=left, same_origin=True).get(cover):
                        out["downloaded"] += 1
            for url in tvmazemod.backdrop_urls(entry, LOOSE_BACKDROP_MIN_W)[:3]:
                if time.monotonic() >= deadline:
                    break
                if _have_picture("backdrop", url):
                    break
                got = covers.fetch_many(http, log, [url], budget_s=max(0.1, deadline - time.monotonic()),
                                        max_bytes=thumbsmod.SHOW_ART_MAX_BYTES, same_origin=True).get(url)
                if got and thumbsmod.convert_fanart_blur(Path(got), 0, log=log, dest=thumbsmod.url_blur_path(url),
                                                         timeout_s=max(0.2, deadline - time.monotonic())):
                    out["downloaded"] += 1
                    break
    except Exception as exc:                   # noqa: BLE001 - a list's covers never fail the warm
        log.warn("loose.art", "warm", result="FAIL", error=f"{type(exc).__name__}: {exc}", **out,
                 suggest="the shows found by name keep the pictures they have; the next warm tries again")
        return out
    log.info("loose.art", "warm", result="PASS" if out["shows"] else "SKIP", **out,
             ms=round((time.monotonic() - t0) * 1000, 1),
             reason="pictures of the packs played last whose verified subtitle file named a show" if out["shows"]
             else "no played show found by name has a verified identity of a show")
    return out


def loose_menu_payload(record: dict, info_hash: str, playing: int) -> dict | None:
    """The player menu's file (`episodes/<id>.json`, `player.build_episodes`'s shape) for the pack being played: one
    row per file in its stored order, titled by the file's own name less what every file of the pack shares
    (`loose.distinct_names`: the row's width would cut it there; no episode titles, pictures or runtimes exist);
    `watched` from this pack's marks only (`loose_episode_marks`); `next` on the episode the viewer is on in this pack
    (`loose_next_episode`: the one played last while it is past the highest watched and unwatched, else the one after
    the highest watched; none after the last file), the Continue Watching row's episode.
    `release` is the pack's hash: the menu's play carries it. None while no order is stored."""
    h = str(info_hash or "").lower()
    episodes = ((record.get("packs") or {}).get(h) or {}).get("episodes") or []
    if not h or not episodes:
        return None
    resume = playermod.resume_entries(record["id"])
    names = [str(e.get("name") or "").rsplit("/", 1)[-1] for e in episodes]
    titles = loosemod.distinct_names([n.rsplit(".", 1)[0] if n.lower().endswith(loosemod.VIDEO_EXT) else n
                                      for n in names])
    if len(set(titles)) < len(titles):          # one name in two folders: the path tells them apart
        titles = [str(e.get("name") or "") for e in episodes]
    marks = loose_pack_marks(episodes, h, resume)
    progress = loose_progress(marks)
    last = loose_last(record)
    on = loose_next_episode(len(episodes), marks, last["n"] if last and last["hash"] == h else None)
    cells = []
    for e, title in zip(episodes, titles):
        n = int(e["n"])
        entry = resume.get(n) or {}
        dur = float(entry.get("dur") or 0)
        state = "watched" if marks[n]["watched"] else "next" if n == on else "aired"
        cells.append({"episode": n, "state": state,
                      "title": title or None, "image": "", "runtime": None,
                      "resume": round(min(marks[n]["position"] / dur, 1.0), 4) if marks[n]["position"] and dur > 0
                      else None})
    return {"mediaId": int(record["id"]), "title": str(record.get("title") or ""), "progress": progress,
            "playing": int(playing), "updatedAt": time.time(), "episodes": cells, "note": "", "fanartUrl": "",
            "logoUrl": "", "loose": True, "release": h}


def loose_played_at(record: dict, info_hash: str, resume: dict[int, dict]) -> float:
    """When the show was last played, in seconds since the epoch (this computer's clock): the later of the last load
    (`last.at`) and the last tick or watched mark of this pack's files (the resume entries' `updatedAt`/`watchedAt`,
    counted for this pack by `loose_episode_marks`' rule). 0 when nothing says."""
    h = str(info_hash or "").lower()
    times = [((record.get("last") or {}) if isinstance(record.get("last"), dict) else {}).get("at")]
    for entry in resume.values():
        if isinstance(entry, dict) and entry.get("info_hash") in (None, "", h):
            times += [entry.get("updatedAt"), entry.get("watchedAt")]
    return max([float(t) for t in times if isinstance(t, (int, float)) and not isinstance(t, bool)], default=0.0)


def loose_watching_row(record: dict, resume: dict[int, dict]) -> tuple[dict | None, str, str]:
    """The Continue Watching row of a show found by the viewer's own words, or None, with a short reason key and its
    sentence for the log. The pack is the one played last (`last`, written once the player loaded a file of it), never
    the one chosen last (`played`). It is in progress while `loose_next_episode` names a file of that pack: the row's
    next episode, the one the player menu's ▶ and the release list's episode step start on. No `last`: no row (no
    play); no stored order for that pack: no row (its files are not known, so no next one is guessed); every file up
    to the last watched: no row (finished).

    The row has no `media` and no `listId`: it is not an AniList entry, and a reader that only knows those skips it.
    `loose` marks it; `next` is in now-playing's shape plus `release` (the pack's hash, which its play carries);
    `updatedAt` is when it was last played (`loose_played_at`), the clock AniList's rows are ordered by."""
    last = loose_last(record)
    if last is None:
        return None, "no_play", "no file of it has loaded in the player yet"
    off = record.get("off")
    if isinstance(off, (int, float)) and off >= float((record.get("last") or {}).get("at") or 0):
        return None, "taken_off", "taken off Continue Watching, and not played since"
    h = last["hash"]
    episodes = ((record.get("packs") or {}).get(h) or {}).get("episodes") or []
    if not episodes:
        return None, "no_order", "the pack played last has no stored episode order (TorBox has not listed its files)"
    marks = loose_pack_marks(episodes, h, resume)
    progress = loose_progress(marks)
    nxt = loose_next_episode(len(episodes), marks, last["n"])
    if nxt is None:
        return None, "finished", f"every file of the pack played last is watched ({progress} of {len(episodes)})"
    title = str(record.get("title") or record.get("words") or "")
    # The pack's pictures (disk only): `coverPath` as a listed show's media carries it, so the row draws it the same
    # way; `artPending` asks the shell for a warm (`ServiceLogic.looseArtPending`). TVmaze's credit is in Settings.
    art = loose_pack_art(record, h)
    row = {"loose": True, "id": int(record["id"]), "title": title, "episodes": len(episodes), "progress": progress,
           "updatedAt": int(loose_played_at(record, h, resume)),
           "next": {"episode": nxt, "aired": True, "airsAt": None, "rewatch": None, "release": h},
           "coverPath": {"large": art["cover"], "medium": art["cover"]}, "artPending": art["pending"]}
    return row, "in_progress", f"file {nxt} of the pack played last ({len(episodes)} files)"


def loose_watching_rows(log: Log) -> list[dict]:
    """Continue Watching's rows for the shows found by the viewer's own words: one per played record in progress
    (`loose_watching_row`), from the played index (`loose.played_ids`: a record never played is not read), those
    records and one read of the resume file. No request. Never raises: a record that cannot be read is left out and
    counted. One `watching loose` line per call: the rows added, and the records left out counted by why."""
    t0 = time.monotonic()
    try:
        ids, how = loosemod.played_ids(log)
    except Exception as exc:                   # noqa: BLE001 - AniList's rows still answer
        log.warn("watching", "loose", result="FAIL", error=f"{type(exc).__name__}: {exc}", added=0,
                 suggest=f"the played index in {loosemod.LOOSE_DIR} could not be read; no show found by name is listed")
        return []
    if not ids:
        log.debug("watching", "loose", result="SKIP", added=0, played=0, index=how,
                  reason="no show found by name has been played here")
        return []
    rows, left_out = [], {}
    try:
        table = playermod.read_resume_table()
    except Exception as exc:                   # noqa: BLE001 - AniList's rows still answer
        log.warn("watching", "loose", result="FAIL", error=f"{type(exc).__name__}: {exc}", added=0,
                 suggest="the resume file could not be read; no show found by name is listed")
        return []
    for media_id in ids:
        try:
            record = loosemod.load(media_id)
            if record is None:
                key = "not_a_record"
            else:
                row, key, _why = loose_watching_row(record, playermod.resume_entries(record["id"], table))
                if row is not None:
                    rows.append(row)
                    continue
        except Exception:                      # noqa: BLE001 - one bad record leaves only itself out
            key = "unreadable"
        left_out[key] = left_out.get(key, 0) + 1
    log.info("watching", "loose", result="PASS" if rows else "EMPTY", added=len(rows), played=len(ids), index=how,
             rows=[{"id": r["id"], "episode": r["next"]["episode"], "of": r["episodes"],
                    "release": r["next"]["release"], "playedAt": r["updatedAt"]} for r in rows],
             left_out=left_out, ms=round((time.monotonic() - t0) * 1000, 2),
             reason="a show found by name is listed while the pack played last has an episode to watch, unless it "
                    "was taken off the list and not played since")
    return rows


def merge_watching(entries: list[dict], local: list[dict]) -> list[dict]:
    """AniList's rows in the order they came, with each local row (`loose_watching_rows`) before the first AniList row
    updated earlier than it was played (`updatedAt` on both: AniList's entry time, the local row's last play). Ties go
    to AniList's row; a row with no time counts as 0. AniList's rows are neither changed nor reordered."""
    def at(row) -> float:
        t = row.get("updatedAt") if isinstance(row, dict) else None
        return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else 0.0
    pending = sorted(local, key=at, reverse=True)
    out, i = [], 0
    for row in entries:
        while i < len(pending) and at(pending[i]) > at(row):
            out.append(pending[i])
            i += 1
        out.append(row)
    return out + pending[i:]


def refresh_loose_panel(log: Log, mpv: Mpv, media_id, playing: int, info_hash: str) -> dict | None:
    """`refresh_episode_panel` for a loose play: the menu's file from the record (`loose_menu_payload`), for the pack
    on screen only, then the script told to read it again. With no stored order the file is removed, so the menu says
    it has no list rather than listing the show's other pack. Never raises: the play goes on either way."""
    h = str(info_hash or "").lower()
    payload = None
    try:
        record = loosemod.load(media_id)
        payload = loose_menu_payload(record, h, playing) if record else None
        if payload is None:
            playermod.episodes_path(media_id).unlink(missing_ok=True)
            log.info("episodes", "write", result="SKIP", mediaId=int(media_id), loose=True, info_hash=h,
                     playing=int(playing), reason="this pack's episode order is not known yet (TorBox has not listed "
                                                  "its files): the menu lists nothing rather than another pack")
        else:
            path = playermod.write_episodes(media_id, payload)
            back = playermod.read_episodes(media_id) or {}
            ok = back.get("release") == h and len(back.get("episodes") or []) == len(payload["episodes"])
            log.emit("info" if ok else "warn", "episodes", "write", result="PASS" if ok else "FAIL", path=str(path),
                     mediaId=int(media_id), loose=True, info_hash=h, count=len(payload["episodes"]),
                     playing=int(playing), progress=payload["progress"],
                     next=next((c["episode"] for c in payload["episodes"] if c["state"] == "next"), None),
                     suggest="" if ok else "the menu's file did not read back as written; the next tick rewrites it")
    except Exception as exc:                   # noqa: BLE001 - the play-start path must not die on the menu
        log.warn("episodes", "write", result="FAIL", mediaId=int(media_id), loose=True,
                 error=f"{type(exc).__name__}: {exc}", suggest="the in-player episode list will show stale data")
        return None
    if cli.EPISODES_SCRIPT.exists():
        mpv.ensure_script(str(cli.EPISODES_SCRIPT), cli.EPISODES_SCRIPT_KEY)
    mpv.script_message_to(cli.EPISODES_SCRIPT_NAME, "reload", str(int(media_id)))
    return payload


def releases_loose(args, log: Log, settings: dict, reg, offered_by: list[str]) -> dict:
    """`releases <looseId> <ep> [--query WORDS] [--refresh]`: the loose show's list, one for the whole show (kept as
    episode 1, `searches.path`). The add-ons' text search only (no ani.zip, no title variants, no show or episode test),
    ranked with each row's reasons, with the record's words unless the viewer typed others; a stored list under
    `searches.SEARCH_TTL` is served as is. Then one TorBox `checkcached` for every listed hash: each row says whether it
    plays (`loose_playable`), and a cached pack lists its episode files (`loose.ordered_files`, kept in the record)."""
    record = loose_record(args.anilist_id)
    words = str(getattr(args, "query", None) or "").strip() or str(record.get("words") or "")
    http = cli.Http(log, settings["httpTimeout"])
    stored = None if (args.refresh or getattr(args, "query", None)) else searches.load(args.anilist_id, 1)
    from_cache = stored is not None
    ms = None
    if stored is None:
        if not offered_by:
            raise StageError("releases.query", "None of your indexers can search by name.",
                             "add an indexer add-on with text search, or a Torznab server under Accounts in Settings",
                             loaded=[ix.name for ix in reg.loaded])
        search = searches.Search(args.anilist_id, 1, log)
        search.query = words
        t0 = time.monotonic()
        releases = cli.text_search(reg, http, log, words, settings)
        ms = round((time.monotonic() - t0) * 1000)
        search.add_raw(releases)
        rejected: list = []
        # No subtitle-track reads here (`track_source=None`): measured live, they took 16.3 s of a 23.1 s list and read
        # only other shows' rows (the show's own two packs had 0 seeders, set aside and never read). A row's
        # languages are known when a play reads the file's own tracks; until then `languages_known` is false.
        ranked = cli.rank_candidates(http, log, releases, settings, dropped_sink={}, rejected_sink=rejected,
                                 track_source=None)
        for rel, code in rejected:
            search.reject(rel, code)
        search.set_passed(ranked)
        # The releases of the list before this one stay findable (as the picker's own words keep them): a pack played
        # from it still plays when an add-on is down at a refresh.
        old = searches.load(args.anilist_id, 1, None) or {}
        for h, rel in (old.get("raw") or {}).items():
            search.raw.setdefault(h, rel)
        search.save()
        stored = searches.load(args.anilist_id, 1, None) or {}
    rows = [*(stored.get("passed") or []), *(stored.get("rejected") or [])]
    for row in rows:
        # TorBox's answer and the record are keyed by lower case; an add-on may give upper case.
        row["info_hash"] = str(row.get("info_hash") or "").lower()
    hashes = [r["info_hash"] for r in rows if r.get("info_hash")]
    cached: dict = {}
    checked, why = False, ""
    if not hashes:
        why = "nothing listed"
    elif not cli.torbox_usable(settings):
        why = "TorBox is not one of your providers with a token: rows are marked by their seeders only"
    elif cli.BlockGuard(log, settings).remembered("torbox") is not None:
        why = "TorBox refused this account recently: rows are marked by their seeders only"
    else:
        try:
            t0 = time.monotonic()
            cached = cli.TorBox(http, log, cli.read_token("torbox")).check_cached(hashes)
            checked, why = True, f"asked in {round((time.monotonic() - t0) * 1000)} ms"
        except StageError as exc:
            why = f"TorBox's cache could not be read ({exc}): rows are marked by their seeders only"
    resume = playermod.resume_entries(args.anilist_id)      # the watched marks, read once for every pack
    orders = {}                    # TorBox's file lists, ordered: each pack's order, TorBox's in place of an add-on's
    for row in rows:
        got = cached.get(row["info_hash"])
        if got and got.get("files"):
            orders[row["info_hash"]] = (row.get("title") or "", loosemod.ordered_files(
                cli.pack_files(got["files"], log, "torbox.checkcached", hash=row["info_hash"]), log,
                {"info_hash": row["info_hash"], "source": "provider"}))
    if orders:
        record = loosemod.update(args.anilist_id, log, "pack order", lambda r: any(
            [loosemod.remember_pack(r, h, title, eps, "provider") for h, (title, eps) in orders.items()])) or record
    for row in rows:
        h = row["info_hash"]
        got = cached.get(h)
        status, playable, row_why = loose_playable(row, bool(got) if checked else None)
        episodes = None
        if loosemod.episode_count(record, h):
            episodes = [{"n": e["n"], "name": str(e["name"]).rsplit("/", 1)[-1], "size": e.get("size"),
                         **loose_episode_marks(resume.get(e["n"]), h)} for e in record["packs"][h]["episodes"]]
        row.update(status=status, playable=playable, playable_why=row_why, cached=bool(got) if checked else None,
                   episodes=episodes, languages_known=row.get("verified_langs") is not None)
    # A cached row the prefilter set aside (for its seeders, its size, …) is listed with the others: it plays.
    passed = [r for r in stored.get("passed") or []]
    moved = [r for r in stored.get("rejected") or [] if r.get("status") == "cached"]
    rest = [r for r in stored.get("rejected") or [] if r.get("status") != "cached"]
    listed = sorted([*passed, *moved], key=lambda r: r.get("status") != "cached")
    names = list(offered_by)
    empty = None if rows else loose_empty_words(words, names)
    log.info("releases.loose", "done", result="PASS" if rows else "EMPTY", anilist=args.anilist_id, q=words,
             from_cache=from_cache, search_ms=ms, found=len(rows), passed=len(passed), cached_moved=len(moved),
             rejected=len(rest), checked=checked, cached=len(cached), check=why, sources=names,
             playable=sum(1 for r in rows if r.get("playable")),
             episodes={r["info_hash"][:12]: len(r["episodes"]) for r in rows if r.get("episodes")},
             reason="text search only (no ani.zip, no title variants, no show test); TorBox asked once for the "
                    "listed hashes")
    out = {"ok": True, "trace": log.trace, **searches.public(stored, from_cache), "releases": listed, "rejected": rest,
           "anilist_id": args.anilist_id, "episode": 1, "query": stored.get("query") or words, "pinned": None,
           "show_title": str(record.get("title") or ""), "subtitle_language": settings["subtitleLanguage"],
           "text_search": bool(offered_by),
           "subtitle_aliases": sorted(set(LANGUAGE_TABLE.get(settings["subtitleLanguage"], ((), ()))[0])
                                      | {settings["subtitleLanguage"]}),
           "loose": {"id": record["id"], "words": record.get("words"), "title": record.get("title"),
                     "played": record.get("played"), "last": loose_last(record)},
           "sources": names, "cache_check": {"checked": checked, "asked": len(hashes), "cached": len(cached),
                                             "why": why},
           "empty": empty}
    return out


def do_loose(args, log: Log) -> dict:
    """`loose --query WORDS`: the loose id of these words (`loose.allocate`: the record made now, or the one already
    made), with nothing searched and no request. The id `releases` and `play` take for a show found by the words.
    `loose --off ID`: that show taken off Continue Watching until a file of it loads again (`loose.take_off`)."""
    if getattr(args, "off", None) is not None:
        if not is_loose(args.off):
            raise StageError("loose.off", "Only a show found by its name can be taken off the list here.", "",
                             anilist_id=args.off)
        loose_record(args.off)
        record = loosemod.take_off(args.off, log)
        ok = record is not None and isinstance(record.get("off"), (int, float))
        log.emit("info" if ok else "warn", "loose", "off", result="PASS" if ok else "FAIL", id=int(args.off),
                 reason="taken off Continue Watching until a file of it loads again; its marks and positions stay",
                 suggest="" if ok else "the record did not keep the mark; take it off again")
        if not ok:
            raise StageError("loose.off", "This show could not be taken off the list. Try again.", "",
                             anilist_id=args.off)
        return {"ok": True, "trace": log.trace, "id": record["id"], "off": record["off"]}
    record = loosemod.allocate(getattr(args, "query", None), log)
    return {"ok": True, "trace": log.trace, "id": record["id"], "words": record.get("words"),
            "title": record.get("title"), "created": record.get("created"), "played": record.get("played"),
            "packs": len(record.get("packs") or {})}


def loose_art(log: Log, args, title: str) -> dict:
    """A loose show's loading screen: its name and the episode, and the backdrop of the pack's verified show when the
    warm has fetched it (`loose_pack_art`: from disk only, so no request on the play's start); no logo (TVmaze's title
    pictures have no transparency: the name stays as text). Nothing for a play with no pack named (a first play: the
    search chooses it) or a pack with no kept identity."""
    out = {"backdrop": "", "logo": "", "still": "", "title": str(title or ""), "episodeTitle": ""}
    h = str(getattr(args, "release", None) or "").lower()
    art = {}
    try:
        art = loose_pack_art(loosemod.load(args.anilist_id), h, log) if h else {}
        if art.get("backdrop"):
            out["backdrop"] = thumbsmod.make_backdrop(art["backdrop"], thumbsmod.BACKDROP_W, thumbsmod.BACKDROP_H,
                                                      timeout_s=LOOSE_LOADING_BACKDROP_S, log=log)
    except Exception as exc:                   # noqa: BLE001 - never on the play path
        log.warn("art", "loose", result="FAIL", anilist=args.anilist_id, error=f"{type(exc).__name__}: {exc}",
                 suggest="the loading screen shows the name only")
    log.info("art", "loose", result="PASS" if out["backdrop"] else "SKIP", anilist=args.anilist_id,
             episode=args.episode, info_hash=h or None, imdb=art.get("imdb"), backdrop=bool(out["backdrop"]),
             reason="the pack's verified show's backdrop, from disk" if out["backdrop"] else
             "no pack named yet" if not h else "pictures from TVmaze are off in Settings" if not tvmaze_on() else
             "the pack has no verified show with a picture on disk")
    return out


def subs_external_loose(args, log: Log, http: Http, lang: str, settings: dict) -> dict:
    """`subs external` for a show found by typed words: no ani.zip, AniList or show ids. The typed words
    and the played file's own name make the ask (`extsubs.loose_plan`); with `--load` (the play's worker) the timing
    reference and the moviehash come from the stream the player has open (`mkvcues.reference`) and nowhere else, and
    `extsubs.by_name_gate` decides what may be turned on. One
    `extsubs.loose ask` line (the words, season, episode and counts) and, with `--load`, one `extsubs.loose outcome`
    line in words a viewer could be shown."""
    record = loosemod.load(args.anilist_id) or {}
    words, title = str(record.get("words") or record.get("title") or ""), str(record.get("title") or "")
    file_name = args.release or ""
    out = {"trace": log.trace, "anilist_id": args.anilist_id, "episode": args.episode, "lang": lang, "loose": True}
    if not words:
        log.warn("extsubs.loose", "record", result="FAIL", anilist=args.anilist_id,
                 suggest="this computer no longer has the search's words; nothing is asked")
        return {**out, "loaded": None, "reason": "the show's words are not known on this computer"}
    expect = {"mediaId": args.anilist_id, "episode": args.episode, "infohash": args.info_hash}
    mpv, stream, reference, used = None, {}, None, {}
    if args.load:
        check = extsubs.still_playing(expect)
        if not check["playing"]:
            log.info("extsubs.worker", "start", result="SKIP", reason="the episode is no longer playing",
                     by=check["by"], why=check["reason"], loose=True)
            return {**out, "loaded": None, "reason": "the episode is no longer playing"}
        mpv = cli.Mpv(log)
        if not mpv.healthy():
            log.warn("extsubs.worker", "mpv", result="FAIL", loose=True, suggest="the player is gone; nothing is asked")
            return {**out, "loaded": None}
        ipc_error = ""
        try:
            # The link is not logged: it may carry the provider's key (`log_data=False`).
            url = mpv.command("get_property", "path", log_data=False)
        except (StageError, OSError) as exc:
            url, ipc_error = None, f"{type(exc).__name__}: {exc}"[:200]
        stream = mkvcues.reference(log, str(url or ""), order=extsubs.REFERENCE_LANG_ORDER) if url else \
            {"cues": None, "moviehash": None,
             "reason": (f"the player did not say its stream ({ipc_error})" if ipc_error
                        else "the player names no stream")}
        reference, used = stream.get("cues"), ({"stream": stream.get("track")} if stream.get("cues") else {})
        # Never a reference from the release list's rows: for a show found by words they may be other shows' (and a
        # pack's record is the whole torrent's). With none from the stream, nothing found by name is turned on.
        if cli.reference_releases_arg(args.reference_releases, log):
            log.info("extsubs.reference", "releases", result="SKIP", loose=True,
                     reason="a show found by words takes its timing reference from the played stream only")
    elif args.reference:
        reference, used = extsubs.reference_from_file(args.reference, log), {"file": args.reference}
    plan = extsubs.loose_plan(words, title, file_name, args.episode, moviehash=stream.get("moviehash"))
    if not (args.load or args.fetch):
        found = extsubs.search(http, log, plan, lang, playing_title=file_name)
        log.info("extsubs.loose", "ask", result="PASS" if found["candidates"] else "EMPTY", words=words,
                 season=plan["season"], episode=plan["episode"], numbering=plan["numbering"], lang=lang,
                 candidates=len(found["candidates"]), dry_run=True)
        return {**out, "plan": {k: plan[k] for k in ("title", "variants", "season", "episode", "numbering")},
                "candidates": [{k: c.get(k) for k in ("service", "name", "release", "show_tie", "moviehash_match")}
                               for c in found["candidates"][:args.limit]], "dry_run": True}
    got = extsubs.prepare(http, log, plan, lang, args.anilist_id, playing_title=file_name, reference=reference)
    tracks = got["tracks"]
    turned = [t for t in tracks if not extsubs.untied(t)]
    log.info("extsubs.loose", "ask", result="PASS" if tracks else "EMPTY", words=words, season=plan["season"],
             episode=plan["episode"], numbering=plan["numbering"], lang=lang, moviehash=bool(plan["moviehash"]),
             reference=len(reference or []), reference_from=used or None, candidates=len(got["candidates"]),
             per_service={svc: {"status": r.get("status"), "kept": r.get("kept")}
                          for svc, r in got["services"].items()},
             downloaded=len(tracks), may_turn_on=len(turned))
    out.update({"reference": used or None, "stream": {k: stream.get(k) for k in ("reason", "bytes", "ms", "reads")}
                if stream else None,
                "tracks": [{k: t.get(k) for k in ("service", "name", "path", "offset", "timing_verified", "match_ratio",
                                                  "show_tie", "show_tie_why")} for t in tracks]})
    if not args.load:
        return out
    # The show a verified file of this pack names, kept for its pictures (`loose_art_warm` fetches them later, off the
    # play): only from the play's own worker (the reference was this stream's), only for the pack still playing.
    found = extsubs.verified_identity(tracks)
    if found and not extsubs.still_playing(expect, mpv)["playing"]:
        log.info("loose.identity", "keep", result="SKIP", id=int(args.anilist_id), info_hash=args.info_hash,
                 reason="the episode is no longer playing: the verified file is not tied to what is on screen")
    else:
        try:
            loosemod.keep_identity(args.anilist_id, args.info_hash, found, log)
        except Exception as exc:               # noqa: BLE001 - the subtitles still load
            log.warn("loose.identity", "keep", result="FAIL", id=int(args.anilist_id),
                     error=f"{type(exc).__name__}: {exc}", suggest="no picture is kept this play; the next one tries")
    loaded = {"added": [], "selected": None}
    if tracks:
        loaded = extsubs.load_into_player(log, mpv, tracks, lang, expect, args.sid, bool(args.nothing_on))
        out["now_playing"] = extsubs.update_now_playing(log, expect, lang, tracks, loaded, mpv)
    out["loaded"] = loaded
    name = subsmod.language_name(lang)
    if loaded.get("selected"):
        best = turned[0] if turned else tracks[0]
        said = (f"{name} subtitles from {extsubs.SERVICE_NAMES.get(best['service'], best['service'])} are on: "
                + ("OpenSubtitles matched them to this video" if best.get("show_tie") == "moviehash"
                   else "their timing matches this video's own subtitles"))
        result = "LOADED"
    elif loaded.get("added"):
        said = (f"{len(loaded['added'])} {name} subtitle file(s) found by name are in the subtitle list, marked "
                f"unverified and not turned on: nothing shows they belong to this video")
        result = "OFFERED"
    else:
        said, result = f"No {name} subtitles were found by name for this episode", "NOTHING"
    log.info("extsubs.loose", "outcome", result=result, said=said, added=len(loaded.get("added") or []),
             selected=loaded.get("selected"), reference=len(reference or []),
             reference_why=None if reference else (stream.get("reason") or "no reference"))
    out["said"] = said
    return out


def loose_restore_menu(log: Log, args, playing: str) -> None:
    """A tick of a loose file whose show has no menu file: a pick of another pack settled (`loose_drop_menu`) and did
    not load, so the file on screen is still this pack (the tick's stamp, else now-playing, names it). Its list is
    written again, so the viewer watching it has its list as before. Nothing is done, and nothing logged, when a file is
    on disk (one stat per tick) or when this pack has no stored order (an uncached pack: there is no list to write).
    An idle player has no ticks, so it stays empty. One `episodes restore` line, PASS only when the list was written.
    Never raises (`refresh_loose_panel`)."""
    if playermod.episodes_path(args.anilist_id).exists():
        return
    if loosemod.episode_count(loosemod.load(args.anilist_id) or {}, playing) is None:
        return
    mpv_client = cli.Mpv(log)
    if not (cli.MPV_SOCKET.exists() and mpv_client._try_connect()):
        log.debug("episodes", "restore", result="SKIP", mediaId=int(args.anilist_id), loose=True, info_hash=playing,
                  reason="no player answers: the list is written at this file's next tick")
        return
    written = cli.refresh_loose_panel(log, mpv_client, args.anilist_id, args.episode, playing) is not None
    log.emit("info" if written else "warn", "episodes", "restore", result="PASS" if written else "FAIL",
             mediaId=int(args.anilist_id), loose=True, info_hash=playing, episode=args.episode,
             reason="no list on disk while this pack's file plays (a pick of another pack settled and did not load): "
                    + ("this pack's list was written again" if written else "its list could not be written"),
             suggest="" if written else "see the `episodes write` line just before; the next tick tries again")


def loose_tick_next(log: Log, args, playing: str | None, when: str) -> dict:
    """The tick's `next` for a loose show: `loose.next_of` of the pack on screen, from the record read now (an order
    stored since the play counts). With no hash for the file on screen (no stamp and no now-playing of this episode)
    there is no next: the pack is never guessed. One `tick next` line."""
    nxt = loosemod.next_of(loosemod.load(args.anilist_id) or {}, playing, args.episode)
    log.info("tick", "next", result="PASS" if nxt["episode"] else "SKIP", episode=args.episode, loose=True,
             next=nxt["episode"], info_hash=nxt["release"], when=when, reason=nxt["why"])
    return nxt


# Every subcommand that takes a media id, and what it does given a loose one (`core.is_loose`): `WORKS`, or the
# viewer's words it refuses with (exit 1, stage `loose.refused`), before anything is read or asked. A test walks the
# parser: a new subcommand with an `anilist_id` argument cannot be added without its row here. One that names its id
# otherwise (`covers --media`, `player resume`'s first word) is listed by hand in `loose_ids_of`; the walk misses it.
WORKS = "works"


LOOSE_COMMANDS = {
    "resolve": WORKS, "play": WORKS, "releases": WORKS, "pin": WORKS, "tick": WORKS, "later": WORKS,
    "keep-waiting": WORKS, "player": WORKS,
    "prefetch": "A show found by your own words is not downloaded ahead.",
    "episodes": "A show found by your own words gets its episode list from its play; choose an episode from its "
                "releases.",
    "media": "This show was found by your own words; it is not on AniList.",
    "progress": "This show was found by your own words; it is not on AniList, so no progress is saved there.",
    # `subs external` works (the play's own worker asks the databases by name); the rest need an AniList entry.
    "subs": "Only `subs external` works for a show found by your own words; the rest need an AniList entry.",
    "anizip": "This show was found by your own words; ani.zip does not know it.",
    "covers": WORKS,                   # `covers warm --media` skips a loose id with the other non-ids
}


def loose_ids_of(args) -> list[int]:
    """The media ids a parsed command names that are loose: its `anilist_id`, `covers --media`'s ids, and
    `player resume`'s media id."""
    ids = [getattr(args, "anilist_id", None)]
    if getattr(args, "cmd", None) == "covers":
        ids += list(getattr(args, "media", None) or [])
    if getattr(args, "cmd", None) == "player" and getattr(args, "action", None) == "resume":
        ids.append(getattr(args, "delta", None))
    return sorted({int(i) for i in ids if is_loose(i)})


def loose_gate(args, log: Log) -> None:
    """Refuse a subcommand given a loose id unless `LOOSE_COMMANDS` says it works; one `loose gate` line either way.
    A command with no loose id passes silently."""
    ids = loose_ids_of(args)
    if not ids:
        return
    rule = LOOSE_COMMANDS.get(args.cmd, "This does not work for a show found by your own words.")
    if args.cmd == "subs" and getattr(args, "action", None) == "external":
        rule = WORKS
    log.info("loose", "gate", result="PASS" if rule == WORKS else "SKIP", cmd=args.cmd, ids=ids,
             reason="this command works for a show found by the viewer's own words" if rule == WORKS else
             "refused: it needs an AniList entry, which a loose show does not have")
    if rule != WORKS:
        raise StageError("loose.refused", rule, "", cmd=args.cmd, ids=ids)
