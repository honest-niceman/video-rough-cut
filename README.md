# video-rough-cut

AI-assisted rough-cut for talking-head / news-style video recordings, driven by the script and a local transcription — no cloud upload, no manual scrubbing through hours of footage.

## The problem

You record a scripted video (a news digest, a tutorial, a talking-head segment) in one continuous take, or several. In practice that recording is never clean: you restart sentences, redo whole sections after a fumble, talk to your editor between takes ("cut this out", "put a title card here"), and leave long silences while you think. Turning that into a rough cut normally means scrubbing through the whole timeline by hand, picking out the good takes, and manually cutting around every retake.

This project automates everything *mechanical* about that process (finding words, timestamps, cutting media, building timelines) and leaves everything *semantic* (which take is the good one, where a repeated sentence starts and ends, what's an aside to the editor) to an LLM — specifically, it's built as a [Claude Code](https://claude.com/claude-code) skill, but the cutting engine works standalone from the command line too.

## How it works

```
raw recording(s) + script
        │
        ▼
  transcribe.py  ──►  local whisper (word-level timestamps)
        │
        ▼
  segments.txt / words.json   (transcript, ~1500 lines for a 30-min recording)
        │
        ▼
  LLM reads the transcript + script, semantically matches them,
  and writes cut_plan.json  (which takes, which is final, what to cut)
        │
        ▼
  cut_takes.py  ──►  ffmpeg stream-copy (no re-encoding) + FCP7 XML timelines
        │
        ▼
  дубли/ (cut clips)  +  timeline.xml  +  timeline_discarded.xml  +  report.md
```

The division of labor is the whole point: an LLM is good at understanding *"this sentence was restarted three times, keep the last full one"* but bad at frame-accurate cutting; a Python script is the opposite. `transcribe.py` and `cut_takes.py` are deterministic and never guess; matching the transcript to the script and deciding take boundaries is left to the model, which writes its decisions into `cut_plan.json` — a plain JSON file you can also write or edit by hand.

What gets removed from the rough cut:
- **Retakes / false starts** — earlier attempts at a section, kept only in the "discarded" timeline.
- **Repeated phrases inside a single take** — you restate a sentence without restarting the whole take; the last full version is kept.
- **Asides to the editor** — both standalone remarks between takes and short interjections *inside* a take ("zoom in here").
- **Silence** — pauses between words longer than a configurable threshold (2s by default) are trimmed down to a natural-sounding gap (0.5s by default).
- **Filler words** — a small built-in list of Russian filler sounds (transcript-detectable ones; see Limitations).

## Requirements

- [ffmpeg / ffprobe](https://ffmpeg.org/) — cutting and probing media.
- [openai-whisper](https://github.com/openai/whisper) with a model that supports word timestamps (the scripts default to `turbo`).
  - **Gotcha:** run word-timestamp transcription on **CPU**. As of openai-whisper 20250625, `--device mps` silently breaks word-level timestamps on Apple Silicon (a float64 op in DTW alignment isn't supported on MPS — whisper exits 0 without producing usable timestamps). `transcribe.py` defaults to CPU for this reason; expect roughly 2x real-time on `turbo`.
- Python 3.9+, standard library only — no pip dependencies.
- Optional: DaVinci Resolve or Premiere Pro, to open the generated timelines.

## Installation

**As a Claude Code skill:**

```bash
cp -r skill ~/.claude/skills/video-rough-cut
```

Then, in a Claude Code session, hand it a recording and a script and ask it to cut the takes. Claude follows `SKILL.md`, runs the scripts, and writes `cut_plan.json` itself.

**As a standalone CLI pipeline:**

```bash
git clone https://github.com/<you>/video-rough-cut.git
cd video-rough-cut/skill
python3 scripts/transcribe.py your_recording.mov --workdir ./work
# write work/cut_plan.json yourself, or have an LLM write it using SKILL.md as its instructions
python3 scripts/cut_takes.py --workdir ./work --validate
python3 scripts/cut_takes.py --workdir ./work
```

## Usage

End-to-end flow:

```bash
# 1. Transcribe (run in the background — this is the slow step)
python3 scripts/transcribe.py rec1.mov rec2.mov --workdir ./rec_нарезка

# 2. Read ./rec_нарезка/segments.txt, match it against your script,
#    and write ./rec_нарезка/cut_plan.json (see format below).
#    scripts/show_words.py helps pin down exact cut points:
python3 scripts/show_words.py --workdir ./rec_нарезка --seg 190 210

# 3. Validate the plan before cutting anything
python3 scripts/cut_takes.py --workdir ./rec_нарезка --validate

# 4. Full run: cuts clips, builds both timelines, writes report.md
python3 scripts/cut_takes.py --workdir ./rec_нарезка
```

If you only changed `cuts` or timeline-related fields and the take files are already cut, re-run with `--timeline-only` to rebuild the XML and report in seconds without re-cutting several GB of footage.

Environment variables override the default binary paths, useful if `ffmpeg`/`whisper` aren't where the scripts expect:

```bash
export VRC_FFMPEG=/usr/local/bin/ffmpeg
export VRC_FFPROBE=/usr/local/bin/ffprobe
export VRC_WHISPER=/path/to/venv/bin/whisper
```

## The `cut_plan.json` format

This is the one file a human or an LLM needs to produce; everything else is generated. See [`examples/cut_plan.example.json`](examples/cut_plan.example.json) for a full worked example. Top-level shape:

- **`items`** — one entry per script section (a news item, a chapter). Each has:
  - **`takes`** — every attempt at that section: `segments: [first, last]` (inclusive transcript-segment ids), `quality` (`ok | aborted | false_start | worse`), optional `start_s`/`end_s` to override segment boundaries with exact seconds, and optional `cuts`.
  - **`cuts`** (only meaningful on the take marked `final_take`) — manual excisions *inside* that take: `{start_s, end_s, kind, reason}` where `kind` is `"повтор"` (repeated phrase — keep the last full version) or `"реплика"` (an aside to the editor mid-take). Silence does **not** belong here — it's trimmed automatically.
  - **`final_take`** — which take number makes it into the rough cut, plus `final_reason`.
- **`extras`** — segments that aren't part of any item: `editor_talk` (remarks between takes) or `unmatched` (irrelevant chatter).
- **`session_warnings`** — free-text notes that get echoed into the final report.

## Output structure

```
<recording>_нарезка/
├── дубли/
│   ├── 01_вступление/итоговый/дубль_2.mov + предыдущие/дубль_1.mov
│   ├── 02_<item>/…
│   ├── 90_разговоры_с_монтажёром/фрагмент_01.mov …
│   └── 91_несопоставленное/…
├── timeline.xml            # rough cut: final takes back-to-back
├── timeline_не_вошло.xml   # discarded material, positioned where it was in the source
├── отчёт.md                # report: what was picked, why, what got cut and how much
├── cut_plan.json           # the plan (safe to edit and re-run cut_takes.py)
└── words.json, segments.txt, fillers.json, frames_N.json, audio_N.wav, transcribe.log  # cache
```

The second timeline (`timeline_не_вошло.xml`, "discarded") is the useful trick here: instead of just deleting rejected takes, it lays every discarded clip — earlier takes, false starts, editor asides, cut repeats — at its **original position in the source recording**, with gaps where material made it into the rough cut. Opening it next to the source footage tells you exactly where in the raw file the discarded material lives, in case you want to recover something the automatic cut got wrong.

## Importing the timelines

- **Premiere Pro:** File → Import → select the `.xml`.
- **DaVinci Resolve:** File → Import → Timeline… → select the `.xml` (or right-click in the Media Pool → Timelines → Import).
- Both timelines reference the original source file(s) — nothing is re-encoded or duplicated except the small per-take files under `дубли/`. If clips show up offline, relink to the source recording.

## Limitations and status

This was built around one specific recording style (a single speaker recording news items to camera, with a written script, restarting freely) and its constants reflect that:

- Silence-trimming thresholds (`SILENCE_TRIM`, `SILENCE_KEEP`) and take-quality heuristics live as constants at the top of `cut_takes.py` — tune them for a different speaking style.
- The built-in filler-word list (`FILLER_PATTERNS` in `transcribe.py`) is Russian-specific.
- Timecodes are computed from the actual PTS packet index rather than `seconds × fps`, specifically to handle iPhone-style variable frame rate recordings, which drift by several frames over a 30-minute file under naive timecode math.

It's a personal tool shared as-is, not a maintained product — fork it and adapt the constants, the filler list, or the transcript-matching instructions in `SKILL.md` to your own recording habits.

## License

MIT — see [LICENSE](LICENSE).

---

## Кратко (RU)

`video-rough-cut` — скилл для Claude Code (и просто CLI-пайплайн), который делает черновой монтаж записи новостного/лекционного видео по сценарию. Локальный whisper транскрибирует запись, LLM сопоставляет транскрипт со сценарием и решает, какие дубли лучшие, а детерминированный Python режет их ffmpeg-ом без перекодирования и собирает два таймлайна FCP7 XML (для DaVinci Resolve и Premiere Pro): черновик с уже вырезанными повторами, репликами монтажёру и тишиной — и «не вошло», где всё отбракованное лежит на позициях исходной записи (удобно, если что-то вырезалось зря).

Установка как скилл: скопировать `skill/` в `~/.claude/skills/video-rough-cut/`. Как отдельный пайплайн: `scripts/transcribe.py` → написать/сгенерировать `cut_plan.json` → `scripts/cut_takes.py --validate` → `scripts/cut_takes.py`. Нужны ffmpeg/ffprobe и openai-whisper с word-timestamps (важно: транскрибировать на CPU, `--device mps` ломает тайминги слов). Скрипты — чистый stdlib, внешние программы вызываются напрямую. Заточено под конкретный стиль записи — пороги тишины и т.п. настраиваются константами в начале `cut_takes.py`.
