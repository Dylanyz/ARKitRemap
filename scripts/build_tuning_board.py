# Copyright (c) 2026 Dylan Gitalis. Source-available under CPAL-1.0 with the Commons Clause; see LICENSE.
# SPDX-License-Identifier: CPAL-1.0 AND LicenseRef-Commons-Clause-1.0
"""ARKitRemap tuning board — builds a per-mask Control Rig that reshapes ARKit curves into mask morphs.

Optional layer ON TOP of the remap (the purity rule: RM_MHA_to_ARKit stays untouched). Put the built rig on the
mask's binding in Sequencer as a Control Rig track; every control is keyable, savable as a Control Rig Pose
(Poses tool: Create Pose / Paste / Blend slider), so presets and expressions work like MetaHuman face poses.

EVERY CONTROL IS NEUTRAL AT 0 (a delta from the plain remap). Layered Control Rig tracks add keyed values to the
control's initial value (measured 2026-10-19: Gain keyed 0.5 on a layered track acted as 1.5), so 0-neutral controls
read the same on layered and absolute tracks, and Poses-tool presets blend additively. Use LAYERED tracks: they pass
the incoming body pose through (verified: Spectacular's bones moved 0.0 cm with the board on) while the board
writes only curves. If a mesh vanishes or turns to "ribbons" when the board is on, test its morph targets alone first
(SkeletalMeshComponent.set_morph_target in the level): Spectacular's own morphs explode the mesh at any weight.

Per input channel (an ARKit curve + its In_<ch> control, e.g. Blink_L <- EyeBlinkLeft):
    x = curve + In_<ch>
    x = x - Drift * slow(x)          high-pass / drift removal; slow = one-pole average over (3 + DriftSecAdd) s
    n = clamp((x - Threshold) / ((1 - CeilingDrop) - Threshold), 0, 1)
    y = clamp(Offset + (1 + GainAdd) * n ^ (2 ^ GammaLog2), Floor, 1 - MaxDrop)
    pairs (L/R): y_L = lerp(y_L, (y_L + y_R) / 2, Link)
    y = lerp-accumulate(y, 1 - Smooth)                   low-pass
Smooth and Drift are one-pole filters with state: exact when played forward (renders, playback), approximate while
scrubbing (they settle within about a second). They assume a 30 fps evaluation rate (FPS below).
Judge a board change from a forward render, not stills: mdr_tools.capture.shot showed no lens change on Spec even with
Expr_Blink keyed to 1 (measured 2026-12-06, cause unknown), and a one-frame seek never builds the Drift/Smooth state.
The face tuner window (face_tuner.py) is the artist front end: it writes these controls' initial values.
Per output morph:  out = clamp((1 + IntensityAdd) * sum((w0 + W_<out>__<in>) * y_in) + sum(Expr on it), 0, 1)
(w0 = the profile's default weight.) Optional, per profile (2026-12-06, Spi1/Spec movie-style lens poses):
  "ramps" {"<morph>__<ch>": [a, b] | [a, b, c]}: y_in goes through an eased ramp (0 at a -> 1 at b) or tent (up a->b,
      down b->c) before the weight, so a half pose and a full pose on one input crossfade instead of adding.
  "budgets" [[morph, ...], ...]: after the per-morph clamp, a group shares one unit of weight in priority order: the
      first morph keeps its value, each later one gets min(its value, what is left) (one dominant pose; stacked lid
      shapes tear the mask, and a normalizing scale would stop a full blink from closing).
All raw inputs are read once up front (written to a scratch curve) so an
output that shares an input's name can't feed a later read.

Run inside the editor:  exec(open(r"<repo>/scripts/build_tuning_board.py").read()); build("<profile.json>")
Profile keys: rig (asset path), mesh, inputs {ch: curve}, pairs [[chL, chR]], groups {name: [ch]},
outputs {morph: {ch: weight}}, expressions {name: {"L": morph, "R": morph}}. Rebuilds are in place (tracks keep
working; keyed values on controls whose names survive are kept by Sequencer).
"""
import json
import unreal

V = unreal.Vector2D
SHAPE = [("Threshold", 0.0, 0.0, 0.95), ("CeilingDrop", 0.0, 0.0, 0.95), ("GammaLog2", 0.0, -2.0, 2.0),
         ("GainAdd", 0.0, -1.0, 2.0), ("Offset", 0.0, -1.0, 1.0), ("MaxDrop", 0.0, 0.0, 1.0), ("Floor", 0.0, 0.0, 1.0),
         ("Smooth", 0.0, 0.0, 0.98), ("Drift", 0.0, 0.0, 1.0), ("DriftSecAdd", 0.0, -2.5, 27.0)]
SCRATCH = "TuningBoard_Prefetch"
FPS = 30.0
DRIFT_SEC = 3.0


class _B:
    def __init__(self, rig):
        self.rig = rig
        self.hc = rig.get_hierarchy_controller()
        self.c = rig.get_controller_by_name("RigVMModel")
        self.n = 0
        self.ctl_nodes = {}

    def node(self, struct, x, y):
        self.n += 1
        name = "n%d" % self.n
        r = self.c.add_unit_node_from_struct_path(struct, "Execute", V(x, y), name)
        if r is None:
            raise RuntimeError("could not add " + struct)
        return r.get_name()

    def pin(self, path, value):
        if not self.c.set_pin_default_value(path, str(value), False):
            raise RuntimeError("pin default failed: %s=%s" % (path, value))

    def link(self, a, b):
        if not self.c.add_link(a, b):
            raise RuntimeError("link failed: %s -> %s" % (a, b))

    def control(self, name, parent, default, lo, hi):
        s = unreal.RigControlSettings()
        s.control_type = unreal.RigControlType.FLOAT
        s.animation_type = unreal.RigControlAnimationType.ANIMATION_CONTROL
        s.shape_visible = False
        s.minimum_value = unreal.RigHierarchy.make_control_value_from_float(lo)
        s.maximum_value = unreal.RigHierarchy.make_control_value_from_float(hi)
        s.limit_enabled = [unreal.RigControlLimitEnabled(True, True)]
        self.hc.add_control(name, parent, s, unreal.RigHierarchy.make_control_value_from_float(default))

    def get_ctl(self, name, x, y):
        """A GetControlFloat node for this control (one per control, reused)."""
        if name not in self.ctl_nodes:
            g = self.node("/Script/ControlRig.RigUnit_GetControlFloat", x, y)
            self.pin(g + ".Control", name)
            self.ctl_nodes[name] = g
        return self.ctl_nodes[name] + ".FloatValue"

    def math(self, op, a, b, x, y):
        n = self.node("/Script/RigVM.RigVMFunction_MathFloat" + op, x, y)
        for p, v in (("A", a), ("B", b)):
            (self.link(v, n + "." + p) if isinstance(v, str) else self.pin(n + "." + p, v))
        return n + ".Result"


def _null(hc, name, parent=None):
    return hc.add_null(name, parent or unreal.RigElementKey(), unreal.Transform(), False)


def build(profile_path):
    prof = json.load(open(profile_path))
    path = prof["rig"]
    mesh = unreal.load_asset(prof["mesh"])
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        # rebuild IN PLACE: deleting the asset would orphan every Control Rig track that uses it
        rig = unreal.load_asset(path)
        rig.set_auto_vm_recompile(False)
        c = rig.get_controller_by_name("RigVMModel")
        c.remove_nodes_by_name([n.get_name() for n in c.get_graph().get_nodes()], False)
        h = rig.get_hierarchy()
        for k in h.get_all_keys():
            if k.type in (unreal.RigElementType.CONTROL, unreal.RigElementType.NULL, unreal.RigElementType.BONE) and h.contains(k):
                rig.get_hierarchy_controller().remove_element(k)
    else:
        rig = unreal.ControlRigBlueprintFactory.create_new_control_rig_asset(path)
        rig.set_auto_vm_recompile(False)
    rig.set_preview_mesh(mesh)
    b = _B(rig)
    hc = b.hc
    # No bones by default (profile "import_bones": true to change): the board only reads/writes curves, and on a
    # LAYERED track the body pose passes through untouched.
    if prof.get("import_bones", False):
        hc.import_bones_from_skeletal_mesh(mesh, "None", True, False, True)
    hc.import_curves_from_skeletal_mesh(mesh, "None", False, False)
    have = {str(k.name).lower() for k in rig.get_hierarchy().get_all_keys() if k.type == unreal.RigElementType.CURVE}
    # ARKit input curves must exist in the hierarchy or the rig never sees them (a mask without ARKit-named morphs)
    for curve in list(prof["inputs"].values()) + [SCRATCH]:
        if curve.lower() not in have:
            hc.add_curve(curve, 0.0)

    inputs, pairs, groups = prof["inputs"], prof.get("pairs", []), prof.get("groups", {})
    outputs, exprs = prof["outputs"], prof.get("expressions", {})

    # ---- controls (grouped under nulls so the Anim Outliner reads as a board)
    g_root = _null(hc, "TuningBoard")
    b.control("IntensityAdd", g_root, 0.0, -1.0, 1.0)
    g_shape = _null(hc, "Shape", g_root)
    for ch in inputs:
        g = _null(hc, "Shape_" + ch, g_shape)
        for p, d, lo, hi in SHAPE:
            b.control("%s_%s" % (ch, p), g, d, lo, hi)
    g_link = _null(hc, "Link", g_root)
    for l, r in pairs:
        b.control("Link_%s" % l.rsplit("_", 1)[0], g_link, 0.0, 0.0, 1.0)
    g_map = _null(hc, "Map", g_root)
    for out, terms in outputs.items():
        for ch, w in terms.items():
            b.control("W_%s__%s" % (out, ch), g_map, 0.0, -2.0, 2.0)
    g_expr = _null(hc, "Expressions", g_root)
    for e, sides in exprs.items():
        for side in sides:
            b.control("Expr_%s_%s" % (e, side), g_expr, 0.0, 0.0, 1.0)
    # In_<ch>: a second input route, added to the curve. Key a face anim onto these (key_inputs_from_anim) when the
    # mask can't carry ARKit curves in its own pose (no skeleton-matching anim, e.g. a mask on a body mesh).
    g_in = _null(hc, "Inputs", g_root)
    for ch in inputs:
        b.control("In_" + ch, g_in, 0.0, 0.0, 1.0)

    # ---- graph
    begin = b.node("/Script/ControlRig.RigUnit_BeginExecution", -2000, 0)
    # empty Backwards Solve: lets the rig sit on a LAYERED Control Rig track, which passes the body pose through.
    b.node("/Script/ControlRig.RigUnit_InverseExecution", -2000, -300)
    raw = {}
    for i, (ch, curve) in enumerate(inputs.items()):
        g = b.node("/Script/ControlRig.RigUnit_GetCurveValue", -1900, i * 120)
        b.pin(g + ".Curve", curve)
        raw[ch] = b.math("Add", g + ".Value", b.get_ctl("In_" + ch, -1900, i * 120 + 60), -1750, i * 120)
    # prefetch: sum every raw input into a scratch curve first, so all reads happen before any write
    acc = None
    for i, ch in enumerate(inputs):
        acc = raw[ch] if acc is None else b.math("Add", acc, raw[ch], -1600, i * 120)
    pre = b.node("/Script/ControlRig.RigUnit_SetCurveValue", -1400, 0)
    b.pin(pre + ".Curve", SCRATCH)
    b.link(acc, pre + ".Value")
    b.link(begin + ".ExecutePin", pre + ".ExecutePin")
    last_exec = pre + ".ExecutePin"

    shaped = {}
    for i, ch in enumerate(inputs):
        y = i * 300
        ctl = lambda p: b.get_ctl("%s_%s" % (ch, p), -1200, y + 40 * SHAPE.index(next(s for s in SHAPE if s[0] == p)))
        # drift removal (high-pass): subtract Drift x a slow one-pole average of the input
        win = b.math("Add", DRIFT_SEC, ctl("DriftSecAdd"), -1150, y - 80)
        slow_blend = b.math("Div", 1.0, b.math("Mul", win, FPS, -1100, y - 80), -1050, y - 80)
        slow = b.node("/Script/RigVM.RigVMFunction_AccumulateFloatLerp", -1000, y - 80)
        b.link(raw[ch], slow + ".TargetValue")
        b.link(raw[ch], slow + ".InitialValue")
        b.link(slow_blend, slow + ".Blend")
        b.pin(slow + ".bIntegrateDeltaTime", False)
        hp = b.math("Sub", raw[ch], b.math("Mul", slow + ".Result", ctl("Drift"), -950, y - 80), -925, y - 80)
        rm = b.node("/Script/RigVM.RigVMFunction_MathFloatRemap", -900, y)
        b.link(hp, rm + ".Value")
        b.link(ctl("Threshold"), rm + ".SourceMinimum")
        b.link(b.math("Sub", 1.0, ctl("CeilingDrop"), -1050, y), rm + ".SourceMaximum")
        b.pin(rm + ".TargetMinimum", 0.0)
        b.pin(rm + ".TargetMaximum", 1.0)
        b.pin(rm + ".bClamp", True)
        v = b.math("Pow", rm + ".Result", b.math("Pow", 2.0, ctl("GammaLog2"), -800, y), -700, y)
        v = b.math("Mul", v, b.math("Add", 1.0, ctl("GainAdd"), -650, y), -550, y)
        v = b.math("Add", v, ctl("Offset"), -400, y)
        cl = b.node("/Script/RigVM.RigVMFunction_MathFloatClamp", -250, y)
        b.link(v, cl + ".Value")
        b.link(ctl("Floor"), cl + ".Minimum")
        b.link(b.math("Sub", 1.0, ctl("MaxDrop"), -350, y), cl + ".Maximum")
        shaped[ch] = cl + ".Result"

    linked = dict(shaped)
    for i, (l, r) in enumerate(pairs):
        y = 20000 + i * 200
        k = b.get_ctl("Link_%s" % l.rsplit("_", 1)[0], -200, y)
        avg = b.math("Mul", b.math("Add", shaped[l], shaped[r], -100, y), 0.5, 0, y)
        for ch in (l, r):
            lp = b.node("/Script/RigVM.RigVMFunction_MathFloatLerp", 150, y + (0 if ch == l else 80))
            b.link(shaped[ch], lp + ".A")
            b.link(avg, lp + ".B")
            b.link(k, lp + ".T")
            linked[ch] = lp + ".Result"

    final = {}
    for j, ch in enumerate(inputs):
        y = 24000 + j * 150
        blend = b.math("Sub", 1.0, b.get_ctl("%s_Smooth" % ch, 300, y), 400, y)
        ac = b.node("/Script/RigVM.RigVMFunction_AccumulateFloatLerp", 550, y)
        b.link(linked[ch], ac + ".TargetValue")
        b.link(linked[ch], ac + ".InitialValue")
        b.link(blend, ac + ".Blend")
        b.pin(ac + ".bIntegrateDeltaTime", False)
        final[ch] = ac + ".Result"

    # outputs: non-input names first, then names that are also inputs (all reads already prefetched anyway)
    input_curves = {c.lower() for c in inputs.values()}
    morphs = list(dict.fromkeys(list(outputs) + [m for s in exprs.values() for m in s.values()]))
    morphs.sort(key=lambda m: m.lower() in input_curves)
    inten = b.math("Add", 1.0, b.get_ctl("IntensityAdd", 800, -200), 850, -200)
    ramps = prof.get("ramps", {})

    def eased(src, lo, hi, x, y):
        # smoothstep of clamp((src - lo) / (hi - lo), 0, 1): eased 0 -> 1 between lo and hi
        rm = b.node("/Script/RigVM.RigVMFunction_MathFloatRemap", x, y)
        b.link(src, rm + ".Value")
        for p, val in (("SourceMinimum", lo), ("SourceMaximum", hi), ("TargetMinimum", 0.0), ("TargetMaximum", 1.0)):
            b.pin(rm + "." + p, float(val))
        b.pin(rm + ".bClamp", True)
        t = rm + ".Result"
        return b.math("Mul", b.math("Mul", t, t, x + 40, y), b.math("Sub", 3.0, b.math("Mul", t, 2.0, x + 40, y + 20), x + 60, y + 20), x + 80, y)

    def ramped(src, spec, x, y):
        # [a, b]: eased ramp 0 at a -> 1 at b. [a, b, c]: tent, up a->b, down b->c. Same-input tents/ramps that
        # share breakpoints sum to 1 (a crossfade between poses, never an add).
        if len(spec) == 2:
            return eased(src, spec[0], spec[1], x, y)
        up = eased(src, spec[0], spec[1], x, y)
        down = b.math("Sub", 1.0, eased(src, spec[1], spec[2], x, y + 40), x + 100, y + 40)
        return b.math("Min", up, down, x + 120, y)

    pre = {}
    for i, m in enumerate(morphs):
        y = i * 160
        v = None
        for ch, w0 in outputs.get(m, {}).items():
            w = b.math("Add", float(w0), b.get_ctl("W_%s__%s" % (m, ch), 900, y), 980, y)
            src = final[ch]
            if "%s__%s" % (m, ch) in ramps:
                src = ramped(src, ramps["%s__%s" % (m, ch)], 1000, y + 60)
            t = b.math("Mul", src, w, 1050, y)
            v = t if v is None else b.math("Add", v, t, 1200, y)
        if v is not None:
            v = b.math("Mul", v, inten, 1350, y)
        for e, sides in exprs.items():
            for side, morph in sides.items():
                if morph == m:
                    ec = b.get_ctl("Expr_%s_%s" % (e, side), 1400, y + 40)
                    v = ec if v is None else b.math("Add", v, ec, 1550, y)
        cl = b.node("/Script/RigVM.RigVMFunction_MathFloatClamp", 1700, y)
        b.link(v, cl + ".Value")
        b.pin(cl + ".Minimum", 0.0)
        b.pin(cl + ".Maximum", 1.0)
        pre[m] = cl + ".Result"
    # budgets: each group's morphs share one unit of weight in priority order (the first keeps its value, each later
    # one gets at most what is left), so poses that would stack (blink + squint, blink + mad) give way to the
    # dominant one instead of tearing the mesh, and a full blink still closes fully
    for gi, group in enumerate(prof.get("budgets", [])):
        members = [m for m in group if m in pre]
        if len(members) < 2:
            continue
        y = 30000 + gi * 200
        left = b.math("Sub", 1.0, pre[members[0]], 1750, y)
        for k, m in enumerate(members[1:]):
            pre[m] = b.math("Min", pre[m], left, 1800, y + 30 * k)
            left = b.math("Sub", left, pre[m], 1850, y + 30 * k)
    for i, m in enumerate(morphs):
        st = b.node("/Script/ControlRig.RigUnit_SetCurveValue", 1900, i * 160)
        b.pin(st + ".Curve", m)
        b.link(pre[m], st + ".Value")
        b.link(last_exec, st + ".ExecutePin")
        last_exec = st + ".ExecutePin"

    rig.set_auto_vm_recompile(True)
    rig.recompile_vm()
    unreal.BlueprintEditorLibrary.compile_blueprint(rig)
    unreal.EditorAssetLibrary.save_asset(path)
    n_ctl = len([k for k in rig.get_hierarchy().get_all_keys() if k.type == unreal.RigElementType.CONTROL])
    print("[tuning-board] %s: %d inputs, %d morphs, %d controls, %d nodes" % (path, len(inputs), len(morphs), n_ctl, b.n))
    return rig


def build_poses(profile_path, control_rig):
    """Control Rig Pose assets (Poses tool presets) from the profile's "poses_folder" + "poses" {name: {control: value}}.
    Each expression gets a pose with just its Expr_<name>_L/_R at 1; each "poses" entry stores every control it names
    (Tune_* entries also store the remaining shaping/map controls at their defaults, so pasting one is a full preset).
    `control_rig` = the live rig instance from Sequencer (ControlRigSequencerLibrary.get_control_rigs(seq))."""
    prof = json.load(open(profile_path))
    folder = prof["poses_folder"]
    h = control_rig.get_hierarchy()
    keys = {str(k.name): k for k in h.get_all_keys() if k.type == unreal.RigElementType.CONTROL}
    defaults = {n: h.get_control_value(keys[n], unreal.RigControlValueType.INITIAL) for n in keys}
    current = {n: h.get_control_value(keys[n]) for n in keys}
    specs = {"Expr_" + e: {"Expr_%s_%s" % (e, s): 1.0 for s in sides} for e, sides in prof.get("expressions", {}).items()}
    specs.update(prof.get("poses", {}))
    made = []
    for name, values in specs.items():
        if name.startswith("Tune_"):
            include = [n for n in keys if not n.startswith(("Expr_", "In_"))]
        else:
            include = list(values)
        for n in include:
            h.set_control_value(keys[n], defaults[n])
        for n, v in values.items():
            h.set_control_value(keys[n], unreal.RigHierarchy.make_control_value_from_float(float(v)))
        control_rig.clear_control_selection()
        for n in include:
            control_rig.select_control(n, True)
        path = "%s/%s" % (folder, name)
        pa = unreal.load_asset(path) if unreal.EditorAssetLibrary.does_asset_exist(path) else \
            unreal.AssetToolsHelpers.get_asset_tools().create_asset(name, folder, unreal.ControlRigPoseAsset, None)
        pa.save_pose(control_rig, False)
        unreal.EditorAssetLibrary.save_asset(path)
        made.append((name, len(pa.get_control_names())))
    for n, v in current.items():
        h.set_control_value(keys[n], v)
    control_rig.clear_control_selection()
    print("[tuning-board] poses in %s: %s" % (folder, made))
    return made


def key_inputs_from_anim(profile_path, level_sequence, control_rig, anim, start_frame=0, anim_start_frame=0, frames=None):
    """Key a face anim's ARKit curves onto the board's In_<ch> controls in `level_sequence` (display frames).
    anim frame `anim_start_frame + i` lands on sequence frame `start_frame + i`; existing In_ keys in that range go.
    Writes the track's channels directly: ControlRigSequencerLibrary.set_local_control_rig_floats wrote no keys on
    5.8.3 (measured 2026-10-19), the single-key set_local_control_rig_float did."""
    prof = json.load(open(profile_path))
    entry = [x for x in unreal.ControlRigSequencerLibrary.get_control_rigs(level_sequence) if x.control_rig == control_rig][0]
    section = entry.track.get_sections()[0]
    chans = section.get_all_channels()
    tpf = int(round(level_sequence.get_tick_resolution().numerator / level_sequence.get_display_rate().numerator *
                    level_sequence.get_display_rate().denominator / level_sequence.get_tick_resolution().denominator))
    n_anim = unreal.AnimationLibrary.get_num_frames(anim)
    count = min(frames or n_anim, n_anim - anim_start_frame)
    lo, hi = start_frame * tpf, (start_frame + count) * tpf
    keyed = {}
    for ch, curve in prof["inputs"].items():
        times, vals = unreal.AnimationLibrary.get_float_keys(anim, curve)
        chan = next((c for c in chans if c.get_name().rsplit("_", 1)[0] == "In_" + ch), None)
        if not vals or chan is None:
            continue
        for k in list(chan.get_keys()):
            if lo <= k.get_time(unreal.MovieSceneTimeUnit.TICK_RESOLUTION).frame_number.value < hi:
                chan.remove_key(k)
        vals = list(vals)[anim_start_frame:anim_start_frame + count]
        for i, v in enumerate(vals):
            chan.add_key(unreal.FrameNumber(start_frame + i), float(v), 0.0, unreal.MovieSceneTimeUnit.DISPLAY_RATE,
                         unreal.MovieSceneKeyInterpolation.LINEAR)
        keyed[ch] = len(vals)
    print("[tuning-board] keyed In_ controls:", keyed)
    return keyed
