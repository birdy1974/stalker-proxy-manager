"""
Media probing for the detail popups (GUI round 3): run the bundled ffmpeg in
analyze mode against a local file or a network stream and extract codec /
resolution / aspect ratio / bitrate / fps / audio info from its stderr — the
same mechanism ffprobe would use, but with the single ffmpeg binary we ship.
"""

from __future__ import annotations

import asyncio
import os
import re
import time

from ..config import FFMPEG_BIN, log
from ..portal.client import is_hls
from . import stream_identity
from .ffmpeg_templates import HLS_INPUT_OPTS

_RE_DURATION = re.compile(
    r"Duration:\s*(\d+):(\d+):([\d.]+)(?:,.*?bitrate:\s*(\d+)\s*kb/s)?", re.I)
_RE_STREAM_VIDEO = re.compile(
    r"Stream .*?:\s*Video:\s*(\w+)[^,]*,[^,]*?,\s*(\d+)x(\d+)(?:.*?)((?:, )?\d+(?:\.\d+)?\s*kb/s)?"
    r"(.*?(\d+(?:\.\d+)?)\s*fps)?", re.I)
_RE_STREAM_AUDIO = re.compile(
    r"Stream .*?:\s*Audio:\s*(\w+)[^,]*,\s*(\d+)\s*Hz,\s*([^,]+)(?:.*?(\d+)\s*kb/s)?", re.I)
_RE_DAR = re.compile(r"DAR\s+([0-9]+:[0-9]+)")
_RE_STREAM_SUBTITLE = re.compile(
    r"Stream\s+#\d+:(\d+)(?:\[[^\]]*\])?(?:\(([^)]*)\))?:\s*Subtitle:\s*([A-Za-z0-9_]+)", re.I)
_RE_STREAM_AV = re.compile(
    r"Stream\s+#\d+:\d+.*?:\s*(Video|Audio):\s*([A-Za-z0-9_]+)", re.I)
_RE_INPUT_FORMAT = re.compile(r"Input #0,\s*([^,]+(?:,[^,]+)*?),\s*from", re.I)

# Wall-clock cap on a single probe. Network streams can be slow to connect and
# to deliver enough data for analysis, so 10s was far too tight; 30s is the
# default (override with SPM_PROBE_TIMEOUT). Failures are NOT cached, so a
# retry after a slow first attempt actually runs again.
PROBE_TIMEOUT = float(os.environ.get("SPM_PROBE_TIMEOUT", "30"))

_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 300  # seconds — probing live streams is expensive

# Every probe table is keyed by target (portal URLs carry a fresh play_token
# per play in _CACHE's case), so without a cap the keyspace is history, not
# configuration: months of GUI popups would accumulate one entry per token
# ever seen, expired ones included - reads checked the TTL but nothing
# evicted. Entries are small; the cap is about the count never stopping.
_CACHE_MAX = 512


def _cache_prune(cache: dict, ttl: float) -> int:
    """Drop expired entries from one probe table; returns how many went."""
    now = time.time()
    stale = [k for k, (at, _value) in cache.items() if now - at >= ttl]
    for key in stale:
        cache.pop(key, None)
    return len(stale)


def _cache_put(cache: dict, key: str, value, ttl: float) -> None:
    """Store one probe result and keep the table bounded.

    Re-putting an existing key refreshes its position, so eviction is by
    least-recently-stored rather than arbitrary; expired entries go before
    live ones are considered.
    """
    cache.pop(key, None)
    cache[key] = (time.time(), value)
    if len(cache) > _CACHE_MAX:
        _cache_prune(cache, ttl)
    while len(cache) > _CACHE_MAX:
        cache.pop(next(iter(cache)), None)


def prune_caches() -> int:
    """Forget every expired probe result (services/janitor.py sweeps hourly;
    `_cache_put` additionally enforces the size cap on the way in)."""
    return (_cache_prune(_CACHE, _CACHE_TTL)
            + _cache_prune(_SUBS_CACHE, _SUBS_CACHE_TTL)
            + _cache_prune(_CODECS_CACHE, _SUBS_CACHE_TTL))


def _probe_args(target: str, *, is_url: bool,
                user_agent: str | None = stream_identity.PLAYER_UA) -> list[str]:
    """ffmpeg argv for one probe. Network streams get the MAG media-player
    identity and the per-input options of the real pipeline (same rules, so
    the probe reflects what the stream path sees - a probe that cannot open an
    HLS playlist would report "no metadata" for a channel that plays fine).

    The default UA is the MAG box's embedded PLAYER identity
    (Lavf53.32.100), not the portal browser identity: play/live.php origins
    answer the browser UA with HTTP 456/403 on the media endpoint while the
    player UA plays (see app/services/stream_identity.py). probe_media walks
    the same short player->browser ladder the stream path does.
    """
    args = [FFMPEG_BIN, "-hide_banner", "-nostdin"]
    if is_url:
        # generous read timeout but a hard wall-clock cap in probe_media
        args += ["-rw_timeout", "15000000", "-reconnect", "1"]
        args += ["-analyzeduration", "2500000", "-probesize", "2500000"]
        # Present the same identity the real ffmpeg pipe presents. A user
        # writing their own -user_agent into a template is unaffected there;
        # the probe always gets an explicit value so a default "Lavf/61.x"
        # can never be refused as an unknown scraper.
        args += ["-user_agent", user_agent or stream_identity.PLAYER_UA]
        origin = target.split("://", 1)[-1].split("/", 1)[0]
        args += ["-referer", f"{target.split('://', 1)[0]}://{origin}/"]
        if is_hls(target):
            args += HLS_INPUT_OPTS
    args += ["-i", target, "-t", "1", "-f", "null", "-"]
    return args


async def probe_duration(path: str) -> float | None:
    """Fast duration-only probe of a local file (no decode, no network flags).

    `ffmpeg -i <file>` prints `Duration: HH:MM:SS.xx` on stderr and exits.
    Used to fill `local_files.duration_s` so the M3U can advertise a real
    `#EXTINF:` instead of live `-1`.
    """
    if not path or not os.path.isfile(path):
        return None
    args = [FFMPEG_BIN, "-hide_banner", "-nostdin", "-i", path]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=15)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return None
    except Exception:  # noqa: BLE001
        return None
    text = (err or b"").decode("utf-8", errors="replace")
    m = _RE_DURATION.search(text)
    if not m:
        return None
    h, mnt, sec = int(m.group(1)), int(m.group(2)), float(m.group(3))
    dur = h * 3600 + mnt * 60 + sec
    return dur if dur > 0 else None


async def probe_media(target: str, *, is_url: bool) -> dict:
    """Return {'duration_s', 'overall_kbps', 'video': {...}, 'audio': [...]}
    or {'error': '...'}. Cached a few minutes per target (successes only)."""
    key = f"{target}|{is_url}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    # local TS-family files: instant pure-python probe (no subprocess); also
    # immune to broken TS demuxers in exotic static ffmpeg builds
    if not is_url:
        from .tsparser import probe_ts
        from pathlib import Path as _P
        if _P(target).suffix.lower() in (".ts", ".m2ts", ".mts"):
            try:
                # Off the event loop: reading the scan window and walking TS
                # packets in pure Python takes tens of ms on a NAS-class CPU,
                # and this runs inside GUI popups while streams are playing.
                out = await asyncio.to_thread(probe_ts, target)
                if "error" not in out:
                    out.setdefault("container", _P(target).suffix.lower().lstrip("."))
                    _cache_put(_CACHE, key, out, _CACHE_TTL)
                    return out
            except Exception:  # noqa: BLE001 - fall through to ffmpeg
                pass

    # Network probes walk the same media-UA ladder as the stream path: an
    # origin that 456/403s the first identity gets one browser-UA attempt
    # before the probe reports "unreachable" for a perfectly playable link.
    uas = stream_identity.ladder(target) if is_url else [None]
    err = b""
    proc = None
    used_ua: str | None = None
    binary_missing = False
    for ua in uas:
        args = _probe_args(target, is_url=is_url, user_agent=ua)
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            try:
                _, err = await asyncio.wait_for(proc.communicate(),
                                                timeout=PROBE_TIMEOUT)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                return {"error": f"probe timed out (>{PROBE_TIMEOUT:.0f}s)"}
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
        except FileNotFoundError:
            binary_missing = True
            break
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}
        elapsed = time.monotonic() - t0
        if not is_url or stream_identity.http_open_error(
                proc.returncode, err.decode("utf-8", "replace"),
                elapsed) is None:
            used_ua = ua
            break
        proc = None
    if binary_missing:
        return {"error": "ffmpeg binary not found"}

    text = err.decode("utf-8", errors="replace")
    # only the INPUT section describes the source; "Output #0, null" lines
    # (decode sinks like wrapped_avframe) would confuse the codec parse
    for stop in ("\nOutput #", "\nStream mapping:"):
        i = text.find(stop)
        if i != -1:
            text = text[:i]
    out: dict = {"video": None, "audio": []}
    container = _RE_INPUT_FORMAT.search(text)
    if container:
        out["container"] = container.group(1).strip().lower()
    m = _RE_DURATION.search(text)
    if m:
        h, mnt, sec = int(m.group(1)), int(m.group(2)), float(m.group(3))
        out["duration_s"] = round(h * 3600 + mnt * 60 + sec, 1)
        if m.group(4):
            out["overall_kbps"] = int(m.group(4))
    for m in _RE_STREAM_VIDEO.finditer(text):
        width, height = int(m.group(2)), int(m.group(3))
        head = text[m.start():].split("\n", 1)[0]
        dar = _RE_DAR.search(head)
        kb = re.search(r"(\d+(?:\.\d+)?)\s*kb/s", head)
        v = {"codec": m.group(1), "width": width, "height": height,
             "ratio": dar.group(1) if dar else None,
             "fps": float(m.group(6)) if m.group(6) else None,
             "kbps": int(float(kb.group(1))) if kb else None}
        out["video"] = v
    for m in _RE_STREAM_AUDIO.finditer(text):
        out["audio"].append({"codec": m.group(1),
                             "rate_hz": int(m.group(2)),
                             "channels": m.group(3).strip(),
                             "kbps": int(m.group(4)) if m.group(4) else None})
    # (group 2 is the language tag ffmpeg prints after the stream index —
    # dut/eng/nl/… — kept because the Matroska nl/en check reads it)
    out["subtitles"] = [{"index": int(m.group(1)), "codec": m.group(3).lower(),
                         "lang": (m.group(2) or "").strip().lower() or None}
                        for m in _RE_STREAM_SUBTITLE.finditer(text)]
    if not out["video"] and not out["audio"] and "duration_s" not in out:
        out = {"error": "no stream info parsed — unreachable or unsupported input"}
        log.warning("probe: unparsed ffmpeg output probably; first lines: %s",
                    "\n".join(text.splitlines()[-3:]))
    elif is_url and used_ua:
        # A UA that produced real metadata is the one the stream path should
        # open with too, so share the learning (next play skips the retry).
        stream_identity.remember(target, used_ua)
    if "error" not in out:
        _cache_put(_CACHE, key, out, _CACHE_TTL)
    return out


# --------------------------------------------------------------------------
# Subtitle-track detection for the dvb/burn template modes.
#
# Unlike probe_media (GUI detail popups, generous timeout) this runs in the
# STREAM START path: a dvb/burn template asks "does this source carry a
# subtitle track we can keep?" before ffmpeg is spawned, and the answer must
# come back fast (8 s cap) and cached (10 min). Returns [{'index', 'codec',
# 'lang'}] ([] = no subtitle track; 'lang' is the ffmpeg tag — dut/eng/nl/… —
# or None when the source does not tag its tracks) or None when the probe
# itself failed - the caller treats None as "no subtitles" so a slow portal
# can never wedge a play.
# --------------------------------------------------------------------------
SUBS_PROBE_TIMEOUT = float(os.environ.get("SPM_SUBS_PROBE_TIMEOUT", "8"))
_SUBS_CACHE: dict[str, tuple[float, list | None]] = {}
_SUBS_CACHE_TTL = 600.0


async def subtitle_streams(target: str, *, is_url: bool,
                           cached_only: bool = False) -> list[dict] | None:
    """Return subtitle metadata, optionally without opening the source.

    MKV portal startup uses cached_only: a separate probe could consume the
    play token or occupy the provider's connection slot before playback opens
    it. None in that mode means unknown, NOT that the source has no subtitles.
    Local files and the MPEG-TS codec gate still probe on a cache miss.
    """
    # The cache key drops the query string: portal links carry a fresh
    # play_token per play, but the FILE (and its subtitle tracks) behind the
    # same path never changes - so a second play of the same movie skips the
    # probe entirely.
    base = target.split("?", 1)[0] if is_url else target
    key = f"{base}|{is_url}"
    hit = _SUBS_CACHE.get(key)
    if hit and time.time() - hit[0] < _SUBS_CACHE_TTL:
        return hit[1]
    if cached_only:
        return None
    # Learned player identity for network URLs (the first-ever probe uses
    # the faithful MAG player UA); local files don't announce anything.
    _ua = stream_identity.learned(target) if is_url else None
    args = _probe_args(target, is_url=is_url, user_agent=_ua)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(),
                                            timeout=SUBS_PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:  # noqa: PERF203
                pass
            return None
    except Exception:  # noqa: BLE001
        return None
    text = err.decode("utf-8", errors="replace")
    i = text.find("\nOutput #")     # only the input section describes the source
    if i != -1:
        text = text[:i]
    # The bundled static ffmpeg build can die inside its (flaky) TS demuxer
    # AFTER printing the stream list - parse whatever was printed.
    subs = [{"index": int(m.group(1)), "codec": m.group(3).lower(),
             "lang": (m.group(2) or "").strip().lower() or None}
            for m in _RE_STREAM_SUBTITLE.finditer(text)]
    if not subs and proc.returncode not in (0, None):
        # nothing parsed AND ffmpeg unhappy: report failure, not "no subs",
        # so the caller logs the difference
        _cache_put(_SUBS_CACHE, key, None, _SUBS_CACHE_TTL)
        return None
    _cache_put(_SUBS_CACHE, key, subs, _SUBS_CACHE_TTL)
    return subs


# --------------------------------------------------------------------------
# A/V codec detection for the spawn-time remux gate (stream_manager).
#
# The remux (copy->mpegts) path must know what it is copying BEFORE ffmpeg is
# spawned: `-bsf:v h264_mp4toannexb` kills the pipe on HEVC/MPEG-2 files (the
# filter aborts with rc=234 and zero output bytes), and audio codecs like
# Vorbis/FLAC/PCM have no berth in MPEG-TS at all. Same cost discipline as
# subtitle_streams: one ffmpeg run in analyze mode, 8 s wall-clock cap, 10 min
# cache keyed without the per-play token. Returns
#   {'video': codec|None, 'audio': codec|None, 'audio_codecs': [codec, ...]}
# (first non-attached-pic video, first audio, all audio codecs) or None when the probe itself
# failed - the caller then leaves the command untouched (status quo).
# --------------------------------------------------------------------------
_CODECS_CACHE: dict[str, tuple[float, dict | None]] = {}


def prime_local_startup_cache(target: str, media: dict | None) -> None:
    """Hydrate (or invalidate) startup-gate caches from scan-persisted data."""
    subs_key = f"{target}|False"
    codecs_key = f"codecs|{target}|False"
    if not media:
        _SUBS_CACHE.pop(subs_key, None)
        _CODECS_CACHE.pop(codecs_key, None)
        return
    subs = media.get("subtitles")
    if isinstance(subs, list):
        _cache_put(_SUBS_CACHE, subs_key, subs, _SUBS_CACHE_TTL)
    video = media.get("video")
    audio = media.get("audio")
    codecs = {
        "video": video.get("codec") if isinstance(video, dict) else None,
        "audio": audio[0].get("codec") if isinstance(audio, list) and audio
                 and isinstance(audio[0], dict) else None,
        "audio_codecs": [a.get("codec") for a in audio
                         if isinstance(a, dict) and a.get("codec")]
                        if isinstance(audio, list) else [],
    }
    if codecs["video"] is not None or codecs["audio"] is not None:
        _cache_put(_CODECS_CACHE, codecs_key, codecs, _SUBS_CACHE_TTL)


def _parse_codecs(text: str) -> dict | None:
    """Extract first video/audio codec names from ffmpeg's stderr banner.

    Input section only (the Output section describes our decode sink). An MP4
    cover image is a video stream too - it is skipped, because `-map 0:v:0`
    addresses the movie, not the attached picture. Returns None when no stream
    line was found at all.
    """
    i = text.find("\nOutput #")
    if i != -1:
        text = text[:i]
    video = audio = None
    audio_codecs = []
    for m in _RE_STREAM_AV.finditer(text):
        end = text.find("\n", m.start())
        line = text[m.start():end if end != -1 else len(text)]
        kind, codec = m.group(1).lower(), m.group(2).lower()
        if kind == "video" and video is None and "(attached pic)" not in line:
            video = codec
        elif kind == "audio":
            audio_codecs.append(codec)
            if audio is None:
                audio = codec
    if video is None and audio is None:
        return None
    return {"video": video, "audio": audio, "audio_codecs": audio_codecs}


async def media_codecs(target: str, *, is_url: bool) -> dict | None:
    """{'video':..., 'audio':...} for the remux gate, or None on probe failure.
    Cached like subtitle_streams (same key discipline, its own table)."""
    base = target.split("?", 1)[0] if is_url else target
    key = f"codecs|{base}|{is_url}"
    hit = _CODECS_CACHE.get(key)
    if hit and time.time() - hit[0] < _SUBS_CACHE_TTL:
        return hit[1]
    _ua = stream_identity.learned(target) if is_url else None
    args = _probe_args(target, is_url=is_url, user_agent=_ua)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(),
                                            timeout=SUBS_PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:  # noqa: PERF203
                pass
            return None
    except Exception:  # noqa: BLE001
        return None
    out = _parse_codecs(err.decode("utf-8", errors="replace"))
    if out is None and proc.returncode not in (0, None):
        _cache_put(_CODECS_CACHE, key, None, _SUBS_CACHE_TTL)
        return None
    _cache_put(_CODECS_CACHE, key, out, _SUBS_CACHE_TTL)
    return out
