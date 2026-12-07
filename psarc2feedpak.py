#!/usr/bin/env python3
"""
psarc2feedpak - convert a Rocksmith 2014 CDLC .psarc into a .feedpak

Usage:
    python psarc2feedpak.py song.psarc [-o song.feedpak]

Requires:
    pip install cryptography pillow
    ffmpeg on PATH
    ww2ogg + packed_codebooks_aoTuV_603.bin  (or vgmstream-cli on PATH)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
import xml.etree.ElementTree as ET

FEEDPAK_VERSION = "1.13.0"
TOOL_NAME = "psarc2feedpak/0.1"

# PSARC container
ARC_KEY = bytes.fromhex(
    "C53DB23870A1A2F71CAE64061FDD0E1157309DC85204D4C5BFDF25090DF2572C")


def _decrypt_toc(data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(ARC_KEY), modes.CFB(b"\x00" * 16)).decryptor()
    pad = (-len(data)) % 16
    return (dec.update(data + b"\x00" * pad) + dec.finalize())[:len(data)]


class PSARC:
    """Read-only Rocksmith 2014 PSARC (v1.4, zlib, encrypted TOC)."""

    def __init__(self, path: str):
        self.raw = open(path, "rb").read()
        magic, _ver, comp, toc_size, _ent, n, bsize, flags = struct.unpack(
            ">4sI4sIIIII", self.raw[:32])
        if magic != b"PSAR" or comp != b"zlib":
            raise ValueError("not a zlib PSARC file")
        self.bsize = bsize
        toc = self.raw[32:toc_size]
        if flags & 4:
            toc = _decrypt_toc(toc)

        self.entries = []
        for i in range(n):
            e = toc[i * 30:(i + 1) * 30]
            self.entries.append({
                "zi": struct.unpack(">I", e[16:20])[0],
                "len": int.from_bytes(e[20:25], "big"),
                "ofs": int.from_bytes(e[25:30], "big"),
            })
        width = {65536: 2, 16777216: 3, 4294967295: 4}[bsize]
        zt = toc[n * 30:]
        self.zblocks = [int.from_bytes(zt[i:i + width], "big")
                        for i in range(0, len(zt), width)]

        names = self._read_entry(0).decode("utf-8").split("\n")
        self.names = ["<manifest>"] + [x for x in names if x]

    def _read_entry(self, i: int) -> bytes:
        e = self.entries[i]
        out, pos, zi = bytearray(), e["ofs"], e["zi"]
        while len(out) < e["len"]:
            n = self.zblocks[zi]
            if n == 0:
                out += self.raw[pos:pos + self.bsize]
                pos += self.bsize
            else:
                chunk = self.raw[pos:pos + n]
                pos += n
                try:
                    out += zlib.decompress(chunk)
                except zlib.error:
                    out += chunk
            zi += 1
        return bytes(out[:e["len"]])

    def read(self, name: str) -> bytes:
        return self._read_entry(self.names.index(name))

    def glob(self, pattern: str):
        rx = re.compile(pattern)
        return [n for n in self.names[1:] if rx.search(n)]


# Arrangement XML -> feedpak arrangement JSON
NOTE_FLAGS = [           # feedpak key, XML attribute
    ("ho", "hammerOn"), ("po", "pullOff"), ("hm", "harmonic"),
    ("hp", "harmonicPinch"), ("pm", "palmMute"), ("mt", "mute"),
    ("vb", "vibrato"), ("tr", "tremolo"), ("ac", "accent"), ("tp", "tap"),
]


def conv_note(el, with_time=True) -> dict:
    g = el.get
    n = {}
    if with_time:
        n["t"] = float(g("time"))
    n["s"] = int(g("string"))
    n["f"] = int(g("fret"))
    n["sus"] = float(g("sustain", 0) or 0)
    n["sl"] = int(g("slideTo", -1) or -1)
    n["slu"] = int(g("slideUnpitchTo", -1) or -1)
    bend = g("bend")
    n["bn"] = float(bend) if bend else 0
    for key, attr in NOTE_FLAGS:
        n[key] = bool(int(g(attr, 0) or 0))
    if g("linkNext", "0") == "1":
        n["ln"] = True
    return n


def conv_chord(el) -> dict:
    c = {
        "t": float(el.get("time")),
        "id": int(el.get("chordId")),
        "hd": bool(int(el.get("highDensity", 0) or 0)),
        "notes": [conv_note(cn, with_time=False) for cn in el.findall("chordNote")],
    }
    return c


def conv_anchor(el) -> dict:
    return {"time": float(el.get("time")), "fret": int(el.get("fret")),
            "width": int(float(el.get("width", 4)))}


def conv_handshape(el, arp_by_id) -> dict:
    cid = int(el.get("chordId"))
    return {"chord_id": cid,
            "start_time": float(el.get("startTime")),
            "end_time": float(el.get("endTime")),
            "arp": arp_by_id.get(cid, False)}


def conv_template(el) -> dict:
    disp = el.get("displayName") or el.get("chordName") or ""
    return {
        "name": el.get("chordName") or "",
        "displayName": disp,
        "arp": disp.endswith("-arp"),
        "fingers": [int(el.get(f"finger{i}", -1) or -1) for i in range(6)],
        "frets": [int(el.get(f"fret{i}", -1) or -1) for i in range(6)],
    }


def slice_level(level, start, end, arp_by_id) -> dict:
    """Everything in one DD level that falls inside [start, end)."""
    def inside(el, attr="time"):
        return start <= float(el.get(attr)) < end
    return {
        "notes": [conv_note(n) for n in level.findall("notes/note") if inside(n)],
        "chords": [conv_chord(c) for c in level.findall("chords/chord") if inside(c)],
        "anchors": [conv_anchor(a) for a in level.findall("anchors/anchor") if inside(a)],
        "handshapes": [conv_handshape(h, arp_by_id)
                       for h in level.findall("handShapes/handShape")
                       if inside(h, "startTime")],
    }


def convert_arrangement(root: ET.Element, tones: dict, globals_too: bool) -> dict:
    song_length = float(root.findtext("songLength"))
    phrases = root.findall("phrases/phrase")
    iters = root.findall("phraseIterations/phraseIteration")
    levels = root.findall("levels/level")

    templates = [conv_template(t) for t in root.findall("chordTemplates/chordTemplate")]
    arp_by_id = {i: t["arp"] for i, t in enumerate(templates)}

    out_phrases = []
    flat = {"notes": [], "chords": [], "anchors": [], "handshapes": []}

    for i, pi in enumerate(iters):
        start = float(pi.get("time"))
        # the trailing "END" phrase has no successor; give it a nominal 1 s
        end = float(iters[i + 1].get("time")) if i + 1 < len(iters) else start + 1.0
        max_diff = int(phrases[int(pi.get("phraseId"))].get("maxDifficulty"))

        lvls = []
        for d in range(max_diff + 1):
            sl = slice_level(levels[min(d, len(levels) - 1)], start, end, arp_by_id)
            lvls.append({"difficulty": d, **sl})
        out_phrases.append({"start_time": start, "end_time": end,
                            "max_difficulty": max_diff, "levels": lvls})
        # the playable chart is the top difficulty of every phrase
        for k in flat:
            flat[k].extend(lvls[-1][k])

    tuning = root.find("tuning")
    arr = {
        "name": root.findtext("arrangement") or "",
        "tuning": [int(tuning.get(f"string{i}", 0)) for i in range(6)],
        "capo": int(root.findtext("capo") or 0),
        "notes": flat["notes"],
        "chords": flat["chords"],
        "anchors": flat["anchors"],
        "handshapes": flat["handshapes"],
        "templates": templates,
        "phrases": out_phrases,
        "tones": tones,
    }
    if globals_too:
        arr["beats"] = [{"time": float(b.get("time")),
                         "measure": int(b.get("measure", -1) or -1)}
                        for b in root.findall("ebeats/ebeat")]
        arr["sections"] = [{"name": s.get("name"),
                            "number": int(s.get("number", 1) or 1),
                            "time": float(s.get("startTime"))}
                           for s in root.findall("sections/section")]
    return arr


# Rocksmith tones -> feedpak tones + rigs
ROLE_RULES = [                        # (role, intent kind, key substrings)
    ("amp", "amp", ("amp_",)),
    ("cab", "cab", ("cab_",)),
    ("eq", "eq", ("eq", "equal")),
    ("filter", "filter", ("wah", "filter", "envelope")),
    ("dynamics", "compressor", ("comp", "sustainer")),
    ("dynamics", "limiter", ("limiter",)),
    ("dynamics", "gate", ("gate", "noise")),
    ("delay", "delay", ("delay", "echo", "slapback")),
    ("reverb", "reverb", ("reverb", "spring", "hall", "plate", "room")),
    ("modulation", "modulation", ("chorus", "flanger", "phaser", "vibe",
                                  "rotary", "trem", "univ", "mod")),
    ("pitch", "pitch", ("octave", "pitch", "whammy", "harmoniz")),
    ("drive", "drive", ("dist", "overdrive", "fuzz", "screamer", "drive",
                        "boost", "metal", "rat", "muff", "crunch")),
]
# canonical signal chain (derived from the reference pack, not from Rocksmith)
SLOT_ORDER = ([f"PrePedal{i}" for i in range(1, 5)] + ["Amp", "Cabinet"] +
              [f"Rack{i}" for i in range(1, 5)] +
              [f"LoopPedal{i}" for i in range(1, 5)] +
              [f"PostPedal{i}" for i in range(1, 5)])


def gear_role(key: str):
    k = key.lower()
    for role, kind, needles in ROLE_RULES:
        if any(n in k for n in needles):
            return role, kind
    return "fx", "fx"


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "tone"


def build_rig(arr_id: str, tone: dict) -> dict:
    gear = tone.get("GearList") or {}
    tags = [re.sub(r"^\$\[\d+\]", "", d).strip().lower()
            for d in tone.get("ToneDescriptors") or []]

    blocks, idx = [], 0
    for slot in SLOT_ORDER:
        g = gear.get(slot)
        if not g or not g.get("Key"):
            continue
        key = g["Key"]
        role, kind = gear_role(key)
        block = {"id": role if role in ("amp", "cab") else f"{role}{idx}",
                 "role": role,
                 "intent": {"kind": kind}}
        if role == "amp" and tags:
            block["intent"]["tags"] = tags
        params = {}
        for knob, val in (g.get("KnobValues") or {}).items():
            name = knob[len(key) + 1:] if knob.lower().startswith(key.lower()) else knob
            params[name.lower()] = val
        if params:
            block["params"] = params
        blocks.append(block)
        idx += 1

    return {"id": f"{arr_id}-{slugify(tone.get('Name', ''))}",
            "name": tone.get("Name", ""),
            "blocks": blocks}


# Audio: Wwise .wem -> .ogg
def wem_total_frames(data: bytes) -> int | None:
    """dwTotalPCMFrames lives at offset 24 of the extended fmt chunk."""
    i = 12
    while i + 8 <= len(data):
        cid, size = data[i:i + 4], struct.unpack("<I", data[i + 4:i + 8])[0]
        if cid == b"fmt " and size >= 28:
            return struct.unpack("<I", data[i + 8 + 24:i + 8 + 28])[0]
        if cid == b"data":
            break
        i += 8 + size + (size & 1)
    return None


def wem_to_ogg(wem: bytes, out_path: str, bitrate: str, tools: dict):
    frames = wem_total_frames(wem)
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.wem")
        open(src, "wb").write(wem)
        mid = os.path.join(td, "mid")

        wav = os.path.join(td, "mid.wav")
        if tools.get("vgmstream"):
            subprocess.run([tools["vgmstream"], "-o", wav, src],
                           check=True, capture_output=True)
        else:
            ogg = mid + ".ogg"
            subprocess.run([tools["ww2ogg"], src, "--pcb", tools["pcb"], "-o", ogg],
                           check=True, capture_output=True)
            # ww2ogg leaves bogus granule positions (what revorb normally fixes);
            # bouncing through wav rebuilds a clean timeline
            subprocess.run(["ffmpeg", "-y", "-loglevel", "fatal", "-i", ogg,
                            "-c:a", "pcm_s16le", wav],
                           check=True, capture_output=True)

        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", wav]
        if frames:
            cmd += ["-af", f"atrim=end_sample={frames}"]
        cmd += ["-c:a", "libvorbis", "-b:a", bitrate, out_path]
        subprocess.run(cmd, check=True)


def find_tools(args) -> dict:
    t = {}
    vg = args.vgmstream or shutil.which("vgmstream-cli") or shutil.which("vgmstream")
    if vg:
        t["vgmstream"] = vg
        return t
    ww = args.ww2ogg or shutil.which("ww2ogg")
    if not ww:
        sys.exit("error: need vgmstream-cli or ww2ogg on PATH (see --help)")
    pcb = args.codebooks or os.path.join(os.path.dirname(os.path.abspath(ww)),
                                         "packed_codebooks_aoTuV_603.bin")
    if not os.path.exists(pcb):
        sys.exit(f"error: codebook file not found: {pcb}  (use --codebooks)")
    t["ww2ogg"], t["pcb"] = ww, pcb
    return t


# manifest.yaml (hand-rolled so we control key order, no PyYAML needed)
def yaml_str(v) -> str:
    s = str(v)
    if s.lower() in ("on", "off", "yes", "no", "true", "false", "null", "") \
            or re.match(r"^[\d.+-]", s) and not re.match(r"^-?\d+(\.\d+)?$", s):
        return f"'{s}'"
    if any(c in s for c in ":#{}[],&*!|>%@`\"'") or s != s.strip():
        return json.dumps(s, ensure_ascii=False)
    return s


def write_manifest(meta: dict) -> str:
    L = [f"feedpak_version: {meta['feedpak_version']}",
         f"title: {yaml_str(meta['title'])}",
         f"artist: {yaml_str(meta['artist'])}",
         f"album: {yaml_str(meta['album'])}",
         f"year: {meta['year']}",
         f"duration: {meta['duration']}",
         f"source_tool: {yaml_str(meta['source_tool'])}"]
    if meta.get("cover"):
        L.append(f"cover: {meta['cover']}")
    L += ["stems:", "- id: full", "  file: stems/full.ogg", "  default: 'on'",
          "arrangements:"]
    for a in meta["arrangements"]:
        L += [f"- id: {a['id']}", f"  name: {yaml_str(a['name'])}",
              f"  file: {a['file']}", "  tuning:"]
        L += [f"  - {t}" for t in a["tuning"]]
        L.append(f"  capo: {a['capo']}")
    if meta.get("lyrics"):
        L += ["lyrics: lyrics.json", "lyrics_source: authored"]
    if meta.get("preview"):
        L.append("preview: preview.ogg")
    L.append("rigs: rigs.json")
    return "\n".join(L) + "\n"


# main
ARR_ORDER = ["lead", "rhythm", "rhythm2", "combo", "combo2", "bass", "bass2"]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("psarc")
    ap.add_argument("-o", "--out")
    ap.add_argument("--ww2ogg", help="path to the ww2ogg binary")
    ap.add_argument("--codebooks", help="path to packed_codebooks_aoTuV_603.bin")
    ap.add_argument("--vgmstream", help="path to vgmstream-cli (preferred if present)")
    ap.add_argument("--song-bitrate", default="256k")
    ap.add_argument("--preview-bitrate", default="192k")
    ap.add_argument("--no-audio", action="store_true", help="charts only, for testing")
    args = ap.parse_args()

    arc = PSARC(args.psarc)
    tools = {} if args.no_audio else find_tools(args)

    xmls = arc.glob(r"songs/arr/.*\.xml$")
    if not xmls:
        sys.exit("error: this psarc has no songs/arr/*.xml; it is probably official\n"
                 "       DLC, which ships only compiled .sng files. Not supported.")

    # gather arrangements
    arrs = []          # (sort_key, arr_id, xml_root, manifest_attrs)
    vocals_root = None
    for path in xmls:
        stem = os.path.basename(path)[:-4]
        arr_id = stem.rsplit("_", 1)[-1].lower()
        root = ET.fromstring(arc.read(path))
        if arr_id == "vocals" or root.tag == "vocals":
            vocals_root = root
            continue
        if arr_id == "showlights":
            continue
        mpath = next((n for n in arc.glob(r"manifests/.*\.json$")
                      if os.path.basename(n)[:-5] == stem), None)
        attrs = {}
        if mpath:
            m = json.loads(arc.read(mpath))
            attrs = list(m["Entries"].values())[0]["Attributes"]
        key = ARR_ORDER.index(arr_id) if arr_id in ARR_ORDER else 99
        arrs.append((key, arr_id, root, attrs))
    arrs.sort(key=lambda x: (x[0], x[1]))
    if not arrs:
        sys.exit("error: no playable arrangements found")

    first_root = arrs[0][2]
    song_length = float(first_root.findtext("songLength"))

    # convert charts
    files, rigs, manifest_arrs = {}, [], []
    for i, (_k, arr_id, root, attrs) in enumerate(arrs):
        tone_defs = attrs.get("Tones") or []
        arr_rigs = [build_rig(arr_id, t) for t in tone_defs]
        rig_by_name = {t.get("Name"): r["id"] for t, r in zip(tone_defs, arr_rigs)}
        rigs.extend(arr_rigs)

        changes = [{"t": float(t.get("time")),
                    "name": t.get("name"),
                    "rig": rig_by_name.get(t.get("name"), f"{arr_id}-{slugify(t.get('name',''))}")}
                   for t in root.findall("tones/tone")]
        base = root.findtext("tonebase") or attrs.get("Tone_Base") or ""
        tones = {"base": base,
                 "changes": changes,
                 "definitions": tone_defs,
                 "base_rig": rig_by_name.get(base, f"{arr_id}-{slugify(base)}")}

        arr = convert_arrangement(root, tones, globals_too=(i == 0))
        files[f"arrangements/{arr_id}.json"] = json.dumps(arr, separators=(",", ":")).encode()
        manifest_arrs.append({"id": arr_id, "name": arr["name"],
                              "file": f"arrangements/{arr_id}.json",
                              "tuning": arr["tuning"], "capo": arr["capo"]})

    # dedupe rigs by id, keep order
    seen, uniq = set(), []
    for r in rigs:
        if r["id"] not in seen:
            seen.add(r["id"])
            uniq.append(r)
    files["rigs.json"] = json.dumps({"version": 1, "rigs": uniq}, separators=(",", ":")).encode()

    # lyrics
    if vocals_root is not None:
        lyr = [{"t": float(v.get("time")), "d": float(v.get("length")),
                "w": v.get("lyric")} for v in vocals_root.findall("vocal")]
        files["lyrics.json"] = json.dumps(lyr, separators=(",", ":")).encode()

    # cover art
    dds = sorted(arc.glob(r"gfxassets/album_art/.*\.dds$"),
                 key=lambda n: arc.entries[arc.names.index(n)]["len"])
    if dds:
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(arc.read(dds[-1]))).convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            files["cover.jpg"] = buf.getvalue()
        except Exception as e:
            print(f"warning: could not convert album art ({e})", file=sys.stderr)

    # audio
    if not args.no_audio:
        bnks = arc.glob(r"audio/.*\.bnk$")
        wem_ids = {}
        for b in bnks:
            data = arc.read(b)
            i, ids = 0, []
            while i + 8 <= len(data):
                cid, size = data[i:i + 4], struct.unpack("<I", data[i + 4:i + 8])[0]
                if cid == b"DIDX":
                    ids = [struct.unpack("<I", data[j:j + 4])[0]
                           for j in range(i + 8, i + 8 + size, 12)]
                i += 8 + size
            kind = "preview" if "preview" in b.lower() else "song"
            if ids:
                wem_ids[kind] = ids[0]

        wems = arc.glob(r"audio/.*\.wem$")
        by_id = {int(os.path.basename(w)[:-4]): w for w in wems
                 if os.path.basename(w)[:-4].isdigit()}
        if "song" not in wem_ids and by_id:
            wem_ids["song"] = max(by_id, key=lambda k: arc.entries[arc.names.index(by_id[k])]["len"])

        with tempfile.TemporaryDirectory() as td:
            for kind, name, br in (("song", "stems/full.ogg", args.song_bitrate),
                                   ("preview", "preview.ogg", args.preview_bitrate)):
                wid = wem_ids.get(kind)
                if wid is None or wid not in by_id:
                    continue
                dst = os.path.join(td, kind + ".ogg")
                print(f"  transcoding {kind} audio ...")
                wem_to_ogg(arc.read(by_id[wid]), dst, br, tools)
                files[name] = open(dst, "rb").read()

    # manifest + zip
    attrs0 = arrs[0][3]
    cst = re.search(r"CST v(\S+)", arc.read(xmls[0]).decode("utf-8", "ignore"))
    meta = {
        "feedpak_version": FEEDPAK_VERSION,
        "title": first_root.findtext("title") or attrs0.get("SongName", ""),
        "artist": first_root.findtext("artistName") or attrs0.get("ArtistName", ""),
        "album": first_root.findtext("albumName") or attrs0.get("AlbumName", ""),
        "year": first_root.findtext("albumYear") or attrs0.get("SongYear", ""),
        "duration": song_length,
        "source_tool": cst.group(1) if cst else TOOL_NAME,
        "cover": "cover.jpg" if "cover.jpg" in files else None,
        "arrangements": manifest_arrs,
        "lyrics": "lyrics.json" in files,
        "preview": "preview.ogg" in files,
    }
    files["manifest.yaml"] = write_manifest(meta).encode()

    out = args.out or re.sub(r"\.psarc$", "", args.psarc, flags=re.I) + ".feedpak"
    order = ["cover.jpg", "lyrics.json", "manifest.yaml", "preview.ogg", "rigs.json"]
    keys = [k for k in order if k in files] + \
           sorted(k for k in files if k not in order)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for k in keys:
            z.writestr(k, files[k])
    print(f"wrote {out}  ({os.path.getsize(out)/1e6:.1f} MB, "
          f"{len(manifest_arrs)} arrangements)")


if __name__ == "__main__":
    main()
