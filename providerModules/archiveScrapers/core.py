# -*- coding: utf-8 -*-
"""
archiveScrapers core - scrapes the Internet Archive (archive.org) for torrents.

Every archive.org item has an official torrent ("<identifier>_archive.torrent",
web-seeded by archive.org itself). Its info-hash is exposed as `btih` on that
file's entry in the item metadata API, so we can hand Prism/Seren a magnet
exactly like any other torrent provider.

Two providers share this code:
  * archiveorg        (torrent) - magnet rows, for debrid cache checks
  * archiveorg_direct (direct)  - plain HTTPS download links, played without debrid

Torrent result rows follow the a4kScrapers/Seren contract:
    scraper, hash, magnet, package ('single' | 'season' | 'show'),
    release_title, size (MB), seeds, [episode_size (MB)]
"""

import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from urllib.parse import quote
except ImportError:  # pragma: no cover
    from urllib import quote

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/%s"
TRACKERS = (
    "http://bt1.archive.org:6969/announce",
    "http://bt2.archive.org:6969/announce",
)

SEARCH_ROWS = 60          # items pulled from the search API
MAX_METADATA = 20         # items we inspect in detail
WORKERS = 8
REQUEST_TIMEOUT = 12
TOTAL_BUDGET = 25         # seconds, whole scrape

# Fallback mode: wait for every other provider to finish, and only search
# archive.org when they found nothing playable (after the user's filters).
# Set to False to always search, alongside the other providers.
FALLBACK_ONLY = True
MAX_WAIT = 90             # seconds, upper bound on waiting for other providers
PROVIDER_PREFIX = "archiveorg"

USER_AGENT = "Mozilla/5.0 (Kodi) archiveScrapers/1.0"

VIDEO_EXT = (".mp4", ".mkv", ".avi", ".m4v", ".mov", ".mpg", ".mpeg",
             ".ogv", ".webm", ".wmv", ".flv", ".ts", ".m2ts", ".divx", ".vob")
JUNK_NAME = re.compile(r"(?:^|[/._ -])(sample|trailer|teaser|preview|extras?)(?:[/._ -]|$)", re.I)

# words that mean "not the actual film/episode" unless the user asked for them
BLACKLIST = ("trailer", "teaser", "review", "reaction", "featurette", "commentary",
             "podcast", "behind the scenes", "making of", "promo", "clip", "clips",
             "interview", "radio", "audiobook", "soundtrack", "ost", "remix",
             "parody", "fan made", "fanmade", "fan film", "explained", "recap",
             "lecture", "analysis", "gameplay", "walkthrough", "rifftrax")


def get_all_relative_py_files(file):
    files = os.listdir(os.path.dirname(file))
    return [f[:-3] for f in files if f.endswith(".py") and not f.startswith("__")]


def log(msg, level="debug"):
    try:
        import xbmc
        lvl = {"debug": xbmc.LOGDEBUG, "info": xbmc.LOGINFO,
               "warning": xbmc.LOGWARNING, "error": xbmc.LOGERROR}.get(level, xbmc.LOGDEBUG)
        xbmc.log("[archiveScrapers] %s" % msg, lvl)
    except Exception:
        print("[archiveScrapers] %s" % msg)


# --------------------------------------------------------------------------- text helpers

def ascii_clean(text):
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c) and 31 < ord(c) < 127)


def clean(text):
    text = ascii_clean(text).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def lucene_phrase(text):
    """Make a safe quoted Lucene phrase from a title."""
    text = ascii_clean(text)
    text = re.sub(r'[\\"+\-!(){}\[\]^~*?:/|&]', " ", text)
    return '"%s"' % re.sub(r"\s+", " ", text).strip()


def to_int(value, default=0):
    try:
        if isinstance(value, list):
            value = value[0]
        return int(float(value))
    except (TypeError, ValueError, IndexError):
        return default


def as_text(value):
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return str(value or "")


def has_blacklisted(item_title, wanted_titles):
    t = " %s " % clean(item_title)
    wanted = " ".join(" %s " % w for w in wanted_titles)
    for word in BLACKLIST:
        w = " %s " % word
        if w in t and w not in wanted:
            return True
    return False


def quality_from_height(height):
    if height >= 1800:
        return "2160p"
    if height >= 900:
        return "1080p"
    if height >= 600:
        return "720p"
    if height >= 400:
        return "480p"
    if height > 0:
        return "SD"
    return ""


def codec_tag(fmt, name):
    s = ("%s %s" % (fmt, name)).lower()
    if "265" in s or "hevc" in s:
        return "x265"
    if "264" in s or "mpeg4" in s or name.lower().endswith(".mp4"):
        return "x264"
    if "ogg" in s or name.lower().endswith(".ogv"):
        return "Theora"
    if "matroska" in s or name.lower().endswith(".mkv"):
        return "MKV"
    if "mpeg2" in s or name.lower().endswith((".mpg", ".mpeg", ".vob")):
        return "MPEG2"
    return ""


def episode_patterns(season, episode):
    s, e = int(season), int(episode)
    return [
        re.compile(r"(?<![a-z0-9])s[ ._-]?0*%d[ ._-]*e[ ._-]?0*%d(?!\d)" % (s, e), re.I),
        re.compile(r"(?<!\d)0*%dx0*%d(?!\d)" % (s, e), re.I),
        re.compile(r"season[ ._-]*0*%d\b.*?\b(?:episode|ep|e)[ ._-]*0*%d(?!\d)" % (s, e), re.I),
    ]


def season_pattern(season):
    s = int(season)
    return re.compile(r"(?:season[ ._-]*0*%d(?!\d)|(?<![a-z0-9])s[ ._-]?0*%d(?![0-9]|[ ._-]*e[ ._-]?\d))" % (s, s), re.I)


ANY_SEASON = re.compile(r"(?:season[ ._-]*\d+|(?<![a-z0-9])s\d{1,2}(?!\d))", re.I)
ANY_EPISODE = re.compile(r"(?:(?<![a-z0-9])s[ ._-]?\d{1,2}[ ._-]*e[ ._-]?\d{1,3}|(?<!\d)\d{1,2}x\d{2,3}(?!\d))", re.I)


# --------------------------------------------------------------------------- scraper

class ArchiveSources(object):
    """Provider for Prism / Seren. Set `direct = True` in a subclass for direct links."""

    direct = False

    def __init__(self, *args, **kwargs):
        self._cancel = threading.Event()
        self._deadline = 0
        self.scraper_name = "archiveorg_direct" if self.direct else "archiveorg"
        self._session = None

    # ---- Prism hooks -------------------------------------------------------
    def cancel_operations(self):
        self._cancel.set()

    def movie(self, title, year, imdb=None, simple_info=None, info=None, **kwargs):
        self._start()
        try:
            if self._defer_to_others():
                return []
            return self._movie(title, year, simple_info or {})
        except Exception as e:
            log("movie scrape failed: %s" % e, "error")
            return []

    def episode(self, simple_info, all_info=None, **kwargs):
        self._start()
        try:
            if self._defer_to_others():
                return []
            return self._episode(simple_info or {}, all_info or {})
        except Exception as e:
            log("episode scrape failed: %s" % e, "error")
            return []

    # ---- fallback mode -----------------------------------------------------
    def _prism_owner(self):
        """Find the Prism/Seren sources object that is running this provider.

        Providers are called from `_get_provider_sources(self, ...)`, so the
        object holding the shared results is `self` in one of our caller frames.
        """
        frame = sys._getframe(1)
        while frame is not None:
            owner = frame.f_locals.get("self")
            if owner is not None and owner is not self and \
                    hasattr(owner, "sources_information") and hasattr(owner, "running_providers"):
                return owner
            frame = frame.f_back
        return None

    @staticmethod
    def _is_ours(source):
        for key in ("scraper", "provider"):
            if str(source.get(key, "")).lower().startswith(PROVIDER_PREFIX):
                return True
        return False

    def _others_found(self, owner):
        """True when another provider produced something the user would see."""
        info = owner.sources_information
        groups = (
            list(info.get("torrentCacheSources", {}).values()),
            list(info.get("hosterSources", {}).values()),
            list(info.get("cloudFiles", [])),
            list(info.get("adaptiveSources", [])),
            list(info.get("directSources", [])),
        )
        theirs = [src for group in groups for src in group
                  if isinstance(src, dict) and not self._is_ours(src)]
        if not theirs:
            return False
        sorter = getattr(owner, "source_sorter", None)
        if sorter is not None and hasattr(sorter, "filter_sources"):
            try:
                # only count what survives the user's quality / size / tag filters
                return len(sorter.filter_sources(theirs)) > 0
            except Exception as e:
                log("could not apply filters, counting all sources: %s" % e, "warning")
        return True

    def _defer_to_others(self):
        """Wait for the other providers; True means they found sources, so stay out."""
        if not FALLBACK_ONLY:
            return False
        owner = self._prism_owner()
        if owner is None:
            return False  # not running under Prism: just scrape
        remaining_of = lambda: [str(r) for r in
                                owner.sources_information["statistics"]["remainingProviders"]
                                if not str(r).lower().startswith(PROVIDER_PREFIX)]
        timeout = to_int(getattr(owner, "timeout", 0), 0) or MAX_WAIT
        wait_until = time.time() + min(MAX_WAIT, max(5, timeout - to_int(getattr(owner, "runtime", 0), 0) - 5))
        while remaining_of():
            if self._cancel.is_set() or getattr(owner, "canceled", False) or time.time() > wait_until:
                log("gave up waiting for other providers: %s" % remaining_of(), "info")
                return True  # no time left to scrape anyway
            time.sleep(0.25)
        found = self._others_found(owner)
        log("other providers %s sources; %s" % (
            "found" if found else "found no", "skipping archive.org" if found else "searching archive.org"), "info")
        # the scrape budget starts now, not when we began waiting
        self._deadline = time.time() + TOTAL_BUDGET
        return found

    # ---- plumbing ----------------------------------------------------------
    def _start(self):
        self._cancel.clear()
        self._deadline = time.time() + TOTAL_BUDGET

    def _stopped(self):
        return self._cancel.is_set() or time.time() > self._deadline

    def _get_json(self, url, params=None):
        if self._stopped():
            return None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        timeout = max(2, min(REQUEST_TIMEOUT, self._deadline - time.time()))
        try:
            if requests is not None:
                if self._session is None:
                    self._session = requests.Session()
                r = self._session.get(url, params=params, headers=headers, timeout=timeout)
                if r.status_code != 200:
                    log("HTTP %s for %s" % (r.status_code, url), "warning")
                    return None
                return r.json()
            import json
            from urllib.request import Request, urlopen
            from urllib.parse import urlencode
            if params:
                url = "%s?%s" % (url, urlencode(params, doseq=True))
            with urlopen(Request(url, headers=headers), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            log("request failed %s: %s" % (url, e), "warning")
            return None

    def _search(self, titles):
        titles = [t for t in titles if clean(t)]
        if not titles:
            return []
        title_q = " OR ".join("title:(%s)" % lucene_phrase(t) for t in titles[:4])
        params = [
            ("q", "(%s) AND mediatype:(movies)" % title_q),
            ("fl[]", "identifier,title,year,date,downloads,item_size"),
            ("sort[]", "downloads desc"),
            ("rows", str(SEARCH_ROWS)), ("page", "1"), ("output", "json"),
        ]
        data = self._get_json(SEARCH_URL, params)
        try:
            return data["response"]["docs"] or []
        except (TypeError, KeyError):
            return []

    def _metadata_many(self, identifiers):
        out = {}
        if not identifiers:
            return out
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(self._get_json, METADATA_URL % quote(i, safe="")): i for i in identifiers}
            for fut in as_completed(futures):
                try:
                    data = fut.result()
                except Exception:
                    data = None
                if data and data.get("files"):
                    out[futures[fut]] = data
        return out

    @staticmethod
    def _torrent_hash(meta):
        for f in meta.get("files", []):
            if f.get("btih") and (f.get("format") == "Archive BitTorrent" or f.get("name", "").endswith(".torrent")):
                return f["btih"].lower()
        return None

    @staticmethod
    def _video_files(meta):
        vids = []
        for f in meta.get("files", []):
            name = f.get("name", "")
            if not name.lower().endswith(VIDEO_EXT) or JUNK_NAME.search(name):
                continue
            vids.append({
                "name": name,
                "size": to_int(f.get("size")),
                "height": to_int(f.get("height")),
                "format": f.get("format", ""),
                            })
        return vids

    def _magnet(self, info_hash, identifier, title):
        dn = quote(ascii_clean(title) or identifier)
        tr = "".join("&tr=%s" % quote(t, safe="") for t in TRACKERS)
        ws = "&ws=%s" % quote("https://archive.org/download/", safe="")
        return "magnet:?xt=urn:btih:%s&dn=%s%s%s" % (info_hash, dn, tr, ws)

    @staticmethod
    def _direct_url(identifier, name):
        return "https://archive.org/download/%s/%s" % (
            quote(identifier, safe=""), quote(name, safe="/"))

    def _direct_row(self, identifier, label, video):
        quality = quality_from_height(video["height"])
        codec = codec_tag(video["format"], video["name"])
        release = " ".join(p for p in (label, quality, codec, "ARCHIVE.ORG") if p)
        return {
            "scraper": self.scraper_name,
            "url": self._direct_url(identifier, video["name"]),
            "release_title": re.sub(r"\s+", " ", ascii_clean(release)).strip(),
            # Prism only knows 4K / 1080p / 720p / SD
            "quality": {"2160p": "4K", "1080p": "1080p", "720p": "720p"}.get(quality, "SD"),
            "size": round(video["size"] / 1024.0 / 1024.0, 2),
            "info": [t for t in (codec, "DIRECT") if t],
        }

    def _row(self, meta, identifier, label, video, package, episode_video=None):
        info_hash = self._torrent_hash(meta)
        if not info_hash:
            return None
        md = meta.get("metadata", {})
        item_title = as_text(md.get("title")) or identifier
        ref = episode_video or video
        quality = quality_from_height(ref["height"])
        codec = codec_tag(ref["format"], ref["name"])
        release = " ".join(p for p in (label, quality, codec, "ARCHIVE.ORG") if p)
        release = re.sub(r"\s+", " ", ascii_clean(release)).strip()

        torrent_mb = round(to_int(meta.get("item_size")) / 1024.0 / 1024.0, 2)
        video_mb = round(video["size"] / 1024.0 / 1024.0, 2)
        row = {
            "scraper": self.scraper_name,
            "hash": info_hash,
            "magnet": self._magnet(info_hash, identifier, item_title),
            "package": package,
            "release_title": release,
            # what actually plays, not every derivative in the item
            "size": video_mb or torrent_mb,
            # archive.org web-seeds every item torrent, so it is always available
            "seeds": 1,
        }
        if episode_video is not None:
            row["episode_size"] = round(episode_video["size"] / 1024.0 / 1024.0, 2)
        return row

    # ---- movies ------------------------------------------------------------
    def _movie(self, title, year, simple_info):
        titles = [title] + [a for a in simple_info.get("aliases", []) if a]
        wanted = []
        for t in titles:
            c = clean(t)
            if c and c not in wanted:
                wanted.append(c)
        year = to_int(year)

        docs = self._search(titles)
        candidates = []
        for d in docs:
            it = as_text(d.get("title"))
            ct = clean(it)
            if not ct or not any(re.search(r"(?:^| )%s(?: |$)" % re.escape(w), ct) for w in wanted):
                continue
            if has_blacklisted(it, wanted):
                continue
            if ANY_EPISODE.search(it):
                continue
            # reject obvious remakes / other films sharing the name
            item_year = to_int(d.get("year")) or to_int(as_text(d.get("date"))[:4])
            title_years = [int(y) for y in re.findall(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", it)]
            if year:
                if title_years and all(abs(y - year) > 1 for y in title_years):
                    continue
                if not title_years and item_year and abs(item_year - year) > 1:
                    continue
            # extra words beyond the title are fine, but not an essay of them
            extra = len(ct.split()) - min(len(w.split()) for w in wanted)
            if extra > 8:
                continue
            candidates.append(d)
            if len(candidates) >= MAX_METADATA:
                break

        metas = self._metadata_many([d["identifier"] for d in candidates])
        results, seen = [], set()
        for d in candidates:
            meta = metas.get(d["identifier"])
            if not meta:
                continue
            vids = self._video_files(meta)
            if not vids:
                continue
            main = max(vids, key=lambda v: (v["height"], v["size"]))
            if main["size"] < 50 * 1024 * 1024:  # < 50 MB: clips, trailers
                continue
            label = "%s %s" % (title, year or "")
            if self.direct:
                row = self._direct_row(d["identifier"], label, main)
                key = row["url"]
            else:
                row = self._row(meta, d["identifier"], label, main, "single")
                key = row and row["hash"]
            if row and key not in seen:
                seen.add(key)
                results.append(row)
        log("movie '%s' (%s): %d results" % (title, year, len(results)), "info")
        return results

    # ---- episodes ----------------------------------------------------------
    def _episode(self, simple_info, all_info):
        show = simple_info.get("show_title") or all_info.get("info", {}).get("tvshowtitle", "")
        season = to_int(simple_info.get("season_number"), -1)
        episode = to_int(simple_info.get("episode_number"), -1)
        if not show or season < 0 or episode < 0:
            return []
        titles = [show] + [a for a in simple_info.get("show_aliases", []) if a]
        wanted = []
        for t in titles:
            c = clean(t)
            if c and c not in wanted:
                wanted.append(c)

        ep_res = episode_patterns(season, episode)
        sea_re = season_pattern(season)
        ep_title = clean(simple_info.get("episode_title", ""))
        # only trust episode titles distinctive enough not to match by accident
        if len(ep_title) < 6 or ep_title in wanted or ep_title.startswith("episode "):
            ep_title = ""

        def title_hit(text):
            if not ep_title:
                return False
            return re.search(r"(?:^| )%s(?: |$)" % re.escape(ep_title), clean(text)) is not None

        def ep_hit(text):
            return any(p.search(text) for p in ep_res) or title_hit(os.path.basename(text))

        docs = self._search(titles)
        candidates = []
        for d in docs:
            it = as_text(d.get("title"))
            ct = clean(it)
            if not ct or not any(re.search(r"(?:^| )%s(?: |$)" % re.escape(w), ct) for w in wanted):
                continue
            if has_blacklisted(it, wanted):
                continue
            if any(p.search(it) for p in ep_res) or title_hit(it):
                kind = "single"
            elif ANY_EPISODE.search(it):
                continue  # a different single episode
            elif sea_re.search(it):
                kind = "season"
            elif ANY_SEASON.search(it):
                continue  # a different season
            else:
                kind = "show"  # collection / complete series / unlabelled pack
            candidates.append((d, kind))
            if len(candidates) >= MAX_METADATA:
                break

        metas = self._metadata_many([d["identifier"] for d, _ in candidates])
        results, seen = [], set()
        sxe = "S%02dE%02d" % (season, episode)
        for d, kind in candidates:
            meta = metas.get(d["identifier"])
            if not meta:
                continue
            vids = self._video_files(meta)
            if not vids:
                continue
            if kind == "single" and self.direct:
                main = max(vids, key=lambda v: (v["height"], v["size"]))
                row = self._direct_row(d["identifier"], "%s %s" % (show, sxe), main)
                key = row["url"]
            elif kind == "single":
                main = max(vids, key=lambda v: (v["height"], v["size"]))
                row = self._row(meta, d["identifier"], "%s %s" % (show, sxe), main, "single")
                key = row and row["hash"]
            else:
                # the requested episode must really be inside the pack
                matches = [v for v in vids if ep_hit(v["name"])]
                if kind == "show" and not matches:
                    # single-season items sometimes number files "Episode 03" only
                    if season == 1 or sea_re.search(as_text(meta.get("metadata", {}).get("title"))):
                        ep_only = re.compile(r"(?:episode|ep|e)[ ._-]*0*%d(?!\d)" % episode, re.I)
                        matches = [v for v in vids if ep_only.search(os.path.basename(v["name"]))]
                if not matches:
                    continue
                ep_file = max(matches, key=lambda v: (v["height"], v["size"]))
                if self.direct:
                    # stream just the episode file out of the pack
                    row = self._direct_row(d["identifier"], "%s %s" % (show, sxe), ep_file)
                    if row["url"] not in seen:
                        seen.add(row["url"])
                        results.append(row)
                    continue
                total = dict(ep_file)
                total["size"] = to_int(meta.get("item_size")) or sum(v["size"] for v in vids)
                label = "%s S%02d" % (show, season) if kind == "season" else "%s Complete" % show
                row = self._row(meta, d["identifier"], label, total, kind, episode_video=ep_file)
                key = row and row["hash"]
            if row and key not in seen:
                seen.add(key)
                results.append(row)
        log("episode '%s' %s: %d results" % (show, sxe, len(results)), "info")
        return results
