# find_truncated.py

Flags media files that are probably missing HLS/DASH fragments, or contain some twice. Scan
downloads that StreamDL finished before:

* pawk0/StreamDL#63, while yt-dlp was still skipping segments that failed;
* pawk0/StreamDL#102 and pawk0/StreamDL#103: a resumed download could skip several segments in a
  row, and a crash or failed write could leave a partial segment before the full one, or write a
  segment twice.

It is read-only and only ever writes the reports you ask for. Needs Python 3.9+ and ffmpeg/ffprobe; no other
dependencies.

```bash
python3 find_truncated.py ~/Downloads/StreamDL --expected durations.csv --csv report.csv
```

Without `--csv`/`--json`, the table goes to stdout as CSV. The summary always goes to stderr.
Exit code: 0 = nothing flagged, 1 = something flagged (`truncated`, `gap`, `repeated` or `splice`), 2 = usage error.

## Verdicts

| verdict | meaning |
|---|---|
| `truncated` | shorter than the expected duration (high), or one track much shorter than another (medium) |
| `gap` | a jump in the timestamps (high when every track shows it), MPEG-TS continuity errors, or missing DASH fragment numbers |
| `repeated` | a segment written twice, or partly and then in full; nothing is necessarily missing. High when two tracks (or a raw segment file) hold the same packets twice in a row, medium when only one track can show it, low when another track doesn't repeat there or the file is only longer than expected |
| `splice` | the audio frames don't line up at some point (always low): more than ~10 s may have been skipped there, but an inserted ad or a stream restart looks the same. Play that place to find out |
| `ok` | matches the expected duration **and** no gaps (high); `medium` if the gap check couldn't run (MP3, `--fast`); `low` if the length is within the tolerance but off by more than rounding explains (over 0.5 s too long, or over 10 s too short after a remux): worth a look, and listed in the summary |
| `unknown` | no usable expected duration, so **a missing ending can't be seen**. This does not mean the file is fine |
| `unreadable` | ffprobe can't open it |

## Expected durations (`--expected`)

StreamDL keeps no record of a finished task's duration or source URL: tasks exist only in
memory (`server/downloader.py`, `self.tasks`), and yt-dlp runs without `writeinfojson`. So the
missing-ending check depends on this file:

```csv
filename,duration,playlist
Episode 1.mp4,1:02:03.5,
Episode 2.mkv,,https://cdn.example/path/index.m3u8
sub/Episode 3.mp4,3725,
```

or JSON: `{"Episode 1.mp4": 3723.5, "Episode 2.mkv": {"playlist": "https://..."}}`.
Names can be bare filenames, paths relative to a scanned folder, or absolute paths. Durations can be
seconds or `[h:]m:s`. A `playlist` (an HLS or DASH URL, or a local file) is fetched again: for HLS the `#EXTINF` values are
added up, for DASH the MPD's `mediaPresentationDuration` is used (or the sum of `Period@duration`).
Live manifests (no `#EXT-X-ENDLIST`, or `type="dynamic"`) are flagged in `expected_source`. This is a last resort: signed URLs usually expire again (add
`--header 'Referer: ...'` if the site needs one). Entries that match no file are listed in the summary.

## Options worth knowing

* `--fast`: duration check only (no packet scan). About 0.3 s per file instead of about 8 s per hour of video (12 Mb/s, file already cached).
* `--tolerance-seconds 2 --tolerance-percent 2`: allowed difference is the larger of the two. With
  the default, one dropped 2 s segment in an MP3 (where gaps are otherwise invisible) is *not* caught;
  `--tolerance-seconds 1` catches it.
* `--gap-min-seconds 1 --gap-factor 10`: a timestamp jump counts as a gap when it is larger than both.
* `-j N`: files checked in parallel (default 4).

## What was verified (ffmpeg 6.1, yt-dlp 2026.11.23)

The handoff left these questions open. Answers from fixture tests and from end-to-end runs
of the real yt-dlp, with StreamDL's pre-#63 options and a local server returning 403 for chosen segments:

* **A timestamp jump of up to ~10 s survives the remux.** (Longer ones: see "Known limits".) A gap stays a ~2 s jump in the timestamps after yt-dlp's
  MPEG-TS→MP4 fixup and after a `-c copy` remux to MKV. The file still reports the full 12 s duration,
  so the duration check alone can't see a gap in the middle.
* **MP3 hides gaps.** Audio extraction re-encodes with new timestamps (gapped 12 s → 10.06 s, no jump).
  Reported as "not checkable" by the timestamp check.
* **Continuity errors are logged only at debug level** in ffmpeg 6.1, so the handoff's `-v error`
  command would never report them. The script runs ffmpeg at `-v debug -c copy` and ignores the
  duplicate lines from ffmpeg's initial stream probing.
* **DASH behaves the same way.** Tested end to end with yt-dlp on H.264/AAC (fragmented MP4) and
  VP9/Opus (WebM) streams: a dropped segment stays a ~2 s jump after the video+audio merge into MP4,
  MKV or WebM, and after yt-dlp's `FixupDuplicateMoov` remux (which yt-dlp runs on every generic MPD
  download). A missing ending gives a shorter, valid file, exactly as with HLS. The jump also
  survives a stale global `sidx` (YouTube-style single file fetched as byte ranges): ffmpeg places
  each fragment by its own `tfdt`, not by the index.
* **Fragmented MP4 without `tfdt`** (some older packagers) is the exception: timestamps then
  continue past a lost fragment and the gap closes up. The script detects these files and marks the timestamp
  check as unable to see gaps, instead of reporting a clean result.
* **yt-dlp's generic MPD parser never fetches byte ranges.** It ignores `SegmentURL@mediaRange`, and
  downloads `SegmentBase` files whole over plain HTTP, which can't skip a piece. Byte-range fragments
  come only from site-specific extractors.
* In MP4, the packet before a gap gets a duration that spans it (durations are stored as time deltas), so packet durations
  far above the median step are ignored when placing the gap.

## Known limits

* HLS discontinuities (inserted ads, stream restarts) can also produce timestamp jumps. Backward jumps
  lower the confidence to medium.
* **More than ~10 s skipped in one place leaves no jump after a remux from MPEG-TS.** ffmpeg treats a longer
  jump as a discontinuity (`-dts_delta_threshold`) and closes it up, so the file is just shorter. The
  audio frames then often don't line up, which gives `splice`. In a test with 144 such skips (4 s segments), about
  half did. The others were a whole number of audio frames long, or off by less than 1.5 ms: those are `unknown` without
  `--expected`. The raw `.ts` still shows the jump. Opus and Vorbis audio is not checked for splices.
* **Partial or repeated segments** are found by content (packet hashes), with or without a remux. In still or
  looping pictures and silence, which repeat by themselves, they can be missed, or show up as `gap` or `splice`.
  An ad or slate that the source itself played twice in a row looks like a repeat.
* **Extra length** is the fallback with `--expected`. Up to 0.5 s counts as rounding. Over the tolerance the file is `repeated` (low), unless the
  excess is above 60 s or 20% of the expected duration: then the mapping entry is probably for a different file.
* Continuity errors without any timestamp jump get `low` confidence when they are frequent (some packagers
  restart the counters in every segment) or come with a backward jump (inserted ads), and `medium` when there
  is at most one per 30 s.
* Files still in segment form get one more check: raw MPEG-TS continuity counters, or the `mfhd`
  sequence numbers of raw fragmented MP4 (DASH that was never merged or remuxed, e.g. from older yt-dlp
  or site extractors). A hole in the numbering is reported even when the timestamps can't show it.
  Merged/remuxed files keep neither.
* A missing **first** segment only shows up in the duration check. For raw fragmented MP4, a
  first fragment number above 1 is mentioned in the context column, but numbering can legitimately
  start anywhere.
* DASH multi-period manifests (ads spliced in as separate periods) can produce timestamp jumps, like HLS discontinuities.
* The bitrate comparison (check 4) is context only and never causes a flag.

## Tests

```bash
python3 test_find_truncated.py
```

Builds the handoff's fixtures with ffmpeg (complete, missing ending, gap in the middle as
MP4/MKV/TS, MP3 of the gap; the same for DASH as merged MP4/MKV/WebM, plus raw fragmented MP4 with
a global `sidx`, with and without `tfdt`, and the MPD as the expected-duration source; merged file with short audio, awkward filenames, an unreadable file,
`.part`/`.ytdl`/staging leftovers; and a 60 s stream with a 12 s skip, partial and repeated segments, an inserted ad,
a still picture with a tone, and restarted continuity counters, as TS/MP4/MKV) and checks every verdict. `--keep DIR` keeps the fixtures.
