"""
Video Editor - Cut & Splice Tool
=================================
Requirements (install once):
    pip install opencv-python Pillow

Also needs ffmpeg on your system:
    Windows: download from https://ffmpeg.org/download.html
             extract, then add the /bin folder to your PATH
    Or just place ffmpeg.exe in the same folder as this script.

HOW IT WORKS
------------
1. Open a video file.
2. Drag the slider to scrub through the video - the preview updates live.
3. Click "Add Marker" to drop a cut-point at the current position.
   Markers appear as yellow lines on the timeline.
4. Click "Remove Last" to undo the most recent marker.
5. Click "Save Edited Video" when done.
   The app keeps every OTHER segment starting from the SECOND one:
       [discard] marker1 [KEEP] marker2 [discard] marker3 [KEEP] ...
   So: place markers around the parts you want to REMOVE,
   and the kept sections are saved into a new file next to the original.
"""

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import threading
import os
import subprocess
import shutil
import tempfile
import time

try:
    import cv2
    from PIL import Image, ImageTk
    DEPS_OK = True
except ImportError:
    DEPS_OK = False


# ── constants ─────────────────────────────────────────────────────────────────

PREVIEW_W  = 640
PREVIEW_H  = 360
TL_HEIGHT  = 48          # timeline canvas height
THUMB_STEP = 0.05        # slider step as fraction of total frames


# ── ffmpeg helper ─────────────────────────────────────────────────────────────

def find_ffmpeg():
    """Return path to ffmpeg executable or None."""
    # check same folder as script first
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg.exe")
    if os.path.exists(local):
        return local
    found = shutil.which("ffmpeg")
    return found


def seconds_to_ts(s):
    h  = int(s // 3600)
    m  = int((s % 3600) // 60)
    ss = s % 60
    return f"{h:02d}:{m:02d}:{ss:06.3f}"


def has_audio(ffmpeg, src):
    """Return True if src contains at least one audio stream."""
    result = subprocess.run([ffmpeg, "-hide_banner", "-i", src],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    info = result.stderr.decode("utf-8", errors="replace")
    return any("Stream #" in line and "Audio:" in line
               for line in info.splitlines())


def export_segments(ffmpeg, src, segments, out_path):
    """Join the [t_start, t_end] segments of src into out_path, frame-accurately.

    A stream copy ("-c copy") can only start a cut on a keyframe, so each
    segment would silently grow back to the previous keyframe and the output
    would run longer than expected.  Instead, trim exactly with filters and
    re-encode once (high quality, visually lossless).
    """
    audio = has_audio(ffmpeg, src)
    parts, labels = [], []
    for i, (t_start, t_end) in enumerate(segments):
        parts.append(f"[0:v]trim=start={t_start:.6f}:end={t_end:.6f},"
                     f"setpts=PTS-STARTPTS[v{i}]")
        labels.append(f"[v{i}]")
        if audio:
            parts.append(f"[0:a]atrim=start={t_start:.6f}:end={t_end:.6f},"
                         f"asetpts=PTS-STARTPTS[a{i}]")
            labels.append(f"[a{i}]")
    n = len(segments)
    a = 1 if audio else 0
    parts.append("".join(labels) + f"concat=n={n}:v=1:a={a}[outv]"
                 + ("[outa]" if audio else ""))

    if out_path.lower().endswith(".webm"):
        vcodec = ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0"]
        acodec = ["-c:a", "libopus", "-b:a", "160k"]
    else:
        vcodec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                  "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "aac", "-b:a", "192k"]

    cmd = [ffmpeg, "-y", "-i", src,
           "-filter_complex", ";".join(parts),
           "-map", "[outv]"] + vcodec
    if audio:
        cmd += ["-map", "[outa]"] + acodec
    cmd.append(out_path)
    subprocess.run(cmd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW)


# ── main application ──────────────────────────────────────────────────────────

class VideoEditor(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Video Editor  ·  Cut & Splice")
        self.resizable(True, True)
        self.minsize(520, 480)
        self.configure(bg="#111")
        _icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_editor.ico")
        if os.path.exists(_icon):
            self.iconbitmap(_icon)

        # state
        self._cap        = None       # cv2.VideoCapture
        self._total_frames = 0
        self._fps        = 30.0
        self._duration   = 0.0        # seconds
        self._current_frame = 0
        self._markers    = []         # list of frame numbers, kept sorted
        self._video_path = ""
        self._dragging   = False
        self._drag_marker_idx = None   # index into self._markers being dragged
        self._drag_start_x    = None
        self._playing    = False
        self._suppress_slider_cb = False  # prevent slider callback during playback
        self._play_t0    = 0.0            # wall-clock time when playback started
        self._play_f0    = 0              # frame number when playback started

        self._build_ui()
        self._center()
        self.bind("<m>", lambda e: self._add_marker())
        self.bind("<space>", lambda e: self._toggle_play())

        if not DEPS_OK:
            messagebox.showerror(
                "Missing packages",
                "Please install required packages:\n\n"
                "    pip install opencv-python Pillow\n\n"
                "Then restart the app."
            )

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        BG   = "#111"
        CARD = "#1c1c1c"
        ACC  = "#f0a500"     # amber
        TXT  = "#eeebe4"
        DIM  = "#666"

        # ── top bar ──
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))

        tk.Label(top, text="✂  Video Editor",
                 font=("Georgia", 17, "bold"), fg=TXT, bg=BG).pack(side="left")

        self._open_btn = tk.Button(
            top, text="Open Video",
            command=self._open_video,
            font=("Courier New", 10, "bold"),
            bg=ACC, fg="#111", activebackground="#d4911a",
            relief="flat", bd=0, padx=16, pady=6, cursor="hand2",
        )
        self._open_btn.pack(side="right")

        tk.Frame(self, height=1, bg="#333").pack(fill="x", padx=16, pady=4)

        # ── preview canvas ──
        preview_frame = tk.Frame(self, bg="#000")
        preview_frame.pack(fill="both", expand=True, padx=16, pady=(6, 0))

        self._canvas = tk.Canvas(
            preview_frame, bg="#000", highlightthickness=0,
        )
        self._canvas.pack(fill="both", expand=True)
        self._canvas.bind("<Configure>", self._on_canvas_resize)
        self._draw_placeholder()

        # ── time label ──
        time_row = tk.Frame(self, bg=BG)
        time_row.pack(fill="x", padx=16, pady=(4, 0))
        self._time_var = tk.StringVar(value="0:00:00.000  /  0:00:00.000")
        tk.Label(time_row, textvariable=self._time_var,
                 font=("Courier New", 10), fg=ACC, bg=BG).pack(side="left")

        self._markers_var = tk.StringVar(value="Markers: none")
        tk.Label(time_row, textvariable=self._markers_var,
                 font=("Courier New", 9), fg=DIM, bg=BG,
                 width=46, anchor="e").pack(side="right")

        # ── expected duration row ──
        dur_row = tk.Frame(self, bg=BG)
        dur_row.pack(fill="x", padx=16, pady=(1, 0))
        self._expected_var = tk.StringVar(value="")
        tk.Label(dur_row, textvariable=self._expected_var,
                 font=("Courier New", 9), fg="#7ab87a", bg=BG,
                 anchor="e").pack(side="right")

        # ── timeline canvas ──
        tl_frame = tk.Frame(self, bg=CARD, bd=0)
        tl_frame.pack(fill="x", padx=16, pady=(6, 0))

        self._tl = tk.Canvas(
            tl_frame, height=TL_HEIGHT, bg="#222",
            highlightthickness=1, highlightbackground="#333",
            cursor="sb_h_double_arrow",
        )
        self._tl.pack(fill="x")
        self._tl.bind("<ButtonPress-1>",   self._tl_press)
        self._tl.bind("<B1-Motion>",       self._tl_drag)
        self._tl.bind("<ButtonRelease-1>", self._tl_release)
        self._tl.bind("<ButtonPress-3>",   self._tl_marker_press)
        self._tl.bind("<B3-Motion>",       self._tl_marker_drag)
        self._tl.bind("<ButtonRelease-3>", self._tl_marker_release)
        self._tl.bind("<Configure>",       self._tl_redraw)

        # ── slider ──
        slider_frame = tk.Frame(self, bg=BG)
        slider_frame.pack(fill="x", padx=16, pady=(2, 0))

        self._slider_var = tk.DoubleVar(value=0)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Amber.Horizontal.TScale",
                        background=BG, troughcolor="#2a2a2a",
                        sliderlength=18, sliderrelief="flat")
        self._slider = ttk.Scale(
            slider_frame, from_=0, to=1000,
            orient="horizontal", variable=self._slider_var,
            style="Amber.Horizontal.TScale",
            command=self._slider_moved,
        )
        self._slider.pack(fill="x")

        # ── control buttons ──
        ctrl = tk.Frame(self, bg=BG)
        ctrl.pack(pady=10)

        btn_cfg = dict(font=("Courier New", 10, "bold"),
                       relief="flat", bd=0, padx=18, pady=8, cursor="hand2")

        self._play_btn = tk.Button(
            ctrl, text="▶  Play",
            command=self._toggle_play,
            bg="#2a2a2a", fg=TXT, activebackground="#333",
            state="disabled", **btn_cfg,
        )
        self._play_btn.pack(side="left", padx=(0, 20))

        self._mark_btn = tk.Button(
            ctrl, text="◆  Add Marker",
            command=self._add_marker,
            bg="#2a2a2a", fg=ACC, activebackground="#333",
            state="disabled", **btn_cfg,
        )
        self._mark_btn.pack(side="left", padx=(0, 8))

        self._undo_btn = tk.Button(
            ctrl, text="↩  Remove Last",
            command=self._remove_last_marker,
            bg="#2a2a2a", fg=TXT, activebackground="#333",
            state="disabled", **btn_cfg,
        )
        self._undo_btn.pack(side="left", padx=(0, 8))

        self._clear_btn = tk.Button(
            ctrl, text="✕  Clear All",
            command=self._clear_markers,
            bg="#2a2a2a", fg="#e06060", activebackground="#333",
            state="disabled", **btn_cfg,
        )
        self._clear_btn.pack(side="left", padx=(0, 20))

        self._save_btn = tk.Button(
            ctrl, text="▶  Save Edited Video",
            command=self._save_video,
            bg=ACC, fg="#111", activebackground="#d4911a",
            state="disabled", **btn_cfg,
        )
        self._save_btn.pack(side="left")

        # ── status bar ──
        self._status_var = tk.StringVar(value="Open a video file to begin.")
        tk.Label(self, textvariable=self._status_var,
                 font=("Courier New", 9), fg=DIM, bg=BG,
                 anchor="w").pack(fill="x", padx=16, pady=(0, 10))

        # ── progress bar (hidden until exporting) ──
        self._progress = ttk.Progressbar(
            self, orient="horizontal", mode="indeterminate", length=400,
        )

    # ── helpers ───────────────────────────────────────────────────────────────

    def _center(self):
        self.update_idletasks()
        w  = self.winfo_width()
        h  = self.winfo_height()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        self.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")

    def _draw_placeholder(self):
        self._canvas.delete("all")
        w = self._canvas.winfo_width()  or PREVIEW_W
        h = self._canvas.winfo_height() or PREVIEW_H
        self._canvas.create_rectangle(0, 0, w, h, fill="#000", outline="")
        self._canvas.create_text(
            w // 2, h // 2,
            text="No video loaded",
            font=("Georgia", 16), fill="#444",
        )

    def _fmt_time(self, seconds):
        h  = int(seconds // 3600)
        m  = int((seconds % 3600) // 60)
        s  = seconds % 60
        return f"{h}:{m:02d}:{s:06.3f}"

    # ── open video ────────────────────────────────────────────────────────────

    def _open_video(self):
        path = filedialog.askopenfilename(
            title="Open video file",
            filetypes=[
                ("Video files", "*.mp4 *.avi *.mov *.mkv *.wmv *.flv *.webm"),
                ("All files", "*.*"),
            ],
        )
        if not path:
            return
        self._stop_playback()
        if self._cap:
            self._cap.release()

        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            messagebox.showerror("Error", "Could not open video file.")
            return

        self._cap           = cap
        self._video_path    = path
        self._fps           = cap.get(cv2.CAP_PROP_FPS) or 30.0
        self._total_frames  = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        self._duration      = self._total_frames / self._fps
        self._markers       = []
        self._current_frame = 0

        self._slider_var.set(0)
        self._slider.config(to=self._total_frames - 1)

        self._show_frame(0)
        self._update_time_label()
        self._update_markers_label()
        self._update_expected_duration()
        self._tl_redraw()

        name = os.path.basename(path)
        self._status_var.set(
            f"Loaded: {name}  |  "
            f"{self._fmt_time(self._duration)}  |  "
            f"{self._fps:.2f} fps  |  "
            f"{self._total_frames} frames"
        )
        self._play_btn.config(state="normal")
        self._mark_btn.config(state="normal")
        self._save_btn.config(state="normal")

    # ── frame display ─────────────────────────────────────────────────────────

    def _show_frame(self, frame_no):
        if not self._cap:
            return
        frame_no = max(0, min(frame_no, self._total_frames - 1))
        self._cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
        ret, frame = self._cap.read()
        if not ret:
            return
        self._current_frame = frame_no

        cw = self._canvas.winfo_width()  or PREVIEW_W
        ch = self._canvas.winfo_height() or PREVIEW_H

        # resize to canvas size maintaining aspect ratio
        fh, fw = frame.shape[:2]
        scale  = min(cw / fw, ch / fh)
        nw, nh = int(fw * scale), int(fh * scale)
        resized = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
        rgb     = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)

        img    = Image.fromarray(rgb)
        photo  = ImageTk.PhotoImage(img)

        # center on canvas
        x = (cw - nw) // 2
        y = (ch - nh) // 2
        self._canvas.delete("all")
        self._canvas.create_rectangle(0, 0, cw, ch, fill="#000", outline="")
        self._canvas.create_image(x, y, anchor="nw", image=photo)
        self._canvas.image = photo   # prevent GC

    def _on_canvas_resize(self, event=None):
        if self._cap:
            self._show_frame(self._current_frame)
        else:
            self._draw_placeholder()

    def _update_time_label(self):
        cur = self._current_frame / self._fps
        self._time_var.set(
            f"{self._fmt_time(cur)}  /  {self._fmt_time(self._duration)}"
        )

    # ── slider ────────────────────────────────────────────────────────────────

    def _slider_moved(self, val):
        if not self._cap or self._suppress_slider_cb:
            return
        frame_no = int(float(val))
        self._show_frame(frame_no)
        self._update_time_label()
        self._tl_redraw()
        if self._playing:
            self._play_t0 = time.perf_counter()
            self._play_f0 = frame_no

    # ── timeline ──────────────────────────────────────────────────────────────

    def _tl_press(self, event):
        # if click is near a marker, drag it instead of seeking
        if self._cap and self._markers:
            w = self._tl.winfo_width()
            if w > 0:
                best_idx, best_dist = None, float("inf")
                for i, m in enumerate(self._markers):
                    d = abs(event.x - int(m / self._total_frames * w))
                    if d < best_dist:
                        best_dist, best_idx = d, i
                if best_dist <= 10:
                    self._drag_marker_idx = best_idx
                    self._drag_start_x    = event.x
                    return
        self._dragging = True
        self._tl_seek(event.x)

    def _tl_drag(self, event):
        if self._drag_marker_idx is not None:
            self._tl_marker_drag(event)
        elif self._dragging:
            self._tl_seek(event.x)

    def _tl_release(self, event):
        if self._drag_marker_idx is not None:
            self._tl_marker_release(event)
        self._dragging = False

    def _tl_marker_press(self, event):
        """Right-click: grab the nearest marker within 10 px."""
        if not self._cap or not self._markers:
            return
        w = self._tl.winfo_width()
        if w <= 0:
            return
        # find closest marker by pixel distance
        best_idx  = None
        best_dist = float("inf")
        for i, m in enumerate(self._markers):
            mx = int(m / self._total_frames * w)
            d  = abs(event.x - mx)
            if d < best_dist:
                best_dist = d
                best_idx  = i
        if best_dist <= 10:
            self._drag_marker_idx = best_idx
            self._drag_start_x    = event.x

    def _tl_marker_drag(self, event):
        """Right-drag: slide the grabbed marker."""
        if self._drag_marker_idx is None or not self._cap:
            return
        w = self._tl.winfo_width()
        if w <= 0:
            return
        frac     = max(0.0, min(1.0, event.x / w))
        frame_no = int(frac * (self._total_frames - 1))
        self._markers[self._drag_marker_idx] = frame_no
        self._markers.sort()
        # keep drag index consistent after sort
        self._drag_marker_idx = self._markers.index(frame_no)
        self._update_markers_label()
        self._update_expected_duration()
        self._tl_redraw()

    def _tl_marker_release(self, event):
        """Right-release: drop the marker."""
        if self._drag_marker_idx is not None:
            t = self._fmt_time(self._markers[self._drag_marker_idx] / self._fps)
            self._status_var.set(f"Marker moved to {t}")
        self._drag_marker_idx = None
        self._drag_start_x    = None

    def _tl_seek(self, x):
        if not self._cap:
            return
        w = self._tl.winfo_width()
        if w <= 0:
            return
        frac     = max(0.0, min(1.0, x / w))
        frame_no = int(frac * (self._total_frames - 1))
        self._suppress_slider_cb = True
        self._slider_var.set(frame_no)
        self._suppress_slider_cb = False
        self._show_frame(frame_no)
        self._update_time_label()
        self._tl_redraw()
        if self._playing:
            self._play_t0 = time.perf_counter()
            self._play_f0 = frame_no

    def _tl_redraw(self, event=None):
        tl = self._tl
        w  = tl.winfo_width()
        h  = TL_HEIGHT
        tl.delete("all")

        # background
        tl.create_rectangle(0, 0, w, h, fill="#222", outline="")

        if not self._cap or self._total_frames == 0:
            return

        # shade the KEPT segments (every other, starting from index 1)
        boundaries = [0] + sorted(self._markers) + [self._total_frames]
        for i in range(1, len(boundaries) - 1, 2):
            x1 = int(boundaries[i]     / self._total_frames * w)
            x2 = int(boundaries[i + 1] / self._total_frames * w)
            tl.create_rectangle(x1, 0, x2, h, fill="#2a4a2a", outline="")

        # tick marks every 10 %
        for pct in range(0, 101, 10):
            x = int(pct / 100 * w)
            tl.create_line(x, h - 10, x, h, fill="#444")

        # marker lines
        for m in self._markers:
            x = int(m / self._total_frames * w)
            tl.create_line(x, 0, x, h, fill="#f0a500", width=2)
            tl.create_polygon(x - 5, 0, x + 5, 0, x, 8,
                              fill="#f0a500", outline="")

        # playhead
        x = int(self._current_frame / self._total_frames * w)
        tl.create_line(x, 0, x, h, fill="#ffffff", width=2)
        tl.create_polygon(x - 5, 0, x + 5, 0, x, 8,
                          fill="#ffffff", outline="")

    # ── markers ───────────────────────────────────────────────────────────────

    def _add_marker(self):
        f = self._current_frame
        if f in self._markers:
            return                          # silently ignore exact duplicate
        self._markers.append(f)
        self._markers.sort()
        self._update_markers_label()
        self._update_expected_duration()
        self._tl_redraw()
        self._undo_btn.config(state="normal")
        self._clear_btn.config(state="normal")
        t = self._fmt_time(f / self._fps)
        self._status_var.set(f"Marker added at {t}  |  {len(self._markers)} marker(s) total")

    def _remove_last_marker(self):
        if not self._markers:
            return
        removed = self._markers.pop()
        t = self._fmt_time(removed / self._fps)
        self._update_markers_label()
        self._update_expected_duration()
        self._tl_redraw()
        if not self._markers:
            self._undo_btn.config(state="disabled")
            self._clear_btn.config(state="disabled")
        self._status_var.set(f"Removed marker at {t}")

    def _clear_markers(self):
        self._markers.clear()
        self._update_markers_label()
        self._update_expected_duration()
        self._tl_redraw()
        self._undo_btn.config(state="disabled")
        self._clear_btn.config(state="disabled")
        self._status_var.set("All markers cleared.")

    def _update_expected_duration(self):
        if not self._markers or self._total_frames == 0:
            self._expected_var.set("")
            return
        boundaries = [0] + sorted(self._markers) + [self._total_frames]
        total = sum(
            (boundaries[i + 1] - boundaries[i]) / self._fps
            for i in range(1, len(boundaries) - 1, 2)
            if boundaries[i + 1] - boundaries[i] > 0
        )
        self._expected_var.set(f"Expected output: {self._fmt_time(total)}")

    def _update_markers_label(self):
        n = len(self._markers)
        if n == 0:
            self._markers_var.set("Markers: none")
        else:
            times = "  |  ".join(self._fmt_time(m / self._fps) for m in self._markers)
            label = f"Markers ({n}):  {times}"
            if len(label) > 46:
                label = label[:43] + "…"
            self._markers_var.set(label)

    # ── save / export ─────────────────────────────────────────────────────────

    def _save_video(self):
        if not self._cap:
            messagebox.showwarning("No video", "Please open a video first.")
            return

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            messagebox.showerror(
                "ffmpeg not found",
                "ffmpeg is required to export video.\n\n"
                "Download from https://ffmpeg.org/download.html\n"
                "and place ffmpeg.exe in the same folder as this script,\n"
                "or add it to your system PATH."
            )
            return

        if len(self._markers) < 2:
            messagebox.showinfo(
                "Not enough markers",
                "Please add at least 2 markers to define the sections.\n\n"
                "The app keeps segments 2, 4, 6 … and discards 1, 3, 5 …\n"
                "So place markers around sections you want to REMOVE."
            )
            return

        # build list of kept segments (every other, starting at index 1)
        boundaries = sorted([0] + self._markers + [self._total_frames])
        kept = []
        for i in range(1, len(boundaries) - 1, 2):
            t_start = boundaries[i]     / self._fps
            t_end   = boundaries[i + 1] / self._fps
            if t_end - t_start > 0.05:   # skip tiny rounding gaps
                kept.append((t_start, t_end))

        if not kept:
            messagebox.showwarning("Nothing to keep",
                                   "No segments selected to keep. "
                                   "Adjust your markers and try again.")
            return

        # choose output path
        base, ext = os.path.splitext(self._video_path)
        default_out = base + "_edited" + ext
        out_path = filedialog.asksaveasfilename(
            title="Save edited video as…",
            initialfile=os.path.basename(default_out),
            initialdir=os.path.dirname(default_out),
            defaultextension=ext,
            filetypes=[("Video files", f"*{ext}"), ("All files", "*.*")],
        )
        if not out_path:
            return

        # disable UI and start export thread
        self._set_ui_state("disabled")
        self._progress.pack(pady=(0, 6))
        self._progress.start(12)
        self._status_var.set("Exporting… please wait.")

        threading.Thread(
            target=self._run_export,
            args=(ffmpeg, self._video_path, kept, out_path),
            daemon=True,
        ).start()

    def _run_export(self, ffmpeg, src, kept_segments, out_path):
        try:
            self._gui(self._status_var.set,
                      f"Cutting and joining {len(kept_segments)} segment(s)…")
            export_segments(ffmpeg, src, kept_segments, out_path)
            self._gui(self._on_export_done, out_path)

        except subprocess.CalledProcessError as e:
            self._gui(messagebox.showerror, "Export failed",
                      f"ffmpeg returned an error.\nCheck that the video is not corrupted.\n\n{e}")
            self._gui(self._status_var.set, "Export failed.")
        except Exception as e:
            self._gui(messagebox.showerror, "Export failed", str(e))
            self._gui(self._status_var.set, f"Error: {e}")
        finally:
            self._gui(self._set_ui_state, "normal")
            self._gui(self._progress.stop)
            self._gui(self._progress.pack_forget)

    def _on_export_done(self, out_path):
        self._status_var.set(f"Done!  Saved: {os.path.basename(out_path)}")
        messagebox.showinfo(
            "Export Complete",
            f"Video saved to:\n{out_path}"
        )

    # ── utilities ─────────────────────────────────────────────────────────────

    def _set_ui_state(self, state):
        for w in (self._open_btn, self._play_btn, self._mark_btn,
                  self._undo_btn, self._clear_btn, self._save_btn,
                  self._slider):
            try:
                w.config(state=state)
            except Exception:
                pass

    # ── playback ──────────────────────────────────────────────────────────────

    def _toggle_play(self):
        if not self._cap:
            return
        if self._playing:
            self._stop_playback()
        else:
            self._playing = True
            self._play_t0  = time.perf_counter()
            self._play_f0  = self._current_frame
            self._play_btn.config(text="⏸  Pause")
            self._play_loop()

    def _stop_playback(self):
        self._playing = False
        try:
            self._play_btn.config(text="▶  Play")
        except Exception:
            pass

    def _play_loop(self):
        if not self._playing or not self._cap:
            return
        next_frame = self._current_frame + 1
        if next_frame >= self._total_frames:
            self._stop_playback()
            return
        self._show_frame(next_frame)
        self._suppress_slider_cb = True
        self._slider_var.set(next_frame)
        self._suppress_slider_cb = False
        self._update_time_label()
        self._tl_redraw()
        # schedule next frame accounting for time already spent rendering
        frames_played = next_frame - self._play_f0 + 1
        target = self._play_t0 + frames_played / self._fps
        delay  = max(1, int((target - time.perf_counter()) * 1000))
        self.after(delay, self._play_loop)

    @staticmethod
    def _gui(fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:
            pass


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = VideoEditor()
    app.mainloop()
