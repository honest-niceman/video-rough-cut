#!/usr/bin/env python3
"""Транскрибация записи выпуска: видео → words.json / segments.txt / fillers.json / frames_N.json.

Использование:
  transcribe.py <video...> --workdir W [--force] [--skip-whisper] [--device mps|cpu]

Кэш: whisper и PTS-индекс переиспользуются, если файл не менялся (fingerprint size+mtime).
Долгий шаг — whisper (~3–15 мин на 30-мин файл на MPS); запускать в фоне, прогресс в transcribe.log.
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import (FFMPEG, WHISPER, build_frames_index, fingerprint, fmt_tc,
                    load_json, probe_file, run, save_json)

INITIAL_PROMPT = "Эм, ну, э-э, так, значит… М-м, это, короче, как бы."

# Филлеры: нормализованный токен целиком. Расширять здесь.
FILLER_PATTERNS = {
    "e_plus": re.compile(r"^э+м*$"),   # э, ээ, э-э, эм, ээм, эмм
    "m_plus": re.compile(r"^м{2,}$"),  # мм, ммм (одиночное «м» — не филлер)
    "y_plus": re.compile(r"^ы+$"),
    "me_be": re.compile(r"^[бм]э+$"),  # бэ, мэ
}
PUNCT = ".,!?…—–:;()«»\"'„“”‚’‘*[]"

# Типовые артефакты ру-whisper на тишине (сегмент целиком, в изоляции паузами)
HALLUC_SNIPPETS = (
    "продолжение следует", "субтитры", "редактор субтитров",
    "спасибо за просмотр", "до новых встреч", "корректор а.егорова",
)


def norm_token(w):
    t = w.strip().lower().replace("ё", "е")
    t = t.strip(PUNCT)
    return t.replace("-", "")


def extract_audio(src, wav_path, fp, log_fh):
    done = Path(str(wav_path) + ".done")
    if Path(wav_path).exists() and done.exists() and done.read_text() == fp:
        return
    run([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)])
    done.write_text(fp)
    print(f"  аудио извлечено: {Path(wav_path).name}", file=log_fh, flush=True)


def run_whisper(wav, raw_dir, device, log_fh):
    cmd = [WHISPER, str(wav), "--model", "turbo", "--language", "ru",
           "--task", "transcribe", "--word_timestamps", "True",
           "--output_format", "json", "--output_dir", str(raw_dir),
           "--device", device,
           "--initial_prompt", INITIAL_PROMPT,
           "--carry_initial_prompt", "True",
           "--condition_on_previous_text", "False",
           "--hallucination_silence_threshold", "2",
           "--verbose", "False"]
    if device == "cpu":
        cmd += ["--fp16", "False"]
    env = dict(os.environ, PYTORCH_ENABLE_MPS_FALLBACK="1")
    print(f"  whisper ({device}) …", file=log_fh, flush=True)
    return subprocess.run(cmd, env=env, stdout=log_fh, stderr=log_fh).returncode


def transcribe_file(src, f, workdir, force, device, log_fh):
    raw_dir = workdir / "whisper_raw"
    raw_dir.mkdir(exist_ok=True)
    fp = fingerprint(src)
    wav = workdir / f"audio_{f}.wav"
    raw_json = raw_dir / f"audio_{f}.json"
    done = raw_dir / f"audio_{f}.done"

    extract_audio(src, wav, fp, log_fh)

    if not force and raw_json.exists() and done.exists() and done.read_text() == fp:
        print(f"  whisper: кэш ок ({raw_json.name})", file=log_fh, flush=True)
        return raw_json

    # ВАЖНО: --device mps с word_timestamps сломан в openai-whisper 20250625
    # (float64 в dtw-таймингах не поддержан MPS, whisper молча скипает файл с rc=0),
    # поэтому по умолчанию сразу CPU. --device mps оставлен для экспериментов.
    ok = False
    devices = ["cpu"] if device in (None, "cpu") else [device, "cpu"]
    for dev in devices:
        rc = run_whisper(wav, raw_dir, dev, log_fh)
        if rc == 0 and raw_json.exists():
            try:
                load_json(raw_json)
                ok = True
                break
            except Exception:
                print(f"  битый JSON после {dev}, ретрай", file=log_fh, flush=True)
        else:
            reason = f"код {rc}" if rc else "нет выходного JSON (traceback выше)"
            print(f"  whisper ({dev}): {reason}", file=log_fh, flush=True)
    if not ok:
        raise SystemExit("whisper не смог транскрибировать (см. transcribe.log)")
    done.write_text(fp)
    return raw_json


def detect_silences(wav):
    p = subprocess.run([FFMPEG, "-nostdin", "-i", str(wav),
                        "-af", "silencedetect=noise=-37dB:d=0.3", "-f", "null", "-"],
                       capture_output=True, text=True)
    silences, start = [], None
    for line in p.stderr.splitlines():
        if "silence_start:" in line:
            start = float(line.split("silence_start:")[1].split()[0])
        elif "silence_end:" in line and start is not None:
            end = float(line.split("silence_end:")[1].split()[0])
            silences.append((start, end))
            start = None
    return silences


def silence_overlap(silences, a, b):
    total = 0.0
    for s, e in silences:
        total += max(0.0, min(e, b) - max(s, a))
    return total


def is_hallucination(seg, prev_end, next_start):
    """Типовой артефакт: короткий сегмент из блэклиста, изолированный паузами > 1.5 с."""
    text = seg["text"].strip().lower().replace("ё", "е")
    if len(text.split()) > 6:
        return False
    if not any(sn in text for sn in HALLUC_SNIPPETS):
        return False
    return (seg["s"] - prev_end) > 1.5 and (next_start - seg["e"]) > 1.5


def assemble(files_meta, raw_jsons, workdir):
    words, segments, fillers, suspect_gaps = [], [], [], []
    seg_lines = []

    for f, (meta, raw_path) in enumerate(zip(files_meta, raw_jsons)):
        raw = load_json(raw_path)
        seg_lines.append(f"# файл {f}: {Path(meta['path']).name} "
                         f"(длительность {fmt_tc(meta['duration_s'])})")
        raw_segs = [s for s in raw.get("segments", []) if s.get("text", "").strip()]

        for si, rs in enumerate(raw_segs):
            gid = len(segments)
            first_word = None
            prev_e = words[-1]["e"] if words and words[-1]["f"] == f else 0.0
            for rw in rs.get("words") or []:
                token = (rw.get("word") or "").strip()
                s, e = float(rw["start"]), float(rw["end"])
                if not token or e - s <= 0.001:
                    continue
                s = max(s, prev_e)          # кламп перекрытий
                e = max(e, s + 0.01)
                prev_e = e
                wid = len(words)
                if first_word is None:
                    first_word = wid
                words.append({"i": wid, "f": f, "w": token, "s": round(s, 3),
                              "e": round(e, 3), "p": round(float(rw.get("probability", 0)), 3),
                              "seg": gid})
            seg = {"i": gid, "f": f, "s": round(float(rs["start"]), 3),
                   "e": round(float(rs["end"]), 3), "text": rs["text"].strip(),
                   "avg_logprob": round(float(rs.get("avg_logprob", 0)), 3),
                   "no_speech_prob": round(float(rs.get("no_speech_prob", 0)), 3),
                   "compression_ratio": round(float(rs.get("compression_ratio", 0)), 3),
                   "suspect": False,
                   "first_word": first_word,
                   "last_word": (len(words) - 1) if first_word is not None else None}
            segments.append(seg)

        # suspect-метки (нужны соседи, поэтому вторым проходом)
        file_segs = [s for s in segments if s["f"] == f]
        for j, seg in enumerate(file_segs):
            prev_end = file_segs[j - 1]["e"] if j > 0 else -10.0
            next_start = file_segs[j + 1]["s"] if j + 1 < len(file_segs) else meta["duration_s"] + 10.0
            if (seg["no_speech_prob"] > 0.5 and seg["avg_logprob"] < -1.0) \
                    or seg["compression_ratio"] > 2.4 \
                    or is_hallucination(seg, prev_end, next_start):
                seg["suspect"] = True

        for seg in file_segs:
            mark = "  ⚠️галлюцинация?" if seg["suspect"] else ""
            seg_lines.append(f"[{seg['i']:04d}] {fmt_tc(seg['s'])}–{fmt_tc(seg['e'])}  "
                             f"{seg['text']}{mark}")
        seg_lines.append("")

        # филлеры по словам файла
        file_words = [w for w in words if w["f"] == f]
        for w in file_words:
            t = norm_token(w["w"])
            for rule, rx in FILLER_PATTERNS.items():
                if rx.match(t):
                    fillers.append({"word_i": w["i"], "f": f, "w": w["w"],
                                    "s": w["s"], "e": w["e"], "rule": rule})
                    break

        # озвученные, но нетранскрибированные гэпы (возможные «эээ», не попавшие в транскрипт)
        silences = detect_silences(workdir / f"audio_{f}.wav")
        for a, b in zip(file_words, file_words[1:]):
            gap = b["s"] - a["e"]
            if not (0.4 <= gap <= 5.0):
                continue
            sil = silence_overlap(silences, a["e"], b["s"])
            voiced = 1.0 - sil / gap
            if voiced > 0.5:
                suspect_gaps.append({"f": f, "after_word_i": a["i"],
                                     "s": round(a["e"], 3), "e": round(b["s"], 3),
                                     "dur": round(gap, 3), "voiced_ratio": round(voiced, 2),
                                     "prev_w": a["w"], "next_w": b["w"]})

    save_json(workdir / "words.json",
              {"version": 1, "files": files_meta, "words": words, "segments": segments},
              compact=True)
    (workdir / "segments.txt").write_text("\n".join(seg_lines), encoding="utf-8")
    save_json(workdir / "fillers.json",
              {"version": 1, "fillers": fillers, "suspect_gaps": suspect_gaps})
    return len(words), len(segments), len(fillers), len(suspect_gaps)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--force", action="store_true", help="сбросить кэш whisper")
    ap.add_argument("--skip-whisper", action="store_true",
                    help="только probe/PTS-индекс/wav (для отладки)")
    ap.add_argument("--device", choices=["mps", "cpu"], default=None,
                    help="по умолчанию mps с fallback на cpu")
    args = ap.parse_args()

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    log_path = workdir / "transcribe.log"

    with open(log_path, "a", encoding="utf-8") as log_fh:
        files_meta, raw_jsons = [], []
        for f, video in enumerate(args.videos):
            src = Path(video)
            if not src.exists():
                raise SystemExit(f"нет файла: {src}")
            print(f"[{f}] {src.name}", file=log_fh, flush=True)
            meta = probe_file(src)
            files_meta.append(meta)
            idx = build_frames_index(src, meta, workdir / f"frames_{f}.json")
            print(f"  PTS-индекс: {idx['nb_frames']} кадров, "
                  f"{len(idx['keyframes'])} keyframes", file=log_fh, flush=True)
            if meta["video"]["nb_frames"] and meta["video"]["nb_frames"] != idx["nb_frames"]:
                print(f"  ⚠️ nb_frames метаданных ({meta['video']['nb_frames']}) != "
                      f"пакетов ({idx['nb_frames']})", file=log_fh, flush=True)
            if args.skip_whisper:
                extract_audio(src, workdir / f"audio_{f}.wav", meta["fingerprint"], log_fh)
                continue
            raw_jsons.append(transcribe_file(src, f, workdir, args.force,
                                             args.device, log_fh))

        if args.skip_whisper:
            print("skip-whisper: готово", file=log_fh, flush=True)
            print("skip-whisper: probe/PTS/wav готовы")
            return

        meta_whisper = {"model": "turbo", "device": args.device or "mps→cpu"}
        for m in files_meta:
            m["whisper"] = meta_whisper
        nw, ns, nf, ng = assemble(files_meta, raw_jsons, workdir)
        print(f"ГОТОВО: {nw} слов, {ns} сегментов, {nf} филлеров, "
              f"{ng} подозрительных гэпов", file=log_fh, flush=True)
        print(f"ГОТОВО: {nw} слов, {ns} сегментов, {nf} филлеров, {ng} подозрительных гэпов")


if __name__ == "__main__":
    main()
