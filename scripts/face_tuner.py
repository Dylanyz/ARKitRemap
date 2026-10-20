# Copyright (c) 2026 Dylan Gitalis. Source-available under CPAL-1.0 with the Commons Clause; see LICENSE.
# SPDX-License-Identifier: CPAL-1.0 AND LicenseRef-Commons-Clause-1.0
"""ARKitRemap face tuner: an artist window for the tuning board (build_tuning_board.py). Runs inside the UE editor.

How the face is shaped, per region (Blink, Lids, Brows, Gaze, Jaw...), as sliders: Strength, Gate (noise floor),
Full-at (input ceiling), Response curve, Bias, Clamp min/max, Low-pass (smoothing), High-pass (drift removal),
L/R sync. A graph shows the input -> output curve; a scope shows the live output while Sequencer plays or scrubs.

Where values go:
  * Moving a slider writes the board's control defaults (INITIAL values) on every live board in the focused level
    sequence, so the viewport updates at once. "Save to rig" writes them into the Control Rig asset: that is the
    character's base mapping everywhere it is used. Closing without saving loses the change (the window asks).
  * "Key this shot" keys the difference from the saved base on the board's layered track at the playhead, for a
    per-shot variation; Sequencer then plays it over the base.
  * Presets are JSON files ({control: value}); Load blends from the current look by the Amount slider.
The second window (Shapes & Expressions) holds per-morph mapping weights and the mask's shipped expressions.

Run:  exec(open(r"<repo>/scripts/face_tuner.py").read()); open_tuner([r"<bnd.json>", r"<spectacular.json>"])
Profiles are the build_tuning_board.py JSON files; optional keys "regions" {name: [channels]} and "tuner_presets"
(folder for preset JSONs; relative paths resolve against the project folder).
"""
import glob
import json
import math
import os

import unreal

H = unreal.RigHierarchy
INIT = unreal.RigControlValueType.INITIAL
LSE = unreal.LevelSequenceEditorBlueprintLibrary
CRS = unreal.ControlRigSequencerLibrary
FPS = 30.0


def _ident(v):
    return v


def _smooth_ms(c):
    return 0.0 if c <= 0 else -1000.0 / (FPS * math.log(max(1e-6, c)))


# (key, label, control suffix, ui min, ui max, ui->control, control->ui, format, tooltip)
PARAMS = [
    ("strength", "Strength", "GainAdd", 0, 300, lambda u: u / 100.0 - 1, lambda c: (c + 1) * 100, "{:.0f}%",
     "How hard the input drives the face. 100% = the plain remap."),
    ("gate", "Gate", "Threshold", 0, 0.9, _ident, _ident, "{:.2f}",
     "Input below this does nothing: kills jitter and resting noise (a noise gate)."),
    ("full", "Full at", "CeilingDrop", 0.1, 1.0, lambda u: 1 - u, lambda c: 1 - c, "{:.2f}",
     "Input level that already gives 100%. Lower = the shape reaches full sooner."),
    ("curve", "Response", "GammaLog2", -2, 2, lambda u: -u, lambda c: -c, "{:+.2f}",
     "Left: eases in (small moves shrink, big ones stay). Right: snaps (small moves grow)."),
    ("bias", "Bias", "Offset", -0.5, 0.5, _ident, _ident, "{:+.2f}",
     "Added to the output. Positive holds the shape partly on; negative needs a bigger input."),
    ("floor", "Clamp min", "Floor", 0, 1, _ident, _ident, "{:.2f}",
     "The output never goes below this."),
    ("ceil", "Clamp max", "MaxDrop", 0, 1, lambda u: 1 - u, lambda c: 1 - c, "{:.2f}",
     "The output never goes above this."),
    ("lowpass", "Low-pass", "Smooth", 0, 0.95, _ident, _ident, None,
     "Smoothing: removes fast jitter, adds a little lag. Shown as the time constant."),
    ("highpass", "High-pass", "Drift", 0, 1, _ident, _ident, "{:.2f}",
     "Drift removal: subtracts the slow-moving average, so a resting offset or slow drift goes to zero. "
     "Also fades shapes held longer than the window."),
    ("window", "  window", "DriftSecAdd", 0.5, 30, lambda u: u - 3.0, lambda c: c + 3.0, "{:.1f} s",
     "How slow counts as drift for the high-pass."),
]
SHAPE_SUFFIXES = {p[2] for p in PARAMS}


def _project_path(p):
    return p if os.path.isabs(p) else os.path.join(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_dir()), p)


class Board:
    """One tuning board: its profile, the rig asset's saved values, and the live instances in the focused sequence."""

    def __init__(self, profile_path):
        self.profile_path = profile_path
        self.prof = json.load(open(profile_path))
        self.name = os.path.splitext(os.path.basename(profile_path))[0]
        self.rig_path = self.prof["rig"]
        self.inputs = list(self.prof["inputs"])
        self.pairs = [tuple(p) for p in self.prof.get("pairs", [])]
        self.regions = self.prof.get("regions") or {"All": self.inputs}
        self.outputs = self.prof["outputs"]
        self.exprs = self.prof.get("expressions", {})
        pdir = self.prof.get("tuner_presets") or os.path.join("Saved", "FaceTuner", self.name)
        self.preset_dir = _project_path(pdir)
        self.instances = []
        self.dirty = False
        self.reload()

    # ---- values
    def reload(self):
        bp = unreal.load_asset(self.rig_path)
        h = bp.get_hierarchy()
        self.keys = {str(k.name): k for k in h.get_all_keys() if k.type == unreal.RigElementType.CONTROL}
        self.saved = {n: H.get_float_from_control_value(h.get_control_value(k, INIT)) for n, k in self.keys.items()}
        self.values = dict(self.saved)
        self.dirty = False

    def tunable(self):
        return [n for n in self.keys if not n.startswith(("Expr_", "In_"))]

    def find_instances(self):
        seq = LSE.get_current_level_sequence()
        cls = self.rig_path.rsplit("/", 1)[1] + "_C"
        self.instances = []
        self.tracks = []
        if seq:
            for e in CRS.get_control_rigs(seq):
                if e.control_rig.get_class().get_name() == cls:
                    self.instances.append(e.control_rig)
                    self.tracks.append(e.track)
            for n, v in self.values.items():  # re-apply unsaved edits to freshly made instances
                if v != self.saved.get(n):
                    self._push(n, v)
        return seq

    def _push(self, name, v):
        for inst in self.instances:
            try:
                inst.get_hierarchy().set_control_value(self.keys[name], H.make_control_value_from_float(v), INIT)
            except Exception:
                pass

    def set(self, name, v):
        if name not in self.keys:
            return
        self.values[name] = float(v)
        self._push(name, float(v))
        self.dirty = self.dirty or self.values[name] != self.saved.get(name)

    def push_all(self, values=None):
        for n, v in (values or self.values).items():
            self._push(n, v)

    def save(self):
        bp = unreal.load_asset(self.rig_path)
        h = bp.get_hierarchy()
        for n, v in self.values.items():
            if not n.startswith("Expr_") and n in self.keys:
                h.set_control_value(self.keys[n], H.make_control_value_from_float(v), INIT)
        bp.recompile_vm()
        unreal.BlueprintEditorLibrary.compile_blueprint(bp)
        unreal.EditorAssetLibrary.save_asset(self.rig_path, only_if_is_dirty=False)
        self.saved = {n: (0.0 if n.startswith("Expr_") else v) for n, v in self.values.items()}
        self.dirty = False

    def key_at_playhead(self, names, values=None):
        """Key (value - saved base) on the board's layered track at the playhead. Returns keys written."""
        frame = LSE.get_current_time()
        n = 0
        for track in self.tracks:
            sec = track.get_sections()[0]
            chans = {c.get_name().rsplit("_", 1)[0]: c for c in sec.get_all_channels()}
            for name in names:
                c = chans.get(name)
                if c is None:
                    continue
                v = (values or self.values)[name] - self.saved.get(name, 0.0)
                for k in c.get_keys():
                    if k.get_time().frame_number.value == frame:
                        c.remove_key(k)
                c.add_key(unreal.FrameNumber(frame), v, 0.0, unreal.MovieSceneTimeUnit.DISPLAY_RATE,
                          unreal.MovieSceneKeyInterpolation.AUTO)
                n += 1
        return n

    def curve(self, name):
        if not self.instances:
            return None
        h = self.instances[0].get_hierarchy()
        k = unreal.RigElementKey(unreal.RigElementType.CURVE, name)
        return h.get_curve_value(k) if h.contains(k) else None

    def main_outputs(self, chans):
        """Output morphs fed mainly by these channels (default weight > 0), for the scope."""
        return [m for m, terms in self.outputs.items() if any(terms.get(c, 0) > 0 for c in chans)][:6]


# ---------------------------------------------------------------------------------------------------------------- UI
# kept in sys.modules so a re-exec of this file (menu launchers exec it) still finds and closes the open window
import sys as _sys
import types as _types
_STATE = _sys.modules.setdefault("_arkitremap_face_tuner", _types.ModuleType("_arkitremap_face_tuner")).__dict__.setdefault("state", {})


def _tip(widget, text):
    import tkinter as tk
    state = {}

    def show(e):
        w = state["w"] = tk.Toplevel(widget)
        w.wm_overrideredirect(True)
        w.attributes("-topmost", True)
        w.geometry("+%d+%d" % (e.x_root + 14, e.y_root + 10))
        tk.Label(w, text=text, justify="left", wraplength=320, background="#ffffe0", relief="solid", borderwidth=1,
                 font=("Segoe UI", 9)).pack()

    def hide(e):
        if state.get("w"):
            state.pop("w").destroy()
    widget.bind("<Enter>", show)
    widget.bind("<Leave>", hide)


def close_tuner():
    st = _STATE.pop("tuner", None)
    if not st:
        return
    if st.get("tick"):
        unreal.unregister_slate_post_tick_callback(st["tick"])
    try:
        st["root"].destroy()
    except Exception:
        pass


def open_tuner(profile_paths):
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog

    close_tuner()
    boards = [Board(p) for p in profile_paths]
    root = tk.Tk()
    root.title("Face Tuner")
    root.attributes("-topmost", True)
    root.geometry("+80+80")
    st = _STATE["tuner"] = {"root": root, "boards": boards, "board": None, "pending": False, "last_frame": None,
                            "hist": {}, "t": 0.0, "scan_t": 0.0, "seq": None, "prog": {}}
    BG = "#20232a"
    FG = "#e6e6e6"
    root.configure(bg=BG)
    style = ttk.Style(root)
    style.theme_use("clam")
    for w in ("TFrame", "TLabel", "TCheckbutton", "TRadiobutton"):
        style.configure(w, background=BG, foreground=FG)
    style.configure("TNotebook", background=BG)
    style.configure("TNotebook.Tab", padding=(10, 4))
    style.configure("Head.TLabel", font=("Segoe UI", 10, "bold"))

    # ---- top bar
    top = ttk.Frame(root, padding=6)
    top.pack(fill="x")
    ttk.Label(top, text="Character", style="Head.TLabel").pack(side="left")
    who = tk.StringVar(value=boards[0].name)
    ttk.OptionMenu(top, who, boards[0].name, *[b.name for b in boards], command=lambda *_: select(who.get())).pack(side="left", padx=4)
    status = ttk.Label(top, text="")
    status.pack(side="left", padx=8)
    bypass = tk.BooleanVar(value=False)
    cb = ttk.Checkbutton(top, text="Compare: plain remap", variable=bypass, command=lambda: on_bypass())
    cb.pack(side="right")
    _tip(cb, "Hold the look at the plain remap (every control at 0) to compare. Untick to come back.")

    bar = ttk.Frame(root, padding=(6, 0))
    bar.pack(fill="x")

    def mkbtn(parent, text, cmd, tip):
        b = ttk.Button(parent, text=text, command=cmd)
        b.pack(side="left", padx=2)
        _tip(b, tip)
        return b
    mkbtn(bar, "Save to rig", lambda: save(), "Write the current look into the Control Rig asset: the base for every shot.")
    mkbtn(bar, "Revert", lambda: revert(), "Go back to what the rig asset has saved.")
    mkbtn(bar, "Find boards", lambda: rescan(force=True), "Look again for this character's board in the focused level sequence.")
    ttk.Label(bar, text="   Preset").pack(side="left")
    preset = tk.StringVar(value="")
    preset_menu = ttk.OptionMenu(bar, preset, "")
    preset_menu.pack(side="left")
    amount = tk.DoubleVar(value=100)
    sc = tk.Scale(bar, from_=0, to=100, orient="horizontal", variable=amount, length=90, showvalue=True, bg=BG, fg=FG,
                  highlightthickness=0, troughcolor="#3a3f4b")
    sc.pack(side="left")
    _tip(sc, "Amount: how far Load moves from the current look toward the preset (blend two presets by loading one "
             "at 100% and the other at 50%).")
    mkbtn(bar, "Load", lambda: load_preset(), "Blend the chosen preset into the current look by Amount.")
    mkbtn(bar, "Save as...", lambda: save_preset(), "Save the current look as a preset (JSON).")

    glob_row = ttk.Frame(root, padding=(6, 4))
    glob_row.pack(fill="x")
    body = ttk.Frame(root, padding=6)
    body.pack(fill="both", expand=True)
    foot = ttk.Frame(root, padding=6)
    foot.pack(fill="x")
    mkbtn(foot, "Shapes & Expressions...", lambda: open_shapes(), "Per-morph mapping weights and the mask's own expressions.")
    msg = ttk.Label(foot, text="")
    msg.pack(side="left", padx=8)

    ui = {}

    def board():
        return st["board"]

    def note(t):
        msg.config(text=t)

    # ---- helpers on values
    def chans_for(region_name, target):
        chs = board().regions[region_name]
        return chs if target == "All" else [target]

    def get_ui(param, ch):
        b = board()
        return param[6](b.values.get("%s_%s" % (ch, param[2]), 0.0))

    def programmatic(key, u):
        """True when this slider callback only echoes a value refresh_tab put there (Tk fires -command for those too)."""
        v = st["prog"].pop(key, None)
        return v is not None and abs(v - u) < 1e-6

    def set_param(param, region_name, target, u):
        if programmatic((region_name, param[0]), u):
            return
        b = board()
        for ch in chans_for(region_name, target):
            b.set("%s_%s" % (ch, param[2]), param[5](u))
        st["pending"] = True

    def fmt(param, u):
        if param[0] == "lowpass":
            return "%.0f ms" % _smooth_ms(u)
        return param[7].format(u)

    # ---- per-region tab
    def build_tab(nb, region_name):
        b = board()
        chs = b.regions[region_name]
        tab = ttk.Frame(nb, padding=6)
        nb.add(tab, text=region_name)
        left = ttk.Frame(tab)
        left.pack(side="left", fill="y")
        right = ttk.Frame(tab)
        right.pack(side="left", fill="both", expand=True, padx=8)
        row0 = ttk.Frame(left)
        row0.pack(fill="x", pady=(0, 4))
        ttk.Label(row0, text="Apply to").pack(side="left")
        target = tk.StringVar(value="All")
        ttk.OptionMenu(row0, target, "All", *(["All"] + chs), command=lambda *_: refresh_tab(region_name)).pack(side="left", padx=4)
        sliders = {}
        for p in PARAMS:
            r = ttk.Frame(left)
            r.pack(fill="x")
            lab = ttk.Label(r, text=p[1], width=11)
            lab.pack(side="left")
            _tip(lab, p[8])
            val = ttk.Label(r, text="", width=8)
            var = tk.DoubleVar()
            res = 1 if p[0] == "strength" else (0.1 if p[0] == "window" else 0.01)
            s = tk.Scale(r, from_=p[3], to=p[4], resolution=res, orient="horizontal", length=230, showvalue=False,
                         variable=var, bg=BG, fg=FG, highlightthickness=0, troughcolor="#3a3f4b",
                         command=lambda u, p=p, var=var, val=val: (set_param(p, region_name, target.get(), float(u)),
                                                                  val.config(text=fmt(p, float(u))), draw_graph(region_name)))
            s.pack(side="left")
            val.pack(side="left")
            s.bind("<Double-Button-1>", lambda e, p=p, s=s: s.set(p[6](0.0)))
            _tip(s, p[8] + "\nDouble-click: back to the plain remap.")
            sliders[p[0]] = (s, var, val)
        pairs = [pr for pr in b.pairs if pr[0] in chs]
        link = None
        if pairs:
            r = ttk.Frame(left)
            r.pack(fill="x", pady=(6, 0))
            lab = ttk.Label(r, text="L/R sync", width=11)
            lab.pack(side="left")
            _tip(lab, "Pull left and right toward their average: 1 = both sides always match.")
            lval = ttk.Label(r, text="", width=8)
            lvar = tk.DoubleVar()
            ls = tk.Scale(r, from_=0, to=1, resolution=0.01, orient="horizontal", length=230, showvalue=False, variable=lvar,
                          bg=BG, fg=FG, highlightthickness=0, troughcolor="#3a3f4b",
                          command=lambda u: None if programmatic((region_name, "link"), float(u)) else
                                            ([board().set("Link_%s" % pr[0].rsplit("_", 1)[0], float(u)) for pr in pairs],
                                             st.__setitem__("pending", True), lval.config(text="%.2f" % float(u))))
            ls.pack(side="left")
            lval.pack(side="left")
            link = (ls, lvar, lval, pairs)
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=6)
        ttk.Button(btns, text="Reset region", command=lambda: reset_region(region_name)).pack(side="left")
        kb = ttk.Button(btns, text="Key this shot", command=lambda: key_region(region_name))
        kb.pack(side="left", padx=4)
        _tip(kb, "Key this region's difference from the saved base at the playhead (layered track), then go back to "
                 "the base. Use it for a per-shot variation.")
        ttk.Label(right, text="input -> output", style="Head.TLabel").pack(anchor="w")
        graph = tk.Canvas(right, width=220, height=220, bg="#15171c", highlightthickness=0)
        graph.pack(anchor="w")
        outs = b.main_outputs(chs)
        ttk.Label(right, text="live output (%s)" % ", ".join(outs[:3]) + (" ..." if len(outs) > 3 else ""),
                  style="Head.TLabel").pack(anchor="w", pady=(8, 0))
        scope = tk.Canvas(right, width=220, height=90, bg="#15171c", highlightthickness=0)
        scope.pack(anchor="w")
        ui[region_name] = {"target": target, "sliders": sliders, "link": link, "graph": graph, "scope": scope,
                           "outs": outs}
        refresh_tab(region_name)

    def refresh_tab(region_name):
        u = ui[region_name]
        ch = board().regions[region_name][0] if u["target"].get() == "All" else u["target"].get()
        for p in PARAMS:
            s, var, val = u["sliders"][p[0]]
            v = get_ui(p, ch)
            r = float(s.cget("resolution"))
            st["prog"][(region_name, p[0])] = round(v / r) * r
            var.set(v)
            val.config(text=fmt(p, v))
        if u["link"]:
            ls, lvar, lval, pairs = u["link"]
            v = board().values.get("Link_%s" % pairs[0][0].rsplit("_", 1)[0], 0.0)
            st["prog"][(region_name, "link")] = round(v, 2)
            lvar.set(v)
            lval.config(text="%.2f" % v)
        draw_graph(region_name)

    def transfer(ch, x):
        g = lambda s: board().values.get("%s_%s" % (ch, s), 0.0)
        t, top_ = g("Threshold"), 1 - g("CeilingDrop")
        n = 0.0 if top_ <= t else min(1.0, max(0.0, (x - t) / (top_ - t)))
        y = g("Offset") + (1 + g("GainAdd")) * n ** (2 ** g("GammaLog2"))
        return min(1 - g("MaxDrop"), max(g("Floor"), y))

    def draw_graph(region_name):
        u = ui.get(region_name)
        if not u:
            return
        c = u["graph"]
        c.delete("all")
        W = 220
        pad = 10
        sz = W - 2 * pad
        for i in range(5):
            q = pad + sz * i / 4
            c.create_line(pad, q, W - pad, q, fill="#262a33")
            c.create_line(q, pad, q, W - pad, fill="#262a33")
        c.create_line(pad, W - pad, W - pad, pad, fill="#555", dash=(3, 3))
        chs = board().regions[region_name] if u["target"].get() == "All" else [u["target"].get()]
        colors = ["#4fc3f7", "#ffb74d", "#81c784", "#e57373", "#ba68c8", "#fff176", "#4db6ac", "#f06292"]
        for i, ch in enumerate(chs[:8]):
            pts = []
            for k in range(0, 101):
                x = k / 100.0
                y = transfer(ch, x)
                pts += [pad + x * sz, W - pad - y * sz]
            c.create_line(*pts, fill=colors[i % len(colors)], width=2)
            c.create_text(W - pad - 2, pad + 2 + 11 * i, text=ch, anchor="ne", fill=colors[i % len(colors)],
                          font=("Segoe UI", 8))

    def draw_scope(region_name):
        u = ui.get(region_name)
        if not u:
            return
        c = u["scope"]
        c.delete("all")
        W, Hh = 220, 90
        colors = ["#4fc3f7", "#ffb74d", "#81c784", "#e57373", "#ba68c8", "#fff176"]
        for i, m in enumerate(u["outs"]):
            h = st["hist"].get(m, [])
            if len(h) > 1:
                pts = []
                for k, v in enumerate(h):
                    pts += [W * k / 119.0, Hh - 4 - v * (Hh - 8)]
                c.create_line(*pts, fill=colors[i % len(colors)])

    # ---- global row
    def build_global():
        for w in glob_row.winfo_children():
            w.destroy()
        lab = ttk.Label(glob_row, text="Intensity", width=11, style="Head.TLabel")
        lab.pack(side="left")
        _tip(lab, "Scales every output of this character together. 100% = as tuned.")
        val = ttk.Label(glob_row, text="", width=8)
        s = tk.Scale(glob_row, from_=0, to=200, resolution=1, orient="horizontal", length=230, showvalue=False, bg=BG,
                     fg=FG, highlightthickness=0, troughcolor="#3a3f4b",
                     command=lambda u: (board().set("IntensityAdd", float(u) / 100 - 1), st.__setitem__("pending", True),
                                        val.config(text="%d%%" % float(u))))
        s.set((board().values.get("IntensityAdd", 0.0) + 1) * 100)
        s.pack(side="left")
        val.pack(side="left")

    def build_board_ui():
        for w in body.winfo_children():
            w.destroy()
        ui.clear()
        st["hist"] = {}
        build_global()
        nb = ttk.Notebook(body)
        nb.pack(fill="both", expand=True)
        for rn in board().regions:
            build_tab(nb, rn)
        st["nb"] = nb
        refresh_presets()

    def current_region():
        nb = st.get("nb")
        if not nb:
            return None
        try:
            return nb.tab(nb.select(), "text")
        except Exception:
            return None

    # ---- actions
    def select(name):
        st["board"] = next(b for b in boards if b.name == name)
        rescan(force=True)
        build_board_ui()

    def rescan(force=False):
        b = board()
        seq = b.find_instances()
        st["seq"] = seq.get_name() if seq else None
        status.config(text=("%d live board(s) in %s" % (len(b.instances), st["seq"])) if b.instances else
                      "no live board - open a sequence with this character's board track (rig default still editable)")
        if force:
            st["pending"] = True

    def on_bypass():
        b = board()
        b.push_all({n: 0.0 for n in b.tunable()} if bypass.get() else None)
        st["pending"] = True

    def save():
        b = board()
        b.save()
        note("saved %s" % b.rig_path)
        rescan(force=True)

    def revert():
        b = board()
        b.reload()
        b.push_all()
        build_board_ui()
        st["pending"] = True
        note("reverted to the saved rig")

    def reset_region(region_name):
        b = board()
        for ch in b.regions[region_name]:
            for p in PARAMS:
                b.set("%s_%s" % (ch, p[2]), 0.0)
        for pr in b.pairs:
            if pr[0] in b.regions[region_name]:
                b.set("Link_%s" % pr[0].rsplit("_", 1)[0], 0.0)
        refresh_tab(region_name)
        st["pending"] = True

    def key_region(region_name):
        b = board()
        names = ["%s_%s" % (ch, p[2]) for ch in b.regions[region_name] for p in PARAMS]
        names += ["Link_%s" % pr[0].rsplit("_", 1)[0] for pr in b.pairs if pr[0] in b.regions[region_name]]
        n = b.key_at_playhead(names)
        for nm in names:
            b.set(nm, b.saved.get(nm, 0.0))
        b.dirty = any(b.values[k] != b.saved.get(k) for k in b.values)
        refresh_tab(region_name)
        st["pending"] = True
        note("keyed %d channels at frame %s" % (n, LSE.get_current_time()) if n else "no board track in the focused sequence")

    def refresh_presets():
        b = board()
        os.makedirs(b.preset_dir, exist_ok=True)
        if not glob.glob(os.path.join(b.preset_dir, "*.json")):  # seed from the profile's Tune_* poses
            for name, vals in b.prof.get("poses", {}).items():
                if name.startswith("Tune_"):
                    json.dump(vals, open(os.path.join(b.preset_dir, name[5:] + ".json"), "w"), indent=1)
        names = sorted(os.path.splitext(os.path.basename(f))[0] for f in glob.glob(os.path.join(b.preset_dir, "*.json")))
        m = preset_menu["menu"]
        m.delete(0, "end")
        for n in names:
            m.add_command(label=n, command=lambda n=n: preset.set(n))
        preset.set(names[0] if names else "")

    def load_preset():
        b = board()
        if not preset.get():
            return
        vals = json.load(open(os.path.join(b.preset_dir, preset.get() + ".json")))
        a = amount.get() / 100.0
        for n in b.tunable():
            cur = b.values.get(n, 0.0)
            b.set(n, cur + (float(vals.get(n, 0.0)) - cur) * a)
        build_board_ui()
        st["pending"] = True
        note("loaded %s at %d%%" % (preset.get(), amount.get()))

    def save_preset():
        b = board()
        name = simpledialog.askstring("Save preset", "Preset name:", parent=root)
        if not name:
            return
        vals = {n: round(v, 4) for n, v in b.values.items() if n in b.tunable() and abs(v) > 1e-6}
        json.dump(vals, open(os.path.join(b.preset_dir, name + ".json"), "w"), indent=1)
        refresh_presets()
        preset.set(name)
        note("saved preset %s (%d values)" % (name, len(vals)))

    # ---- Shapes & Expressions window
    def open_shapes():
        b = board()
        w = tk.Toplevel(root)
        w.title("Shapes & Expressions - %s" % b.name)
        w.attributes("-topmost", True)
        w.configure(bg=BG)
        nb = ttk.Notebook(w)
        nb.pack(fill="both", expand=True)
        # expressions
        ef = ttk.Frame(nb, padding=6)
        nb.add(ef, text="Expressions")
        ttk.Label(ef, text="Preview with the slider, then Key to put it in the shot at the playhead.",
                  wraplength=380).pack(anchor="w", pady=(0, 6))
        expr_vals = {}
        for e, sides in b.exprs.items():
            r = ttk.Frame(ef)
            r.pack(fill="x")
            ttk.Label(r, text=e, width=24).pack(side="left")
            var = tk.DoubleVar(value=0.0)
            names = ["Expr_%s_%s" % (e, s) for s in sides]
            expr_vals[e] = (var, names)
            tk.Scale(r, from_=0, to=1, resolution=0.01, orient="horizontal", length=220, variable=var, bg=BG, fg=FG,
                     showvalue=False,
                     highlightthickness=0, troughcolor="#3a3f4b",
                     command=lambda u, names=names: ([b.set(n, float(u)) for n in names],
                                                     st.__setitem__("pending", True))).pack(side="left")
            ttk.Button(r, text="Key", width=5, command=lambda var=var, names=names: key_expr(names, var)).pack(side="left")

        def key_expr(names, var):
            vals = {n: var.get() for n in names}
            n = b.key_at_playhead(names, {**b.values, **vals})
            for nm in names:
                b.set(nm, 0.0)
            var.set(0.0)
            st["pending"] = True
            note("keyed %s at frame %s" % (", ".join(names), LSE.get_current_time()) if n else "no board track")

        def on_close():
            for var, names in expr_vals.values():
                for n in names:
                    b.set(n, 0.0)
            st["pending"] = True
            w.destroy()
        w.protocol("WM_DELETE_WINDOW", on_close)
        # mapping weights
        mf = ttk.Frame(nb)
        nb.add(mf, text="Mapping weights")
        cv = tk.Canvas(mf, width=540, height=560, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(mf, orient="vertical", command=cv.yview)
        inner = ttk.Frame(cv, padding=6)
        inner.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.create_window((0, 0), window=inner, anchor="nw")
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        cv.bind_all("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120), "units"))
        ttk.Label(inner, text="How much each input drives each morph (1 = full). Saved with Save to rig.",
                  wraplength=440).pack(anchor="w", pady=(0, 6))
        for m, terms in b.outputs.items():
            ttk.Label(inner, text=m, style="Head.TLabel").pack(anchor="w", pady=(6, 0))
            for ch, w0 in terms.items():
                r = ttk.Frame(inner)
                r.pack(fill="x")
                ttk.Label(r, text="  <- " + ch, width=22).pack(side="left")
                name = "W_%s__%s" % (m, ch)
                var = tk.DoubleVar(value=w0 + b.values.get(name, 0.0))
                vl = ttk.Label(r, text="%.2f" % var.get(), width=6)
                tk.Scale(r, from_=-1, to=2, resolution=0.01, orient="horizontal", length=220, showvalue=False,
                         variable=var, bg=BG, fg=FG, highlightthickness=0, troughcolor="#3a3f4b",
                         command=lambda u, name=name, w0=w0, vl=vl: (b.set(name, float(u) - w0),
                                                                     vl.config(text="%.2f" % float(u)),
                                                                     st.__setitem__("pending", True))).pack(side="left")
                vl.pack(side="left")

    # ---- tick: re-evaluate after edits, feed the scope, rescan now and then
    def tick(dt):
        try:
            st["t"] += dt
            b = board()
            if st["t"] - st["scan_t"] > 2.0:
                st["scan_t"] = st["t"]
                seq = LSE.get_current_level_sequence()
                if (seq.get_name() if seq else None) != st["seq"]:
                    rescan()
            playing = LSE.is_playing()
            if st["pending"] and b.instances and not playing:
                f = LSE.get_current_time()
                LSE.set_current_time(f + 1)
                LSE.set_current_time(f)
            st["pending"] = False
            f = LSE.get_current_time() if b.instances else None
            rn = current_region()
            if rn and f is not None and f != st["last_frame"]:
                st["last_frame"] = f
                for m in ui[rn]["outs"]:
                    v = b.curve(m)
                    if v is not None:
                        h = st["hist"].setdefault(m, [])
                        h.append(max(0.0, min(1.0, v)))
                        del h[:-120]
                draw_scope(rn)
            root.title("Face Tuner%s" % (" *" if b.dirty else ""))
            root.update()
        except Exception as ex:  # a closed window or a deleted rig must not leave a broken tick running
            if "application has been destroyed" in str(ex) or "invalid command name" in str(ex):
                close_tuner()
            else:
                unreal.log_warning("Face Tuner: %s" % ex)

    def on_close():
        dirty = [b.name for b in boards if b.dirty]
        if dirty:
            r = messagebox.askyesnocancel("Face Tuner", "Save the changes to %s before closing?" % ", ".join(dirty),
                                          parent=root)
            if r is None:
                return
            for b in boards:
                if b.dirty:
                    if r:
                        b.save()
                    else:
                        b.reload()
                        b.find_instances()
                        b.push_all()
        close_tuner()
    root.protocol("WM_DELETE_WINDOW", on_close)

    st["board"] = boards[0]
    rescan()
    build_board_ui()
    st["tick"] = unreal.register_slate_post_tick_callback(tick)
    return st
