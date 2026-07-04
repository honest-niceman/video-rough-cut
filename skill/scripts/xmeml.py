#!/usr/bin/env python3
"""Генератор чернового таймлайна FCP7 XMEML (.xml).

Формат читают и DaVinci Resolve (File → Import → Timeline), и Premiere Pro
(File → Import). Клипы ссылаются на ИСХОДНЫЕ видеофайлы — без перекодирования.

Два выстраданных требования (проверено импортом через API Resolve 20):
1. В полном определении <file> ОБЯЗАТЕЛЕН блок <timecode> — без него Resolve
   привязывает к медиапулу только видео, а аудио-клипы остаются немыми
   (V линкуется, A — нет). Premiere в своих экспортах тоже его пишет.
2. Все in/out — порядковые номера кадров через common.frame_idx по PTS-индексу,
   не round(t*fps): у iPhone-записей VFR даёт дрейф до ~6 кадров на 29 минутах.

Стерео — в родной форме Premiere: два mono-clipitem на дорожках A1/A2
(sourcetrack trackindex 1/2, тройные link с groupindex); с timecode в file
эту форму корректно читает и Resolve (A1/A2 обе привязываются).
"""
import urllib.parse
from pathlib import Path


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _rate(tb, ntsc):
    return (f"<rate><timebase>{tb}</timebase>"
            f"<ntsc>{'TRUE' if ntsc else 'FALSE'}</ntsc></rate>")


def _file_def(f, meta, tb, ntsc, full):
    """<file>: полное определение при первом упоминании, дальше — ссылка по id.
    Блок <timecode> обязателен (см. докстринг модуля)."""
    if not full:
        return f'<file id="file-{f}"/>'
    p = Path(meta["path"])
    pathurl = "file://localhost" + urllib.parse.quote(str(p), safe="/")
    audio = ""
    if meta.get("audio"):
        audio = ("<audio><samplecharacteristics><depth>16</depth>"
                 f"<samplerate>{meta['audio']['sample_rate']}</samplerate>"
                 "</samplecharacteristics>"
                 f"<channelcount>{meta['audio']['channels']}</channelcount></audio>")
    w, h = meta["video"]["width"], meta["video"]["height"]
    if meta["video"].get("rotation", 0) in (90, 270, -90):
        w, h = h, w
    return (f'<file id="file-{f}">'
            f"<name>{esc(p.name)}</name>"
            f"<pathurl>{esc(pathurl)}</pathurl>"
            f"<timecode><string>00:00:00:00</string>"
            f"<displayformat>NDF</displayformat>{_rate(tb, ntsc)}</timecode>"
            f"{_rate(tb, ntsc)}"
            f"<duration>{meta['nb_frames']}</duration>"
            f"<media><video><samplecharacteristics>{_rate(tb, ntsc)}"
            f"<width>{w}</width><height>{h}</height>"
            f"</samplecharacteristics></video>{audio}</media>"
            f"</file>")


def _links(k, has_audio):
    links = [f"<link><linkclipref>ci-v{k}</linkclipref><mediatype>video</mediatype>"
             f"<trackindex>1</trackindex><clipindex>{k}</clipindex></link>"]
    if has_audio:
        for a in (1, 2):
            links.append(f"<link><linkclipref>ci-a{a}-{k}</linkclipref>"
                         f"<mediatype>audio</mediatype><trackindex>{a}</trackindex>"
                         f"<clipindex>{k}</clipindex><groupindex>1</groupindex></link>")
    return "".join(links)


def build_timeline(seq_name, files_meta, clips, markers, tb, ntsc, total_frames=None):
    """clips: [{f, in_f, out_f, label, [start]}] (out эксклюзивный).
    Если у клипа задан `start` — это его позиция на таймлайне в кадрах (режим
    «не вошло»: клипы стоят на позициях исходной записи, между ними дыры). Иначе
    клипы пакуются встык от нуля (режим черновика).
    markers: [{frame, name, comment}] в кадрах таймлайна.
    total_frames: минимальная длина таймлайна (для «не вошло» — длина исходника).
    files_meta: список метаданных файлов (индекс = f) с добавленным nb_frames."""
    pos = 0
    for c in clips:
        length = c["out_f"] - c["in_f"]
        if "start" not in c:
            c["start"] = pos
        c["end"] = c["start"] + length
        pos = c["end"]
    total = max((c["end"] for c in clips), default=0)
    if total_frames:
        total = max(total, total_frames)

    m0 = files_meta[clips[0]["f"]] if clips else files_meta[0]
    w, h = m0["video"]["width"], m0["video"]["height"]
    if m0["video"].get("rotation", 0) in (90, 270, -90):
        w, h = h, w
    has_audio = bool(m0.get("audio"))
    sr = m0["audio"]["sample_rate"] if has_audio else 48000

    seen_files, v_items = set(), []
    a_items = {1: [], 2: []}
    for k, c in enumerate(clips, start=1):
        meta = files_meta[c["f"]]
        fdef = _file_def(c["f"], meta, tb, ntsc, full=c["f"] not in seen_files)
        seen_files.add(c["f"])
        common = (f"<name>{esc(c['label'])}</name><enabled>TRUE</enabled>"
                  f"<duration>{meta['nb_frames']}</duration>{_rate(tb, ntsc)}"
                  f"<start>{c['start']}</start><end>{c['end']}</end>"
                  f"<in>{c['in_f']}</in><out>{c['out_f']}</out>")
        v_items.append(f'<clipitem id="ci-v{k}">{common}{fdef}{_links(k, has_audio)}'
                       f"</clipitem>")
        if has_audio:
            for a in (1, 2):
                a_items[a].append(
                    f'<clipitem id="ci-a{a}-{k}">{common}<file id="file-{c["f"]}"/>'
                    f"<sourcetrack><mediatype>audio</mediatype>"
                    f"<trackindex>{a}</trackindex></sourcetrack>"
                    f"{_links(k, has_audio)}</clipitem>")

    marker_xml = "".join(
        f"<marker><comment>{esc(m.get('comment', ''))}</comment>"
        f"<name>{esc(m['name'])}</name>"
        f"<in>{m['frame']}</in><out>-1</out></marker>" for m in markers)

    audio_xml = ""
    if has_audio:
        tracks = "".join(
            f"<track>{''.join(a_items[a])}<enabled>TRUE</enabled>"
            f"<locked>FALSE</locked></track>" for a in (1, 2))
        audio_xml = ("<audio><numOutputChannels>2</numOutputChannels>"
                     "<format><samplecharacteristics><depth>16</depth>"
                     f"<samplerate>{sr}</samplerate></samplecharacteristics></format>"
                     f"{tracks}</audio>")

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n'
        '<xmeml version="4">\n'
        '<sequence id="sequence-1">\n'
        f"<name>{esc(seq_name)}</name>\n"
        f"<duration>{total}</duration>\n"
        f"{_rate(tb, ntsc)}\n"
        f"<timecode>{_rate(tb, ntsc)}<string>00:00:00:00</string>"
        "<frame>0</frame><displayformat>NDF</displayformat></timecode>\n"
        "<media>\n<video>\n"
        f"<format><samplecharacteristics>{_rate(tb, ntsc)}"
        f"<width>{w}</width><height>{h}</height>"
        "<anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio>"
        "<fielddominance>none</fielddominance></samplecharacteristics></format>\n"
        f"<track>{''.join(v_items)}<enabled>TRUE</enabled>"
        "<locked>FALSE</locked></track>\n"
        "</video>\n"
        f"{audio_xml}\n"
        "</media>\n"
        f"{marker_xml}\n"
        "</sequence>\n</xmeml>\n")
