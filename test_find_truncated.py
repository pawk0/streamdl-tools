#!/usr/bin/env python3
"""Fixture tests for find_truncated.py. Needs ffmpeg/ffprobe; stdlib only.

    python3 test_find_truncated.py            # run
    python3 test_find_truncated.py --keep DIR # also leave the generated fixtures in DIR

Fixtures follow the handoff: a 12 s HLS stream of 6 x 2 s segments, joined the way yt-dlp's
native HLS downloader does it (raw bytes appended), then remuxed the way yt-dlp's
FFmpegFixupM3u8PP does it (-map 0 -dn -ignore_unknown -c copy -f mp4 -bsf:a aac_adtstoasc).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "find_truncated.py")
FIXTURES: str = ""


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


def join(hls: str, segments: list[int], out: str) -> None:
    with open(out, "wb") as dst:
        for i in segments:
            with open(os.path.join(hls, f"seg{i}.ts"), "rb") as src:
                dst.write(src.read())


def build_fixtures(root: str) -> None:
    hls = os.path.join(root, "_hls")
    os.makedirs(hls)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10",
         "-f", "lavfi", "-i", "sine=duration=12", "-c:v", "libx264", "-g", "20", "-c:a", "aac", "-shortest",
         "-hls_time", "2", "-hls_list_size", "0", "-hls_segment_filename", "seg%d.ts", "index.m3u8"],
        cwd=hls, check=True)
    dl = os.path.join(root, "downloads")
    os.makedirs(dl)
    cases = {"complete": [0, 1, 2, 3, 4, 5], "trunc": [0, 1, 2], "gap": [0, 1, 3, 4, 5]}
    for name, segs in cases.items():
        ts = os.path.join(dl, f"{name}.ts")
        join(hls, segs, ts)
        ff("-i", ts, "-map", "0", "-dn", "-ignore_unknown", "-c", "copy", "-f", "mp4", "-bsf:a", "aac_adtstoasc",
           os.path.join(dl, f"{name}.mp4"))
        ff("-i", ts, "-map", "0", "-c", "copy", os.path.join(dl, f"{name}.mkv"))
        if name != "gap":  # keep only the gapped raw .ts (for check 3)
            os.remove(ts)
    # Audio-only download converted to MP3 by StreamDL's FFmpegExtractAudio
    ff("-i", os.path.join(dl, "gap.ts"), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", os.path.join(dl, "gap.mp3"))
    # Separately downloaded video + audio merged into one file, audio cut at 6 s
    ff("-i", os.path.join(dl, "complete.mp4"), "-i", os.path.join(dl, "trunc.mp4"), "-map", "0:v", "-map", "1:a",
       "-c", "copy", os.path.join(dl, "merged_short_audio.mkv"))
    # Awkward name: Unicode, spaces, %, leading dash, colon-free so it works on Windows too
    shutil.copy(os.path.join(dl, "gap.mp4"), os.path.join(dl, "-weird ü %20 name.mp4"))
    # Not media
    with open(os.path.join(dl, "broken.mp4"), "wb") as f:
        f.write(b"this is not a video" * 100)
    # Unfinished downloads that must be skipped
    shutil.copy(os.path.join(dl, "trunc.mp4"), os.path.join(dl, "unfinished.mp4.part"))
    shutil.copy(os.path.join(dl, "trunc.mp4"), os.path.join(dl, "unfinished.mp4.part-Frag3.part"))
    open(os.path.join(dl, "unfinished.mp4.ytdl"), "w").close()
    os.makedirs(os.path.join(dl, ".streamdl-incomplete"))
    shutil.copy(os.path.join(dl, "trunc.mp4"), os.path.join(dl, ".streamdl-incomplete", "staged.mp4"))
    # Subfolder
    os.makedirs(os.path.join(dl, "sub"))
    shutil.copy(os.path.join(dl, "trunc.mkv"), os.path.join(dl, "sub", "nested_trunc.mkv"))

    build_dash_fixtures(root, dl)
    build_damage_fixtures(root)

    with open(os.path.join(root, "expected.csv"), "w", encoding="utf-8") as f:
        f.write("filename,duration\n")
        for name in ("complete.mp4", "complete.mkv", "trunc.mp4", "trunc.mkv", "gap.mp4", "gap.mkv", "gap.ts",
                     "gap.mp3", "merged_short_audio.mkv", "-weird ü %20 name.mp4", *DASH_FILES):
            f.write(f'"{name}",12\n')
        f.write("sub/nested_trunc.mkv,0:12\n")
        f.write("no_such_file.mp4,99\n")
    mpd = os.path.join(root, "_dash_fmp4", "manifest.mpd")
    with open(os.path.join(root, "expected_playlist.json"), "w", encoding="utf-8") as f:
        json.dump({"trunc.mp4": {"playlist": os.path.join(hls, "index.m3u8")},
                   "complete.mp4": {"playlist": os.path.join(hls, "index.m3u8")},
                   "dash_trunc.mp4": {"playlist": mpd},
                   "dash_complete.mp4": {"playlist": mpd}}, f)


# --------------------------------------------------------------------------- DASH

DASH_FILES = ("dash_complete.mp4", "dash_gap.mp4", "dash_gap.mkv", "dash_trunc.mp4", "dash_complete.webm",
              "dash_gap.webm", "dash_trunc.webm", "dash_raw_complete.mp4", "dash_raw_gap.mp4",
              "dash_raw_notfdt_gap.mp4")


def mp4_boxes(data: bytes):
    pos = 0
    while pos + 8 <= len(data):
        size, typ = struct.unpack_from(">I4s", data, pos)
        if size == 1:
            size = struct.unpack_from(">Q", data, pos + 8)[0]
        elif size == 0:
            size = len(data) - pos
        yield typ.decode("latin-1"), pos, size
        pos += size


def drop_fragments(src: str, dst: str, drop: set[int], strip_tfdt: bool = False) -> None:
    """Copy a fragmented MP4 without the moof+mdat pairs in `drop` (0-based), as yt-dlp would
    produce it when those byte-range fragments were skipped."""
    with open(src, "rb") as f:
        data = f.read()
    if strip_tfdt:  # same-size rename: players ignore a 'free' box, so fragments lose their start times
        data = data.replace(b"tfdt", b"free")
    out = bytearray()
    index = -1
    for typ, pos, size in mp4_boxes(data):
        if typ == "moof":
            index += 1
        if index in drop and typ in ("moof", "mdat"):
            continue
        out += data[pos:pos + size]
    with open(dst, "wb") as f:
        f.write(out)


def join_dash(seg_dir: str, stream: int, numbers: list[int], ext: str, out: str) -> None:
    """init segment + media segments appended as raw bytes, like yt-dlp's dashsegments downloader."""
    with open(out, "wb") as dst:
        for name in [f"init-stream{stream}.{ext}"] + [f"chunk-stream{stream}-{n:05d}.{ext}" for n in numbers]:
            with open(os.path.join(seg_dir, name), "rb") as src:
                dst.write(src.read())


def build_dash_fixtures(root: str, dl: str) -> None:
    common = ["-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10", "-f", "lavfi", "-i", "sine=duration=12"]
    dash = ["-shortest", "-seg_duration", "2", "-use_template", "1", "-use_timeline", "0",
            "-adaptation_sets", "id=0,streams=v id=1,streams=a", "-f", "dash", "manifest.mpd"]
    variants = {
        "fmp4": (["-c:v", "libx264", "-g", "20", "-keyint_min", "20", "-sc_threshold", "0", "-c:a", "aac"], "m4s",
                 ("mp4", "mkv")),
        "webm": (["-c:v", "libvpx-vp9", "-deadline", "realtime", "-g", "20", "-keyint_min", "20", "-c:a", "libopus",
                  "-dash_segment_type", "webm"], "webm", ("webm",)),
    }
    cases = {"complete": None, "gap": {3}, "trunc": "first3"}
    for variant, (codecs, ext, outputs) in variants.items():
        seg_dir = os.path.join(root, f"_dash_{variant}")
        os.makedirs(seg_dir)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *common, *codecs, *dash], cwd=seg_dir, check=True)
        counts = {s: len([n for n in os.listdir(seg_dir) if n.startswith(f"chunk-stream{s}-")]) for s in (0, 1)}
        for case, rule in cases.items():
            parts = []
            for s in (0, 1):
                numbers = list(range(1, counts[s] + 1))
                if rule == "first3":
                    numbers = numbers[:3]
                elif rule:
                    numbers = [n for n in numbers if n not in rule]
                part = os.path.join(seg_dir, f"{case}-{s}.{ext}")
                join_dash(seg_dir, s, numbers, ext, part)
                parts.append(part)
            for out_ext in outputs:
                if case == "trunc" and out_ext == "mkv":
                    continue
                # FFmpegMergerPP: -c copy -map 0:v:0 -map 1:a:0
                ff("-i", parts[0], "-i", parts[1], "-c", "copy", "-map", "0:v:0", "-map", "1:a:0",
                   os.path.join(dl, f"dash_{case}.{out_ext}"))

    # Raw fragmented MP4 (no merge or fixup step ran), e.g. a site extractor fetching byte ranges of
    # one file with a global sidx. The sidx still lists the dropped fragment.
    raw = os.path.join(root, "_dash_raw")
    os.makedirs(raw)
    src = os.path.join(raw, "v.mp4")
    ff("-f", "lavfi", "-i", "testsrc=duration=12:size=160x120:rate=10", "-c:v", "libx264", "-g", "20",
       "-keyint_min", "20", "-sc_threshold", "0", "-movflags", "+dash+global_sidx", "-frag_duration", "2000000", src)
    drop_fragments(src, os.path.join(dl, "dash_raw_complete.mp4"), set())
    drop_fragments(src, os.path.join(dl, "dash_raw_gap.mp4"), {2})
    drop_fragments(src, os.path.join(dl, "dash_raw_notfdt_gap.mp4"), {2}, strip_tfdt=True)


def restart_counters(segment: bytes) -> bytes:
    """Number the TS packets of every PID from 0, like packagers that restart them per segment."""
    out = bytearray(segment)
    counters: dict[int, int] = {}
    for pos in range(0, len(out), 188):
        pid = (out[pos + 1] & 0x1F) << 8 | out[pos + 2]
        if out[pos + 3] & 0x10:  # only packets with payload count
            counters[pid] = (counters.get(pid, -1) + 1) % 16
        out[pos + 3] = out[pos + 3] & 0xF0 | max(counters.get(pid, 0), 0)
    return bytes(out)


def build_damage_fixtures(root: str) -> None:
    """60 s of 4 s segments, damaged at segment 6 (24-28 s) as StreamDL could before PRs #102/#103."""
    hls = os.path.join(root, "_hls60")
    dl = os.path.join(root, "damaged")
    os.makedirs(hls)
    os.makedirs(dl)

    def encode(video: str, freq: int, seconds: int, name: str, *extra: str) -> None:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"{video}=size=320x180:rate=30",
             "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000", "-t", str(seconds), "-c:v", "libx264",
             "-preset", "ultrafast", "-g", "60", "-c:a", "aac", *extra, "-f", "hls", "-hls_time", "4",
             "-hls_list_size", "0", "-hls_segment_filename", f"{name}%02d.ts", f"{name}.m3u8"], cwd=hls, check=True)

    encode("testsrc2", 440, 60, "seg")
    encode("testsrc", 880, 4, "ad", "-output_ts_offset", "21")  # overlaps the timestamps of segment 5
    encode("smptebars", 1000, 60, "still")  # picture and tone repeat by themselves

    def read(name: str) -> bytes:
        with open(os.path.join(hls, name), "rb") as f:
            return f.read()

    seg = [read(f"seg{i:02d}.ts") for i in range(15)]
    size = len(seg[6])
    cases = {
        "intact": seg,
        "skip3": seg[:6] + seg[9:],
        "quarter": seg[:6] + [seg[6][:size // 4]] + seg[6:],
        "half": seg[:6] + [seg[6][:size // 2]] + seg[6:],
        "twice": seg[:7] + seg[6:],
        "ad": seg[:6] + [read("ad00.ts")] + seg[6:],
        "restarted_counters": [restart_counters(s) for s in seg],
        "still": [read(f"still{i:02d}.ts") for i in range(15)],
        "lost_packets": seg[:6] + [seg[6][:188 * 100] + seg[6][188 * 105:]] + seg[7:],
    }
    for name, parts in cases.items():
        ts = os.path.join(dl, f"{name}.ts")
        with open(ts, "wb") as f:
            f.write(b"".join(parts))
        # -v quiet: ffmpeg complains about the damage, which is the point
        for args in (["-dn", "-ignore_unknown", "-c", "copy", "-f", "mp4", "-bsf:a", "aac_adtstoasc", f"{name}.mp4"],
                     ["-c", "copy", f"{name}.mkv"]):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "quiet", "-y", "-i", ts, "-map", "0", *args], cwd=dl, check=True)
    with open(os.path.join(root, "expected60.csv"), "w", encoding="utf-8") as f:
        f.write("filename,duration\n")
        f.writelines(f"{n},60\n" for n in sorted(os.listdir(dl)))


def scan(*extra: str, folder: str = "downloads") -> tuple[int, dict[str, dict], str]:
    out = os.path.join(FIXTURES, f"report{abs(hash((folder, extra)))}.json")
    proc = subprocess.run([sys.executable, SCRIPT, os.path.join(FIXTURES, folder), "-q", "--json", out, *extra],
                          capture_output=True, encoding="utf-8", check=False)
    if proc.returncode not in (0, 1):
        raise AssertionError(proc.stderr)
    with open(out, encoding="utf-8") as f:
        rows = json.load(f)
    base = os.path.join(FIXTURES, folder) + os.sep
    return proc.returncode, {r["path"].replace(base, "").replace(os.sep, "/"): r for r in rows}, proc.stderr


class WithExpected(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rc, cls.r, cls.summary = scan("--expected", os.path.join(FIXTURES, "expected.csv"))

    def test_exit_code_signals_findings(self):
        self.assertEqual(self.rc, 1)

    def test_complete_files_ok(self):
        for name in ("complete.mp4", "complete.mkv"):
            self.assertEqual((self.r[name]["verdict"], self.r[name]["confidence"]), ("ok", "high"), name)

    def test_missing_ending_flagged_by_duration(self):
        for name in ("trunc.mp4", "trunc.mkv", "sub/nested_trunc.mkv"):
            row = self.r[name]
            self.assertEqual((row["verdict"], row["confidence"]), ("truncated", "high"), name)
            self.assertIn("timestamps", row["checks_run"])
            self.assertFalse(any("[gap" in d for d in row["details"]), f"{name}: check 2 should find nothing")

    def test_gap_in_middle_survives_remux(self):
        for name in ("gap.mp4", "gap.mkv", "gap.ts", "-weird ü %20 name.mp4"):
            row = self.r[name]
            self.assertEqual((row["verdict"], row["confidence"]), ("gap", "high"), name)
            jumps = [d for d in row["details"] if "timestamp jump" in d]
            self.assertEqual(len(jumps), 2, f"{name}: video and audio should both show the jump: {jumps}")
            for d in jumps:  # about 2 s long, starting at about 4 s (audio starts ~0.2 s earlier)
                self.assertRegex(d, r": 1 timestamp jump\(s\): (1\.9|2\.0|2\.1) s at 0:0(3\.[6-9]|4\.[0-1])", d)

    def test_continuity_on_raw_ts(self):
        row = self.r["gap.ts"]
        self.assertIn("continuity", row["checks_run"])
        # one missing segment = one break (ffmpeg logs breaks seen while probing more than once)
        self.assertTrue(any("continuity counter broke 1 time(s) near 0:03.7" in d for d in row["details"]),
                        row["details"])
        self.assertTrue(any("continuity: not raw MPEG-TS or fragmented MP4" in s
                            for s in self.r["gap.mp4"]["checks_skipped"]))

    def test_mp3_gap_not_checkable(self):
        row = self.r["gap.mp3"]
        self.assertTrue(any(s.startswith("timestamps[") and "not checkable" in s for s in row["checks_skipped"]))
        self.assertNotIn("timestamps", row["checks_run"])
        # 10.06 s vs 12 s is within the default 2 s tolerance, so the verdict can only be a hedged ok
        self.assertEqual((row["verdict"], row["confidence"]), ("ok", "medium"))

    def test_mp3_flagged_with_tighter_tolerance(self):
        _, r, _ = scan("--expected", os.path.join(FIXTURES, "expected.csv"), "--tolerance-seconds", "1", "--fast")
        self.assertEqual(r["gap.mp3"]["verdict"], "truncated")

    def test_one_track_cut_short(self):
        row = self.r["merged_short_audio.mkv"]
        self.assertEqual((row["verdict"], row["confidence"]), ("truncated", "high"))
        self.assertTrue(any("audio" in d and "missing" in d for d in row["details"]), row["details"])

    def test_unreadable(self):
        self.assertEqual(self.r["broken.mp4"]["verdict"], "unreadable")

    def test_unfinished_skipped(self):
        names = set(self.r)
        self.assertFalse(any(".part" in n or ".ytdl" in n or "streamdl-incomplete" in n for n in names), names)
        self.assertIn("Skipped", self.summary)

    def test_unused_mapping_entry_reported(self):
        self.assertIn("no_such_file.mp4", self.summary)


class WithoutExpected(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rc, cls.r, cls.summary = scan()

    def test_never_ok_without_expected(self):
        for name, row in self.r.items():
            self.assertNotEqual(row["verdict"], "ok", name)

    def test_missing_ending_is_unknown_not_ok(self):
        row = self.r["trunc.mp4"]
        self.assertEqual(row["verdict"], "unknown")
        self.assertTrue(any(s.startswith("duration:") and "missing ending" in s for s in row["checks_skipped"]))

    def test_gaps_still_found(self):
        self.assertEqual(self.r["gap.mkv"]["verdict"], "gap")

    def test_track_mismatch_flagged_medium(self):
        row = self.r["merged_short_audio.mkv"]
        self.assertEqual((row["verdict"], row["confidence"]), ("truncated", "medium"))

    def test_summary_warns_about_unknown(self):
        self.assertIn("NOT confirmed fine", self.summary)


class FastAndPlaylist(unittest.TestCase):
    def test_fast_runs_duration_only(self):
        _, r, _ = scan("--fast", "--expected", os.path.join(FIXTURES, "expected.csv"))
        self.assertEqual(r["gap.mp4"]["checks_run"], ["duration"])
        self.assertEqual((r["gap.mp4"]["verdict"], r["gap.mp4"]["confidence"]), ("ok", "medium"))
        self.assertEqual(r["trunc.mp4"]["verdict"], "truncated")

    def test_expected_from_playlist(self):
        _, r, _ = scan("--fast", "--expected", os.path.join(FIXTURES, "expected_playlist.json"))
        self.assertEqual(r["trunc.mp4"]["verdict"], "truncated")
        self.assertEqual(r["trunc.mp4"]["expected_duration_s"], 12.0)
        self.assertIn("#EXTINF", r["trunc.mp4"]["expected_source"])
        self.assertEqual(r["complete.mp4"]["verdict"], "ok")

    def test_read_only(self):
        dl = os.path.join(FIXTURES, "downloads")
        before = {}
        for d, _, files in os.walk(dl):
            for f in files:
                p = os.path.join(d, f)
                st = os.stat(p)
                before[p] = (st.st_size, st.st_mtime_ns)
        scan("--expected", os.path.join(FIXTURES, "expected.csv"))
        after = {}
        for d, _, files in os.walk(dl):
            for f in files:
                p = os.path.join(d, f)
                st = os.stat(p)
                after[p] = (st.st_size, st.st_mtime_ns)
        self.assertEqual(before, after)


class Dash(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rc, cls.r, cls.summary = scan("--expected", os.path.join(FIXTURES, "expected.csv"))

    def test_complete_ok(self):
        for name in ("dash_complete.mp4", "dash_complete.webm", "dash_raw_complete.mp4"):
            self.assertEqual((self.r[name]["verdict"], self.r[name]["confidence"]), ("ok", "high"), name)

    def test_gap_survives_merge(self):
        for name in ("dash_gap.mp4", "dash_gap.mkv", "dash_gap.webm"):
            row = self.r[name]
            self.assertEqual((row["verdict"], row["confidence"]), ("gap", "high"), name)
            jumps = [d for d in row["details"] if "timestamp jump" in d]
            self.assertEqual(len(jumps), 2, f"{name}: video and audio should both show the jump: {jumps}")
            for d in jumps:
                self.assertRegex(d, r": 1 timestamp jump\(s\): (1\.9|2\.0|2\.1) s at 0:0(3\.[6-9]|4\.[0-1])", d)

    def test_missing_ending(self):
        for name in ("dash_trunc.mp4", "dash_trunc.webm"):
            self.assertEqual((self.r[name]["verdict"], self.r[name]["confidence"]), ("truncated", "high"), name)

    def test_raw_fragment_numbering(self):
        row = self.r["dash_raw_gap.mp4"]
        self.assertEqual((row["verdict"], row["confidence"]), ("gap", "high"))
        self.assertIn("continuity", row["checks_run"])
        self.assertTrue(any("1 DASH fragment(s) missing from the numbering: #2→#4 (resumes at 0:06.0)" in d
                            for d in row["details"]), row["details"])
        self.assertIn("continuity", self.r["dash_raw_complete.mp4"]["checks_run"])

    def test_without_tfdt_timestamps_are_blind_but_numbering_is_not(self):
        row = self.r["dash_raw_notfdt_gap.mp4"]
        self.assertNotIn("timestamps", row["checks_run"])
        self.assertTrue(any(s.startswith("timestamps:") and "without tfdt" in s for s in row["checks_skipped"]))
        self.assertTrue(any("missing from the numbering: #2→#4" in d for d in row["details"]), row["details"])
        self.assertEqual(row["verdict"], "gap")

    def test_expected_from_mpd(self):
        _, r, _ = scan("--fast", "--expected", os.path.join(FIXTURES, "expected_playlist.json"))
        self.assertEqual(r["dash_trunc.mp4"]["verdict"], "truncated")
        self.assertEqual(r["dash_trunc.mp4"]["expected_duration_s"], 12.0)
        self.assertIn("MPD mediaPresentationDuration", r["dash_trunc.mp4"]["expected_source"])
        self.assertEqual(r["dash_complete.mp4"]["verdict"], "ok")

    def test_mpd_parsing(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft
        self.assertEqual(ft.mpd_duration('<MPD type="static" mediaPresentationDuration="PT1H2M3.5S">')[0], 3723.5)
        self.assertEqual(ft.mpd_duration('<MPD><Period duration="PT30S"/><Period duration="PT1M"/></MPD>')[0], 90.0)
        value, how = ft.mpd_duration('<MPD type="dynamic" mediaPresentationDuration="PT10M">')
        self.assertEqual(value, 600.0)
        self.assertIn("live", how)
        self.assertIsNone(ft.mpd_duration('<MPD type="dynamic"><Period/></MPD>')[0])


class Damage(unittest.TestCase):
    """Skips over 10 s, partial and repeated segments (StreamDL before PRs #102 and #103)."""

    @classmethod
    def setUpClass(cls):
        cls.expected = os.path.join(FIXTURES, "expected60.csv")
        _, cls.r, cls.summary = scan("--expected", cls.expected, folder="damaged")
        _, cls.blind, _ = scan(folder="damaged")

    def check(self, rows, name, verdict, confidence):
        self.assertEqual((rows[name]["verdict"], rows[name]["confidence"]), (verdict, confidence),
                         f"{name}: {rows[name]['details']}")

    def test_intact(self):
        for ext in ("ts", "mp4", "mkv"):
            self.check(self.r, f"intact.{ext}", "ok", "high")
            self.check(self.r, f"still.{ext}", "ok", "high")
            self.check(self.blind, f"intact.{ext}", "unknown", "low")
            self.check(self.blind, f"still.{ext}", "unknown", "low")

    def test_repeats_in_raw_ts(self):
        for rows in (self.r, self.blind):
            for name, length in (("quarter", "1.0"), ("half", "2.0"), ("twice", "4.0")):
                self.check(rows, f"{name}.ts", "repeated", "high")
                details = rows[f"{name}.ts"]["details"]
                self.assertTrue(any("video" in d and f"{length} s from 0:24.0" in d for d in details), details)
                self.assertFalse(any("[gap" in d for d in details), details)

    def test_repeats_after_remux_found_by_content(self):
        for rows in (self.r, self.blind):
            for ext in ("mp4", "mkv"):
                for name, length in (("quarter", "1.0"), ("half", "2.0"), ("twice", "4.0")):
                    self.check(rows, f"{name}.{ext}", "repeated", "high")
                    details = rows[f"{name}.{ext}"]["details"]
                    for track in ("video", "audio"):
                        self.assertTrue(any(track in d and f"{length} s from 0:24.0" in d for d in details), details)
                    self.assertFalse(any("[gap" in d or "line up" in d for d in details), details)

    def test_repeats_show_as_extra_length_without_packet_scan(self):
        _, r, summary = scan("--fast", "--expected", self.expected, folder="damaged")
        for ext in ("mp4", "mkv"):
            self.check(r, f"quarter.{ext}", "ok", "low")  # within the tolerance
            self.assertIn(f"quarter.{ext}: file is 1.1 s LONGER", summary)
            for name in ("half", "twice"):
                self.check(r, f"{name}.{ext}", "repeated", "low")

    def test_long_skip(self):
        self.check(self.r, "skip3.ts", "gap", "high")
        for ext in ("mp4", "mkv"):  # ffmpeg closed up the 12 s jump
            self.check(self.r, f"skip3.{ext}", "truncated", "high")
            self.check(self.blind, f"skip3.{ext}", "splice", "low")  # but the audio frames don't line up
            self.assertIn("1 place(s): 0:24.0 (+11 ms)", self.blind[f"skip3.{ext}"]["details"][0])

    def test_long_skip_within_tolerance_is_not_high(self):
        wide = ("--expected", self.expected, "--tolerance-seconds", "15")
        _, r, _ = scan("--fast", *wide, folder="damaged")
        self.check(r, "skip3.mp4", "ok", "low")
        _, r, _ = scan(*wide, folder="damaged")
        self.check(r, "skip3.mp4", "gap", "medium")  # short, and spliced

    def test_inserted_ad_is_not_a_repeat(self):
        self.check(self.r, "ad.ts", "gap", "low")
        self.assertTrue(any("jump backwards" in d for d in self.r["ad.ts"]["details"]), self.r["ad.ts"]["details"])
        self.check(self.blind, "ad.mp4", "splice", "low")

    def test_continuity_confidence(self):
        self.check(self.r, "restarted_counters.ts", "gap", "low")
        self.check(self.r, "lost_packets.ts", "gap", "medium")

    def test_much_longer_file_blames_the_mapping(self):
        path = os.path.join(FIXTURES, "expected_wrong.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write("filename,duration\nintact.mp4,30\n")
        _, r, _ = scan("--fast", "--expected", path, folder="damaged")
        self.check(r, "intact.mp4", "unknown", "low")
        self.assertTrue(any("different file" in d for d in r["intact.mp4"]["details"]))

    def test_repeats_alone_set_the_exit_code(self):
        proc = subprocess.run([sys.executable, SCRIPT, os.path.join(FIXTURES, "damaged", "twice.ts"), "-q"],
                              capture_output=True, check=False)
        self.assertEqual(proc.returncode, 1)


class Helpers(unittest.TestCase):
    def test_repeated_content(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft

        def stream(items, step=0.1):
            return [(round(i * step, 3), f"{x} {'K' if x % 10 == 0 else '_'}") for i, x in enumerate(items)]

        def joins(**streams):
            found = ft.find_repeated_content({k: stream(v) for k, v in streams.items()})
            return {k: [(c.start, c.join) for c in v] for k, v in found.items()}

        new = list(range(100))
        self.assertEqual(joins(v=new), {"v": []})
        self.assertEqual(joins(v=new[:50] + new[30:]), {"v": [(3.0, 5.0)]})             # written twice
        self.assertEqual(joins(v=new[:44] + [999] + new[30:]), {"v": [(3.0, 4.5)]})     # cut-off packet
        self.assertEqual(joins(v=new[:50] + new[33:]), {"v": []})                       # not from a keyframe
        self.assertEqual(joins(v=new[:30] + new[30:50] * 4 + new[50:]), {"v": []})      # goes on repeating
        self.assertEqual(joins(v=new[:30] + [30] * 40 + new[30:]), {"v": []})           # still picture
        self.assertEqual(joins(v=new[:38] + new[30:]), {"v": []})                       # short, unconfirmed
        self.assertEqual(joins(v=new[:38] + new[30:], a=new[:38] + new[30:]),
                         {"v": [(3.0, 3.8)], "a": [(3.0, 3.8)]})                        # short, confirmed

    def test_irregular_steps(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft
        step = 1024 / 48000
        exact = [(i * step, "") for i in range(100)]
        self.assertEqual(ft.irregular_steps([(round(t, 3), c) for t, c in exact]), [])  # Matroska rounding
        shifted = [(t + (0.005 if i >= 50 else 0), c) for i, (t, c) in enumerate(exact)]
        (at, off), = ft.irregular_steps(shifted)
        self.assertAlmostEqual(at, 50 * step + 0.005)
        self.assertAlmostEqual(off, 0.005)

    def test_backward_jumps(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft
        video = [(float(t), str(1000 + t * 7)) for t in range(20)]
        audio = [(float(t), "300") for t in range(20)]  # constant bitrate: sizes prove nothing
        other = [(float(t), str(5000 + t)) for t in range(4, 10)]
        resets, repeats = ft.find_backward_jumps({0: video[:10] + video[4:], 1: audio[:10] + audio[4:]}, 1.0)
        self.assertEqual((resets, repeats), ({0: [], 1: []}, {0: [(4.0, 5.0)], 1: [(4.0, 5.0)]}))
        # an ad whose audio happens to match, but whose video doesn't
        resets, repeats = ft.find_backward_jumps({0: video[:10] + other, 1: audio[:10] + audio[4:10]}, 1.0)
        self.assertEqual((resets, repeats), ({0: [9.0], 1: [9.0]}, {0: [], 1: []}))

    def test_fmt_time_rounding(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft
        self.assertEqual(ft.fmt_time(1799.97), "30:00.0")
        self.assertEqual(ft.fmt_time(3599.96), "1:00:00.0")
        self.assertEqual(ft.fmt_time(4.0), "0:04.0")

    def test_parse_duration(self):
        sys.path.insert(0, HERE)
        import find_truncated as ft
        self.assertEqual(ft.parse_duration("1:02:03.5"), 3723.5)
        self.assertEqual(ft.parse_duration("00:00:12.023000000"), 12.023)
        self.assertEqual(ft.parse_duration(" 90 "), 90.0)
        self.assertIsNone(ft.parse_duration("N/A"))
        self.assertIsNone(ft.parse_duration("abc"))
        self.assertIsNone(ft.parse_duration(-1))


if __name__ == "__main__":
    keep = None
    if "--keep" in sys.argv:
        i = sys.argv.index("--keep")
        keep = sys.argv[i + 1]
        del sys.argv[i:i + 2]
    tmp = tempfile.mkdtemp(prefix="truncation-fixtures-")
    FIXTURES = tmp
    try:
        build_fixtures(tmp)
        result = unittest.main(exit=False, verbosity=2).result
        if keep:
            shutil.copytree(tmp, keep, dirs_exist_ok=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0 if result.wasSuccessful() else 1)
