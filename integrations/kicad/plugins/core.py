"""GUI-independent fastroute <-> KiCad bridge.

Routing uses the Specctra file exchange that KiCad supports natively:
export the board as DSN, run `fastroute -de board.dsn -do board.ses`,
import the SES session back. Only the `pcbnew` Python module is needed, so
this works both inside the PCB editor and headless (see route_cli.py).
"""

import fnmatch
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import pcbnew

PLUGIN_DIR = Path(__file__).resolve().parent

# Lines like "   12.345 INFO  message" from fastroute's stderr.
_LOG_LINE = re.compile(r"^\s*\d+\.\d+\s+(\w+)\s+(.*)$")
# "Board has 12 pre-existing clearance violation(s) in the loaded design (12 unfixable)."
_PREEXISTING = re.compile(r"Board has (\d+) pre-existing clearance violation\(s\).*\((\d+) unfixable\)")
# "live viewer: http://127.0.0.1:7878" (fastroute --live).
_LIVE_URL = re.compile(r"live viewer: (http://\S+)")
# Router score reports; the last one seen is the final state of the board.
_SCORES = (
    re.compile(r"final score: ([\d.]+) \((\d+) unrouted and (\d+) violations?\)"),
    re.compile(
        r"router score: ([\d.]+), incomplete connections: (\d+), clearance violations: (\d+)"
    ),
)


def _exe_name():
    return "fastroute.exe" if os.name == "nt" else "fastroute"


def platform_tag():
    """Platform directory name used for bundled binaries, e.g. macos-arm64."""
    system = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(
        platform.system(), platform.system().lower()
    )
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine, machine
    )
    return f"{system}-{arch}"


def _make_runnable(path):
    """Bundled binaries may lose the executable bit when the package is
    unzipped, and macOS quarantines downloaded unsigned executables."""
    if os.name == "nt":
        return
    try:
        mode = path.stat().st_mode
        if not mode & 0o100:
            path.chmod(mode | 0o755)
    except OSError:
        pass
    if platform.system() == "Darwin":
        subprocess.run(
            ["xattr", "-d", "com.apple.quarantine", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def find_binary():
    """Locates the fastroute executable.

    Order: $FASTROUTE_BIN, the binary bundled with the plugin
    (bin/<platform>/fastroute), then PATH.
    """
    env = os.environ.get("FASTROUTE_BIN")
    if env and Path(env).is_file():
        return Path(env)
    for candidate in (
        PLUGIN_DIR / "bin" / platform_tag() / _exe_name(),
        PLUGIN_DIR / "bin" / _exe_name(),
    ):
        if candidate.is_file():
            _make_runnable(candidate)
            return candidate
    found = shutil.which("fastroute")
    return Path(found) if found else None


def has_board_outline(board):
    """True if the board has an outline on Edge.Cuts (KiCad's DSN export crashes without)."""
    try:
        for d in board.GetDrawings():
            if d.GetLayer() == pcbnew.Edge_Cuts:
                return True
        for fp in board.GetFootprints():
            for g in fp.GraphicalItems():
                if g.GetLayer() == pcbnew.Edge_Cuts:
                    return True
    except Exception:
        return True  # cannot tell: let KiCad try
    return False


def export_dsn(board, path):
    """Writes the board as a Specctra DSN file. Returns True on success."""
    if not has_board_outline(board):
        return False
    try:
        ok = pcbnew.ExportSpecctraDSN(board, str(path))
    except TypeError:  # KiCad 6: operates on the board open in the editor
        ok = pcbnew.ExportSpecctraDSN(str(path))
    return bool(ok) and Path(path).is_file()


def import_ses(board, path, in_editor=False):
    """Loads a Specctra session into the board. Returns True on success.

    The session replaces all tracks and vias. Inside the PCB editor the
    frame-level import is used, which also updates the editor's state
    (selection, connectivity, ratsnest).
    """
    if in_editor:
        try:
            return bool(pcbnew.ImportSpecctraSES(str(path)))
        except TypeError:
            pass
    try:
        ok = pcbnew.ImportSpecctraSES(board, str(path))
    except TypeError:  # KiCad 6
        ok = pcbnew.ImportSpecctraSES(str(path))
    return bool(ok)


def kicad_unconnected_count(board):
    """KiCad's own count of open connections (its ratsnest), or None if the API lacks it."""
    try:
        board.BuildConnectivity()
        c = board.GetConnectivity()
        try:
            return int(c.GetUnconnectedCount(False))
        except TypeError:  # older API without the "visible only" argument
            return int(c.GetUnconnectedCount())
    except Exception:
        return None


def refill_zones(board):
    """Refills all copper zones so they clear the newly routed tracks."""
    zones = board.Zones()
    if len(zones) == 0:
        return
    filler = pcbnew.ZONE_FILLER(board)
    filler.Fill(zones)


def _dsn_quote(name):
    return '"' + name.replace('"', "") + '"'


def _convex_hull(points):
    """Andrew's monotone chain; returns the hull counter-clockwise."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _text_glyph_hulls(item):
    """Convex hulls (in nm) of the stroked glyphs of a copper text."""
    polys = pcbnew.SHAPE_POLY_SET()
    try:
        item.TransformTextToPolySet(polys, 0, pcbnew.FromMM(0.005), pcbnew.ERROR_INSIDE)
    except Exception:
        box = item.GetBoundingBox()
        return [[(box.GetX(), box.GetY()), (box.GetRight(), box.GetY()),
                 (box.GetRight(), box.GetBottom()), (box.GetX(), box.GetBottom())]]
    hulls = []
    for i in range(polys.OutlineCount()):
        outline = polys.Outline(i)
        pts = [(outline.CPoint(k).x, outline.CPoint(k).y) for k in range(outline.PointCount())]
        hull = _convex_hull(pts)
        if len(hull) >= 3:
            hulls.append(hull)
    return hulls


def add_copper_text_keepouts(board, dsn_path):
    """Adds keepouts for texts on copper layers, which KiCad's DSN export omits.

    Each stroked glyph becomes a convex polygon keepout, so traces may pass
    close to the text but not through it. Coordinates follow the export:
    micrometres with the y axis flipped. Returns the number of keepouts added.
    """
    keepouts = []
    for item in board.GetDrawings():
        if item.GetClass() not in ("PCB_TEXT", "PCB_TEXTBOX"):
            continue
        layers = [l for l in item.GetLayerSet().Seq() if pcbnew.IsCopperLayer(l)]
        if not layers:
            continue
        hulls = _text_glyph_hulls(item)
        for layer in layers:
            name = _dsn_quote(board.GetLayerName(layer))
            for hull in hulls:
                coords = " ".join(f"{x / 1000.0:.3f} {-y / 1000.0:.3f}" for x, y in hull)
                keepouts.append(f'    (keepout "" (polygon {name} 0 {coords}))\n')
    if not keepouts:
        return 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    # Keepouts may only use layers defined before them: insert after the
    # layer definitions, i.e. in front of the boundary.
    at = text.find("(boundary")
    if at < 0:
        return 0
    at = text.rfind("\n", 0, at) + 1
    Path(dsn_path).write_text(text[:at] + "".join(keepouts) + text[at:], encoding="utf-8")
    return len(keepouts)


def _scope_end(text, start):
    """Index just past the S-expression starting with '(' at `start`."""
    depth, k, quoted = 0, start, False
    while k < len(text):
        c = text[k]
        if c == '"':
            quoted = not quoted
        elif not quoted and c == "(":
            depth += 1
        elif not quoted and c == ")":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    return len(text)


def strip_unlocked_wiring(dsn_path):
    """Removes unlocked wires and vias from the DSN `(wiring ...)` scope.

    Locked tracks are exported with `(type fix)` (or `protect`) and kept. The
    router then routes from scratch, and KiCad's session import replaces all
    tracks and vias with the result, so nothing has to be deleted on the board.
    Returns the number of removed entries.
    """
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    w = text.find("(wiring")
    if w < 0:
        return 0
    end = _scope_end(text, w)
    body_start = w + len("(wiring")
    out, i, removed = [text[:body_start]], body_start, 0
    while True:
        j = text.find("(", i, end - 1)
        if j < 0:
            out.append(text[i:end])
            break
        k = _scope_end(text, j)
        entry = text[j:k]
        keep = not entry.startswith(("(wire", "(via")) or "(type fix)" in entry or "(type protect)" in entry
        if keep:
            out.append(text[i:k])
        else:
            removed += 1
        i = k
    out.append(text[end:])
    Path(dsn_path).write_text("".join(out), encoding="utf-8")
    return removed


def _polygon_area(coords):
    pts = list(zip(coords[0::2], coords[1::2]))
    return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]))) / 2.0


def _numbers_after(text, pattern):
    """Numbers following a regex match (the coordinate list of a shape)."""
    m = re.search(pattern, text)
    if not m:
        return []
    rest = text[m.end():]
    end = rest.find(")")
    return [float(v) for v in rest[: end if end >= 0 else len(rest)].split()]


# A power-type layer counts as a real plane layer if one plane covers at
# least this fraction of the board.
PLANE_LAYER_MIN_COVERAGE = 0.5


def _outline_key(points):
    """Order-independent key of polygon corners in DSN micrometres."""
    return frozenset((round(x), round(y)) for x, y in points)


_DRU_RULE = re.compile(r"\(rule\s+\"((?:[^\"\\]|\\.)*)\"(.*?)(?=\(rule\s+\"|\Z)", re.S)
_DRU_TERM = re.compile(r"([AB])\.NetClass\s*(==|!=)\s*'([^']*)'")
_DRU_TYPE_TERM = re.compile(r"([AB])\.Type\s*(==|!=)\s*'([^']*)'")

# Names of the .kicad_dru rules the translators below carried into the DSN or the fastroute
# options (reset by Router.prepare); dru_warnings() reports the other routing rules.
_HANDLED_RULES = set()
# clearance rules applied without their A.Type/B.Type terms (to all item types)
_TYPE_DROPPED_RULES = set()


def add_dru_class_clearances(board, dsn_path):
    """Carries simple net-class clearance rules of the board's .kicad_dru into the DSN.

    KiCad's DSN export has one clearance per net class; custom rules are lost.
    Rules whose condition only compares net classes (A.NetClass == 'X' combined
    with B.NetClass == / != 'Y' terms, joined by &&) and whose constraint is a
    minimum clearance become Specctra class_class clearances. Returns the rules
    that were carried over (name, pairs).
    """
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    classes = re.findall(r"\(class\s+\"?([^\s\"()]+)", text)
    dsn_name = {c: c for c in classes}
    dsn_name["Default"] = "kicad_default" if "kicad_default" in classes else "Default"
    unit_um = 1.0
    m = re.search(r"\(resolution\s+(\w+)", text)
    if m and m.group(1) == "mm":
        unit_um = 1000.0
    pairs = {}  # (class a, class b) -> clearance in DSN units
    # KiCad uses the larger clearance of two net classes; Freerouting fills its clearance
    # matrix class by class, so the class read last wins for a pair (e.g. a 0.2 mm via next
    # to a 0.15 mm track). Every pair of classes with different clearances gets its maximum.
    own = {}
    for m in re.finditer(r"\(class\s+\"?([^\s\"()]+)", text):
        scope = text[m.start():_scope_end(text, m.start())]
        c = re.search(r"\(rule\b[^()]*(?:\([^()]*\)[^()]*)*?\(clearance\s+([\d.]+)\)", scope)
        if c:
            own.setdefault(m.group(1), float(c.group(1)))
    names = sorted(own)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if own[a] != own[b]:
                pairs[tuple(sorted((a, b)))] = max(own[a], own[b])
    carried = []
    for name, body in _DRU_RULE.findall(rules_text):
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        cons = re.search(r"\(constraint\s+clearance\s+\(min\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        if not cond or not cons:
            continue
        terms = [t.strip() for t in cond.group(1).split("&&")]
        # A.Type / B.Type terms are dropped: the clearance then applies to all item types,
        # which is at least as strict as the rule
        type_terms = [t for t in terms if _DRU_TYPE_TERM.fullmatch(t)]
        terms = [t for t in terms if not _DRU_TYPE_TERM.fullmatch(t)]
        parsed = [_DRU_TERM.fullmatch(t) for t in terms]
        if not terms or not all(parsed):
            continue
        a_eq = [p.group(3) for p in parsed if p.group(1) == "A" and p.group(2) == "=="]
        if len(a_eq) != 1 or any(p.group(1) == "A" and p.group(2) == "!=" for p in parsed):
            continue
        b_eq = [p.group(3) for p in parsed if p.group(1) == "B" and p.group(2) == "=="]
        b_ne = {p.group(3) for p in parsed if p.group(1) == "B" and p.group(2) == "!="}
        value, unit = float(cons.group(1)), cons.group(2) or "mm"
        um = value * {"mm": 1000.0, "mil": 25.4, "um": 1.0}[unit]
        a = dsn_name.get(a_eq[0])
        others = [dsn_name.get(b) for b in b_eq] if b_eq else [c for c in classes if c not in {dsn_name.get(x) for x in b_ne}]
        if a is None:
            continue
        done = []
        for b in others:
            if b is None:
                continue
            key = tuple(sorted((a, b)))
            clearance = um / unit_um
            if clearance > pairs.get(key, 0.0):
                pairs[key] = clearance
            done.append(b)
        if done:
            carried.append((name, done))
            _HANDLED_RULES.add(name)
            if type_terms:
                _TYPE_DROPPED_RULES.add(name)
    if not pairs:
        return carried
    start = text.find("(network")
    if start < 0:
        return []
    end = _scope_end(text, start)
    block = "".join(
        f"    (class_class (classes {a} {b}) (rule (clearance {c:g})))\n" for (a, b), c in sorted(pairs.items())
    )
    text = text[: end - 1] + block + "  " + text[end - 1 :]
    Path(dsn_path).write_text(text, encoding="utf-8")
    return carried


_DRU_NET_TERM = re.compile(r"A\.(NetClass|NetName)\s*==\s*'([^']*)'")
_DRU_DIFF_TERM = re.compile(r"A\.inDiffPair\('([^']*)'\)")


def _pair_base(name):
    """KiCad's differential pair naming: (base, '+' or '-') for names ending in +/- or P/N."""
    if len(name) > 1 and name[-1] in "+P":
        return name[:-1], "+"
    if len(name) > 1 and name[-1] in "-N":
        return name[:-1], "-"
    return None, None


def _dru_matches(cond, name, cls):
    """True/False if the net matches a .kicad_dru condition; None if the condition uses
    anything but A.NetClass == '...', A.NetName == '...' and A.inDiffPair('...') joined by
    && or ||."""
    for alt in cond.split("||"):
        terms = [t.strip().strip("()") for t in alt.split("&&")]
        ok = True
        for t in terms:
            m = _DRU_NET_TERM.fullmatch(t)
            d = _DRU_DIFF_TERM.fullmatch(t + ")" if t.startswith("A.inDiffPair(") and not t.endswith(")") else t)
            if m:
                key, val = m.groups()
                ok = ok and (cls == val if key == "NetClass" else fnmatch.fnmatchcase(name, val))
            elif d:
                base, _ = _pair_base(name)
                ok = ok and base is not None and fnmatch.fnmatchcase(base, d.group(1))
            else:
                return None  # unsupported condition
        if ok:
            return True
    return False


def _net_class_name(net):
    for getter in ("GetNetClassName", "GetNetClassSlow"):
        try:
            v = getattr(net, getter)()
            return v if isinstance(v, str) else v.GetName()
        except Exception:
            continue
    return ""


def write_tune_file(board, path):
    """Writes a fastroute --tune file from the length rules of the board's .kicad_dru.

    `(constraint skew (max X))` makes the matching nets one group (matched to the longest
    net, X allowed); with `(within_diff_pairs)` each differential pair is its own group;
    `(constraint length (min A) ...)` brings every matching net to at least A.
    Conditions: A.NetClass == 'X' and A.NetName == 'pattern' (* = any text), joined by &&
    or ||. Returns the number of groups (0: no file written).
    """
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return 0
    nets = {}
    try:
        for name, net in board.GetNetsByName().items():
            name = str(name)
            if name:
                nets[name] = _net_class_name(net)
    except Exception:
        return 0

    def mm(value, unit):
        return float(value) * {"mm": 1.0, "mil": 0.0254, "um": 0.001}[unit or "mm"]

    groups = []
    for rule_name, body in _DRU_RULE.findall(rules_text):
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        skew = re.search(r"\(constraint\s+skew\s+\(max\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        length = re.search(r"\(constraint\s+length\s+\(min\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        if not cond or not (skew or length):
            continue
        members = []
        for name, cls in sorted(nets.items()):
            r = _dru_matches(cond.group(1), name, cls)
            if r is None:
                members = []
                break
            if r:
                members.append(name)
        if not members:
            continue
        tag = re.sub(r"\W+", "_", rule_name).strip("_") or "rule"
        _HANDLED_RULES.add(rule_name)
        if skew and re.search(r"\(within_diff_pairs\)", body):
            # KiCad: `(within_diff_pairs)` limits the skew inside each pair; without it the
            # skew is between all matching nets
            pairs = {}
            for name in members:
                base, _ = _pair_base(name)
                pairs.setdefault(base, []).append(name)
            for base, pair_nets in sorted(pairs.items()):
                if len(pair_nets) == 2:
                    ptag = tag + "_" + (re.sub(r"\W+", "_", base).strip("_") or "pair")
                    groups.append((ptag, f"tolerance={mm(*skew.groups()):g}", sorted(pair_nets)))
        elif skew:
            groups.append((tag, f"tolerance={mm(*skew.groups()):g}", members))
        if length:
            groups.append((tag + "_min", f"tolerance=0 target={mm(*length.groups()):g}", members))
    if not groups:
        return 0
    lines = []
    for tag, opts, members in groups:
        lines.append(f"group {tag} {opts}")
        lines.extend(f"  {n}" for n in members)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(groups)


def _board_layer_name(board, layer):
    """The board's own name of a layer given by its canonical name ("In1.Cu")."""
    try:
        lid = board.GetLayerID(layer)
        if lid >= 0:
            return board.GetLayerName(lid)
    except Exception:
        pass
    return layer


def layer_heights_mm(board):
    """Height of each copper layer from the top of the board (stackup), for via lengths in
    length matching; [] if the stackup cannot be read."""
    try:
        import impedance

        layers, _defined = impedance.read_stackup(Path(board.GetFileName()))
    except Exception:
        return []
    heights, z = [], 0.0
    for layer in layers:
        if layer.kind == "copper":
            heights.append(z)
        z += layer.thickness
    return heights


def write_pairs_file(board, path):
    """Writes a fastroute --pairs file from the diff_pair_gap rules of the board's .kicad_dru.

    Every rule with `(constraint diff_pair_gap ...)` makes the matching nets differential
    pairs, paired by KiCad's naming (NAME+/NAME-, NAMEP/NAMEN), with the rule's opt gap
    (min if there is no opt), for one layer if the rule has `(layer "...")`. Returns the
    number of pairs (0: no file written).
    """
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
        nets = {str(n): _net_class_name(net) for n, net in board.GetNetsByName().items() if str(n)}
    except Exception:
        return 0
    pairs = {}  # base -> {"+": name, "-": name, "gap": mm, "layers": {layer: mm}}
    for rule_name, body in _DRU_RULE.findall(rules_text):
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        gap = re.search(r"\(constraint\s+diff_pair_gap\b([^\n]*)", body)
        if not cond or not gap:
            continue
        value = re.search(r"\(opt\s+([\d.]+)\s*(mm|mil|um)?\)", gap.group(1)) or re.search(
            r"\(min\s+([\d.]+)\s*(mm|mil|um)?\)", gap.group(1)
        )
        mm = float(value.group(1)) * {"mm": 1.0, "mil": 0.0254, "um": 0.001}[value.group(2) or "mm"] if value else None
        layer = re.search(r"\(layer\s+\"?([^\"\s)]+)\"?\)", body)
        for name, cls in nets.items():
            base, pol = _pair_base(name)
            if base is None or not _dru_matches(cond.group(1), name, cls):
                continue
            _HANDLED_RULES.add(rule_name)
            entry = pairs.setdefault(base, {"gap": None, "layers": {}})
            entry[pol] = name
            if mm is not None:
                if layer:
                    entry["layers"][_board_layer_name(board, layer.group(1))] = mm
                else:
                    entry["gap"] = mm
    lines = []
    for base, e in sorted(pairs.items()):
        if "+" not in e or "-" not in e:
            continue
        opts = ([f"gap={e['gap']:g}"] if e["gap"] is not None else []) + [f"gap@{l}={g:g}" for l, g in sorted(e["layers"].items())]
        lines.append(" ".join(["pair", e["+"], e["-"]] + opts))
    if not lines:
        return 0
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


# constraints that matter for routing (the others, e.g. silk or courtyard, are KiCad's alone)
_ROUTING_CONSTRAINTS = {
    "clearance", "track_width", "hole_clearance", "edge_clearance", "length", "skew",
    "diff_pair_gap", "diff_pair_uncoupled", "via_diameter", "disallow", "hole_to_hole",
    "physical_clearance", "physical_hole_clearance", "connection_width",
}
_UNTRANSLATABLE_TERMS = (
    ("insideArea", "insideArea()"), ("intersectsArea", "intersectsArea()"), ("enclosedByArea", "enclosedByArea()"),
    ("memberOfFootprint", "memberOfFootprint()"), ("memberOfGroup", "memberOfGroup()"), (".Type", "A.Type/B.Type"),
    ("Hole_Size", "Hole_Size"), ("Pad_Type", "Pad_Type"), (".Layer", "Layer"), ("isPlated", "isPlated()"),
)


def dru_warnings(board, layer_widths=()):
    """One line per routing rule of the board's .kicad_dru that fastroute does not apply
    (completely or in part), with the reason. Call after the translators."""
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    width_keys = {(c, l) for c, l, _ in layer_widths}
    out = []
    for name, body in _DRU_RULE.findall(rules_text):
        kinds = re.findall(r"\(constraint\s+(\w+)", body)
        relevant = [k for k in kinds if k in _ROUTING_CONSTRAINTS]
        if not relevant:
            continue
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        cond_text = cond.group(1) if cond else ""
        layer = re.search(r"\(layer\s+\"?([^\"\s)]+)\"?\)", body)
        handled = name in _HANDLED_RULES
        if not handled and "track_width" in relevant and layer:
            cls = re.fullmatch(r"\s*A\.NetClass\s*==\s*'([^']*)'\s*", cond_text)
            handled = bool(cls) and (cls.group(1), layer.group(1)) in width_keys
        if handled:
            if name in _PAD_PAIR_RULES:
                out.append(f"rule '{name}': applies between pads only (fixed copper), nothing to route; KiCad's DRC checks it")
            if name in _PAD_RULES_STRICTER:
                out.append(f"rule '{name}': applied to the matching pads, but not below their net class clearance (stricter)")
            if name in _TYPE_DROPPED_RULES:
                out.append(f"rule '{name}': applied to all item types (its A.Type/B.Type terms cannot be translated; this is stricter)")
            if "length" in relevant and re.search(r"\(constraint\s+length\s+[^\n]*\(max\s", body):
                out.append(f"rule '{name}': the maximum length is not enforced (only the minimum by meanders); check it in KiCad's DRC")
            continue
        terms = [label for key, label in _UNTRANSLATABLE_TERMS if key in cond_text]
        if "length" in relevant and not re.search(r"\(min\s", body):
            reason = "a maximum length is not enforced by the router"
        elif terms:
            reason = "its condition uses " + ", ".join(terms)
        elif set(relevant) <= {"hole_clearance", "edge_clearance", "hole_to_hole", "via_diameter", "disallow", "connection_width", "physical_clearance", "physical_hole_clearance", "diff_pair_uncoupled"}:
            reason = "the constraint (" + ", ".join(relevant) + ") is not supported"
        elif not re.search(r"[!=]=|insideArea|memberOf", cond_text) or re.fullmatch(r"\s*A\.(NetClass|NetName)\s*==\s*'[^']*'\s*", cond_text):
            reason = "the constraint (" + ", ".join(relevant) + ") is not supported in this form"
        else:
            reason = "its condition cannot be translated"
        out.append(f"rule '{name}' ({', '.join(relevant)}) is NOT applied: {reason}")
    return out


class _PadExpr:
    """Evaluates a .kicad_dru condition for one pad (as item A): A.Type == 'Pad',
    A.Hole_Size_X/Y compared with a length, A.memberOfFootprint('X1?'), A.NetClass /
    A.NetName == / != 'pattern', joined by &&, ||, ! and parentheses. `ok` is False if the
    condition uses anything else."""

    _TOKEN = re.compile(r"\s*(\(|\)|&&|\|\||!(?!=)|A\.[A-Za-z_]+(?:\('[^']*'\))?\s*(?:==|!=|>=|<=|>|<)\s*(?:'[^']*'|[\d.]+\s*(?:mm|mil|um)?)|A\.memberOfFootprint\('[^']*'\))")

    def __init__(self, text):
        self.tokens, pos, self.ok = [], 0, True
        text = text.strip()
        while pos < len(text):
            m = self._TOKEN.match(text, pos)
            if not m:
                self.ok = False
                return
            self.tokens.append(m.group(1))
            pos = m.end()

    def __call__(self, pad):
        self.i, self.pad = 0, pad
        try:
            v = self._or()
        except Exception:
            return None
        return v if self.i == len(self.tokens) else None

    def _peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _or(self):
        v = self._and()
        while self._peek() == "||":
            self.i += 1
            v = self._and() or v
        return v

    def _and(self):
        v = self._not()
        while self._peek() == "&&":
            self.i += 1
            v = self._not() and v
        return v

    def _not(self):
        if self._peek() == "!":
            self.i += 1
            return not self._not()
        if self._peek() == "(":
            self.i += 1
            v = self._or()
            if self._peek() != ")":
                raise ValueError("missing )")
            self.i += 1
            return v
        tok = self.tokens[self.i]
        self.i += 1
        return self._term(tok)

    def _term(self, tok):
        pad = self.pad
        m = re.fullmatch(r"A\.memberOfFootprint\('([^']*)'\)", tok)
        if m:
            fp = pad.GetParentFootprint()
            return bool(fp) and fnmatch.fnmatchcase(fp.GetReference(), m.group(1))
        m = re.fullmatch(r"A\.([A-Za-z_]+)\s*(==|!=|>=|<=|>|<)\s*(?:'([^']*)'|([\d.]+)\s*(mm|mil|um)?)", tok)
        if not m:
            raise ValueError(tok)
        field, op, text, number, unit = m.groups()
        if field in ("Type", "NetClass", "NetName"):
            if field == "Type":
                value = "Pad"
            elif field == "NetClass":
                value = _net_class_name(pad.GetNet()) if pad.GetNet() else ""
            else:
                value = pad.GetNetname()
            hit = fnmatch.fnmatchcase(value, text if text is not None else "")
            return hit if op == "==" else not hit if op == "!=" else _raise(tok)
        if field in ("Hole_Size_X", "Hole_Size_Y") and number is not None:
            size = pad.GetDrillSize()
            have = (size.x if field.endswith("X") else size.y) / 1e6
            want = float(number) * {"mm": 1.0, "mil": 0.0254, "um": 0.001}[unit or "mm"]
            return {"==": have == want, "!=": have != want, ">": have > want, "<": have < want, ">=": have >= want, "<=": have <= want}[op]
        raise ValueError(tok)


def _raise(tok):
    raise ValueError(tok)


def lock_existing_tracks(board):
    """Locks the unlocked tracks and vias for one routing run. Returns their ids.

    KiCad exports locked tracks as fixed wiring, which the router neither moves nor rips up,
    and its session import keeps them. Without it unlocked existing tracks may be moved,
    shortened or rerouted while the router optimizes."""
    ids = set()
    for t in board.GetTracks():
        if not t.IsLocked():
            t.SetLocked(True)
            ids.add(t.m_Uuid.AsString())
    return ids


def via_diameter(via):
    """The via's pad diameter. KiCad 9+ asks for the layer (the bare call asserts in KiCad 10 and
    stops the process); older versions take no argument."""
    try:
        return via.GetWidth(pcbnew.F_Cu)
    except TypeError:
        return via.GetWidth()


def stitching_vias(board):
    """The vias that no track touches: zone stitching / thermal vias (a via that only joins the
    copper zones of its net on two layers). Returns the vias, in board order."""
    ends = set()
    for t in board.GetTracks():
        if t.GetClass() in ("PCB_TRACK", "PCB_ARC"):
            ends.add((t.GetStart().x, t.GetStart().y))
            ends.add((t.GetEnd().x, t.GetEnd().y))
    out = []
    for v in board.GetTracks():
        if v.GetClass() != "PCB_VIA" or v.GetNetCode() <= 0:
            continue
        c = v.GetPosition()
        r = via_diameter(v) // 2
        if any(abs(x - c.x) <= r and abs(y - c.y) <= r for x, y in ends):
            continue
        out.append(v)
    return out


def lock_stitching_vias(board):
    """Locks the unlocked stitching vias for one routing run and returns their ids.

    To the router a lone via is a dangling tail: Freerouting removes unconnected vias after
    every pass, and with "remove existing tracks" they are stripped from the export like any
    other wiring. Locked vias are exported as fixed wiring and survive both."""
    ids = set()
    for v in stitching_vias(board):
        if not v.IsLocked():
            v.SetLocked(True)
            ids.add(v.m_Uuid.AsString())
    return ids


def unlock_tracks(board, ids):
    """Undoes `lock_existing_tracks` / `lock_stitching_vias`."""
    if not ids:
        return
    for t in board.GetTracks():
        if t.m_Uuid.AsString() in ids:
            t.SetLocked(False)


_KEEPOUT_CIRCLE_MARGIN_UM = 50.0


def add_hole_clearance_keepouts(board, dsn_path, ignored_classes=()):
    """Carries `hole_clearance` rules of the .kicad_dru into the DSN as keepout circles
    around the matching pad holes (hole radius + clearance) on all copper layers.

    A keepout also blocks the pad's own net, so only holes without a net or with a net of an
    ignored class (routed by hand or a script) are handled; the others stay in the warnings.
    Returns the number of holes."""
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return 0
    copper = [_dsn_quote(board.GetLayerName(l)) for l in board.GetEnabledLayers().CuStack()]
    keepouts, holes = [], 0
    for name, body in _DRU_RULE.findall(rules_text):
        cons = re.search(r"\(constraint\s+hole_clearance\s+\(min\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        if not cons or not cond:
            continue
        expr = _PadExpr(cond.group(1))
        if not expr.ok:
            continue
        clearance_mm = float(cons.group(1)) * {"mm": 1.0, "mil": 0.0254, "um": 0.001}[cons.group(2) or "mm"]
        matched, usable = [], True
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if pad.GetDrillSize().x <= 0:
                    continue
                r = expr(pad)
                if r is None:
                    usable = False
                    break
                if r:
                    matched.append(pad)
            if not usable:
                break
        if not usable or not matched:
            continue
        if any(p.GetNetname() and _net_class_name(p.GetNet()) not in ignored_classes for p in matched):
            continue
        for pad in matched:
            pos = pad.GetPosition()
            # + margin: the router approximates the circle by a polygon inside it, KiCad measures exactly
            d_um = (max(pad.GetDrillSize().x, pad.GetDrillSize().y) / 1000.0) + 2 * clearance_mm * 1000.0 + 2 * _KEEPOUT_CIRCLE_MARGIN_UM
            for layer in copper:
                keepouts.append(f'    (keepout "" (circle {layer} {d_um:.3f} {pos.x / 1000.0:.3f} {-pos.y / 1000.0:.3f}))\n')
            holes += 1
        _HANDLED_RULES.add(name)
    if not keepouts:
        return 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    at = text.find("(boundary")
    if at < 0:
        return 0
    at = text.rfind("\n", 0, at) + 1
    Path(dsn_path).write_text(text[:at] + "".join(keepouts) + text[at:], encoding="utf-8")
    return holes


_PAD_PAIR_RULES = set()  # clearance rules between pads only (fixed copper): nothing to route
_PAD_RULES_STRICTER = set()  # pad clearance rules applied at least as strict as the net class


def _dsn_image_pins(text):
    """{image name: [(pin id, x, y)]} of the DSN library (DSN units, y up)."""
    images = {}
    start = text.find("(library")
    if start < 0:
        return images
    end = _scope_end(text, start)
    for m in re.finditer(r"\(image\s+(\"(?:[^\"\\]|\\.)*\"|[^\s()]+)", text[start:end]):
        at = start + m.start()
        scope = text[at:_scope_end(text, at)]
        pins = []
        for p in re.finditer(r"\(pin\s+(?:\"[^\"]*\"|[^\s()]+)\s*(?:\(rotate\s+[-\d.]+\)\s*)?(\"[^\"]*\"|[^\s()]+)\s+([-\d.]+)\s+([-\d.]+)", scope):
            pins.append((p.group(1).strip('"'), float(p.group(2)), float(p.group(3))))
        images[m.group(1).strip('"')] = pins
    return images


def _dsn_pin_ids(fp, pins, unit_um):
    """{pad index: DSN pin id} for the pads of a footprint, given the pins of its DSN image.

    Pads with a unique number are matched by name. Pads without a number (KiCad exports
    them as @1, @2, ...) or with a repeated number are matched by position; the mapping of
    board to image coordinates (rotation direction, mirroring of back-side footprints) is
    calibrated on the named pads."""
    by_id = {pid: (x, y) for pid, x, y in pins}
    pads = list(fp.Pads())
    numbers = [p.GetNumber() for p in pads]
    origin = fp.GetPosition()
    angle = math.radians(fp.GetOrientationDegrees())

    def local(pad, variant):
        rot, sx, sy = variant
        dx = (pad.GetPosition().x - origin.x) / 1000.0 / unit_um
        dy = (pad.GetPosition().y - origin.y) / 1000.0 / unit_um
        a = rot * angle
        lx = dx * math.cos(a) - dy * math.sin(a)
        ly = dx * math.sin(a) + dy * math.cos(a)
        return sx * lx, sy * ly

    def unique(n):
        return n and numbers.count(n) == 1 and n in by_id

    named = [p for p in pads if unique(p.GetNumber())]
    variants = [(r, sx, sy) for r in (1, -1) for sx in (1, -1) for sy in (1, -1)]
    best = min(variants, key=lambda v: sum(math.dist(local(p, v), by_id[p.GetNumber()]) for p in named)) if named else (1, 1, -1)
    result = {}
    for i, pad in enumerate(pads):
        if unique(pad.GetNumber()):
            result[i] = pad.GetNumber()
            continue
        pos = local(pad, best)
        near = min(pins, key=lambda q: math.dist(pos, (q[1], q[2])), default=None)
        if near and math.dist(pos, (near[1], near[2])) < 50.0 / unit_um:
            result[i] = near[0]
    return result


def add_dru_pad_clearances(board, dsn_path):
    """Carries `clearance` rules of the .kicad_dru that select pads into the DSN.

    The condition is evaluated for each pad as item A (A.Type == 'Pad', memberOfFootprint(),
    A.NetClass/A.NetName, A.Hole_Size_X/Y, see _PadExpr) and may not test item B, so the
    clearance applies between the matching pads and everything else, as in KiCad. Each rule
    becomes an empty Specctra net class with that clearance plus class_class rules against
    every other class (at least the class's own clearance), and the matching pins get it as
    their clearance class in the placement scope (a later rule wins, as in KiCad). A rule
    whose items are both pads (A.Type == 'Pad' && B.Type == 'Pad') only concerns fixed copper;
    it is reported, not translated. Returns the number of pins that got a clearance class."""
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    unit_um = 1000.0 if re.search(r"\(resolution\s+mm\b", text) else 1.0
    own = {}
    for m in re.finditer(r"\(class\s+\"?([^\s\"()]+)", text):
        scope = text[m.start():_scope_end(text, m.start())]
        c = re.search(r"\(rule\b[^()]*(?:\([^()]*\)[^()]*)*?\(clearance\s+([\d.]+)\)", scope)
        if c:
            own.setdefault(m.group(1), float(c.group(1)))
    assign, classes = {}, []
    for name, body in _DRU_RULE.findall(rules_text):
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        cons = re.search(r"\(constraint\s+clearance\s+\(min\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        if not cond or not cons:
            continue
        cond_text = cond.group(1)
        if re.search(r"\bB\.", cond_text):
            if re.search(r"A\.Type\s*==\s*'Pad'", cond_text) and re.search(r"B\.Type\s*==\s*'Pad'", cond_text):
                _PAD_PAIR_RULES.add(name)
                _HANDLED_RULES.add(name)
            continue
        if "memberOfFootprint" not in cond_text and not re.search(r"A\.Type\s*==\s*'Pad'", cond_text):
            continue  # net class / net name rules: add_dru_class_clearances
        expr = _PadExpr(cond_text)
        if not expr.ok:
            continue
        value = float(cons.group(1)) * {"mm": 1000.0, "mil": 25.4, "um": 1.0}[cons.group(2) or "mm"] / unit_um
        matched, usable = [], True
        for fp in board.GetFootprints():
            for i, pad in enumerate(fp.Pads()):
                r = expr(pad)
                if r is None:
                    usable = False
                    break
                if r:
                    matched.append((fp.GetReference(), i))
            if not usable:
                break
        if not usable or not matched:
            continue
        cls = f"fr_pad_{len(classes) + 1}"
        classes.append((cls, value))
        for key in matched:
            assign[key] = cls
        _HANDLED_RULES.add(name)
        if any(value < c for c in own.values()):
            _PAD_RULES_STRICTER.add(name)
    if not assign:
        return 0
    images = _dsn_image_pins(text)
    footprints = {fp.GetReference(): fp for fp in board.GetFootprints()}
    per_fp = {}
    for (ref, i), cls in assign.items():
        per_fp.setdefault(ref, []).append((i, cls))
    start = text.find("(placement")
    if start < 0:
        return 0
    end = _scope_end(text, start)
    inserts, done = [], 0
    for ref, items in per_fp.items():
        m = re.compile(r"\(place\s+\"?" + re.escape(ref.replace('"', "")) + r"\"?\s").search(text, start, end)
        if not m:
            continue
        comp = text.rfind("(component", start, m.start())
        image = re.match(r"\(component\s+(\"(?:[^\"\\]|\\.)*\"|[^\s()]+)", text[comp:]).group(1).strip('"')
        ids = _dsn_pin_ids(footprints[ref], images.get(image, []), unit_um)
        found = [(ids[i], cls) for i, cls in items if i in ids]
        if found:
            pins = "".join(f" (pin {_dsn_quote(pid)} (clearance_class {cls}))" for pid, cls in found)
            inserts.append((_scope_end(text, m.start()) - 1, pins))
            done += len(found)
    for pos, pins in sorted(inserts, reverse=True):
        text = text[:pos] + pins + text[pos:]
    start = text.find("(network")
    if start < 0:
        return 0
    end = _scope_end(text, start)
    lines = []
    for cls, value in classes:
        lines.append(f"    (class {cls} (rule (clearance {value:g})))\n")
        for other, c in sorted(own.items()):
            lines.append(f"    (class_class (classes {cls} {other}) (rule (clearance {max(value, c):g})))\n")
    for i, (a, va) in enumerate(classes):
        for b, vb in classes[i + 1:]:
            lines.append(f"    (class_class (classes {a} {b}) (rule (clearance {max(va, vb):g})))\n")
    text = text[: end - 1] + "".join(lines) + "  " + text[end - 1 :]
    Path(dsn_path).write_text(text, encoding="utf-8")
    return done


def _insert_structure_keepouts(dsn_path, keepouts):
    """Inserts keepout lines into the DSN structure scope (before the boundary)."""
    if not keepouts:
        return False
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    at = text.find("(boundary")
    if at < 0:
        return False
    at = text.rfind("\n", 0, at) + 1
    Path(dsn_path).write_text(text[:at] + "".join(keepouts) + text[at:], encoding="utf-8")
    return True


def _polygon_keepouts(poly_set, layers):
    """DSN keepout polygons (um, y up) for the outlines of a SHAPE_POLY_SET on the given layers."""
    result = []
    for i in range(poly_set.OutlineCount()):
        chain = poly_set.COutline(i)
        pts = [chain.CPoint(j) for j in range(chain.PointCount())]
        if len(pts) < 3:
            continue
        coords = "  ".join(f"{p.x / 1000.0:.3f} {-p.y / 1000.0:.3f}" for p in pts)
        for layer in layers:
            result.append(f'    (keepout "" (polygon {layer} 0  {coords}))\n')
    return result


def add_cutout_edge_keepouts(board, dsn_path):
    """Applies the copper-to-edge clearance to cutouts inside the board outline.

    KiCad exports an inner Edge.Cuts contour as a keepout exactly on the edge, while fastroute's
    copper_to_edge_clearance only applies to the outer boundary. The holes of the board outline are
    added again, inflated by the clearance. Returns the number of cutouts."""
    import pcbnew

    clearance = copper_edge_clearance_nm(board)
    if clearance <= 0:
        return 0
    outlines = pcbnew.SHAPE_POLY_SET()
    try:
        if not board.GetBoardPolygonOutlines(outlines, False):
            return 0
    except Exception:
        return 0
    keepouts, count = [], 0
    for o in range(outlines.OutlineCount()):
        for h in range(outlines.HoleCount(o)):
            hole = pcbnew.SHAPE_POLY_SET()
            hole.AddOutline(outlines.CHole(o, h))
            hole.Inflate(clearance, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
            keepouts += _polygon_keepouts(hole, ["signal"])
            count += 1
    return count if _insert_structure_keepouts(dsn_path, keepouts) else 0


def add_netless_pad_keepouts(board, dsn_path):
    """Carries the local clearance of pads without a net (fiducials, mounting pads) into the DSN.

    The DSN export has no per-pad clearance; as no trace connects to such a pad, a keepout of the
    pad shape inflated by its clearance is equivalent. Returns the number of pads."""
    import pcbnew

    keepouts, count = [], 0
    for fp in board.GetFootprints():
        fp_clearance = None
        try:
            fp_clearance = fp.GetLocalClearance()
        except Exception:
            pass
        for pad in fp.Pads():
            if pad.GetNetCode() > 0:
                continue
            clearance = None
            try:
                clearance = pad.GetLocalClearance()
            except Exception:
                pass
            if clearance is None:
                clearance = fp_clearance
            if not clearance or clearance <= 0:
                continue
            added = False
            for layer in board.GetEnabledLayers().CuStack():
                if not pad.IsOnLayer(layer):
                    continue
                poly = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(poly, layer, int(clearance), 5000, pcbnew.ERROR_OUTSIDE)
                keepouts += _polygon_keepouts(poly, [_dsn_quote(board.GetLayerName(layer))])
                added = True
            count += added
    return count if _insert_structure_keepouts(dsn_path, keepouts) else 0


def add_dru_layer_widths(board, dsn_path):
    """Carries per-layer track widths of the .kicad_dru (e.g. the controlled-impedance rules
    written by impedance_cli.py) into the DSN as class layer rules. Returns
    [(class, layer, width mm)]."""
    try:
        import impedance

        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        widths = impedance.layer_widths_from_dru(dru.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    if not widths:
        return []
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    unit_um = 1000.0 if re.search(r"\(resolution\s+mm", text) else 1.0
    done = []
    for (cls, layer), w in sorted(widths.items()):
        dsn_cls = "kicad_default" if cls == "Default" and "(class kicad_default" in text else cls
        m = re.search(r"\(class\s+\"?" + re.escape(dsn_cls) + r"\"?[\s)]", text)
        if not m:
            continue
        end = _scope_end(text, m.start())
        # the DSN uses the board's layer names ("L1-Signal"), the rules may use canonical ones
        dsn_layer = layer
        try:
            lid = board.GetLayerID(layer)
            if lid >= 0:
                dsn_layer = board.GetLayerName(lid)
        except Exception:
            pass
        if re.search(r"[\s()]", dsn_layer):
            dsn_layer = f'"{dsn_layer}"'
        rule = f" (layer_rule {dsn_layer} (rule (width {w * 1000.0 / unit_um:g})))"
        text = text[: end - 1] + rule + text[end - 1 :]
        done.append((cls, layer, w))
    Path(dsn_path).write_text(text, encoding="utf-8")
    return done


def add_clearance_margin(dsn_path, margin_um):
    """Adds `margin_um` to every clearance of the DSN. The router models vias and track ends
    with polygons; KiCad measures the exact circles and found 3-5 um too little next to vias
    (0.197 mm against 0.2 mm). Returns the number of clearances changed."""
    if margin_um <= 0:
        return 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    margin = margin_um / 1000.0 if re.search(r"\(resolution\s+mm", text) else margin_um
    count = 0

    def bump(m):
        nonlocal count
        count += 1
        return f"{m.group(1)}{float(m.group(2)) + margin:g}"

    text = re.sub(r"(\(clearance\s+)([\d.]+)", bump, text)
    Path(dsn_path).write_text(text, encoding="utf-8")
    return count


def fix_rule_area_keepouts(board, dsn_path):
    """Corrects the keepouts KiCad exports for rule areas.

    KiCad writes every rule area as a Specctra keepout, including areas that
    forbid neither tracks nor vias (e.g. KiCad 10's multichannel
    "auto-placement-area" regions); the router then blocks everything inside,
    so whole channels become unroutable. Such keepouts are removed; areas that
    only forbid vias become via keepouts, areas that only forbid tracks wire keepouts
    (fastroute; Freerouting would block vias there as well). Returns (removed, converted).
    """
    # keyed by (layer, outline): a rule area that only carries a DRC rule may share its shape
    # with a blocking one on the same layer (a tester lost six keepouts that way)
    nonblocking, via_only, track_only, blocking = set(), set(), set(), set()
    for zone in board.Zones():
        if not zone.GetIsRuleArea():
            continue
        tracks, vias = zone.GetDoNotAllowTracks(), zone.GetDoNotAllowVias()
        layers = [board.GetLayerName(l) for l in zone.GetLayerSet().Seq()]
        outline = zone.Outline()
        for i in range(outline.OutlineCount()):
            chain = outline.Outline(i)
            shape = _outline_key(
                (chain.CPoint(k).x / 1000.0, -chain.CPoint(k).y / 1000.0)
                for k in range(chain.PointCount())
            )
            group = blocking if tracks and vias else track_only if tracks else via_only if vias else nonblocking
            for layer in layers:
                group.add((layer, shape))
    if not nonblocking and not via_only and not track_only:
        return 0, 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    out, i, removed, converted = [], 0, 0, 0
    seen_blocking = set()
    while True:
        j = text.find("(keepout", i)
        if j < 0:
            out.append(text[i:])
            break
        k = _scope_end(text, j)
        scope = text[j:k]
        nums = _numbers_after(scope, r"\(polygon\s+(?:\"[^\"]*\"|\S+)")
        layer = re.search(r"\(polygon\s+(\"[^\"]*\"|\S+)", scope)
        key = (layer.group(1).strip('"'), _outline_key(zip(nums[1::2], nums[2::2]))) if layer and len(nums) >= 7 else None
        out.append(text[i:j])
        if key is not None and key in blocking:
            # the blocking area's own keepout stays; a same-shaped DRC-only area's copy goes
            if key in seen_blocking:
                removed += 1
            else:
                seen_blocking.add(key)
                out.append(scope)
        elif key is not None and key in nonblocking:
            removed += 1
        elif key is not None and key in via_only:
            out.append("(via_keepout" + scope[len("(keepout"):])
            converted += 1
        elif key is not None and key in track_only:
            out.append("(wire_keepout" + scope[len("(keepout"):])
            converted += 1
        else:
            out.append(scope)
        i = k
    Path(dsn_path).write_text("".join(out), encoding="utf-8")
    return removed, converted


def obstacle_zone_fills(board, dsn_path, keep_net):
    """Replaces the planes of the obstacle zones (nets satisfying `keep_net`) by the zones'
    filled areas: KiCad exports the zone outline, so pads of other nets inside the outline
    would be inside the obstacle, while the fill leaves clearance around them. The zones are
    filled first. Returns the number of zones replaced."""
    zones = [z for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname() and keep_net(z.GetNetname())]
    if not zones:
        return 0
    try:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    except Exception:
        return 0
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    planes = []
    done = set()
    for z in zones:
        net = z.GetNetname()
        for layer in z.GetLayerSet().Seq():
            if not pcbnew.IsCopperLayer(layer):
                continue
            polys = z.GetFilledPolysList(layer).CloneDropTriangulation() if hasattr(z.GetFilledPolysList(layer), "CloneDropTriangulation") else z.GetFilledPolysList(layer)
            polys.Fracture()
            name = _dsn_quote(board.GetLayerName(layer))
            for i in range(polys.OutlineCount()):
                chain = polys.Outline(i)
                coords = " ".join(f"{chain.CPoint(k).x / 1000.0:.3f} {-chain.CPoint(k).y / 1000.0:.3f}" for k in range(chain.PointCount()))
                planes.append(f"    (plane {_dsn_quote(net)} (polygon {name} 0 {coords}))\n")
            done.add((net, board.GetLayerName(layer)))
    # drop the exported outline planes of these zones
    out, pos = [], 0
    while True:
        j = text.find("(plane ", pos)
        if j < 0:
            out.append(text[pos:])
            break
        k = _scope_end(text, j)
        m = re.match(r'\(plane\s+("[^"]*"|\S+)\s+\((?:polygon|rect)\s+"?([^\s"()]+)"?', text[j:k])
        out.append(text[pos:j])
        if not (m and (m.group(1).strip('"'), m.group(2)) in done):
            out.append(text[j:k])
        pos = k
    text = "".join(out)
    at = text.find("(boundary")
    if at < 0 or not planes:
        return 0
    at = text.rfind("\n", 0, at) + 1
    Path(dsn_path).write_text(text[:at] + "".join(planes) + text[at:], encoding="utf-8")
    return len(zones)


def strip_planes(dsn_path, keep_net=None):
    """Prepares the zones of a KiCad DSN export for routing.

    KiCad exports every copper zone as a plane covering the zone outline, so the
    router treats every pad of the zone's net inside the outline as connected.
    The real fill leaves clearance around the new tracks and can cut pads off
    into islands, so zones are dropped and their nets routed with tracks; the
    refilled zones then only add copper.

    Exception: a power-type layer with a plane covering most of the board is a
    real plane layer. Its plane is kept (pads reach it reliably through vias)
    and the router keeps the layer free of tracks. The same holds for an inner
    layer of any type with such a plane and no tracks of other nets (KiCad types
    inner layers "signal" by default); it becomes a power layer. Other power-type layers
    (e.g. a top layer typed "power" with a few pours) become signal layers,
    since Freerouting never routes on power layers. Planes whose net satisfies
    `keep_net` (the obstacle zones) are kept as well. Returns the number of removed planes.
    """
    text = Path(dsn_path).read_text(encoding="utf-8", errors="replace")
    boundary = _numbers_after(text, r"\(boundary\s*\(path\s+pcb\s+[\d.]+")
    board_area = _polygon_area(boundary) if len(boundary) >= 6 else 0.0

    planes = []  # (start, end, layer, area)
    i = 0
    while True:
        j = text.find("(plane ", i)
        if j < 0:
            break
        k = _scope_end(text, j)
        scope = text[j:k]
        m = re.match(r'\(plane\s+("[^"]*"|\S+)\s+\((polygon|rect)\s+"?([^\s"()]+)"?', scope)
        layer, area, net = None, 0.0, None
        if m:
            net = m.group(1).strip('"')
            layer = m.group(3)
            nums = _numbers_after(scope, r"\((?:polygon|rect)\s+\S+")
            if m.group(2) == "polygon" and len(nums) >= 7:
                area = _polygon_area(nums[1:])  # skip the aperture width
            elif m.group(2) == "rect" and len(nums) >= 4:
                area = abs(nums[2] - nums[0]) * abs(nums[3] - nums[1])
        planes.append((j, k, layer, area, net))
        i = k

    layer_types = [
        (m.group(1), m.group(2))
        for m in re.finditer(r'\(layer\s+"?([^\s"()]+)"?\s*\(type\s+(\w+)\)', text)
    ]
    power_layers = {name for name, kind in layer_types if kind == "power"}
    inner_layers = {name for name, _ in layer_types[1:-1]}
    big = {
        layer
        for _, _, layer, area, _ in planes
        if board_area > 0 and area >= PLANE_LAYER_MIN_COVERAGE * board_area
    }
    # nets with wiring on each layer (an inner layer carrying other nets' tracks is a signal layer)
    wired = {}
    for m in re.finditer(r'\(wire\s*\(\w+\s+"?([^\s"()]+)"?', text):
        net = re.search(r'\(net\s+("[^"]*"|[^\s()]+)', text[m.start():_scope_end(text, m.start())])
        wired.setdefault(m.group(1), set()).add(net.group(1).strip('"') if net else None)
    plane_nets = {}
    for _, _, layer, _, net in planes:
        plane_nets.setdefault(layer, set()).add(net)
    # A power-type layer with a big plane is a plane layer; so is an inner layer of any type
    # whose zones cover most of the board (KiCad types inner layers "signal" by default, a
    # 4-layer board's GND layer included) unless it has tracks of other nets.
    plane_layers = {
        layer
        for layer in big
        if layer in power_layers or (layer in inner_layers and wired.get(layer, set()) <= plane_nets.get(layer, set()))
    }

    out, pos, removed = [], 0, 0
    for j, k, layer, _, net in planes:
        out.append(text[pos:j])
        if layer in plane_layers or (keep_net is not None and net is not None and keep_net(net)):
            out.append(text[j:k])
        else:
            removed += 1
        pos = k
    out.append(text[pos:])
    result = "".join(out)
    for layer in power_layers - plane_layers:
        result = re.sub(
            r'(\(layer\s+"?' + re.escape(layer) + r'"?\s*\(type\s+)power\)', r"\1signal)", result
        )
    for layer in plane_layers - power_layers:
        result = re.sub(
            r'(\(layer\s+"?' + re.escape(layer) + r'"?\s*\(type\s+)\w+\)', r"\1power)", result
        )
    Path(dsn_path).write_text(result, encoding="utf-8")
    return removed


def copper_edge_clearance_nm(board):
    """The board's copper-to-edge clearance constraint (0 if unset)."""
    try:
        return int(board.GetDesignSettings().m_CopperEdgeClearance)
    except Exception:
        return 0


def min_track_width_nm(board):
    """The board's minimum track width constraint (0 if unset)."""
    try:
        return int(board.GetDesignSettings().m_TrackMinWidth)
    except Exception:
        return 0


_IGNORED = re.compile(r"(\d+) of the \d+ unrouted connections are in ignored net classes")


def length_max_violations(board):
    """Nets of the routed board longer than a `length (max ...)` rule of the .kicad_dru allows
    (track lengths; the router does not enforce maximum lengths)."""
    try:
        dru = Path(board.GetFileName()).with_suffix(".kicad_dru")
        rules_text = dru.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    rules = []
    for name, body in _DRU_RULE.findall(rules_text):
        cond = re.search(r"\(condition\s+\"([^\"]*)\"", body)
        mx = re.search(r"\(constraint\s+length\b[^\n]*\(max\s+([\d.]+)\s*(mm|mil|um)?\)", body)
        if cond and mx:
            rules.append((name, cond.group(1), float(mx.group(1)) * {"mm": 1.0, "mil": 0.0254, "um": 0.001}[mx.group(2) or "mm"]))
    if not rules:
        return []
    lengths = {}
    for t in board.GetTracks():
        if t.GetClass() in ("PCB_TRACK", "PCB_ARC"):
            lengths[t.GetNetname()] = lengths.get(t.GetNetname(), 0.0) + t.GetLength() / 1e6
    out = []
    for name, cond, limit in rules:
        for net_name, net in board.GetNetsByName().items():
            net_name = str(net_name)
            if not net_name or net_name not in lengths:
                continue
            m = _dru_matches(cond, net_name, _net_class_name(net))
            if m is None:
                out.append(f"length rule '{name}': its condition cannot be checked")
                break
            if m and lengths[net_name] > limit:
                out.append(f"length rule '{name}': {net_name} is {lengths[net_name]:.2f} mm, longer than {limit:g} mm")
    return out


class RouteResult:
    def __init__(self):
        self.ok = False
        self.cancelled = False
        # True if fastroute stopped early (time limit, error) and only its best board so far
        # (the checkpoint session it keeps rewriting) was imported.
        self.partial = False
        self.message = ""
        self.score = None
        self.unrouted = None
        # unrouted connections in net classes the autorouter ignores (part of `unrouted`)
        self.unrouted_ignored = None
        self.violations = None
        # open connections KiCad itself counts after the import and the zone refill (None if
        # not available). The router counts connections it had to route; a pad that KiCad
        # connects through a zone is unrouted to the router and connected here.
        self.kicad_unconnected = None
        # clearance violations that were in the design before routing and that the router
        # cannot fix (fixed items too close to each other; part of `violations`)
        self.violations_unfixable = None
        self.log = []
        # .kicad_dru rules not applied, length (max) violations of the result
        self.warnings = []


class Router:
    """Runs one export → route → import cycle; can be cancelled from another thread."""

    def __init__(
        self,
        board,
        binary=None,
        extra_args=(),
        work_dir=None,
        refill=True,
        route_zone_nets=True,
        text_keepouts=True,
        clear_tracks=False,
        keep_existing=False,
        in_editor=False,
        max_time=None,
        clearance_margin_um=5.0,
        obstacle_zones=(),
        live=False,
        keep_stitching=True,
    ):
        self.board = board
        self.clearance_margin_um = clearance_margin_um
        # zones (by net name or net class pattern) kept as fixed copper, an obstacle for the
        # other nets (e.g. a current path poured on an outer layer)
        self.obstacle_zones = [p for p in obstacle_zones if p]
        self.clear_tracks = clear_tracks
        # existing tracks and vias are kept unchanged (ignored with clear_tracks)
        self.keep_existing = keep_existing and not clear_tracks
        # zone stitching vias (vias without a track) are kept through the run
        self.keep_stitching = keep_stitching
        self.stitching_kept = 0
        self.in_editor = in_editor
        self.text_keepouts = text_keepouts
        self.refill = refill
        self.route_zone_nets = route_zone_nets
        self.binary = Path(binary) if binary else find_binary()
        self.extra_args = list(extra_args)
        if max_time:
            # fastroute stops by itself and writes its best result (no kill needed)
            self.extra_args.append(f"--max-time={int(max_time)}")
        if live and not any(x == "--live" or x.startswith("--live=") for x in self.extra_args):
            # local web page with the routing as it happens; fastroute opens the browser
            self.extra_args.append("--live")
        self.work_dir = Path(work_dir) if work_dir else None
        self._proc = None
        self._cancel = threading.Event()
        self.dru_rules = []
        self.layer_widths = []

    def cancel(self):
        self._cancel.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()

    def run(self, on_line=None):
        """Routes the board in place. `on_line(level, text)` receives progress lines.

        GUI callers should instead call `prepare()` and `finish()` on the GUI
        thread and only `route()` in a worker thread (pcbnew is not thread-safe).
        """
        result = self.prepare()
        if result is not None:
            return result
        return self.finish(self.route(on_line))

    def prepare(self):
        """Exports the board. Returns a failed RouteResult, or None on success."""
        if self.binary is None:
            result = RouteResult()
            result.message = (
                "fastroute executable not found (set FASTROUTE_BIN, bundle it in the "
                "plugin's bin/ directory, or put it on PATH)"
            )
            return result
        tmp = self.work_dir or Path(tempfile.mkdtemp(prefix="fastroute_"))
        self._dsn, self._ses = tmp / "board.dsn", tmp / "board.ses"
        for f in (self._dsn, self._ses):
            f.unlink(missing_ok=True)
        self._temp_locked = lock_existing_tracks(self.board) if self.keep_existing else set()
        if self.keep_stitching:
            stitched = lock_stitching_vias(self.board)
            self.stitching_kept = len(stitched)
            self._temp_locked |= stitched
        if not export_dsn(self.board, self._dsn):
            unlock_tracks(self.board, self._temp_locked)
            result = RouteResult()
            result.message = (
                "KiCad could not export the board as Specctra DSN"
                + ("" if has_board_outline(self.board) else " (the board has no outline on Edge.Cuts)")
            )
            return result
        fix_rule_area_keepouts(self.board, self._dsn)
        _HANDLED_RULES.clear()
        _TYPE_DROPPED_RULES.clear()
        _PAD_PAIR_RULES.clear()
        _PAD_RULES_STRICTER.clear()
        self.dru_rules = add_dru_class_clearances(self.board, self._dsn)
        self.layer_widths = add_dru_layer_widths(self.board, self._dsn)
        ignored = set()
        for a in self.extra_args:
            if a.startswith("--router.autorouter.ignore_net_classes="):
                ignored |= {c.strip() for c in a.split("=", 1)[1].split(",") if c.strip()}
        self.hole_keepouts = add_hole_clearance_keepouts(self.board, self._dsn, ignored)
        self.pad_clearances = add_dru_pad_clearances(self.board, self._dsn)
        self.cutout_keepouts = add_cutout_edge_keepouts(self.board, self._dsn)
        self.pad_keepouts = add_netless_pad_keepouts(self.board, self._dsn)
        self._tune = self._dsn.with_name("tune.txt")
        self._tune.unlink(missing_ok=True)
        self.tune_groups = 0
        if not any(a.startswith("--tune=") for a in self.extra_args):
            self.tune_groups = write_tune_file(self.board, self._tune)
        self._pairs = self._dsn.with_name("pairs.txt")
        self._pairs.unlink(missing_ok=True)
        self.diff_pairs = 0
        if not any(a.startswith("--pairs=") for a in self.extra_args):
            self.diff_pairs = write_pairs_file(self.board, self._pairs)
        if self.clear_tracks:
            strip_unlocked_wiring(self._dsn)
        keep = None
        if self.obstacle_zones:
            classes = {}
            for name, net in self.board.GetNetsByName().items():
                classes[str(name)] = _net_class_name(net)

            def keep(net_name):
                cls = classes.get(net_name, "")
                return any(fnmatch.fnmatchcase(net_name, p) or fnmatch.fnmatchcase(cls, p) for p in self.obstacle_zones)

            if not any(a.startswith("--router.plane_as_obstacle") for a in self.extra_args):
                self.extra_args.append("--router.plane_as_obstacle=true")
            obstacle_zone_fills(self.board, self._dsn, keep)
        if self.route_zone_nets:
            strip_planes(self._dsn, keep)
        if self.text_keepouts:
            add_copper_text_keepouts(self.board, self._dsn)
        self.warnings = dru_warnings(self.board, self.layer_widths)
        add_clearance_margin(self._dsn, self.clearance_margin_um)
        return None

    def command(self):
        """The fastroute command line for the exported file (after `prepare()`)."""
        cmd = [str(self.binary), "-de", str(self._dsn), "-do", str(self._ses)] + self.extra_args
        classes = sorted({c for c, _, _ in getattr(self, "layer_widths", [])})
        if classes and not any(x.startswith("--no-neckdown-classes=") for x in self.extra_args):
            cmd.append("--no-neckdown-classes=" + ",".join(classes))
        if getattr(self, "tune_groups", 0):
            cmd.append(f"--tune={self._tune}")
            heights = layer_heights_mm(self.board)
            if heights and not any(x.startswith("--layer-heights=") for x in self.extra_args):
                cmd.append("--layer-heights=" + ",".join(f"{h:.4f}" for h in heights))
        if getattr(self, "diff_pairs", 0):
            cmd.append(f"--pairs={self._pairs}")
        return cmd

    def route(self, on_line=None):
        """Runs fastroute on the exported file (does not touch the board)."""
        result = RouteResult()
        if getattr(self, "stitching_kept", 0):
            line = f"{self.stitching_kept} zone stitching vias kept (locked for the run)"
            result.log.append("INFO  " + line)
            if on_line:
                on_line("INFO", line)
        for w in getattr(self, "warnings", []):
            result.log.append("WARN  .kicad_dru " + w)
            result.warnings.append(".kicad_dru " + w)
            if on_line:
                on_line("WARN", ".kicad_dru " + w)
        cmd = self.command()
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
        for raw in self._proc.stderr:
            line = raw.rstrip("\n")
            result.log.append(line)
            m = _LOG_LINE.match(line)
            level, text = (m.group(1), m.group(2)) if m else ("INFO", line)
            for pattern in _SCORES:
                s = pattern.search(text)
                if s:
                    result.score = float(s.group(1))
                    result.unrouted = int(s.group(2))
                    result.violations = int(s.group(3))
            ig = _IGNORED.search(text)
            if ig:
                result.unrouted_ignored = int(ig.group(1))
            pe = _PREEXISTING.search(text)
            if pe:
                result.violations_unfixable = int(pe.group(2))
            if on_line:
                on_line(level, text)
        code = self._proc.wait()
        if self._cancel.is_set():
            result.cancelled = True
            result.message = "cancelled"
        elif code != 0 and self._ses.is_file():
            # fastroute rewrites the session with its best board after every improvement:
            # keep that result even if the run ended abnormally (killed, crashed).
            result.ok = True
            result.partial = True
            tail = "\n".join(result.log[-5:])
            result.message = f"fastroute ended with exit code {code}; imported its best result so far\n{tail}"
        elif code != 0 or not self._ses.is_file():
            tail = "\n".join(result.log[-5:])
            result.message = f"fastroute failed (exit code {code})\n{tail}"
        else:
            result.ok = True
        return result

    def finish(self, result):
        """Imports the routed session into the board (if routing succeeded)."""
        try:
            return self._finish(result)
        finally:
            unlock_tracks(self.board, getattr(self, "_temp_locked", set()))

    def _finish(self, result):
        if not result.ok:
            return result
        if not import_ses(self.board, self._ses, self.in_editor):
            result.ok = False
            result.message = "KiCad could not import the routed session"
            return result
        if self.refill:
            refill_zones(self.board)
        result.kicad_unconnected = kicad_unconnected_count(self.board)
        result.warnings.extend(length_max_violations(self.board))
        if not result.partial:
            result.message = "routed"
        return result


def live_url(text):
    """The live viewer address from fastroute's log line, or None."""
    m = _LIVE_URL.search(text)
    return m.group(1) if m else None


def mode_args(
    mode, max_passes=0, threads=0, neckdown=True, min_track_width_nm=0, edge_clearance_nm=0
):
    """Command-line options for the plugin's routing modes.

    fast  - default: parallel optimizer, wall-clock time limits.
    exact - bit-identical to Freerouting's deterministic mode (slower).
    neckdown=False forbids narrowing traces at pins (keeps KiCad's minimum width).
    quick - autorouter only, no optimizer pass.
    """
    args = []
    if mode == "exact":
        args.append("--parity")
    elif mode == "quick":
        args.append("--router.optimizer.enabled=false")
    if max_passes and max_passes > 0:
        args += ["-mp", str(max_passes)]
    if threads and threads > 0:
        args.append(f"--router.optimizer.max_threads={threads}")
    if not neckdown:
        # Neck-down narrows traces at pins below the net's width.
        args.append("--router.automatic_neckdown=false")
    if min_track_width_nm > 0:
        width_um = f"{min_track_width_nm / 1000.0:g}"
        # KiCad's board minimum track width is not part of the DSN export;
        # this fastroute option also bounds the fanout's escape traces.
        args.append(f"--router.min_trace_width_um={width_um}")
        # Connections whose path is found but whose trace does not fit are
        # retried with traces of the minimum width (Freerouting's "necked
        # retry", off by default there).
        args.append(f"--router.neck_width_um={width_um}")
    if edge_clearance_nm > 0:
        # Board Setup > Constraints > Copper to edge clearance (not in the DSN
        # export; Freerouting's own default is 250 um).
        args.append(f"--router.copper_to_edge_clearance_um={edge_clearance_nm / 1000.0:g}")
    return args
