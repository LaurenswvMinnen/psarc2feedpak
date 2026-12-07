#!/usr/bin/env python3
"""
psarc2feedpak-gui - small Tkinter front-end for psarc2feedpak.py

Keep this file next to psarc2feedpak.py and run:

    python psarc2feedpak_gui.py
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
CONVERTER = os.path.join(HERE, "psarc2feedpak.py")
SETTINGS = os.path.join(os.path.expanduser("~"), ".psarc2feedpak.json")
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def autodetect_decoder() -> str:
    """vgmstream-cli is preferred; ww2ogg is the fallback."""
    for name in ("vgmstream-cli", "vgmstream", "ww2ogg"):
        found = shutil.which(name) or (
            os.path.join(HERE, name) if os.path.exists(os.path.join(HERE, name)) else None)
        if found:
            return found
    return ""


class App(ttk.Frame):
    def __init__(self, root: tk.Tk):
        super().__init__(root, padding=12)
        self.root = root
        self.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)

        self.files: list[str] = []
        self.msgs: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.proc: subprocess.Popen | None = None
        self.cancelled = False

        saved = self._load_settings()
        self.outdir = tk.StringVar(value=saved.get("outdir", ""))
        self.decoder = tk.StringVar(value=saved.get("decoder") or autodetect_decoder())
        self.codebooks = tk.StringVar(value=saved.get("codebooks", ""))
        self.no_audio = tk.BooleanVar(value=False)

        self._build()
        self.after(100, self._drain)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # layout
    def _build(self):
        r = 0
        ttk.Label(self, text="Rocksmith files").grid(row=r, column=0, sticky="nw", pady=(0, 4))

        box = ttk.Frame(self)
        box.grid(row=r, column=1, columnspan=2, sticky="ew", pady=(0, 4))
        box.columnconfigure(0, weight=1)
        self.listbox = tk.Listbox(box, height=6, activestyle="none")
        self.listbox.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.listbox.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.listbox.config(yscrollcommand=sb.set)

        btns = ttk.Frame(box)
        btns.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(btns, text="Add .psarc files…", command=self.add_files).pack(side="left")
        ttk.Button(btns, text="Add folder…", command=self.add_folder).pack(side="left", padx=6)
        ttk.Button(btns, text="Clear", command=self.clear_files).pack(side="left")

        r += 1
        ttk.Label(self, text="Output folder").grid(row=r, column=0, sticky="w", pady=6)
        ttk.Entry(self, textvariable=self.outdir).grid(row=r, column=1, sticky="ew", pady=6)
        ttk.Button(self, text="Browse…", command=self.pick_outdir).grid(row=r, column=2, padx=(6, 0))

        r += 1
        ttk.Separator(self, orient="horizontal").grid(row=r, column=0, columnspan=3,
                                                      sticky="ew", pady=10)

        r += 1
        ttk.Label(self, text="Audio decoder").grid(row=r, column=0, sticky="w")
        ttk.Entry(self, textvariable=self.decoder).grid(row=r, column=1, sticky="ew")
        ttk.Button(self, text="Browse…", command=self.pick_decoder).grid(row=r, column=2, padx=(6, 0))

        r += 1
        ttk.Label(self, text="Codebooks").grid(row=r, column=0, sticky="w", pady=6)
        ttk.Entry(self, textvariable=self.codebooks).grid(row=r, column=1, sticky="ew", pady=6)
        ttk.Button(self, text="Browse…", command=self.pick_codebooks).grid(row=r, column=2,
                                                                          padx=(6, 0), pady=6)

        r += 1
        ttk.Label(self, text="ww2ogg only; leave blank if it sits beside the binary",
                  foreground="#777").grid(row=r, column=1, sticky="w")

        r += 1
        ttk.Checkbutton(self, text="Skip audio (charts only, for testing)",
                        variable=self.no_audio).grid(row=r, column=1, sticky="w", pady=(10, 0))

        r += 1
        bar = ttk.Frame(self)
        bar.grid(row=r, column=0, columnspan=3, sticky="ew", pady=(14, 6))
        bar.columnconfigure(1, weight=1)
        self.go = ttk.Button(bar, text="Convert", command=self.start)
        self.go.grid(row=0, column=0)
        self.progress = ttk.Progressbar(bar, mode="determinate")
        self.progress.grid(row=0, column=1, sticky="ew", padx=10)
        self.stop = ttk.Button(bar, text="Cancel", command=self.cancel, state="disabled")
        self.stop.grid(row=0, column=2)

        r += 1
        self.log = tk.Text(self, height=10, wrap="word", state="disabled",
                           font=("TkFixedFont", 9))
        self.log.grid(row=r, column=0, columnspan=3, sticky="nsew")
        self.rowconfigure(r, weight=1)
        lsb = ttk.Scrollbar(self, orient="vertical", command=self.log.yview)
        lsb.grid(row=r, column=3, sticky="ns")
        self.log.config(yscrollcommand=lsb.set)

        self._say("Pick one or more .psarc files, choose where the .feedpak files "
                  "should go, then hit Convert.")
        if not self.decoder.get():
            self._say("No Wwise decoder found on PATH. Install vgmstream-cli, or point "
                      "the field above at a ww2ogg binary. Charts-only conversion works "
                      "without one.")

    # files
    def add_files(self):
        picked = filedialog.askopenfilenames(
            title="Select Rocksmith archives",
            filetypes=[("Rocksmith archive", "*.psarc"), ("All files", "*.*")])
        self._extend(picked)

    def add_folder(self):
        d = filedialog.askdirectory(title="Select a folder of .psarc files")
        if not d:
            return
        found = sorted(os.path.join(d, f) for f in os.listdir(d)
                       if f.lower().endswith(".psarc"))
        if not found:
            messagebox.showinfo("Nothing found", "No .psarc files in that folder.")
        self._extend(found)

    def _extend(self, paths):
        added = 0
        for p in paths:
            if p not in self.files:
                self.files.append(p)
                self.listbox.insert("end", os.path.basename(p))
                added += 1
        if added:
            self._say(f"Added {added} file(s); {len(self.files)} queued.")
        if not self.outdir.get() and self.files:
            self.outdir.set(os.path.dirname(self.files[0]))

    def clear_files(self):
        self.files.clear()
        self.listbox.delete(0, "end")

    def pick_outdir(self):
        d = filedialog.askdirectory(title="Where should the .feedpak files go?")
        if d:
            self.outdir.set(d)

    def pick_decoder(self):
        f = filedialog.askopenfilename(title="Select vgmstream-cli or ww2ogg")
        if f:
            self.decoder.set(f)

    def pick_codebooks(self):
        f = filedialog.askopenfilename(
            title="Select packed_codebooks_aoTuV_603.bin",
            filetypes=[("Codebook", "*.bin"), ("All files", "*.*")])
        if f:
            self.codebooks.set(f)

    # conversion
    def start(self):
        if not self.files:
            messagebox.showwarning("Nothing to do", "Add at least one .psarc file.")
            return
        if not self.outdir.get():
            messagebox.showwarning("No output folder", "Choose an output folder.")
            return
        if not os.path.exists(CONVERTER):
            messagebox.showerror("Converter missing",
                                 f"Could not find psarc2feedpak.py next to this script.\n\n"
                                 f"Expected at:\n{CONVERTER}")
            return

        self._save_settings()
        self.cancelled = False
        self.go.config(state="disabled")
        self.stop.config(state="normal")
        self.progress.config(maximum=len(self.files), value=0)
        self.worker = threading.Thread(target=self._run_batch, daemon=True)
        self.worker.start()

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.msgs.put(("log", "Cancelled."))

    def _run_batch(self):
        outdir, ok, failed = self.outdir.get(), 0, 0
        os.makedirs(outdir, exist_ok=True)

        for i, src in enumerate(self.files, 1):
            if self.cancelled:
                break
            name = os.path.basename(src)
            stem = os.path.splitext(name)[0]
            dst = os.path.join(outdir, stem + ".feedpak")
            self.msgs.put(("log", f"\n[{i}/{len(self.files)}] {name}"))

            cmd = [sys.executable, "-u", CONVERTER, src, "-o", dst]
            if self.no_audio.get():
                cmd.append("--no-audio")
            else:
                dec = self.decoder.get().strip()
                if dec:
                    flag = "--ww2ogg" if "ww2ogg" in os.path.basename(dec).lower() \
                        else "--vgmstream"
                    cmd += [flag, dec]
                if self.codebooks.get().strip():
                    cmd += ["--codebooks", self.codebooks.get().strip()]

            try:
                self.proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, creationflags=NO_WINDOW)
                for line in self.proc.stdout:
                    self.msgs.put(("log", "    " + line.rstrip()))
                code = self.proc.wait()
            except Exception as exc:
                self.msgs.put(("log", f"    failed to launch: {exc}"))
                code = 1
            finally:
                self.proc = None

            if code == 0:
                ok += 1
            elif not self.cancelled:
                failed += 1
            self.msgs.put(("progress", i))

        verb = "Cancelled after" if self.cancelled else "Done:"
        self.msgs.put(("log", f"\n{verb} {ok} converted"
                              + (f", {failed} failed." if failed else ".")))
        self.msgs.put(("done", None))

    # glue
    def _drain(self):
        try:
            while True:
                kind, payload = self.msgs.get_nowait()
                if kind == "log":
                    self._say(payload)
                elif kind == "progress":
                    self.progress.config(value=payload)
                elif kind == "done":
                    self.go.config(state="normal")
                    self.stop.config(state="disabled")
        except queue.Empty:
            pass
        self.after(100, self._drain)

    def _say(self, text: str):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    # settings
    def _load_settings(self) -> dict:
        try:
            with open(SETTINGS) as fh:
                return json.load(fh)
        except Exception:
            return {}

    def _save_settings(self):
        try:
            with open(SETTINGS, "w") as fh:
                json.dump({"outdir": self.outdir.get(),
                           "decoder": self.decoder.get(),
                           "codebooks": self.codebooks.get()}, fh)
        except Exception:
            pass

    def _on_close(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self._save_settings()
        self.root.destroy()


def main():
    root = tk.Tk()
    root.title("psarc → feedpak")
    root.minsize(680, 620)
    if sys.platform.startswith("linux"):
        try:
            ttk.Style().theme_use("clam")
        except tk.TclError:
            pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
