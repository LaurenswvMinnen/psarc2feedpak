# psarc2feedpak

Convert a Rocksmith 2014 CDLC `.psarc` into a `.feedpak`. Two files:
`psarc2feedpak.py` (the converter) and `psarc2feedpak_gui.py` (an optional
Tkinter front-end).

## Install

```bash
pip install cryptography pillow
```

You also need `ffmpeg` on your PATH, plus a Wwise `.wem` decoder: either
`vgmstream-cli` (easiest; the script finds it automatically) or `ww2ogg` with
its `packed_codebooks_aoTuV_603.bin`. ffmpeg alone can't decode Wwise Vorbis,
which is why the second tool is needed.

## Usage

GUI (file picker, output folder, batch queue):

```bash
python psarc2feedpak_gui.py
```

Command line:

```bash
python psarc2feedpak.py song.psarc                 # -> song.feedpak
python psarc2feedpak.py song.psarc -o out.feedpak
python psarc2feedpak.py song.psarc --no-audio      # charts only, fast
python psarc2feedpak.py song.psarc --ww2ogg ./ww2ogg
```

`--no-audio` skips the slow audio transcode, handy for quickly checking whether
a pack's charts load.

## Notes

- Only custom songs (CDLC) work. They ship the readable `songs/arr/*.xml`;
  official Ubisoft DLC ships only compiled `.sng`, which this doesn't parse.
- Output is validated byte-identical against a known reference pack. The format
  was reverse-engineered, so the converter source is commented if you want the
  specifics.
- If a converted pack won't load, check the section names first (e.g. `solo`);
  some players only accept a fixed vocabulary.

## License

See the `LICENSE` file.