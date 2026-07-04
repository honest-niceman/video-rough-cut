#!/usr/bin/env python3
"""Исполнение cut_plan.json: валидация → stream-copy нарезка дублей по папкам →
timeline.xml (FCP7 XMEML с вырезанными филлерами) → отчёт.md.

  cut_takes.py --workdir W --validate   # только проверить план (обязательный первый прогон)
  cut_takes.py --workdir W              # полный прогон

Идемпотентно: удаляет только свои артефакты (дубли/, timeline.xml, отчёт.md),
кэш транскрибации не трогает.
"""
import argparse
import re
import shutil
import subprocess
import sys
from bisect import bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import (FFMPEG, FFPROBE, ffprobe_json, fmt_tc, frame_idx, load_json,
                    probe_file, run, timebase_ntsc)
from xmeml import build_timeline

BAD_FS = re.compile(r'[/\\:*?"<>|]')
CLIP_HANDLE_IN = 6    # кадров «ручки» перед первым словом дубля
CLIP_HANDLE_OUT = 8   # кадров после последнего слова
CUT_PAD = 2           # кадров запаса вокруг филлерной склейки
MIN_CUT_GAIN = 8      # не резать, если выигрыш меньше (кадров)
MIN_FILLER_DUR = 0.25
SILENCE_TRIM = 2.0    # с: паузу между словами длиннее — резать (пустота/залипание)
SILENCE_KEEP = 0.5    # с: сколько паузы оставлять после чистки (естественный вдох)


def slugify(s):
    s = BAD_FS.sub("-", str(s)).strip().rstrip(".")
    return s[:60] or "без-имени"


def resolve_span(words, rng, start_s=None, end_s=None):
    first, last = rng
    ws = [w for w in words if first <= w["seg"] <= last]
    if start_s is not None:
        ws = [w for w in ws if w["s"] >= start_s - 1e-3]
    if end_s is not None:
        ws = [w for w in ws if w["e"] <= end_s + 1e-3]
    if not ws:
        return None
    return {"f": ws[0]["f"], "start": ws[0]["s"], "end": ws[-1]["e"], "words": ws}


def script_section_words(script_path):
    """{'## Заголовок': число слов для начитки} — для sanity-оценки длительности."""
    try:
        lines = Path(script_path).read_text(encoding="utf-8").splitlines()
    except Exception:
        return None
    counts, cur, in_sources = {}, None, False
    for ln in lines:
        if ln.startswith("## "):
            cur, in_sources = ln.strip(), False
            counts[cur] = 0
            continue
        if cur is None:
            continue
        if ln.strip().lower().startswith("источники"):
            in_sources = True
        if in_sources:
            continue
        counts[cur] += len([t for t in ln.split() if not t.startswith("http")])
    return counts


def validate(plan, ctx):
    errors, warnings, infos = [], [], []
    words, segments = ctx["words"], ctx["segments"]
    nseg = len(segments)
    spans = []  # (start_time_key, label, span) для проверки пересечений

    def check_range(rng, label, start_s=None, end_s=None):
        if (not isinstance(rng, (list, tuple))) or len(rng) != 2:
            errors.append(f"{label}: segments должен быть [first, last]")
            return None
        first, last = rng
        if not (0 <= first <= last < nseg):
            errors.append(f"{label}: диапазон [{first},{last}] вне 0..{nseg - 1}")
            return None
        if segments[first]["f"] != segments[last]["f"]:
            errors.append(f"{label}: дубль пересекает границу видеофайлов")
            return None
        span = resolve_span(words, rng, start_s, end_s)
        if span is None:
            errors.append(f"{label}: в диапазоне не осталось слов "
                          f"(проверь start_s/end_s)")
            return None
        spans.append((span["f"], span["start"], label, span))
        return span

    ids = [it.get("id") for it in plan.get("items", [])]
    if len(ids) != len(set(ids)):
        errors.append("items: id не уникальны")
    slugs = [slugify(it.get("slug", "")) for it in plan.get("items", [])]
    if len(slugs) != len(set(slugs)):
        errors.append("items: slug не уникальны (после санитизации)")

    sec_words = script_section_words(plan.get("script_file", "")) or {}
    if plan.get("script_file") and not sec_words:
        warnings.append(f"сценарий не прочитан: {plan.get('script_file')}")

    resolved = {"items": [], "extras": []}
    for it in plan.get("items", []):
        label_i = f"[{it.get('slug', it.get('id'))}]"
        takes = it.get("takes", [])
        r_takes = []
        ns = [t.get("n") for t in takes]
        if len(ns) != len(set(ns)):
            errors.append(f"{label_i}: номера дублей не уникальны")
        for t in takes:
            span = check_range(t.get("segments"), f"{label_i} дубль {t.get('n')}",
                               t.get("start_s"), t.get("end_s"))
            r_takes.append({**t, "span": span})
        good = [t for t in r_takes if t["span"]]
        for a, b in zip(good, good[1:]):
            if (a["span"]["f"], a["span"]["start"]) > (b["span"]["f"], b["span"]["start"]):
                warnings.append(f"{label_i}: дубли не в хронологическом порядке")
                break
        ft = it.get("final_take")
        r_final = next((t for t in r_takes if t.get("n") == ft), None)
        if takes and r_final is None:
            errors.append(f"{label_i}: final_take={ft} не найден среди дублей")
        if not takes:
            warnings.append(f"{label_i}: новость без дублей (не найдена в записи?)")
        # cuts (чистка повторов) имеют смысл только на итоговом дубле
        for t in r_takes:
            if t.get("cuts") and t is not r_final:
                warnings.append(f"{label_i} дубль {t.get('n')}: cuts заданы на "
                                f"не-итоговом дубле — игнорируются")
        if r_final and r_final["span"] and r_final.get("cuts"):
            sp = r_final["span"]
            prev_end = None
            cut_total = 0.0
            for j, c in enumerate(r_final["cuts"]):
                cs, ce = c.get("start_s"), c.get("end_s")
                lbl = f"{label_i} cut[{j}]"
                if cs is None or ce is None or ce <= cs:
                    errors.append(f"{lbl}: нужны start_s < end_s")
                    continue
                if cs < sp["start"] - 0.05 or ce > sp["end"] + 0.05:
                    errors.append(f"{lbl}: [{fmt_tc(cs)}–{fmt_tc(ce)}] вне итогового "
                                  f"дубля [{fmt_tc(sp['start'])}–{fmt_tc(sp['end'])}]")
                if prev_end is not None and cs < prev_end - 0.05:
                    errors.append(f"{lbl}: пересекается с предыдущим cut или не "
                                  f"отсортирован")
                prev_end = ce
                cut_total += ce - cs
            take_dur = sp["end"] - sp["start"]
            if take_dur and (take_dur - cut_total) < 0.6 * take_dur:
                warnings.append(f"{label_i}: после чистки повторов от итогового "
                                f"дубля остаётся <60% ({take_dur - cut_total:.0f} "
                                f"из {take_dur:.0f} с) — проверь границы cuts")
        if r_final and r_final["span"]:
            fdur = r_final["span"]["end"] - r_final["span"]["start"]
            best = max((t["span"]["end"] - t["span"]["start"]
                        for t in good), default=fdur)
            if fdur < 0.6 * best:
                warnings.append(f"{label_i}: итоговый дубль ({fdur:.0f} с) короче "
                                f"лучшего ({best:.0f} с) более чем на 40%")
            nw = sec_words.get(it.get("script_heading", ""))
            if nw:
                est = nw / 2.5
                if not (0.4 * est <= fdur <= 3.0 * est):
                    warnings.append(f"{label_i}: длительность итогового {fdur:.0f} с "
                                    f"вне 0.4–3× оценки по сценарию (~{est:.0f} с)")
            elif it.get("script_heading") and sec_words:
                warnings.append(f"{label_i}: заголовок «{it.get('script_heading')}» "
                                f"не найден в сценарии")
        resolved["items"].append({**it, "takes": r_takes, "final": r_final})

    for k, ex in enumerate(plan.get("extras", [])):
        span = check_range(ex.get("segments"), f"extras[{k}] ({ex.get('kind')})")
        if ex.get("kind") not in ("editor_talk", "unmatched"):
            errors.append(f"extras[{k}]: kind должен быть editor_talk|unmatched")
        resolved["extras"].append({**ex, "span": span})

    # пересечения по времени
    spans.sort(key=lambda x: (x[0], x[1]))
    for (f1, s1, l1, sp1), (f2, s2, l2, sp2) in zip(spans, spans[1:]):
        if f1 == f2 and sp2["start"] < sp1["end"] - 0.05:
            errors.append(f"пересечение: {l1} и {l2} "
                          f"({fmt_tc(sp2['start'])} < {fmt_tc(sp1['end'])})")

    # покрытие: непокрытые планом сегменты с речью
    covered = set()
    for it in plan.get("items", []):
        for t in it.get("takes", []):
            rng = t.get("segments") or [0, -1]
            covered.update(range(rng[0], rng[1] + 1))
    for ex in plan.get("extras", []):
        rng = ex.get("segments") or [0, -1]
        covered.update(range(rng[0], rng[1] + 1))
    run_ids, prev = [], None
    for seg in segments:
        if seg["i"] in covered or seg["suspect"] or seg["first_word"] is None:
            continue
        if prev is not None and seg["i"] == prev[-1] + 1:
            prev.append(seg["i"])
        else:
            prev = [seg["i"]]
            run_ids.append(prev)
    for grp in run_ids:
        dur = sum(segments[i]["e"] - segments[i]["s"] for i in grp)
        if dur > 3.0:
            s0, s1 = segments[grp[0]], segments[grp[-1]]
            infos.append(f"не покрыто планом: [{grp[0]:04d}–{grp[-1]:04d}] "
                         f"{fmt_tc(s0['s'])}–{fmt_tc(s1['e'])} (~{dur:.0f} с речи) — "
                         f"«{s0['text'][:60]}…» — разнеси по дублям или пометь unmatched")

    # диагностика VFR-дрейфа
    for f, fr in enumerate(ctx["frames"]):
        tb = ctx["tb"]
        drift = max((abs(frame_idx(fr["pts"], w["s"]) - round(w["s"] * tb))
                     for w in words if w["f"] == f), default=0)
        infos.append(f"файл {f}: макс. VFR-дрейф naive-пересчёта {drift} кадров "
                     f"(PTS-маппинг это компенсирует)")

    return errors, warnings, infos, resolved


def print_validation(plan, errors, warnings, infos, resolved):
    print("=== ПЛАН ===")
    for it in resolved["items"]:
        takes = it["takes"]
        parts = []
        for t in takes:
            sp = t["span"]
            tc = f"{fmt_tc(sp['start'])}–{fmt_tc(sp['end'])}" if sp else "✗"
            fin = "→ИТОГ" if t.get("n") == it.get("final_take") else ""
            parts.append(f"№{t.get('n')} {tc} [{t.get('quality', '?')}]{fin}")
        print(f"  {slugify(it.get('slug', ''))}: {len(takes)} дубл. | " + "; ".join(parts))
    print(f"  extras: {len(resolved['extras'])}")
    for name, arr in (("ОШИБКИ", errors), ("ПРЕДУПРЕЖДЕНИЯ", warnings), ("ИНФО", infos)):
        if arr:
            print(f"=== {name} ({len(arr)}) ===")
            for x in arr:
                print(f"  - {x}")
    if not errors:
        print("=== ОК: план валиден ===")


def cut_stream_copy(src_meta, keyframes, span, out_path):
    i = bisect_right(keyframes, span["start"] - 0.5) - 1
    cut_start = keyframes[i] if i >= 0 else 0.0
    cut_end = min(span["end"] + 1.0, src_meta["duration_s"])
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-y",
           "-ss", f"{cut_start:.6f}", "-i", src_meta["path"],
           "-t", f"{cut_end - cut_start:.6f}", "-map", "0:v:0"]
    if src_meta.get("audio"):
        cmd += ["-map", "0:a:0"]
    cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart", str(out_path)]
    run(cmd)
    return cut_start, cut_end


def verify_cut(out_path, src_meta, cut_start, cut_end):
    problems = []
    d = float(ffprobe_json(["-show_entries", "format=duration",
                            str(out_path)])["format"]["duration"])
    if d < (cut_end - cut_start) - 0.2:
        problems.append(f"длительность {d:.2f} с < ожидаемой {cut_end - cut_start:.2f} с")
    flags = run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-read_intervals", "%+0.5", "-show_entries", "packet=flags",
                 "-of", "csv=p=0", str(out_path)]).stdout.splitlines()
    if not flags or "K" not in flags[0]:
        problems.append("первый видеопакет — не keyframe")
    om = probe_file(out_path)
    if om["video"]["codec"] != src_meta["video"]["codec"]:
        problems.append("видеокодек изменился (перекодирование?!)")
    if src_meta.get("audio") and (not om["audio"]
                                  or om["audio"]["codec"] != src_meta["audio"]["codec"]):
        problems.append("аудиокодек изменился")
    return problems, d


def final_take_subclips(span, filler_ids, pts, nb, repeat_cuts=None):
    """Подклипы итогового дубля с вырезанными филлерами, повторами и тишиной.
    repeat_cuts: [(start_s, end_s, reason, kind)] — ручные вырезы из плана
    (kind: «повтор» | «реплика» | …).
    Возвращает (subclips, cut_fillers[(s,e)], cut_repeats[(in_f,out_f,reason,kind)],
    cut_silences[(s,e,gap_s)]).
    cut_repeats — сырые (без паддинга/мержа) границы вырезов для «не вошло»."""
    ws = span["words"]
    in_f = max(0, frame_idx(pts, ws[0]["s"]) - CLIP_HANDLE_IN)
    out_f = min(nb, frame_idx(pts, ws[-1]["e"]) + CLIP_HANDLE_OUT)

    runs, cur = [], []
    for w in ws:
        if w["i"] in filler_ids:
            cur.append(w)
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)

    cuts, cut_fillers = [], []
    cut_repeats = []
    rep_spans = []
    for start_s, end_s, reason, kind in (repeat_cuts or []):
        a = frame_idx(pts, start_s)
        b = frame_idx(pts, end_s)
        if b > a:
            cuts.append((a, b))
            cut_repeats.append((a, b, reason, kind))
            rep_spans.append((start_s, end_s))
    # чистка тишины/пустот: паузы между словами длиннее SILENCE_TRIM, оставляя
    # ~SILENCE_KEEP естественной паузы (вырезанное в исходнике — просто тишина,
    # на «не вошло» не выносим; повторы уже покрыты — не считаем дважды)
    cut_silences = []
    for a_w, b_w in zip(ws, ws[1:]):
        gap = b_w["s"] - a_w["e"]
        if gap <= SILENCE_TRIM:
            continue
        if any(rs - 0.05 <= a_w["e"] and b_w["s"] <= re + 0.05
               for rs, re in rep_spans):
            continue
        cs = frame_idx(pts, a_w["e"] + SILENCE_KEEP)
        ce = frame_idx(pts, b_w["s"]) - CUT_PAD
        if ce - cs >= MIN_CUT_GAIN:
            cuts.append((cs, ce))
            cut_silences.append((a_w["e"], b_w["s"], gap))
    for r in runs:
        i0 = ws.index(r[0])
        i1 = ws.index(r[-1])
        prev_w = ws[i0 - 1] if i0 > 0 else None
        next_w = ws[i1 + 1] if i1 + 1 < len(ws) else None
        if prev_w is None and next_w is None:
            continue
        if prev_w is None:                       # филлер в начале — сдвиг in
            in_f = max(in_f, frame_idx(pts, next_w["s"]) - CUT_PAD)
            cut_fillers.append((r[0]["s"], r[-1]["e"]))
            continue
        if next_w is None:                       # филлер в конце — сдвиг out
            out_f = min(out_f, frame_idx(pts, prev_w["e"]) + CUT_PAD)
            cut_fillers.append((r[0]["s"], r[-1]["e"]))
            continue
        if (r[-1]["e"] - r[0]["s"]) < MIN_FILLER_DUR:
            continue
        a = frame_idx(pts, prev_w["e"]) + CUT_PAD
        b = frame_idx(pts, next_w["s"]) - CUT_PAD
        if b - a >= MIN_CUT_GAIN:
            cuts.append((a, b))
            cut_fillers.append((r[0]["s"], r[-1]["e"]))

    scuts = sorted(cuts)
    # фальстарт в самом начале/конце дубля — поглотить «ручку», иначе останется
    # осколок в 6–8 кадров с обрывком отброшенной версии
    if scuts and scuts[0][0] <= in_f + CLIP_HANDLE_IN:
        scuts[0] = (in_f, scuts[0][1])
    if scuts and scuts[-1][1] >= out_f - CLIP_HANDLE_OUT:
        scuts[-1] = (scuts[-1][0], out_f)
    subs, cur_in = [], in_f
    for a, b in scuts:
        a = max(a, cur_in)
        if a > cur_in:
            subs.append((cur_in, a))
        cur_in = max(cur_in, b)
    if out_f > cur_in:
        subs.append((cur_in, out_f))
    return ([(i, o) for i, o in subs if o - i >= 2],
            cut_fillers, cut_repeats, cut_silences)


def span_source_frames(span, pts):
    """Точные (без ручек) кадры фрагмента в исходнике: [in_f, out_f) по PTS."""
    in_f = frame_idx(pts, span["start"])
    out_f = max(in_f + 1, frame_idx(pts, span["end"]) + 1)
    return in_f, out_f


def source_clip(f, in_f, out_f, offsets, label, comment=""):
    """Клип таймлайна «не вошло»: стоит на позиции исходной записи
    (start = смещение файла + in-кадр). Плюс маркер в его начале."""
    start = offsets[f] + in_f
    clip = {"f": f, "in_f": in_f, "out_f": out_f, "label": label, "start": start}
    marker = {"frame": start, "name": label, "comment": comment}
    return clip, marker


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--plan", default=None)
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--timeline-only", action="store_true",
                    help="не перерезать файлы дублей, только timeline.*.xml и отчёт")
    args = ap.parse_args()
    wd = Path(args.workdir)

    data = load_json(wd / "words.json")
    fill = load_json(wd / "fillers.json")
    plan = load_json(args.plan or wd / "cut_plan.json")
    files_meta = data["files"]
    frames = [load_json(wd / f"frames_{f}.json") for f in range(len(files_meta))]
    for m, fr in zip(files_meta, frames):
        m["nb_frames"] = fr["nb_frames"]
    tb, ntsc = timebase_ntsc(files_meta[0]["video"]["r_frame_rate"])
    # смещения файлов на общей ленте «не вошло» (последовательно по длительностям)
    offsets, acc = [], 0
    for m in files_meta:
        offsets.append(acc)
        acc += m["nb_frames"]
    total_source_frames = acc

    ctx = {"words": data["words"], "segments": data["segments"],
           "frames": frames, "tb": tb}
    errors, warnings, infos, resolved = validate(plan, ctx)
    print_validation(plan, errors, warnings, infos, resolved)
    if args.validate:
        sys.exit(2 if errors else 0)
    if errors:
        print("ОШИБКИ в плане — нарезка не запускалась", file=sys.stderr)
        sys.exit(2)

    # чистим только свои артефакты
    out_root = wd / "дубли"
    if not args.timeline_only:
        if out_root.exists():
            shutil.rmtree(out_root)
        out_root.mkdir()
    for p in (wd / "timeline.xml", wd / "timeline.premiere.xml",
              wd / "timeline.resolve.xml", wd / "timeline_не_вошло.xml",
              wd / "отчёт.md"):
        p.unlink(missing_ok=True)

    filler_ids = {x["word_i"] for x in fill["fillers"]}
    cut_problems, news_rows = [], []
    clips, markers = [], []            # черновик: итоговые дубли встык
    nv_clips, nv_markers = [], []      # «не вошло»: по позициям исходника
    fillers_cut_all = []
    repeats_cut_all = []               # (slug, start_s, end_s, reason)
    silences_cut_all = []              # (slug, start_s, end_s, gap_s)
    pos = 0  # текущий кадр таймлайна черновика

    for it in resolved["items"]:
        slug = slugify(it.get("slug", str(it.get("id"))))
        title = it.get("title", slug)
        row = {"slug": slug, "title": title, "takes": [], "final_n": it.get("final_take"),
               "reason": it.get("final_reason", ""), "final_dur": None, "warns": []}
        item_dir = out_root / slug
        for t in it["takes"]:
            sp = t["span"]
            if sp is None:
                continue
            meta = files_meta[sp["f"]]
            ext = Path(meta["path"]).suffix.lower() or ".mov"
            role = "итоговый" if t.get("n") == it.get("final_take") else "предыдущие"
            dest = item_dir / role
            out_path = dest / f"дубль_{t.get('n')}{ext}"
            if args.timeline_only:
                d = sp["end"] - sp["start"]
            else:
                dest.mkdir(parents=True, exist_ok=True)
                cut_start, cut_end = cut_stream_copy(meta, frames[sp["f"]]["keyframes"],
                                                     sp, out_path)
                probs, d = verify_cut(out_path, meta, cut_start, cut_end)
                for pr in probs:
                    cut_problems.append(f"{slug}/{role}/{out_path.name}: {pr}")
            row["takes"].append(
                {"n": t.get("n"), "tc": f"{fmt_tc(sp['start'])}–{fmt_tc(sp['end'])}",
                 "quality": t.get("quality", ""), "note": t.get("note", ""),
                 "role": role, "dur": d})
            if role == "итоговый":
                row["final_dur"] = sp["end"] - sp["start"]
            else:
                # предыдущий/оборванный дубль → «не вошло» на позиции исходника
                in_f, out_f = span_source_frames(sp, frames[sp["f"]]["pts"])
                q = t.get("quality", "")
                clip, mk = source_clip(
                    sp["f"], in_f, out_f, offsets,
                    f"{slug} · дубль {t.get('n')} ({q})" if q else
                    f"{slug} · дубль {t.get('n')}",
                    comment=t.get("note", ""))
                nv_clips.append(clip)
                nv_markers.append(mk)

        # итоговый дубль → таймлайн черновика (повторы вырезаны)
        fin = it.get("final")
        if fin and fin["span"]:
            sp = fin["span"]
            fr = frames[sp["f"]]
            rep = [(c["start_s"], c["end_s"], c.get("reason", ""),
                    c.get("kind", "повтор")) for c in (fin.get("cuts") or [])]
            subs, cut_fs, cut_reps, cut_sils = final_take_subclips(
                sp, filler_ids, fr["pts"], fr["nb_frames"], repeat_cuts=rep)
            fillers_cut_all.extend((slug, s, e) for s, e in cut_fs)
            silences_cut_all.extend((slug, s, e, g) for s, e, g in cut_sils)
            first_sub = True
            for (i_f, o_f) in subs:
                label = f"{slug} · дубль {fin.get('n')}"
                if first_sub:
                    markers.append({"frame": pos, "name": f"{slug}",
                                    "comment": f"дубль {fin.get('n')} "
                                               f"из {len(it['takes'])}"})
                    first_sub = False
                clips.append({"f": sp["f"], "in_f": i_f, "out_f": o_f,
                              "label": label, "start": pos})
                pos += o_f - i_f
            # ручные вырезы (повторы/реплики монтажёру) → «не вошло» на позициях
            for (i_f, o_f, reason, kind) in cut_reps:
                clip, mk = source_clip(sp["f"], i_f, o_f, offsets,
                                       f"{slug} · вырезано ({kind})", comment=reason)
                nv_clips.append(clip)
                nv_markers.append(mk)
            for (cs, ce, reason, kind) in rep:
                repeats_cut_all.append((slug, cs, ce, reason, kind))
            # маркеры возможных «э-э» внутри итогового дубля
            for g in fill["suspect_gaps"]:
                if g["f"] != sp["f"] or not (sp["start"] <= g["s"] <= sp["end"]):
                    continue
                gf = frame_idx(fr["pts"], (g["s"] + g["e"]) / 2)
                fin_label = f"{slug} · дубль {fin.get('n')}"
                for c in clips:
                    if c["f"] == sp["f"] and c["in_f"] <= gf < c["out_f"] \
                            and c["label"] == fin_label:
                        tl_frame = c["start"] + (gf - c["in_f"])
                        markers.append({"frame": tl_frame, "name": f"э? {fmt_tc(g['s'])}",
                                        "comment": f"возможный филлер {g['dur']:.1f} с: "
                                                   f"…{g['prev_w']} ___ {g['next_w']}…"})
                        break
        news_rows.append(row)

    # extras
    kind_dirs = {"editor_talk": "90_разговоры_с_монтажёром",
                 "unmatched": "91_несопоставленное"}
    extras_rows = {"editor_talk": [], "unmatched": []}
    counters = {"editor_talk": 0, "unmatched": 0}
    for ex in sorted(resolved["extras"],
                     key=lambda e: (e["span"]["f"], e["span"]["start"]) if e["span"] else (9, 9e9)):
        sp = ex["span"]
        if sp is None:
            continue
        counters[ex["kind"]] += 1
        meta = files_meta[sp["f"]]
        ext = Path(meta["path"]).suffix.lower() or ".mov"
        dest = out_root / kind_dirs[ex["kind"]]
        out_path = dest / f"фрагмент_{counters[ex['kind']]:02d}{ext}"
        if not args.timeline_only:
            dest.mkdir(parents=True, exist_ok=True)
            cut_start, cut_end = cut_stream_copy(meta, frames[sp["f"]]["keyframes"],
                                                 sp, out_path)
            probs, _ = verify_cut(out_path, meta, cut_start, cut_end)
            for pr in probs:
                cut_problems.append(f"{kind_dirs[ex['kind']]}/{out_path.name}: {pr}")
        segs = ctx["segments"][ex["segments"][0]: ex["segments"][1] + 1]
        quote = " ".join(s["text"] for s in segs)[:300]
        extras_rows[ex["kind"]].append(
            {"tc": f"{fmt_tc(sp['start'])}–{fmt_tc(sp['end'])}",
             "note": ex.get("note", ""), "quote": quote, "file": out_path.name})
        # extras → «не вошло» на позиции исходника
        in_f, out_f = span_source_frames(sp, frames[sp["f"]]["pts"])
        kind_ru = "монтажёру" if ex["kind"] == "editor_talk" else "несопоставленное"
        clip, mk = source_clip(sp["f"], in_f, out_f, offsets,
                               f"{kind_ru} · {out_path.stem}",
                               comment=(ex.get("note", "") or quote)[:200])
        nv_clips.append(clip)
        nv_markers.append(mk)

    # таймлайны — FCP7 XMEML для обеих монтажек (в file обязателен timecode,
    # иначе Resolve не привязывает аудио к медиапулу — немой звук)
    seq_name = plan.get("sequence_name", "Черновик")
    tl_paths = []
    if clips:
        xml = build_timeline(seq_name, files_meta, clips, markers, tb, ntsc)
        p = wd / "timeline.xml"
        p.write_text(xml, encoding="utf-8")
        if shutil.which("xmllint"):
            subprocess.run(["xmllint", "--noout", str(p)], check=True)
        tl_paths.append(p)

    # «не вошло»: клипы на позициях исходника, длина ленты = длине записи
    nv_overlaps = []
    for a, b in zip(sorted(nv_clips, key=lambda c: c["start"]),
                    sorted(nv_clips, key=lambda c: c["start"])[1:]):
        if b["start"] < a["start"] + (a["out_f"] - a["in_f"]):
            nv_overlaps.append(f"перекрытие на «не вошло»: «{a['label']}» и «{b['label']}»")
    cut_problems.extend(nv_overlaps)
    if nv_clips:
        nv_name = re.sub(r"черновик", "не вошло", seq_name, flags=re.IGNORECASE)
        if nv_name == seq_name:
            nv_name = f"{seq_name} — не вошло"
        xml = build_timeline(nv_name, files_meta, sorted(nv_clips, key=lambda c: c["start"]),
                             nv_markers, tb, ntsc, total_frames=total_source_frames)
        p = wd / "timeline_не_вошло.xml"
        p.write_text(xml, encoding="utf-8")
        if shutil.which("xmllint"):
            subprocess.run(["xmllint", "--noout", str(p)], check=True)
        tl_paths.append(p)

    write_report(wd, plan, files_meta, news_rows, extras_rows, fillers_cut_all,
                 repeats_cut_all, silences_cut_all, warnings + cut_problems, infos,
                 ctx, fill, tb, nv_count=len(nv_clips))
    ok = "с проблемами (см. отчёт)" if cut_problems else "без проблем"
    mode = " (только таймлайн)" if args.timeline_only else ""
    sil_total = sum(g for _, _, _, g in silences_cut_all)
    print(f"ГОТОВО {ok}{mode}: {sum(len(r['takes']) for r in news_rows)} дублей, "
          f"{len(clips)} клипов в черновике, {len(nv_clips)} клипов в «не вошло», "
          f"{len(fillers_cut_all)} филлеров + {len(repeats_cut_all)} повторов + "
          f"{len(silences_cut_all)} пауз (~{sil_total:.0f} с) вырезано")
    print("\n".join(f"  {p}" for p in [out_root, *tl_paths, wd / 'отчёт.md']))


def write_report(wd, plan, files_meta, news_rows, extras_rows, fillers_cut,
                 repeats_cut, silences_cut, warnings, infos, ctx, fill, tb,
                 nv_count=0):
    L = [f"# Отчёт: {plan.get('sequence_name', 'черновая нарезка')}", ""]
    L.append("## Исходники")
    for m in files_meta:
        L.append(f"- `{m['path']}` — {fmt_tc(m['duration_s'])}, "
                 f"{m['video']['width']}×{m['video']['height']}, "
                 f"{m['video']['codec']}/{(m.get('audio') or {}).get('codec', '—')}")
    L += ["", "## Новости и дубли", "",
          "| № | Новость | Дублей | Итоговый | Причина | Длит. итогового |",
          "|---|---------|--------|----------|---------|-----------------|"]
    for k, r in enumerate(news_rows, 1):
        fd = fmt_tc(r["final_dur"]) if r["final_dur"] else "—"
        L.append(f"| {k} | {r['title']} | {len(r['takes'])} | "
                 f"дубль {r['final_n']} | {r['reason']} | {fd} |")
    L += ["", "### Тайм-коды дублей (в исходнике)", ""]
    for r in news_rows:
        L.append(f"- **{r['slug']}**")
        for t in r["takes"]:
            star = " ★итоговый" if t["role"] == "итоговый" else ""
            note = f" — {t['note']}" if t["note"] else ""
            L.append(f"  - дубль {t['n']}: {t['tc']} [{t['quality']}]{star}{note}")
    all_warn = warnings + [f"(сессия) {w}" for w in plan.get("session_warnings", [])]
    if all_warn:
        L += ["", "## ⚠ Предупреждения", ""]
        L += [f"- {w}" for w in all_warn]
    if extras_rows["editor_talk"]:
        L += ["", "## Разговоры с монтажёром (дубли/90_разговоры_с_монтажёром/)", ""]
        for e in extras_rows["editor_talk"]:
            L.append(f"- `{e['file']}` {e['tc']}: «{e['quote']}»"
                     + (f" — {e['note']}" if e["note"] else ""))
    if extras_rows["unmatched"]:
        L += ["", "## Несопоставленное (дубли/91_несопоставленное/)", ""]
        for e in extras_rows["unmatched"]:
            L.append(f"- `{e['file']}` {e['tc']}: «{e['quote'][:120]}»")
    gaps_final = [g for g in fill["suspect_gaps"]]
    L += ["", "## Возможные «э-э» (маркеры `э?` в таймлайне)", "",
          "Озвученные, но не транскрибированные интервалы по всей записи — автоматически "
          "НЕ вырезаны (консервативно). Маркеры в таймлайне стоят только внутри "
          "итоговых дублей:", ""]
    n_marked = 0
    for g in gaps_final:
        L.append(f"- {fmt_tc(g['s'])} ({g['dur']:.1f} с, голоса {g['voiced_ratio']:.0%}): "
                 f"…{g['prev_w']} ___ {g['next_w']}…")
        n_marked += 1
    if not n_marked:
        L.append("- не найдено")
    # ручные вырезы: повторы/фальстарты + реплики монтажёру внутри итогового дубля
    rep_total = sum(ce - cs for _, cs, ce, _, _ in repeats_cut)
    L += ["", f"## Вырезанные повторы и реплики: {len(repeats_cut)} шт, "
          f"~{rep_total:.1f} с", "",
          "Повторы/фальстарты (оставлена последняя полная версия) и реплики монтажёру "
          "внутри итогового дубля — вырезаны из черновика. Отброшенное лежит на "
          "«не вошло» на исходных позициях (файлы дублей на диске не тронуты):", ""]
    if repeats_cut:
        for slug, cs, ce, reason, kind in repeats_cut:
            L.append(f"- **{slug}** [{kind}] {fmt_tc(cs)}–{fmt_tc(ce)} "
                     f"(~{ce - cs:.1f} с): {reason}")
    else:
        L.append("- нет")
    # вырезанная тишина/пустоты (авточистка пауз внутри итогового дубля)
    sil_total = sum(g for _, _, _, g in silences_cut)
    sil_saved = sum((g - SILENCE_KEEP) for _, _, _, g in silences_cut)
    L += ["", f"## Вырезанная тишина/пустоты: {len(silences_cut)} шт, "
          f"убрано ~{sil_saved:.0f} с (из ~{sil_total:.0f} с пауз)", "",
          f"Паузы между словами длиннее {SILENCE_TRIM:.0f} с автоматически "
          f"подрезаны в черновике до ~{SILENCE_KEEP:.1f} с (пустота/залипание). "
          "На «не вошло» тишину не выносим — там только контент:", ""]
    if silences_cut:
        for slug, s, e, g in silences_cut:
            L.append(f"- **{slug}** {fmt_tc(s)}–{fmt_tc(e)}: пауза {g:.1f} с → "
                     f"{SILENCE_KEEP:.1f} с")
    else:
        L.append("- нет")
    total_cut = sum(e - s for _, s, e in fillers_cut)
    L += ["", f"## Вырезанные филлеры: {len(fillers_cut)} шт, ~{total_cut:.1f} с", ""]
    per_item = {}
    for slug, s, e in fillers_cut:
        per_item[slug] = per_item.get(slug, 0) + 1
    L += [f"- {slug}: {n}" for slug, n in per_item.items()] or ["- нет"]
    sus = [s for s in ctx["segments"] if s["suspect"]]
    if sus:
        L += ["", "## Исключено как галлюцинации whisper", ""]
        L += [f"- [{s['i']:04d}] {fmt_tc(s['s'])}: «{s['text'][:80]}»" for s in sus]
    L += ["", "## Таймлайны", "",
          "- **`timeline.xml`** — черновик: итоговые дубли встык по порядку сценария, "
          "повторы и филлеры вырезаны.",
          f"- **`timeline_не_вошло.xml`** — {nv_count} фрагментов, что не попали в итог "
          "(предыдущие/оборванные дубли, разговоры с монтажёром, несопоставленное, "
          "вырезанные повторы). Клипы стоят на позициях исходной записи: таймкод клипа = "
          "его место в исходнике, между клипами — дыры (там материал ушёл в черновик).",
          "", "### Как импортировать", "",
          "- **Premiere Pro**: File → Import → выбери `.xml`.",
          "- **DaVinci Resolve**: File → Import → Timeline… → `.xml` "
          "(или ПКМ в Media Pool → Timelines → Import).",
          "- Если клипы offline — Relink на исходный файл записи.",
          "- Склейки внутри клипов черновика — вырезанные филлеры, повторы и "
          f"паузы >{SILENCE_TRIM:.0f} с (подрезаны до ~{SILENCE_KEEP:.1f} с).", ""]
    (wd / "отчёт.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
