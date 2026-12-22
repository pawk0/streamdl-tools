#!/usr/bin/env python3
"""Find media files that are probably missing HLS/DASH fragments.

Before StreamDL PR #63, yt-dlp ran with skip_unavailable_fragments on (its default): a
segment that still failed after its retries (typically an expired signed URL returning 403)
was skipped and the task was still marked completed. Before PRs #102 and #103, a resumed
download could also skip several segments in a row, and a crash or failed write could leave a
partial segment before the full one, or write a segment twice. This script scans folders of
finished downloads and flags files that look affected. It is strictly read-only: it never modifies,
moves or deletes media files. The only things it writes are the reports you ask for.

Checks, from most to least reliable:

  1. duration   Actual duration (container and every stream) against an expected duration
                from --expected (a CSV/JSON mapping you supply). The only check that sees a
                missing ending. StreamDL itself keeps no record of a finished task's duration
                or source URL (tasks live only in memory), so without --expected this check
                cannot run and such files are reported as "unknown", never as "ok".
                Without an expected duration, video and audio tracks of very different
                lengths are still flagged (one track was cut short), with medium confidence.
                A file somewhat longer than expected may contain repeated data (a segment
                written twice, or partly and then in full).
  2. timestamps A dropped segment leaves a jump in the presentation timestamps, because
                yt-dlp joins segments without rewriting them. Verified with ffmpeg 6.1 and
                yt-dlp 2026.11: for HLS the jump survives yt-dlp's MPEG-TS -> MP4 fixup and
                a -c copy remux to MKV; for DASH (fragmented MP4 and WebM) it survives the
                video+audio merge into MP4/MKV/WebM and the FixupDuplicateMoov remux, also
                with a stale global sidx, because ffmpeg places fragments by their tfdt.
                ffmpeg closes up jumps over 10 s when it remuxes MPEG-TS. Usually the audio frames
                then no longer line up at that point, which is reported as a possible splice.
                Repeated data: in raw segment data, a backward jump followed by the same packets
                again is a segment written twice or partly. A remux rewrites the timestamps but
                not the packets, so there the same packets coming twice in a row show it.
                MP3 files made by StreamDL's audio extraction are re-encoded with fresh
                timestamps, and fragmented MP4 without tfdt runs its timestamps on, so this
                check cannot see gaps in either (reported as not checkable).
  3. continuity Only for files still in segment form (detected by content, not extension):
                raw MPEG-TS: continuity-counter errors from ffmpeg's demuxer (logged only at
                debug level); raw fragmented MP4 (DASH): holes in the moof sequence numbers.
                Merged or remuxed files keep neither.
  4. bitrate    Size / duration compared with other files of the same type in the same
                folder. Context only, never the basis of a flag.

Requires ffprobe and ffmpeg on PATH (or --ffprobe / --ffmpeg). Python 3.9+, stdlib only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import statistics
import struct
import subprocess
import sys
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

MEDIA_EXTENSIONS = {".mp4", ".mkv", ".webm", ".ts", ".m4a", ".mp3"}
STAGING_DIR_NAME = ".streamdl-incomplete"  # StreamDL's folder for unfinished downloads
# yt-dlp leftovers of unfinished work: name.mp4.part, name.mp4.ytdl, name.mp4.part-Frag3.part,
# name.temp.mp4 (merge/fixup output in progress).
UNFINISHED_RE = re.compile(r"(\.part|\.ytdl|\.part-frag\d+(\.part)?|\.temp\.[^.]+)$", re.IGNORECASE)

# Length differences up to this are normal rounding (intact files were within about 0.03 s, but
# expected durations are often rounded to whole seconds).
ROUNDING_SECONDS = 0.5
# A file longer than expected by more than the tolerance, but by no more than both of these, may
# contain repeated segments. Beyond them the expected duration is more likely for another file.
MAX_REPEAT_SECONDS = 60.0
MAX_REPEAT_FRACTION = 0.2
# ffmpeg's -dts_delta_threshold: remuxing MPEG-TS closes up timestamp jumps longer than this.
REMUX_MAX_JUMP_SECONDS = 10.0
# Packagers that restart continuity counters do it in every segment (a few seconds each). Breaks
# rarer than one per this many seconds don't fit that pattern.
ISOLATED_BREAK_SECONDS = 30.0

# Audio codecs whose packets all last equally long, and how far (seconds) a step between two packets
# may be off. Matroska rounds timestamps to 1 ms.
FIXED_FRAME_AUDIO = {"aac", "ac3", "eac3", "mp2"}
AUDIO_STEP_SLACK = 0.0015
# Repeated content: shortest run of packets that counts, and how many packets at the cut may differ
# (truncated, or merged with the next one).
MIN_REPEAT_PACKETS = 5
CUT_PACKETS = 3
# Shorter repeats need a second track to confirm them: pure tones repeat by themselves for a moment.
SHORT_REPEAT_SECONDS = 1.0

FLAGGED_VERDICTS = ("truncated", "gap", "repeated", "splice")
CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1, "": 0}


# --------------------------------------------------------------------------- data


@dataclass
class Expected:
    seconds: float | None = None
    playlist: str | None = None
    source: str = ""          # where the expected duration came from, for the report
    problem: str | None = None  # why an entry yielded no duration


@dataclass
class Flag:
    kind: str        # "truncated" | "gap" | "repeated" | "splice"
    confidence: str  # "high" | "medium" | "low"
    detail: str


@dataclass
class Result:
    path: str
    size: int | None = None
    duration: float | None = None
    stream_durations: dict[str, float | None] = field(default_factory=dict)
    expected: float | None = None
    expected_source: str = ""
    verdict: str = "unknown"
    confidence: str = ""
    details: list[str] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)
    checks_skipped: list[str] = field(default_factory=list)
    bitrate_kbps: float | None = None
    context: list[str] = field(default_factory=list)
    # internal
    flags: list[Flag] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    format_name: str = ""
    format_start: float | None = None
    length_doubt: str = ""  # within tolerance, but off by more than rounding explains
    shortfall: float = 0.0  # seconds missing compared with the expected duration
    repeats: int = 0        # places where check 2 found the same packets twice
    resets: bool = False    # check 2 found other backward jumps (e.g. inserted ads)

    def skip(self, check: str, reason: str) -> None:
        self.checks_skipped.append(f"{check}: {reason}")


# --------------------------------------------------------------------------- helpers


def fmt_time(seconds: float | None) -> str:
    """0:04.0 / 1:02:03.4"""
    if seconds is None or math.isnan(seconds):
        return "?"
    sign = "-" if seconds < 0 else ""
    seconds = round(abs(seconds), 1)  # round first so 59.97 shows as 1:00.0, not 0:60.0
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h >= 1:
        return f"{sign}{int(h)}:{int(m):02d}:{s:04.1f}"
    return f"{sign}{int(m)}:{s:04.1f}"


def parse_duration(value: object) -> float | None:
    """Seconds as a number, "123.4", "2:03", "1:02:03.5" or "00:00:12.023000000"."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 and math.isfinite(value) else None
    text = str(value).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        return None
    if len(parts) > 3 or any(p < 0 or not math.isfinite(p) for p in parts):
        return None
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return total


def norm_key(text: str) -> str:
    """Normalize a path or filename for matching mapping entries (Unicode form, case on Windows)."""
    return os.path.normcase(unicodedata.normalize("NFC", text))


def ff_input(path: str) -> str:
    """Path as an ffmpeg input: the file: prefix stops names like 'a:b.mp4' or '-x.mp4' from
    being read as a protocol or an option. The file protocol does not URL-decode, so '%' is safe."""
    return "file:" + os.path.abspath(path)


# --------------------------------------------------------------------------- expected durations


class ExpectedDurations:
    """Mapping file → expected duration per file, matched by absolute path, path relative to a
    scanned folder, or bare filename."""

    def __init__(self) -> None:
        self.entries: dict[str, Expected] = {}
        self.used: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def load(cls, path: str) -> ExpectedDurations:
        self = cls()
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
        rows: list[tuple[str, object, object]] = []
        if path.lower().endswith(".json") or text.lstrip()[:1] in "[{":
            data = json.loads(text)
            if isinstance(data, dict):
                for name, val in data.items():
                    if isinstance(val, dict):
                        rows.append((name, val.get("duration"), val.get("playlist") or val.get("url")))
                    elif isinstance(val, str) and re.match(r"^(https?://|.*\.(m3u8|mpd)$)", val, re.I):
                        rows.append((name, None, val))
                    else:
                        rows.append((name, val, None))
            elif isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("filename") or item.get("file") or item.get("path") or item.get("name")
                    if name:
                        rows.append((str(name), item.get("duration"), item.get("playlist") or item.get("url")))
            else:
                raise ValueError("JSON must be an object or a list of objects")
        else:
            try:
                dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            reader = list(csv.reader(io.StringIO(text), dialect))
            if not reader:
                return self
            header = [h.strip().lower() for h in reader[0]]
            name_col = next((header.index(h) for h in ("filename", "file", "path", "name") if h in header), None)
            if name_col is not None:
                dur_col = header.index("duration") if "duration" in header else None
                pl_col = next((header.index(h) for h in ("playlist", "url") if h in header), None)
                body = reader[1:]
            else:  # no header: filename, duration[, playlist]
                name_col, dur_col, pl_col, body = 0, 1, 2, reader
            for r in body:
                if len(r) <= name_col or not r[name_col].strip():
                    continue
                get = lambda c: r[c].strip() if c is not None and c < len(r) and r[c].strip() else None  # noqa: E731
                rows.append((r[name_col].strip(), get(dur_col), get(pl_col)))

        for name, dur, playlist in rows:
            seconds = parse_duration(dur)
            exp = Expected(seconds=seconds, playlist=playlist or None, source="mapping file")
            if dur not in (None, "") and seconds is None:
                exp.problem = f"unparseable duration {dur!r} in mapping file"
            self.entries[norm_key(name)] = exp
        return self

    def lookup(self, file_path: str, roots: list[str]) -> tuple[str, Expected] | None:
        candidates = [os.path.abspath(file_path)]
        for root in roots:
            try:
                rel = os.path.relpath(file_path, root)
            except ValueError:  # different drive on Windows
                continue
            if not rel.startswith(".."):
                candidates += [rel, rel.replace(os.sep, "/")]
        candidates.append(os.path.basename(file_path))
        for c in candidates:
            key = norm_key(c)
            if key in self.entries:
                with self._lock:
                    self.used.add(key)
                return key, self.entries[key]
        return None


class PlaylistFetcher:
    """Last-resort expected duration: re-fetch the playlist and add up #EXTINF (or read an MPD's
    mediaPresentationDuration). Signed URLs that expired during the download have probably
    expired again, so failures are expected and reported, not fatal."""

    def __init__(self, headers: dict[str, str], timeout: float) -> None:
        self.headers = {"User-Agent": "Mozilla/5.0 (media-check)"} | headers
        self.timeout = timeout
        self._cache: dict[str, tuple[float | None, str]] = {}
        self._lock = threading.Lock()

    def _read(self, ref: str) -> str:
        if re.match(r"^https?://", ref, re.I):
            req = urllib.request.Request(ref, headers=self.headers)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - http(s) only
                return resp.read(20_000_000).decode("utf-8", "replace")
        with open(ref, encoding="utf-8", errors="replace") as f:
            return f.read()

    def duration(self, ref: str) -> tuple[float | None, str]:
        with self._lock:
            if ref in self._cache:
                return self._cache[ref]
        try:
            result = self._duration(ref, depth=0)
        except urllib.error.HTTPError as e:
            hint = " (the signed URL has probably expired)" if e.code in (401, 403, 410) else ""
            result = (None, f"playlist fetch failed: HTTP {e.code}{hint}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            result = (None, f"playlist fetch failed: {e}")
        with self._lock:
            self._cache[ref] = result
        return result

    def _duration(self, ref: str, depth: int) -> tuple[float | None, str]:
        text = self._read(ref)
        if "<MPD" in text[:4000]:
            return mpd_duration(text)
        if "#EXTM3U" not in text[:1024]:
            raise ValueError("not an HLS playlist or DASH manifest")
        lines = [ln.strip() for ln in text.splitlines()]
        if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
            if depth > 2:
                raise ValueError("too many nested master playlists")
            # All variants of a master playlist have the same length: use the first.
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF"):
                    uri = next((u for u in lines[i + 1:] if u and not u.startswith("#")), None)
                    if uri:
                        return self._duration(urllib.parse.urljoin(ref, uri) if "://" in ref
                                              else os.path.join(os.path.dirname(ref), uri), depth + 1)
            raise ValueError("master playlist lists no variant")
        total = 0.0
        count = 0
        for ln in lines:
            m = re.match(r"#EXTINF:\s*([0-9.]+)", ln)
            if m:
                total += float(m.group(1))
                count += 1
        if not count:
            raise ValueError("playlist has no #EXTINF entries")
        note = f"sum of {count} #EXTINF in playlist"
        if "#EXT-X-ENDLIST" not in text:
            note += " (no #EXT-X-ENDLIST: live/event playlist, total may not be the full length)"
        return total, note


def iso_duration(text: str) -> float | None:
    """xs:duration as used in MPDs: PT1H2M3.5S, P1DT2H, PT12.0S."""
    m = re.fullmatch(r"\s*P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?\s*",
                     text)
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (float(x) if x else 0.0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def mpd_duration(text: str) -> tuple[float | None, str]:
    """Length of a DASH manifest: mediaPresentationDuration, else the sum of Period@duration."""
    mpd_tag = re.search(r"<MPD\b[^>]*>", text, re.S)
    attrs = mpd_tag.group(0) if mpd_tag else ""
    live = re.search(r'\btype="dynamic"', attrs) is not None
    m = re.search(r'\bmediaPresentationDuration="([^"]+)"', attrs)
    total = iso_duration(m.group(1)) if m else None
    how = "MPD mediaPresentationDuration"
    if total is None:
        periods = [iso_duration(p) for p in re.findall(r'<Period\b[^>]*?\bduration="([^"]+)"', text, re.S)]
        if periods and all(p is not None for p in periods):
            total, how = sum(periods), f"sum of {len(periods)} MPD Period durations"
    if total is None:
        return None, "MPD gives no duration" + (" (live manifest)" if live else "")
    if live:
        how += ' (type="dynamic": live manifest, total may not be the full length)'
    return total, how


# --------------------------------------------------------------------------- fragmented MP4 (DASH)


@dataclass
class Fragment:
    offset: int
    sequence: int | None
    tfdt: dict[int, int]  # track_ID -> baseMediaDecodeTime


@dataclass
class FragmentedMP4:
    fragments: list[Fragment]
    timescales: dict[int, int]  # track_ID -> mdhd timescale

    @property
    def has_tfdt(self) -> bool:
        return any(f.tfdt for f in self.fragments)


def _children(buf: bytes, start: int, end: int):
    """(type, start, size) of the boxes in buf[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack_from(">I4s", buf, pos)
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size, header = struct.unpack_from(">Q", buf, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield typ.decode("latin-1"), pos, size
        pos += size


def scan_fragmented_mp4(path: str, max_box: int = 64 << 20) -> FragmentedMP4 | None:
    """Fragment sequence numbers (mfhd) and start times (tfdt) of a fragmented MP4, reading only
    box headers, moov and moof boxes (media data is skipped). None when the file has no moof."""
    fragments: list[Fragment] = []
    timescales: dict[int, int] = {}
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        file_size = f.tell()
        pos = 0
        while pos + 8 <= file_size:
            f.seek(pos)
            head = f.read(16)
            if len(head) < 8:
                break
            size, typ_b = struct.unpack_from(">I4s", head)
            typ = typ_b.decode("latin-1")
            header = 8
            if size == 1 and len(head) >= 16:
                size, header = struct.unpack_from(">Q", head, 8)[0], 16
            elif size == 0:
                size = file_size - pos
            if size < header:
                break  # damaged: stop rather than guess
            if typ in ("moov", "moof") and size <= max_box:
                f.seek(pos)
                buf = f.read(size)
                if typ == "moov":
                    _read_moov(buf, header, timescales)
                else:
                    fragments.append(_read_moof(buf, header, pos))
            pos += size
    if not fragments:
        return None
    return FragmentedMP4(fragments, timescales)


def _read_moov(buf: bytes, header: int, timescales: dict[int, int]) -> None:
    for typ, start, size in _children(buf, header, len(buf)):
        if typ != "trak":
            continue
        track_id = timescale = None
        for t2, s2, z2 in _children(buf, start + 8, start + size):
            if t2 == "tkhd" and s2 + 32 <= s2 + z2:
                version = buf[s2 + 8]
                track_id = struct.unpack_from(">I", buf, s2 + (28 if version == 1 else 20))[0]
            elif t2 == "mdia":
                for t3, s3, _ in _children(buf, s2 + 8, s2 + z2):
                    if t3 == "mdhd":
                        version = buf[s3 + 8]
                        timescale = struct.unpack_from(">I", buf, s3 + (28 if version == 1 else 20))[0]
        if track_id is not None and timescale:
            timescales[track_id] = timescale


def _read_moof(buf: bytes, header: int, offset: int) -> Fragment:
    frag = Fragment(offset=offset, sequence=None, tfdt={})
    for typ, start, size in _children(buf, header, len(buf)):
        if typ == "mfhd" and size >= 16:
            frag.sequence = struct.unpack_from(">I", buf, start + 12)[0]
        elif typ == "traf":
            track_id = None
            decode_time = None
            for t2, s2, z2 in _children(buf, start + 8, start + size):
                if t2 == "tfhd" and z2 >= 16:
                    track_id = struct.unpack_from(">I", buf, s2 + 12)[0]
                elif t2 == "tfdt" and z2 >= 16:
                    if buf[s2 + 8] == 1 and z2 >= 20:
                        decode_time = struct.unpack_from(">Q", buf, s2 + 12)[0]
                    else:
                        decode_time = struct.unpack_from(">I", buf, s2 + 12)[0]
            if track_id is not None and decode_time is not None:
                frag.tfdt[track_id] = decode_time
    return frag


# --------------------------------------------------------------------------- scanning


def iter_media_files(targets: list[str], recursive: bool) -> tuple[list[str], list[str]]:
    """Media files under the targets, and what was skipped as unfinished (for the summary)."""
    found: list[str] = []
    skipped: list[str] = []

    def consider(path: str) -> None:
        name = os.path.basename(path)
        if UNFINISHED_RE.search(name):
            skipped.append(path)
        elif os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS:
            found.append(path)

    for target in targets:
        if os.path.isfile(target):
            consider(target)
            continue
        for dirpath, dirnames, filenames in os.walk(target):
            # Never descend into StreamDL's staging folder: everything there is unfinished.
            for d in list(dirnames):
                if d == STAGING_DIR_NAME:
                    skipped.append(os.path.join(dirpath, d) + os.sep)
                    dirnames.remove(d)
            if not recursive:
                dirnames.clear()
            dirnames.sort()
            for name in sorted(filenames):
                consider(os.path.join(dirpath, name))
    return sorted(set(found)), skipped


class Checker:
    def __init__(self, args: argparse.Namespace, expected: ExpectedDurations | None,
                 fetcher: PlaylistFetcher, roots: list[str]) -> None:
        self.args = args
        self.expected = expected
        self.fetcher = fetcher
        self.roots = roots

    # -- ffprobe

    def run(self, cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace",  # noqa: S603
                              stdin=subprocess.DEVNULL, check=False)

    def probe(self, path: str) -> tuple[dict | None, str]:
        proc = self.run([
            self.args.ffprobe, "-v", "error", "-of", "json",
            "-show_entries",
            "format=duration,format_name,start_time:"
            "stream=index,codec_type,codec_name,duration,start_time:stream_tags:stream_disposition=attached_pic",
            "-i", ff_input(path),
        ])
        if proc.returncode != 0:
            msg = (proc.stderr.strip().splitlines() or ["ffprobe failed"])[-1]
            return None, msg.replace(ff_input(path) + ": ", "").replace(ff_input(path), path)
        try:
            return json.loads(proc.stdout), ""
        except json.JSONDecodeError as e:
            return None, f"ffprobe output unreadable: {e}"

    # -- per file

    def check(self, path: str) -> Result:
        r = Result(path=path)
        try:
            r.size = os.path.getsize(path)
        except OSError as e:
            r.verdict, r.details = "unreadable", [f"cannot stat file: {e}"]
            return r

        info, err = self.probe(path)
        fmt = (info or {}).get("format") or {}
        streams = [
            s for s in (info or {}).get("streams") or []
            if s.get("codec_type") in ("video", "audio")
            and not (s.get("disposition") or {}).get("attached_pic")  # cover art / thumbnails
        ]
        if info is None or not streams:
            r.verdict = "unreadable"
            r.details.append(f"ffprobe could not read it: {err}" if info is None
                             else "no audio or video stream found")
            return r

        r.format_name = fmt.get("format_name", "")
        r.format_start = parse_float(fmt.get("start_time"))
        r.duration = parse_duration(fmt.get("duration"))
        labels: dict[int, str] = {}
        for s in streams:
            label = f"{s['codec_type']}#{s['index']}({s.get('codec_name', '?')})"
            labels[s["index"]] = label
            dur = parse_duration(s.get("duration"))
            if dur is None:  # Matroska/WebM keep per-stream length in a DURATION tag
                tags = s.get("tags") or {}
                dur = next((parse_duration(v) for k, v in tags.items() if k.upper().startswith("DURATION")), None)
            r.stream_durations[label] = dur
        if r.duration is None:
            known = [d for d in r.stream_durations.values() if d is not None]
            r.duration = max(known) if known else None
        if r.duration and r.size:
            r.bitrate_kbps = r.size * 8 / r.duration / 1000

        self.check_duration(r)
        if self.args.fast:
            r.skip("timestamps", "--fast")
            r.skip("continuity", "--fast")
            decide(r)
            return r

        frag = None
        if "mp4" in r.format_name.split(","):
            try:
                frag = scan_fragmented_mp4(path)
            except OSError as e:
                r.notes.append(f"could not read MP4 boxes: {e}")
        self.check_timestamps(r, streams, labels, raw="mpegts" in r.format_name or frag is not None)
        if frag is not None and not frag.has_tfdt and "timestamps" in r.checks_run:
            # Without tfdt, a demuxer runs the timestamps on across a missing fragment.
            r.checks_run.remove("timestamps")
            r.skip("timestamps", "fragmented MP4 without tfdt: timestamps run on across a lost "
                   "fragment, so gaps are invisible this way")
        if "mpegts" in r.format_name:
            self.check_continuity(r)
        elif frag is not None:
            self.check_fragments(r, frag)
        else:
            r.skip("continuity", "not raw MPEG-TS or fragmented MP4 "
                   "(remuxed/merged files keep no continuity counters or fragment numbers)")
        decide(r)
        return r

    # -- check 1

    def tolerance(self, expected: float) -> float:
        return max(self.args.tolerance_seconds, expected * self.args.tolerance_percent / 100)

    def check_duration(self, r: Result) -> None:
        exp: Expected | None = None
        if self.expected is not None:
            hit = self.expected.lookup(r.path, self.roots)
            if hit:
                exp = hit[1]
        expected = exp.seconds if exp else None
        source = exp.source if exp else ""
        problem = exp.problem if exp else None
        if exp and expected is None and exp.playlist:
            expected, how = self.fetcher.duration(exp.playlist)
            if expected is None:
                problem = how
            else:
                source = f"playlist ({how})"

        durations = {"container": r.duration, **r.stream_durations}
        known = {k: v for k, v in durations.items() if v is not None}

        if expected is None or expected <= 0:
            why = problem or ("no expected duration for this file in the mapping file" if self.expected
                              else "no expected duration known (StreamDL keeps none; pass --expected)")
            r.skip("duration", why + "; a missing ending cannot be detected")
        elif not known:
            r.skip("duration", "ffprobe reported no duration")
        else:
            r.expected, r.expected_source = expected, source
            r.checks_run.append("duration")
            tol = self.tolerance(expected)
            worst_name, worst = min(known.items(), key=lambda kv: kv[1])
            shortfall = r.shortfall = expected - worst
            if shortfall > tol:
                which = "file" if worst_name == "container" else worst_name
                r.flags.append(Flag("truncated", "high",
                                    f"{which} is {fmt_time(worst)} long, expected {fmt_time(expected)}: "
                                    f"{shortfall:.1f} s ({shortfall / expected:.0%}) missing "
                                    f"(tolerance {tol:.1f} s)"))
            else:
                self.check_excess(r, expected, max(known.values()) - expected, shortfall, tol)

        # Without an expected duration, tracks of very different length still show a cut.
        stream_known = {k: v for k, v in r.stream_durations.items() if v is not None}
        if len(stream_known) >= 2:
            (short_name, short), (long_name, long) = (min(stream_known.items(), key=lambda kv: kv[1]),
                                                      max(stream_known.items(), key=lambda kv: kv[1]))
            tol = self.tolerance(long)
            if long - short > tol:
                r.flags.append(Flag("truncated", "medium",
                                    f"{short_name} is {fmt_time(short)} but {long_name} is {fmt_time(long)}: "
                                    f"one track was probably cut short ({long - short:.1f} s difference)"))

    def check_excess(self, r: Result, expected: float, excess: float, shortfall: float, tol: float) -> None:
        """The file is not too short: is it longer than expected, or short by a closed-up skip?"""
        longer = f"file is {excess:.1f} s LONGER than the expected {fmt_time(expected)}"
        live = "live" in r.expected_source  # the playlist may have been fetched before it was complete
        if excess > tol:
            if not live and excess <= min(MAX_REPEAT_SECONDS, expected * MAX_REPEAT_FRACTION):
                r.flags.append(Flag("repeated", "low",
                                    f"{longer}: a segment may have been written twice, or partly and then in "
                                    "full (or the mapping entry is for a different file)"))
                return
            r.notes.append(f"{longer}: " + ("the live playlist probably did not list everything" if live else
                                            "the mapping entry is probably for a different file"))
            r.checks_run.remove("duration")
            r.skip("duration", "expected duration does not match this file (file is longer)")
            r.expected = None
        elif excess > ROUNDING_SECONDS and not live:
            r.length_doubt = (f"{longer}: within the tolerance, but a segment may have been written twice, "
                              "or partly and then in full")
        elif shortfall > REMUX_MAX_JUMP_SECONDS and "mpegts" not in r.format_name:
            r.length_doubt = (f"file is {shortfall:.1f} s shorter than the expected {fmt_time(expected)}: within "
                              f"the tolerance, but skipped segments of more than {REMUX_MAX_JUMP_SECONDS:.0f} s "
                              "in a row leave no timestamp jump after a remux")

    # -- check 2

    def check_timestamps(self, r: Result, streams: list[dict], labels: dict[int, str],
                         raw: bool) -> None:
        """raw: the file is still in segment form, so its timestamps are the original ones."""
        wanted: dict[int, str] = {}
        for s in streams:
            if s.get("codec_name") == "mp3":
                r.skip(f"timestamps[{labels[s['index']]}]",
                       "MP3 is re-encoded by the audio extraction, which rewrites timestamps; "
                       "gaps are invisible (not checkable this way)")
            else:
                wanted[s["index"]] = labels[s["index"]]
        if not wanted:
            return

        cmd = [self.args.ffprobe, "-v", "error", "-show_data_hash", "crc32", "-show_entries",
               "packet=stream_index,pts_time,dts_time,duration_time,size,data_hash,flags", "-of", "compact=p=0",
               "-i", ff_input(r.path)]
        pts: dict[int, list[tuple[float, float]]] = {i: [] for i in wanted}
        stored: dict[int, list[tuple[float, str]]] = {i: [] for i in wanted}  # (dts, content) in file order
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,  # noqa: S603
                                    stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", bufsize=1 << 16)
        except OSError as e:
            r.skip("timestamps", f"could not run ffprobe: {e}")
            return
        err_lines: list[str] = []
        t = threading.Thread(target=lambda: err_lines.extend(proc.stderr.readlines()), daemon=True)
        t.start()
        assert proc.stdout is not None
        for line in proc.stdout:
            fields = dict(kv.split("=", 1) for kv in line.strip().split("|") if "=" in kv)
            try:
                idx = int(fields.get("stream_index", -1))
            except ValueError:
                continue
            if idx not in pts:
                continue
            p = parse_float(fields.get("pts_time"))
            d = parse_float(fields.get("dts_time"))
            if p is None:
                p = d
            if p is None:
                continue
            pts[idx].append((p, parse_float(fields.get("duration_time")) or 0.0))
            if d is not None:
                stored[idx].append((d, " ".join(
                    fields.get(k, "") for k in ("size", "data_hash", "flags"))))
        proc.wait()
        t.join(timeout=5)
        if proc.returncode != 0 and not any(pts.values()):
            r.skip("timestamps", "ffprobe could not list packets: "
                   + (err_lines[-1].strip() if err_lines else f"exit {proc.returncode}"))
            return

        dts_resets, repeats = find_backward_jumps(stored, self.args.gap_min_seconds)
        r.resets = any(dts_resets.values())

        per_stream_gaps: dict[str, list[tuple[float, float]]] = {}
        checked = 0
        for idx, packets in pts.items():
            label = wanted[idx]
            if len(packets) < 3:
                stored.pop(idx)
                r.skip(f"timestamps[{label}]", f"only {len(packets)} timestamped packets")
                continue
            checked += 1
            packets.sort()  # B-frames are stored out of display order
            steps = [b[0] - a[0] for a, b in zip(packets, packets[1:])]
            positive = [s for s in steps if s > 0]
            median = statistics.median(positive) if positive else 0.0
            threshold = max(self.args.gap_min_seconds, self.args.gap_factor * median)
            origin = packets[0][0]  # only steps matter, not where the stream starts
            gaps = []
            for i, step in enumerate(steps):
                if step > threshold:
                    # MP4 stores durations as DTS deltas, so the packet before a hole "lasts" across it:
                    # trust a packet's own duration only when it is close to the usual step.
                    dur = packets[i][1]
                    start = packets[i][0] + (dur if 0 < dur <= 2 * max(median, 1e-6) else median)
                    gaps.append((start - origin, packets[i + 1][0] - start))
            per_stream_gaps[label] = gaps
            if dts_resets[idx]:
                r.notes.append(f"{label}: timestamps jump backwards {len(dts_resets[idx])} time(s) "
                               f"(stream discontinuity or reset); gap positions are less reliable")

        if not checked:
            return
        r.checks_run.append("timestamps")
        for idx, found in repeats.items():
            if not found:
                continue
            r.repeats = max(r.repeats, len(found))
            origin = pts[idx][0][0] if pts[idx] else 0.0
            shown = ", ".join(f"{length:.1f} s from {fmt_time(at - origin)}" for at, length in found[:10])
            more = f" (+{len(found) - 10} more)" if len(found) > 10 else ""
            r.flags.append(Flag("repeated", "high",
                                f"{wanted[idx]}: the same packets are stored twice in a row in {len(found)} "
                                f"place(s): {shown}{more} (a segment written twice, or partly and then in full)"))
        copies = {} if raw or r.repeats else find_repeated_content(stored)
        self.report_copies(r, copies, stored, wanted)
        per_stream_gaps = drop_explained_gaps(r, copies, stored, wanted, per_stream_gaps)
        if not raw:
            self.check_splices(r, streams, copies, stored, wanted, per_stream_gaps)
        gapped = {k: v for k, v in per_stream_gaps.items() if v}
        if not gapped:
            return
        all_agree = len(gapped) == len(per_stream_gaps)
        confidence = "high" if all_agree and not r.resets else "medium"
        for label, gaps in gapped.items():
            shown = ", ".join(f"{g:.1f} s at {fmt_time(at)}" for at, g in gaps[:10])
            more = f" (+{len(gaps) - 10} more)" if len(gaps) > 10 else ""
            r.flags.append(Flag("gap", confidence, f"{label}: {len(gaps)} timestamp jump(s): {shown}{more}"))
        if not all_agree:
            clean = [k for k in per_stream_gaps if k not in gapped]
            r.notes.append(f"no jump in {', '.join(clean)}: may be a source-side dropout rather than a lost segment")
        if r.resets:
            r.notes.append("HLS discontinuities (e.g. inserted ads) can also cause jumps")

    def report_copies(self, r: Result, copies: dict[int, list[Copy]], stored: dict[int, list[tuple[float, str]]],
                      labels: dict[int, str]) -> None:
        for idx, found in copies.items():
            if not found:
                continue
            r.repeats = max(r.repeats, len(found))
            support = [copy_support(c, idx, copies, stored) for c in found]
            confidence = max(support, key=CONFIDENCE_RANK.__getitem__)
            origin = stored[idx][0][0]
            shown = ", ".join(f"{c.join - c.start:.1f} s from {fmt_time(c.start - origin)}" for c in found[:10])
            more = f" (+{len(found) - 10} more)" if len(found) > 10 else ""
            why = {"high": "", "medium": "; no other track can confirm it",
                   "low": "; another track does not repeat there, so this may be a still or looping picture"}[confidence]
            r.flags.append(Flag("repeated", confidence,
                                f"{labels[idx]}: the same packets are stored twice in a row in {len(found)} "
                                f"place(s): {shown}{more} (a segment written twice, or partly and then in full{why})"))

    def check_splices(self, r: Result, streams: list[dict], copies: dict[int, list[Copy]],
                      stored: dict[int, list[tuple[float, str]]], labels: dict[int, str],
                      gaps: dict[str, list[tuple[float, float]]]) -> None:
        """Closing up a skip shifts all tracks by one amount, which rarely is a whole number of
        audio frames: one step between two audio packets is then a few ms off."""
        known = [(c.start - stored[i][0][0], c.end - stored[i][0][0]) for i, found in copies.items() for c in found]
        known += [(at, at + length) for found in gaps.values() for at, length in found]
        for s in streams:
            idx = s["index"]
            if idx not in stored or s.get("codec_name") not in FIXED_FRAME_AUDIO:
                continue
            origin = stored[idx][0][0]
            places = [(at - origin, off) for at, off in irregular_steps(stored[idx])
                      if not any(a - 1.0 <= at - origin <= b + 1.0 for a, b in known)]
            if not places:
                continue
            shown = ", ".join(f"{fmt_time(at)} ({off * 1000:+.0f} ms)" for at, off in places[:10])
            more = f" (+{len(places) - 10} more)" if len(places) > 10 else ""
            detail = f"{labels[idx]}: audio frames don't line up in {len(places)} place(s): {shown}{more}"
            if (stored[idx][-1][0] - origin) / len(places) < ISOLATED_BREAK_SECONDS:
                r.notes.append(f"{detail}; too often for skipped segments, probably how the source was packaged")
            elif REMUX_MAX_JUMP_SECONDS < r.shortfall <= self.tolerance(r.expected or 0.0):
                r.flags.append(Flag("gap", "medium", f"{detail}; together with the {r.shortfall:.1f} s missing "
                                    "from the expected length, segments were probably skipped there"))
            elif r.expected is not None:  # the duration check already says whether anything is missing
                r.notes.append(f"{detail}: a splice, e.g. skipped segments, an inserted ad or a stream restart")
            else:
                r.flags.append(Flag("splice", "low",
                                    f"{detail}: more than {REMUX_MAX_JUMP_SECONDS:.0f} s of segments may have been "
                                    "skipped there; an inserted ad, a stream restart or a repeated still "
                                    "picture looks the same"))

    # -- check 3

    def check_continuity(self, r: Result) -> None:
        # ffmpeg logs "Continuity check failed" only at debug level; -c copy avoids decoding.
        cmd = [self.args.ffmpeg, "-nostdin", "-hide_banner", "-v", "debug",
               "-i", ff_input(r.path), "-map", "0", "-c", "copy", "-f", "null", "-"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,  # noqa: S603
                                    stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
        except OSError as e:
            r.skip("continuity", f"could not run ffmpeg: {e}")
            return
        # Stream probing reads the start of the file and seeks back, so breaks there are logged
        # more than once. Count only what is logged after probing (all of it if the marker is absent).
        events: list[tuple[bool, str]] = []
        after_probe = False
        assert proc.stderr is not None
        for line in proc.stderr:
            if "After avformat_find_stream_info()" in line:
                after_probe = True
            elif "Continuity check failed" in line or "Packet corrupt" in line:
                events.append((after_probe, line))
        if after_probe:
            events = [e for e in events if e[0]]
        per_pid: dict[str, int] = {}
        corrupt_dts: list[float] = []
        for _, line in events:
            m = re.search(r"Continuity check failed for pid (\d+)", line)
            if m:
                per_pid[m.group(1)] = per_pid.get(m.group(1), 0) + 1
                continue
            m = re.search(r"Packet corrupt \(stream = \d+, dts = (-?\d+)\)", line)
            if m:
                corrupt_dts.append(int(m.group(1)) / 90000)  # MPEG-TS 90 kHz clock
        proc.wait()
        if proc.returncode != 0 and not per_pid:
            r.skip("continuity", f"ffmpeg exited with {proc.returncode}")
            return
        r.checks_run.append("continuity")
        if not per_pid:
            return
        breaks = max(per_pid.values())
        unexplained = breaks - r.repeats  # every repeated stretch breaks the counters once
        # Positions: corrupt packets near each other belong to the same break.
        positions: list[float] = []
        for t in sorted(corrupt_dts):
            if not positions or t - positions[-1] > 1.0:
                positions.append(t)
        where = ""
        if positions:
            base = r.format_start or 0.0
            where = " near " + ", ".join(fmt_time(p - base) for p in positions[:10])
            if r.format_start is None:
                where += " (raw stream time)"
        has_ts_gap = any(f.kind == "gap" for f in r.flags)
        if unexplained <= 0 and not has_ts_gap:
            r.notes.append(f"MPEG-TS continuity counter broke {breaks} time(s){where}, explained by the repeated data")
            return
        if has_ts_gap:
            confidence = "high"
        elif "timestamps" in r.checks_run and r.resets:
            confidence = "low"
            r.notes.append("continuity errors along with backward timestamp jumps: possibly an inserted ad "
                           "or a stream restart")
        elif "timestamps" in r.checks_run and (r.duration or 0.0) / unexplained >= ISOLATED_BREAK_SECONDS:
            confidence = "medium"
            r.notes.append("continuity errors without timestamp jumps, too few for a packager that restarts "
                           "counters per segment: lost TS packets or a cut-off segment")
        elif "timestamps" in r.checks_run:
            # Counters break but timestamps run on: some packagers restart the counters in every
            # segment, which looks like this without anything being lost.
            confidence = "low"
            r.notes.append("continuity errors without timestamp jumps: possibly a packager that restarts "
                           "counters per segment, or isolated lost TS packets")
        else:
            confidence = "medium"
        r.flags.append(Flag("gap", confidence,
                            f"MPEG-TS continuity counter broke {breaks} time(s){where}"))

    # -- check 3 for DASH that stayed fragmented MP4

    def check_fragments(self, r: Result, frag: FragmentedMP4) -> None:
        """yt-dlp joins DASH fragments as they are, so each moof keeps its mfhd sequence number.
        A skipped fragment leaves a hole in the numbering, whatever the timestamps say."""
        frags = frag.fragments
        seqs = [f.sequence for f in frags]
        if len(frags) < 2 or any(s is None for s in seqs):
            r.skip("continuity", f"fragmented MP4 with {len(frags)} fragment(s) or no sequence numbers")
            return
        steps = [b - a for a, b in zip(seqs, seqs[1:])]
        if any(s <= 0 for s in steps):
            r.skip("continuity", "fragment sequence numbers are not increasing (packager-specific numbering)")
            return
        r.checks_run.append("continuity")
        usual = statistics.mode(steps)
        if usual != 1:
            r.notes.append(f"fragment sequence numbers usually step by {usual}")
        if seqs[0] > usual:
            r.context.append(f"first fragment is number {seqs[0]} (a missing first segment would look like this; "
                             "so would a stream that simply numbers from there)")
        breaks = [i for i, s in enumerate(steps) if s > usual]
        if not breaks:
            return
        missing = sum(steps[i] // usual - 1 for i in breaks)
        where = []
        for i in breaks[:10]:
            after = frags[i + 1]
            label = f"#{seqs[i]}→#{seqs[i + 1]}"
            track = next((t for t in after.tfdt if t in frag.timescales and t in frags[0].tfdt), None)
            if track is not None:
                at = (after.tfdt[track] - frags[0].tfdt[track]) / frag.timescales[track]
                label += f" (resumes at {fmt_time(at)})"
            where.append(label)
        if any(f.kind == "gap" for f in r.flags):
            confidence = "high"
        elif frag.has_tfdt:
            confidence = "low"
            r.notes.append("fragment numbers skip but timestamps run on: possibly packager numbering, "
                           "not a lost fragment")
        else:
            confidence = "medium"  # timestamps can't show the gap here, so this is the only evidence
        r.flags.append(Flag("gap", confidence,
                            f"{missing} DASH fragment(s) missing from the numbering: " + ", ".join(where)))


def find_backward_jumps(
        stored: dict[int, list[tuple[float, str]]], min_reset: float,
) -> tuple[dict[int, list[float]], dict[int, list[tuple[float, float]]]]:
    """Places where a stream's decode timestamps jump backwards, from its (dts, content) packets in
    file order. Returns per stream the plain resets (dts before the jump; only jumps over
    min_reset) and the repeats (start, length): jumps after which the packets just before the
    jump come again, with the same timestamps and content. Inserted ads jump back too, but don't
    repeat what precedes them."""
    resets: dict[int, list[float]] = {}
    repeats: dict[int, list[tuple[float, float]]] = {}
    contradicted: list[float] = []  # jumps where a stream clearly holds different packets
    for idx, packets in stored.items():
        resets[idx], repeats[idx] = [], []
        jumps = [i for i in range(1, len(packets)) if packets[i][0] < packets[i - 1][0]]
        for n, i in enumerate(jumps):
            back_to, prev = packets[i][0], packets[i - 1][0]
            run_start = jumps[n - 1] if n else 0
            run_end = jumps[n + 1] if n + 1 < len(jumps) else len(packets)
            first = i
            while first > run_start and packets[first - 1][0] >= back_to:
                first -= 1
            last = i
            while last < run_end and packets[last][0] <= prev:
                last += 1
            before, after = packets[first:i], packets[i:last]
            # Not all need to match: the packets at the cut are truncated or merged with the next.
            matches = len(set(before) & set(after))
            shorter = min(len(before), len(after))
            if matches >= 2 and matches >= shorter / 2:
                repeats[idx].append((back_to, prev - back_to))
                continue
            if shorter >= 5:
                contradicted.append(prev)
            if prev - back_to > min_reset:
                resets[idx].append(prev)
    # Silent audio can match by chance, so every stream has to agree.
    for idx, found in repeats.items():
        for at, length in list(found):
            if any(abs(at + length - c) <= 1.0 for c in contradicted):
                found.remove((at, length))
                if length > min_reset:
                    resets[idx].append(at + length)
    return resets, repeats


@dataclass
class Copy:
    """A stretch of packets stored twice in a row (decode timestamps)."""
    start: float  # of the first copy
    join: float   # where the second copy starts
    end: float    # of the second copy


def find_repeated_content(stored: dict[int, list[tuple[float, str]]]) -> dict[int, list[Copy]]:
    """Per stream, the places where a run of packets is followed at once by the same packets.
    Still pictures and silence repeat by themselves: they are left out because they hold few
    different packets, go on repeating, or don't start at a keyframe like a segment does."""
    result: dict[int, list[Copy]] = {}
    for idx, packets in stored.items():
        result[idx] = []
        content = [c for _, c in packets]
        latest: dict[str, int] = {}
        i = 0
        while i < len(content):
            lag = i - latest.get(content[i], i)
            if not lag:
                latest[content[i]] = i
                i += 1
                continue
            n = 0  # length of the run that repeats what came `lag` packets earlier
            while i + n < len(content) and content[i + n] == content[i + n - lag]:
                latest[content[i + n]] = i + n
                n += 1
            if (n >= MIN_REPEAT_PACKETS and lag - CUT_PACKETS <= n <= lag
                    and " K" in content[i] and distinct(content[i - lag:i]) >= 0.5):
                result[idx].append(Copy(packets[i - lag][0], packets[i][0], packets[i + n - 1][0]))
            i += n
    return {idx: [c for c in found if c.join - c.start >= SHORT_REPEAT_SECONDS or confirmed(c, idx, result)]
            for idx, found in result.items()}


def distinct(items: list[str]) -> float:
    return len(set(items)) / len(items) if items else 0.0


def confirmed(copy: Copy, idx: int, copies: dict[int, list[Copy]]) -> bool:
    """Does another stream repeat from the same place?"""
    return any(abs(c.start - copy.start) <= 1.0 for other, found in copies.items() if other != idx for c in found)


def copy_support(copy: Copy, idx: int, copies: dict[int, list[Copy]],
                 stored: dict[int, list[tuple[float, str]]]) -> str:
    """Confidence in a repeat: high when another stream repeats at the same place, low when
    another stream has new content during the second copy, medium when none can tell."""
    if confirmed(copy, idx, copies):
        return "high"
    for other, packets in stored.items():
        if other == idx:
            continue
        earlier = {c for t, c in packets if t < copy.join - 0.5}
        second = [c for t, c in packets if copy.join + 0.5 <= t <= copy.end - 0.5]
        if len(second) >= MIN_REPEAT_PACKETS and sum(c not in earlier for c in second) >= len(second) / 2:
            return "low"
    return "medium"


def drop_explained_gaps(r: Result, copies: dict[int, list[Copy]], stored: dict[int, list[tuple[float, str]]],
                        labels: dict[int, str], gaps: dict[str, list[tuple[float, float]]],
                        ) -> dict[str, list[tuple[float, float]]]:
    """Remuxing repeated data can leave a forward jump in or next to it, no longer than the
    repeated stretch: nothing is missing there."""
    every = [c for found in copies.values() for c in found]
    kept: dict[str, list[tuple[float, float]]] = {}
    dropped = 0
    for idx, label in labels.items():
        if label not in gaps:
            continue
        origin = stored[idx][0][0] if stored.get(idx) else 0.0
        kept[label] = [(at, length) for at, length in gaps[label]
                       if not any(c.start - origin - 0.5 <= at <= c.end - origin + 0.5
                                  and length <= c.join - c.start + 0.5 for c in every)]
        dropped += len(gaps[label]) - len(kept[label])
    if dropped:
        r.notes.append(f"{dropped} timestamp jump(s) next to the repeated data left out: remuxing it causes them")
    return kept


def irregular_steps(packets: list[tuple[float, str]]) -> list[tuple[float, float]]:
    """(time, deviation) where two packets are not the usual step apart. The first and last few
    are ignored: encoder priming and trimming change them."""
    times = [t for t, _ in packets]
    steps = [b - a for a, b in zip(times, times[1:])]
    if len(steps) < 10:
        return []
    usual = statistics.median(steps)
    return [(times[i + 1], step - usual) for i, step in enumerate(steps)
            if 2 <= i < len(steps) - 2 and abs(step - usual) > AUDIO_STEP_SLACK]


def parse_float(text: str | None) -> float | None:
    if text is None or text in ("", "N/A"):
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def decide(r: Result) -> None:
    if r.flags:
        best = max(r.flags, key=lambda f: (CONFIDENCE_RANK[f.confidence], -FLAGGED_VERDICTS.index(f.kind)))
        r.verdict, r.confidence = best.kind, best.confidence
        r.details = [f"[{f.kind}, {f.confidence}] {f.detail}" for f in
                     sorted(r.flags, key=lambda f: -CONFIDENCE_RANK[f.confidence])]
        r.details += ([r.length_doubt] if r.length_doubt else []) + r.notes
        return
    if "duration" in r.checks_run:
        r.verdict = "ok"
        gap_checked = "timestamps" in r.checks_run and not any(s.startswith("timestamps") for s in r.checks_skipped)
        if r.length_doubt:
            r.confidence = "low"
            r.details = [r.length_doubt] + r.notes
        elif gap_checked:
            r.confidence = "high"
            r.details = ["duration matches the expected length and no timestamp jumps"] + r.notes
        else:
            r.confidence = "medium"
            r.details = ["duration matches the expected length; a single dropped segment in the middle "
                         "(shorter than the tolerance) could not be ruled out"] + r.notes
        return
    r.verdict, r.confidence = "unknown", "low"
    found_nothing = [c for c in r.checks_run if c != "duration"]
    msg = "no usable expected duration, so a missing ending cannot be detected (it looks like a shorter, valid file)"
    if found_nothing:
        msg += f"; {', '.join(found_nothing)} found nothing"
    if "timestamps" in r.checks_run and "mpegts" not in r.format_name:
        msg += (f"; in a file remuxed from MPEG-TS, a skip over {REMUX_MAX_JUMP_SECONDS:.0f} s can leave no trace")
    r.details = [msg] + r.notes


def add_bitrate_context(results: list[Result]) -> None:
    """Check 4: context only. Compare each file's average bitrate with others in the same folder."""
    groups: dict[tuple[str, str], list[Result]] = {}
    for r in results:
        if r.bitrate_kbps:
            groups.setdefault((os.path.dirname(r.path), os.path.splitext(r.path)[1].lower()), []).append(r)
    for members in groups.values():
        if len(members) < 3:
            for r in members:
                r.context.append(f"bitrate {r.bitrate_kbps:.0f} kb/s (too few similar files to compare)")
            continue
        median = statistics.median(m.bitrate_kbps for m in members)
        for r in members:
            ratio = r.bitrate_kbps / median if median else 1
            note = f"bitrate {r.bitrate_kbps:.0f} kb/s, folder median {median:.0f} kb/s"
            if ratio < 0.5 or ratio > 2:
                note += f" ({ratio:.1f}x, unusual; weak signal only)"
            r.context.append(note)


# --------------------------------------------------------------------------- output

COLUMNS = ["path", "verdict", "size_bytes", "actual_duration_s", "stream_durations", "expected_duration_s",
           "expected_source", "confidence", "details", "checks_run", "checks_skipped",
           "bitrate_kbps", "context"]


def row(r: Result) -> dict:
    return {
        "path": r.path,
        "verdict": r.verdict,
        "size_bytes": r.size,
        "actual_duration_s": round(r.duration, 3) if r.duration is not None else None,
        "stream_durations": {k: (round(v, 3) if v is not None else None) for k, v in r.stream_durations.items()},
        "expected_duration_s": round(r.expected, 3) if r.expected is not None else None,
        "expected_source": r.expected_source,
        "confidence": r.confidence,
        "details": r.details,
        "checks_run": r.checks_run,
        "checks_skipped": r.checks_skipped,
        "bitrate_kbps": round(r.bitrate_kbps, 1) if r.bitrate_kbps else None,
        "context": r.context,
    }


def write_csv(results: list[Result], out) -> None:
    w = csv.DictWriter(out, fieldnames=COLUMNS)
    w.writeheader()
    for r in results:
        d = row(r)
        d["stream_durations"] = "; ".join(f"{k}={'?' if v is None else v}" for k, v in d["stream_durations"].items())
        for k in ("details", "checks_run", "checks_skipped", "context"):
            d[k] = " | ".join(d[k])
        w.writerow({k: "" if v is None else v for k, v in d.items()})


def summary(results: list[Result], skipped_unfinished: list[str], unused_mapping: list[str], fast: bool) -> str:
    counts: dict[str, int] = {}
    for r in results:
        counts[r.verdict] = counts.get(r.verdict, 0) + 1
    order = [*FLAGGED_VERDICTS, "unreadable", "unknown", "ok"]
    lines = [f"Scanned {len(results)} file(s): " + ", ".join(f"{counts[v]} {v}" for v in order if v in counts)]
    if skipped_unfinished:
        lines.append(f"Skipped {len(skipped_unfinished)} unfinished item(s) (.part/.ytdl/staging folder).")
    splices = [r for r in results if r.verdict == "splice"]
    flagged = [r for r in results if r.verdict in FLAGGED_VERDICTS and r not in splices]
    flagged.sort(key=lambda r: (-CONFIDENCE_RANK[r.confidence], r.path))
    if flagged:
        lines.append("\nProbably damaged (consider downloading again):")
        for r in flagged:
            lines.append(f"  [{r.verdict}, {r.confidence}] {r.path}")
            lines.append(f"      {r.details[0]}")
    if splices:
        lines.append("\nPossible splices (play these places: skipped segments, or just an ad or a restart):")
        lines += [f"  {r.path}: {r.details[0]}" for r in splices]
    unreadable = [r for r in results if r.verdict == "unreadable"]
    if unreadable:
        lines.append("\nUnreadable:")
        lines += [f"  {r.path}: {r.details[0]}" for r in unreadable]
    doubtful = [r for r in results if r.verdict == "ok" and r.length_doubt]
    if doubtful:
        lines.append("\nLength within the tolerance, but off by more than rounding (worth a look):")
        lines += [f"  {r.path}: {r.details[0]}" for r in doubtful]
    if counts.get("unknown"):
        lines.append(f"\n{counts['unknown']} file(s) are 'unknown': no usable expected duration was available, so a "
                     "missing ending could not be checked.\nThese are NOT confirmed fine. Add their expected "
                     "durations with --expected to check them.")
    if fast:
        lines.append("\n--fast: only the duration check ran; gaps in the middle were not looked for.")
    if unused_mapping:
        lines.append(f"\n{len(unused_mapping)} mapping entr{'y' if len(unused_mapping) == 1 else 'ies'} matched no "
                     "scanned file: " + ", ".join(unused_mapping[:5]) + (" ..." if len(unused_mapping) > 5 else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Flag downloaded media files that are probably missing HLS/DASH fragments. Read-only.",
        epilog="Mapping file (--expected): CSV with columns filename,duration[,playlist] (header optional), "
               "or JSON {\"name.mp4\": 3600.5, \"other.mkv\": {\"playlist\": \"https://.../index.m3u8\"}} "
               "or [{\"filename\": ..., \"duration\": ...}]. Filenames may be bare names, paths relative to a "
               "scanned folder, or absolute paths. Durations: seconds or [h:]m:s.")
    p.add_argument("folders", nargs="+", help="folders (or individual files) to scan")
    p.add_argument("--expected", metavar="FILE", help="CSV/JSON mapping of filename to expected duration")
    p.add_argument("--csv", metavar="PATH", help="write the per-file table as CSV (UTF-8 with BOM, opens in Excel)")
    p.add_argument("--json", metavar="PATH", help="write the per-file table as JSON")
    p.add_argument("--fast", action="store_true", help="run only the duration check (skip packet and TS scans)")
    p.add_argument("--tolerance-seconds", type=float, default=2.0, metavar="S",
                   help="duration shortfall tolerance, absolute part (default 2)")
    p.add_argument("--tolerance-percent", type=float, default=2.0, metavar="P",
                   help="duration shortfall tolerance, relative part; the larger one applies (default 2)")
    p.add_argument("--gap-min-seconds", type=float, default=1.0, metavar="S",
                   help="smallest timestamp jump reported as a gap (default 1)")
    p.add_argument("--gap-factor", type=float, default=10.0, metavar="X",
                   help="a jump must also exceed X times the stream's median packet step (default 10)")
    p.add_argument("--no-recursive", dest="recursive", action="store_false", help="do not descend into subfolders")
    p.add_argument("--jobs", "-j", type=int, default=min(4, os.cpu_count() or 1), help="files checked in parallel")
    p.add_argument("--header", action="append", default=[], metavar="'Name: value'",
                   help="HTTP header for playlist re-fetches (repeatable), e.g. 'Referer: https://site/'")
    p.add_argument("--timeout", type=float, default=20.0, help="playlist fetch timeout in seconds (default 20)")
    p.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable")
    p.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg executable")
    p.add_argument("--quiet", "-q", action="store_true", help="no progress lines")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    for exe in (args.ffprobe, args.ffmpeg):
        try:
            subprocess.run([exe, "-version"], capture_output=True, check=True, stdin=subprocess.DEVNULL)  # noqa: S603
        except (OSError, subprocess.CalledProcessError):
            print(f"error: cannot run {exe!r}; install ffmpeg or pass --ffprobe/--ffmpeg", file=sys.stderr)
            return 2
    missing = [f for f in args.folders if not os.path.exists(f)]
    if missing:
        print("error: not found: " + ", ".join(missing), file=sys.stderr)
        return 2

    expected = None
    if args.expected:
        try:
            expected = ExpectedDurations.load(args.expected)
        except (OSError, ValueError) as e:
            print(f"error: cannot read {args.expected}: {e}", file=sys.stderr)
            return 2
    headers = {}
    for h in args.header:
        name, sep, value = h.partition(":")
        if not sep:
            print(f"error: --header must look like 'Name: value', got {h!r}", file=sys.stderr)
            return 2
        headers[name.strip()] = value.strip()

    roots = [os.path.abspath(f) for f in args.folders if os.path.isdir(f)]
    files, skipped_unfinished = iter_media_files(args.folders, args.recursive)
    if not files:
        print("No media files found.", file=sys.stderr)
    checker = Checker(args, expected, PlaylistFetcher(headers, args.timeout), roots)

    done = 0
    lock = threading.Lock()

    def work(path: str) -> Result:
        nonlocal done
        try:
            r = checker.check(path)
        except Exception as e:  # noqa: BLE001 - one odd file must not stop the scan
            r = Result(path=path, verdict="unreadable", details=[f"internal error: {type(e).__name__}: {e}"])
        with lock:
            done += 1
            if not args.quiet:
                print(f"[{done}/{len(files)}] {r.verdict:<10} {path}", file=sys.stderr, flush=True)
        return r

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(work, files))
    add_bitrate_context(results)

    if args.csv:
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            write_csv(results, f)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump([row(r) for r in results], f, indent=2, ensure_ascii=False)
    if not args.csv and not args.json:
        write_csv(results, sys.stdout)

    unused = []
    if expected is not None:
        unused = [k for k in expected.entries if k not in expected.used]
    print("\n" + summary(results, skipped_unfinished, unused, args.fast), file=sys.stderr)
    return 1 if any(r.verdict in FLAGGED_VERDICTS for r in results) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
