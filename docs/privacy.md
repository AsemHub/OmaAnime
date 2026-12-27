# Privacy

[Back to the README](../README.md)

`omarchy-anime` in a command here is the plugin's own command, on your PATH once you have run the link line in
the README's [Install](../README.md#install).

### What is stored, and where

| What | Where |
|---|---|
| Your tokens and keys (AniList, TorBox, Real-Debrid, Subdl, OpenSubtitles) | `~/.config/omaanime/<name>-token`, mode 600, in a folder at mode 700. Nowhere else: not in `shell.json`, not in a log line, not on a command line. The plugin refuses to read a token file others can read |
| Your settings | `~/.config/omarchy/shell.json` (the plugin's entry) and, if you create it, `~/.config/omaanime/config.json` |
| Your indexer add-ons | `~/.config/omaanime/indexers/`. An add-on runs as you, so one is loaded only while the folder, the folder above it and the file are yours and not writable by others (by your group only when it is yours alone, as with a umask of 002), and a link only when it leads to a file inside the folder. It is read from the file itself each time: no `__pycache__` is used or written. Settings and `omarchy-anime addons check` name a refused one and why |
| Your Torznab servers and their API keys | `~/.config/omaanime/torznab-servers.json`, mode 600, beside the tokens and kept the same way: never in `shell.json`, a log line or a command line (Settings sends the key to the CLI over stdin), shown by its last four characters (none under 16), and not read while others can read it. Written only by **Add** and **Remove** in Accounts (or `omarchy-anime torznab`), one at a time under a lock, which keep any field they do not know, read it back, and refuse to rewrite a file they could not read whole |
| Caches: AniList lists, the shows around a later season, or a first season whose releases state a part (`anilist/franchise/`, 8 days; a day while a related show's count is not known or none is related; up to 30 days while AniList cannot be read), ani.zip mappings, which kind of TMDB id each show has and the IMDb ids that are its own (`tmdb-kinds.json`, from Fribb's anime-lists, a week), covers and episode pictures, TVmaze's answer for each show found by your own words that has a picture (`tvmaze/`, asked again after 30 days, a week when TVmaze does not have the show, 15 minutes and longer after a failure; deleted once no show you played names it, or after 90 days) and its pictures, the last search per episode, borrowed and external subtitles, pins, resume positions, progress writes not yet sent, what was learned about groups, each add-on's own cache (`indexers/<name>/`; for Torznab, `indexers/torznab/`: each feed's capabilities, a refusal such as a wrong key for 10 minutes, a pause a feed asked for, and in `servers/` what each server is and a Prowlarr's indexer ids, names and priorities, with a fingerprint of the key, never a key) | `~/.cache/omaanime/`, each file mode 600 in folders at 700 from the moment it is written (a folder an earlier build made wider is tightened on the next write). Covers and pictures prune themselves (30 days, and a size limit), the borrowed subtitles keep 30 days and `subsCacheMaxBytes`, and the external subtitles 30 days; all of it can be deleted |
| The log | `~/.cache/omaanime/log/<date>.jsonl`, mode 600 in a folder at 700, kept 14 days |
| A show you searched for by your own words that no list holds: the words, the name shown, when, each listed pack's episode files in order, the pack last played, and per pack the show its subtitle file was checked against the video under (the IMDb and TMDB numbers and the show's name as the subtitle database files it, the database, the file's id and name, and how it was checked) | `~/.cache/omaanime/loose/<id>.json`, mode 600 in a folder at 700, one file per set of words; its list of releases is the last search kept for its episode 1. The words go to your indexers each time its list is searched (TorBox is sent only the releases' infohashes) and, for subtitles, to Subdl and OpenSubtitles when you added their keys (below); the IMDb number goes to TVmaze for the show's pictures only when you turned them on in Settings (below); nothing else of it leaves the computer. Kept until you delete it: nothing prunes these files |
| What a notification's click plays (the AniList id, the episode, the release) | `~/.cache/omaanime/notify-clicks/<token>.json`, mode 600 in a folder at 700, the newest 200 kept. The notification carries only the token |

**Every log line is scrubbed as it is written.** A URL keeps its host and path and loses any
credential parameter (`?token=`, `api_key=`, `passkey=` and similar) and any user name or password
(`user:password@`); any text equal to a token you stored is
replaced wherever it appears, a key you paste included, from before it is first checked, and a token another
command saved meanwhile; and `omarchy-anime trace` scrubs again when it renders. A token is shown
in the plugin's own output by its last four characters only. `omarchy-anime trace`, which a bug report asks for,
prints a service's control characters as `\xNN` (`\u00NN` in its `--json` and `--tail` forms; never as bytes your
terminal would act on) and your home folder as `~`.

**A notification** ("Tell me when it's ready", an episode that loaded paused, an entry not out yet) goes from the
plugin's own process to the desktop's notification server over the session bus: the show's title and the episode
are never on a command line, where any account on the machine could read them (`/proc/<pid>/cmdline`). Its click
runs `omarchy-anime --trace <id> notify-click <token>`, a random token naming the file above.

**Signing out** (`omarchy-anime signout <name>`, or **Sign out** in Accounts) deletes the token file, a copy a
killed save left behind, and `accounts.json`, and:

- AniList: the cached lists (Watching and the others, Top 100, Airing, and their saved copies), and any queued
  progress write that names no account (an earlier version queued it). A queued write made under the account stays
  queued and is sent only to that account if it signs in again, never to another one.
- TorBox: the downloads you asked to be told about (`pending-downloads.json`), the record of the next episode
  added ahead (`prefetch.json`), and TorBox's entry in `provider-blocks.json`.
- Real-Debrid: its entry in `provider-blocks.json`.
- Subdl, OpenSubtitles: that service's entry in `extsubs/quota.json`.

Signing in again, or with another account, removes `accounts.json`, AniList's cached lists (for an AniList sign-in)
and the queued writes that name no account; the other records above stay.

### What other accounts on this computer can see

A program's command line is readable by every account on the computer (`ps`, `/proc/<pid>/cmdline`); its environment
and its working folder only by you. So no process the plugin starts, from the shell, the player or the command
itself, has what you watch on its command line: no AniList id, title, release or file name, info hash, address or
search text. Its command line holds the command and its fixed words (`omarchy-anime --trace <id> play`), the trace id
(an action, a time, a random part, at most an episode number), a notification click's random token, and at most a
language, a font, a sign-in page or the setup prompt you hand your AI agent. Everything else travels in the
`OMAANIME_ARGS` environment variable, a JSON list of words that `omarchy-anime` adds after its own arguments and
removes from its environment before it starts anything, so nothing it starts inherits it. The panel runs the command
under `timeout` and `bash` (its time limit and the limit on what is read of its answer); those hold the same variable
in their own environment for as long as the command runs, and an environment is readable only by you. Thumbnail conversion
(`ffmpeg`) reads the picture on its input and writes in the plugin's thumbnail cache: the show's own folder there, or
the cache itself for the one shared backdrop. So neither the show's id nor the picture's cached name is on its command
line. The log still records the whole command (`cli start`, with how many of its words came in the variable), in its
private file.

What you type into a terminal yourself, `omarchy-anime play <id> <episode>` for instance, is on that command's line
as you typed it; a script that wants it private sets `OMAANIME_ARGS='["<id>", "<episode>"]'` instead.

### What is sent, and to whom

- **AniList** (`graphql.anilist.co`): your lists, your progress and your searches, with your token. A show found by your own words
  (no list holds it) is never named to AniList or ani.zip, and no progress is written for it.
- **ani.zip** (`api.ani.zip`): the AniList id of each show you open or play, to map its episodes.
- **Fribb's anime-lists** (`raw.githubusercontent.com`, GitHub): one fixed file, `anime-list-full.json` (about
  7.5 MB). It is fetched by the subtitle search after a play started (or `omarchy-anime subs external`), only for a
  show whose ani.zip mapping names a TMDB id, and only when the copy kept is a week old or missing; while a fetch
  fails, it is tried again every 6 hours. The request names no show, no id and nothing of yours; GitHub sees your IP
  address. It tells whether a TMDB id is a movie's or a TV series' (a movie's id from ani.zip is often its series').
- **TVmaze** (`api.tvmaze.com`, pictures from `static.tvmaze.com` only: a redirect anywhere else is not followed),
  with no key or account, and only when you turn on **Pictures from TVmaze** in Settings (`tvmazePictures`). It is
  off by default, and off means no request to TVmaze at all. On: TVmaze is sent the show's IMDb number and sees your
  IP address, nothing else. For a show found by your own words, only once a subtitle file of the pack you played has
  been checked against the video, the IMDb number the subtitle database files that file under (never your words, a
  release's or a file's name). Asked when the shell starts or reads Continue Watching again (at start, every 5
  minutes, when a file of such a show loads, and when you open Continue Watching) while a row waits for its pictures,
  and then only for the shows Continue Watching lists: a show you finished or took off the list is asked nothing until
  it is listed again; never by the play itself. The answer is kept 30 days (a show TVmaze does not have, a week; a
  failure, 15 minutes and longer after each one in a row). Turned off again, pictures already fetched are no longer
  shown; they stay in the cache until its own clean-up and are shown again if you turn it back on. TVmaze's credit, at
  the foot of Settings, opens tvmaze.com in your browser only when you click it (or press Enter on it); the plugin
  sends nothing then.
- **Image hosts** named in the AniList and ani.zip answers: cover images, episode stills and show
  art, fetched once and cached. They see the picture's address and your IP address; no account is
  involved.
- **Your indexer add-ons**: whatever each one sends to the index it searches. The plugin hands it the
  show's titles and ids, the episode, your own words when you search with them, and (when it offers
  those capabilities) a release id to read subtitle tracks, files or show ids for. The plugin ships no
  add-on for any site, so it contacts no index by itself.
- **Your own Torznab servers** (your Prowlarr or Jackett), only the ones you added in Accounts (or listed in
  `torznab-servers.json`), and nothing until you add one. **Add and check** and **Check** ask it at once what
  it is and read its indexer list and capabilities again; a server that fails the check on adding is not
  saved and asked nothing more. Otherwise: once, to tell what a server is, Prowlarr's status
  endpoint (`/api/v1/system/status`) and the capabilities call; for a Prowlarr, its indexer list
  (`/api/v1/indexer`) once a day; each feed's capabilities once a day; then per play the show's titles
  with the episode's number (or your own words) and the categories (anime, and movies for a film). Your
  API key goes to a Prowlarr in the `X-Api-Key` header, to any other feed as the `apikey` parameter. Of
  Prowlarr's answers only its name, version and URL base, and each indexer's id, name and priority, are
  kept; an indexer's own settings are never logged, and no error body of any call to a Torznab server
  (Prowlarr's own API, its indexer feeds, Jackett or any other feed) is: the log line gives its length in
  bytes. Prowlarr answers a failure with .NET stack text, and messages that can name its local paths;
  Jackett answers a failed search with the whole exception text. Of an error answer the plugin uses only
  the HTTP status, a `Retry-After`, a 401's `WWW-Authenticate`, and a Torznab `<error>`'s code and
  description. The log keeps the code when it is a number of up to five digits (else `?`), and the
  description's first line, cut before any nested exception or stack frame, at most 200 characters, with
  the key masked and local paths shown as `<path>`: a quoted path whole (as .NET quotes them), and up
  to its first space a UNC path (`\\host\share\…`), a `file://` address, or any other path of two or more
  parts that starts with `/`, `~/` or a drive letter. The links in their answers
  are never opened, and a redirect to another host (other than the same host's https address) is not
  followed while the key is attached. A server on another machine reached over plain `http://` is used, but
  Accounts says after each check that its key travels unencrypted, and the log warns; use `https://` unless
  that network is only yours.
- **Your AI agent**, only when you press one of the two buttons under **Indexers** in Settings: the prompt, which
  names this plugin's command and your add-on folder and nothing else. What the agent sends from then on, and to
  whom, is up to it and you.
- **TorBox**, when you sign in with a code: a request for a code, naming this app ("OmaAnime"), then
  the device code TorBox gave back, every few seconds, until you approve it. No key is sent: TorBox
  returns one.
- **TorBox**, with your key: the infohashes of the releases being considered (whether it already has
  them), a magnet naming one release to add, with seeding switched off, and the request for the file; while a
  download you asked to be told about is pending, its download list (every 30 s, growing to 5 minutes); with
  `prefetchNext` on, the next episode's add. A list of releases found by your own words (a show no list holds)
  asks TorBox once, with the infohashes of every release listed, which ones it already has and their files; playing
  one that nobody shares asks it once more, for that one. When Accounts is opened (at most every 10 minutes) or refreshed (a
  sign-in, a sign-out, a Torznab change), `/user/me`, to check the key and read the plan.
  When no add-on lists a pack's files, the infohash of up to four packs is sent to TorBox's torrent
  information lookup, which needs no key and is sent none; only when TorBox is one of your providers
  and has a token (`torrentInfoSeconds`, 0 turns it off).
- **Real-Debrid**, with your token: a magnet naming one release, and the request for the file; and, when
  Accounts is opened or refreshed, `/user`, to check the token.
- **Subdl** and **OpenSubtitles**, only when you added their keys. For a play, only when no release has your
  language or the track borrowed from another release has timing that could not be checked:
  your language, the show's TMDB or IMDB id (or its title), the season and episode, and the download
  of the files chosen. For a show found by your own words (no TMDB or IMDB id): the words you typed and the show's
  name as the played file's own name gives it, the season and episode from that file's name (or its number in the
  pack), and, to OpenSubtitles only, the played file's **moviehash**: a fingerprint computed from the file's size and
  its first and last 64 KiB, which names that exact video file. And when Accounts is opened or refreshed, a check
  that the key works: Subdl's
  `/api/v2/me`, and for OpenSubtitles a download request for file 1: OpenSubtitles answers a working key that this
  file id is invalid, and nothing is downloaded.

**The player** is your own mpv with your `mpv.conf`, started so that it never writes what it plays to disk: the
plugin passes `--save-position-on-quit=no --write-filename-in-watch-later-config=no --save-watch-history=no
--log-file=`, because a TorBox stream's address carries your key (the plugin keeps its own resume point). For the
same reason it passes `--tls-verify=yes`: the player checks the stream server's certificate, and when the certificate
does not check out (a network that intercepts the connection) the episode does not open, the request and your key
are never sent, and the player's own line, the popout and the player's corner line all say one sentence: "The
player couldn't confirm TorBox's server was genuine, so it didn't open episode 7.", then "Try again on another
network". Your scripts still load, mpv-mpris (`/etc/mpv/scripts/mpris.so`, the media keys) included, and mpv-mpris
publishes the playing address, key included, as `xesam:url` on your desktop session bus: any program running as
you can read it there, as it can read your token files; no other user can.

**The subtitle timing check** for a show found by your own words reads the same address too, from the plugin
itself, a few seconds after the episode starts, when the file has no track in your language and you have a Subdl or
OpenSubtitles key: two or three ranges of the file (its first 64 KiB, its last 64 KiB, and the part of its index
that lists subtitle times, at most 2 MiB), to align files found by name with the file's own subtitles and to compute
the moviehash above. The certificate is verified, only an https address on a public host is opened (see **Addresses on
your own network**), and no redirect is followed. What it reads stays on this computer; the address is not written to the plugin's log.

**The subtitle-track check** (`ffprobe`, before a play, when a release's languages are not known) reads the same
address, so it checks the certificate too: the plugin tells ffprobe to verify it, gives it only an https address,
and does not run the check with an ffprobe that cannot verify. When the certificate does not check out the request
and your key are never sent and the release is played without that check.

**Redirects.** A stream server can answer with a redirect to another address, and the key would go with it. Only the
plugin's own check of the stream (one two-byte request) follows a redirect, and only to an https address on a public
host; the subtitle-track check, the player and the subtitle timing check are given the address it ended at and
follow none themselves. A redirect anywhere else is refused before anything is sent there, and that copy is not played; when every copy is
refused this way, the popout says the server tried to move the episode to an address that isn't safe. The player and
the track check need FFmpeg 8.1 or later for this (FFmpeg 8.0 and 8.0.1, the 8.0 versions Arch shipped, cannot be told
to follow no redirect): with an older FFmpeg the player is not given the address (the popout says to update FFmpeg and close the
player window), and the track check is not used.
TorBox's servers have not redirected in any play recorded while this was written.

**Addresses on your own network.** Some addresses come from a service's answer: a stream, a cover, a TVmaze picture, a
subtitle file. The plugin's own requests to them (its check of the stream and the subtitle timing check included) must
not reach a device on your network through a name that only looks public. So the plugin looks the name up once, keeps
only public addresses and connects to one of those; the certificate must still match the name. When there is none,
nothing is sent, the log says `not_public` with the addresses it got, and for a stream the popout says "Your network gave
no public address for the video server, so the episode wasn't opened." What this does not cover:
- **The player and `ffprobe`** look the name up again themselves. The plugin's check has just refused a name without a
  public address, but they are not given the address it saw (with an address in place of the name, FFmpeg does not tell
  the server which name it wants, which many hosts need). There the certificate check is what stops another server.
- **A proxy you set** (`https_proxy`) is given the name and looks it up itself, so the address is the proxy's choice.
- **"Fake IP" DNS**, which some VPN and proxy apps use, answers every name with an address from `198.18.0.0/15`. That is
  not a public address, so with it no episode plays and no cover loads: turn that setting off.
- **The services' own fixed addresses** (AniList, TorBox, Real-Debrid and the others named above) are written in the
  plugin, not taken from an answer, so they are asked as usual: https, with the certificate checked.
- **Servers you added yourself** (Prowlarr, Jackett, an add-on's own requests) may be on your network, as they should.

The plugin never joins a torrent swarm: nothing is uploaded to other peers, and nothing is fetched
from a package registry while it runs.
