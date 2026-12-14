#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Autoroute a Signex board with fastroute.

fastroute and Signex stay separate programs. This bridge talks to Signex only
through `signex-cli` (JSON Lines on stdin/stdout) and to fastroute only through
Specctra files:

  1. `signex-cli run <project>`: open the board, `read_document` it (JSON).
  2. Write a Specctra DSN of the board: outline, copper layers, footprints and
     pads, nets, the board's clearance/width/via rules, existing copper as
     fixed wiring, pours as planes.
  3. `fastroute -de board.dsn -do board.ses`.
  4. Read the SES and send the new tracks and vias back through
     `signex-cli run` (`place_board_track`, `place_board_via`); a headless run
     also saves the board, a run attached to an open Signex leaves it unsaved
     for the person to review and save.

Usage:
  fastroute_signex.py <project.snxprj> <board.snxpcb> [options]

Prototype: net classes, keepout areas and differential pairs are not carried
over yet; see README.md.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

UM_PER_MM = 1000.0
# Copper layers of a footprint pad, in the order Signex names them.
COPPER_SUFFIX = "Copper"


# --------------------------------------------------------------------------
# signex-cli


class SignexError(RuntimeError):
    pass


def find_signex_cli(explicit: str | None) -> str:
    for candidate in (explicit, os.environ.get("SIGNEX_CLI"), shutil.which("signex-cli")):
        if candidate and Path(candidate).is_file():
            return candidate
    raise SignexError(
        "signex-cli not found: pass --signex-cli, set SIGNEX_CLI, or put it on PATH"
    )


def run_signex(cli: str, project: Path, commands: list[dict], extra: list[str]) -> list[dict]:
    """Run `commands` in one signex-cli run; answer the result lines."""
    stdin = "".join(json.dumps(c) + "\n" for c in commands)
    proc = subprocess.run(
        [cli, "run", str(project), *extra],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=project.parent,
    )
    results = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            results.append(json.loads(line))
    if proc.returncode not in (0, 1) or not results:
        tail = proc.stderr.strip().splitlines()[-5:]
        raise SignexError(f"signex-cli exited {proc.returncode}: " + " | ".join(tail))
    return results


def read_board(cli: str, project: Path, board: str) -> tuple[dict, str]:
    """The board as `read_document` answers it, all pages merged, and the
    run's mode (`headless` or `attached`)."""
    header, elements, mode, offset = None, {}, "headless", 0
    # A run attached to an open Signex reads the document it already has (the
    # agent channel opens no path); a headless run opens it first.
    opened = False
    while True:
        read = {
            "id": "read_document",
            "args": {"document": board, "offset": str(offset), "limit": "500"},
        }
        commands = [{"id": "open_document", "args": {"path": board}}, read] if opened else [read]
        results = run_signex(cli, project, commands, ["--mode", "plan"])
        answer = results[-1]
        if answer.get("status") != "answered" and not opened and answer.get("mode") != "attached":
            opened = True
            continue
        if answer.get("status") != "answered":
            raise SignexError(f"read_document: {answer.get('error') or answer}")
        mode = answer.get("mode", mode)
        data = answer["data"]
        header = header or data["header"]
        for kind, items in data["elements"].items():
            elements.setdefault(kind, []).extend(items)
        if data.get("next_offset") is None:
            break
        offset = int(data["next_offset"])
    return {"header": header, "elements": elements}, mode


# --------------------------------------------------------------------------
# Board model (mm, Signex's frame: Y down)


@dataclass
class Pin:
    name: str  # unique within its component
    x: float  # world mm
    y: float
    padstack: str
    net: str | None


@dataclass
class Component:
    ref: str
    x: float
    y: float
    pins: list[Pin] = field(default_factory=list)


def rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return x * c - y * s, x * s + y * c


def pad_to_world(fp: dict, x: float, y: float) -> tuple[float, float]:
    """A point of a pad, footprint-local mm, to board mm. A bottom-side
    footprint mirrors its local x before the footprint turns (checked against
    the routed boards of Signex's test corpus)."""
    if fp["layer"].startswith("Bottom"):
        x = -x
    dx, dy = rotate(x, y, fp["rotation"])
    return fp["position"]["x"] + dx, fp["position"]["y"] + dy


def pad_outline(pad: dict) -> tuple[str, list[tuple[float, float]], float]:
    """The pad's copper in pad-local mm: ("circle", [(cx, cy)], diameter),
    ("path", [a, b], width) or ("polygon", corners, 0)."""
    w, h = pad["size"]["x"], pad["size"]["y"]
    shape = pad.get("shape", "rect")
    px, py = pad["position"]["x"], pad["position"]["y"]
    rot = pad.get("rotation", 0.0)

    def place(points):
        out = []
        for x, y in points:
            rx, ry = rotate(x, y, rot)
            out.append((px + rx, py + ry))
        return out

    if shape == "circle" or (shape == "oval" and abs(w - h) < 1e-9):
        return "circle", [(px, py)], max(w, h)
    if shape == "oval":
        if w >= h:
            half = (w - h) / 2
            return "path", place([(-half, 0), (half, 0)]), h
        half = (h - w) / 2
        return "path", place([(0, -half), (0, half)]), w
    if shape == "custom" and pad.get("custom_outline"):
        pts = [(p["x"], p["y"]) for p in pad["custom_outline"]]
        return "polygon", place(pts), 0.0
    if shape == "trapezoid":
        d = pad.get("trapezoid_delta") or {"x": 0, "y": 0}
        dx, dy = d.get("x", 0.0) / 2, d.get("y", 0.0) / 2
        pts = [(-w / 2 - dy, -h / 2 + dx), (w / 2 + dy, -h / 2 - dx),
               (w / 2 - dy, h / 2 + dx), (-w / 2 + dy, h / 2 - dx)]
        return "polygon", place(pts), 0.0
    # rect, round_rect and anything else: the bounding rectangle (a round
    # rect's corners are inside it, so the router keeps a little more room).
    pts = [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
    return "polygon", place(pts), 0.0


# --------------------------------------------------------------------------
# DSN writer. DSN units: um, Y up (y_dsn = -y_mm * 1000).


def q(name: str) -> str:
    """A DSN token, quoted when it needs to be."""
    if name and re.fullmatch(r"[A-Za-z0-9_.\-+/\[\]:@#$%&*]+", name) and not name[0].isdigit():
        return name
    return '"' + name.replace('"', "'") + '"'


def um(v: float) -> str:
    s = f"{v * UM_PER_MM:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def xy(x: float, y: float) -> str:
    return f"{um(x)} {um(-y)}"


@dataclass
class Dsn:
    text: str
    copper: list[str]
    via_name: str
    nets: dict[int, str]


def write_dsn(board: dict, name: str) -> Dsn:
    header, el = board["header"], board["elements"]
    setup = header["setup"]
    copper = [l["name"] for l in header["layers"] if l.get("layer_type") == "copper"]
    if not copper:
        copper = [l["name"] for l in header["layers"] if l["name"].endswith(COPPER_SUFFIX)]
    nets = {n["number"]: n["name"] for n in header["nets"]}

    clearance = setup.get("clearance", 0.2)
    width = setup.get("trace_width", 0.25)
    via_d = setup.get("via_diameter", 0.6)
    via_drill = setup.get("via_drill", 0.3)
    via_name = f"Via[0-{len(copper) - 1}]_{um(via_d)}:{um(via_drill)}_um"

    padstacks: dict[str, str] = {}
    components: list[Component] = []
    keepouts: list[str] = []

    def padstack_for(fp: dict, pad: dict, cx: float, cy: float) -> str | None:
        layers = [l for l in pad.get("layers", []) if l in copper]
        if pad.get("pad_type") == "thru" or (pad.get("drill") and len(layers) >= 2):
            layers = list(copper)
        if not layers:
            return None
        kind, pts, size = pad_outline(pad)
        # To world, then relative to the pin's own centre.
        world = [pad_to_world(fp, x, y) for x, y in pts]
        rel = [(x - cx, y - cy) for x, y in world]
        if kind == "circle":
            shape_body = lambda layer: f"(circle {q(layer)} {um(size)})"
        elif kind == "path":
            coords = " ".join(xy(x, y) for x, y in rel)
            shape_body = lambda layer: f"(path {q(layer)} {um(size)} {coords})"
        else:
            coords = " ".join(xy(x, y) for x, y in rel)
            shape_body = lambda layer: f"(polygon {q(layer)} 0 {coords})"
        body = " ".join(f"(shape {shape_body(l)})" for l in layers)
        key = f"(padstack NAME {body} (attach off))"
        for existing, text in padstacks.items():
            if text == key:
                return existing
        ps_name = f"Pad_{len(padstacks)}"
        padstacks[ps_name] = key
        return ps_name

    for fp in el.get("footprints", []):
        comp = Component(ref=fp.get("reference") or fp["uuid"], x=fp["position"]["x"], y=fp["position"]["y"])
        seen: dict[str, int] = {}
        for pad in fp.get("pads", []):
            cx, cy = pad_to_world(fp, pad["position"]["x"], pad["position"]["y"])
            ps = padstack_for(fp, pad, cx, cy)
            if ps is None:
                drill = (pad.get("drill") or {}).get("diameter")
                if drill:  # a hole with no copper: keep the router out of it
                    keepouts.append(f"(keepout \"\" (circle signal {um(drill)} {xy(cx, cy)}))")
                continue
            number = str(pad.get("number") or "")
            count = seen.get(number, 0)
            seen[number] = count + 1
            pin_name = number if count == 0 else f"{number}@{count}"
            net = pad.get("net")
            comp.pins.append(Pin(pin_name, cx, cy, ps, net["name"] if net else None))
        if comp.pins:
            components.append(comp)

    out: list[str] = []
    w = out.append
    w(f"(pcb {q(name)}")
    w("  (parser (string_quote \") (space_in_quoted_tokens on) (host_cad \"Signex\") (host_version \"fastroute-signex\"))")
    w("  (resolution um 10)")
    w("  (unit um)")
    w("  (structure")
    for i, layer in enumerate(copper):
        w(f"    (layer {q(layer)} (type signal) (property (index {i})))")
    outline = header.get("outline") or []
    if outline:
        pts = outline + [outline[0]]
        w("    (boundary (path pcb 0 " + " ".join(xy(p["x"], p["y"]) for p in pts) + "))")
    for k in keepouts:
        w("    " + k)
    for zone in el.get("zones", []):
        net = zone.get("net_name") or nets.get(zone.get("net"))
        if net and zone.get("layer") in copper and zone.get("outline"):
            pts = zone["outline"]
            w(f"    (plane {q(net)} (polygon {q(zone['layer'])} 0 " + " ".join(xy(p["x"], p["y"]) for p in pts) + "))")
    w(f"    (via {q(via_name)})")
    w(f"    (rule (width {um(width)}) (clearance {um(clearance)}))")
    w("  )")
    w("  (placement")
    for comp in components:
        w(f"    (component {q('IMG_' + comp.ref)} (place {q(comp.ref)} {xy(comp.x, comp.y)} front 0))")
    w("  )")
    w("  (library")
    for comp in components:
        w(f"    (image {q('IMG_' + comp.ref)}")
        for pin in comp.pins:
            w(f"      (pin {q(pin.padstack)} {q(pin.name)} {xy(pin.x - comp.x, pin.y - comp.y)})")
        w("    )")
    for ps_name, text in padstacks.items():
        w("    " + text.replace("NAME", q(ps_name), 1))
    via_shapes = " ".join(f"(shape (circle {q(l)} {um(via_d)}))" for l in copper)
    w(f"    (padstack {q(via_name)} {via_shapes} (attach off))")
    w("  )")
    w("  (network")
    by_net: dict[str, list[str]] = {}
    for comp in components:
        for pin in comp.pins:
            if pin.net:
                by_net.setdefault(pin.net, []).append(f"{q(comp.ref)}-{q(pin.name)}" if not re.search(r'[\s"()]', comp.ref + pin.name) else q(f"{comp.ref}-{pin.name}"))
    for net_name, pins in by_net.items():
        w(f"    (net {q(net_name)} (pins {' '.join(pins)}))")
    w(f"    (class default {' '.join(q(n) for n in by_net)} (circuit (use_via {q(via_name)})) (rule (width {um(width)}) (clearance {um(clearance)})))")
    w("  )")
    w("  (wiring")
    for seg in el.get("segments", []):
        net = nets.get(seg.get("net"))
        if seg.get("layer") not in copper or not net:
            continue
        w(f"    (wire (path {q(seg['layer'])} {um(seg['width'])} {xy(seg['start']['x'], seg['start']['y'])} {xy(seg['end']['x'], seg['end']['y'])}) (net {q(net)}) (type protect))")
    for via in el.get("vias", []):
        net = nets.get(via.get("net"))
        if net:
            w(f"    (via {q(via_name)} {xy(via['position']['x'], via['position']['y'])} (net {q(net)}) (type protect))")
    w("  )")
    w(")")
    return Dsn("\n".join(out) + "\n", copper, via_name, nets)


# --------------------------------------------------------------------------
# SES reader


def sexp(text: str):
    """A minimal s-expression reader: lists of tokens and sub-lists."""
    tokens = re.findall(r'\(|\)|"[^"]*"|[^\s()]+', text)
    stack: list[list] = [[]]
    for tok in tokens:
        if tok == "(":
            stack.append([])
        elif tok == ")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(tok[1:-1] if tok.startswith('"') else tok)
    return stack[0][0] if stack[0] else []


def children(node, name):
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


@dataclass
class Wire:
    net: str
    layer: str
    width: float  # mm
    points: list[tuple[float, float]]  # mm, Signex frame (Y down)


@dataclass
class Via:
    net: str
    x: float
    y: float


def read_ses(text: str) -> tuple[list[Wire], list[Via]]:
    root = sexp(text)
    routes = children(root, "routes")
    if not routes:
        return [], []
    routes = routes[0]
    scale_um = 1.0
    for res in children(routes, "resolution"):
        unit, value = res[1], float(res[2])
        per_unit_um = {"um": 1.0, "mm": 1000.0, "mil": 25.4, "inch": 25400.0}.get(unit, 1.0)
        scale_um = per_unit_um / value
    to_mm = scale_um / UM_PER_MM
    wires, vias = [], []
    for network in children(routes, "network_out"):
        for net in children(network, "net"):
            name = net[1]
            for wire in children(net, "wire"):
                for path in children(wire, "path"):
                    layer, width = path[1], float(path[2]) * to_mm
                    nums = [float(v) for v in path[3:] if not isinstance(v, list)]
                    pts = [(nums[i] * to_mm, -nums[i + 1] * to_mm) for i in range(0, len(nums) - 1, 2)]
                    if len(pts) >= 2:
                        wires.append(Wire(name, layer, width, pts))
            for via in children(net, "via"):
                vias.append(Via(name, float(via[2]) * to_mm, -float(via[3]) * to_mm))
    return wires, vias


# --------------------------------------------------------------------------
# Back into Signex


def board_point(header: dict, x: float, y: float) -> list[float]:
    """Signex's command frame: mm from the board origin with Y up."""
    origin = (header.get("options") or {}).get("origin") or {}
    at = origin.get("at") or {"x": 0.0, "y": 0.0}
    return [round(x - at["x"], 6), round(at["y"] - y, 6)]


def key(p) -> tuple[int, int]:
    return round(p[0] * 1000), round(p[1] * 1000)


def edit_commands(board: dict, document: str, wires: list[Wire], vias: list[Via], dsn: Dsn) -> list[dict]:
    header, el = board["header"], board["elements"]
    existing = set()
    for seg in el.get("segments", []):
        a, b = key((seg["start"]["x"], seg["start"]["y"])), key((seg["end"]["x"], seg["end"]["y"]))
        existing.add((seg["layer"], min(a, b), max(a, b)))
    existing_vias = {key((v["position"]["x"], v["position"]["y"])) for v in el.get("vias", [])}
    setup = header["setup"]
    commands = []
    for wire in wires:
        legs = list(zip(wire.points, wire.points[1:]))
        if all((wire.layer, min(key(a), key(b)), max(key(a), key(b))) in existing for a, b in legs):
            continue  # fixed copper the router echoed back
        start, end = wire.points[0], wire.points[-1]
        args = {
            "document": document,
            "start": board_point(header, *start),
            "end": board_point(header, *end),
            "layer": wire.layer,
            "width": f"{wire.width:.4f}mm",
            "net": wire.net,
            "corner": "free",
        }
        if len(wire.points) > 2:
            args["through"] = ";".join(
                "{},{}".format(*board_point(header, *p)) for p in wire.points[1:-1]
            )
        commands.append({"id": "place_board_track", "args": args})
    for via in vias:
        if key((via.x, via.y)) in existing_vias:
            continue
        commands.append({
            "id": "place_board_via",
            "args": {
                "document": document,
                "at": board_point(header, via.x, via.y),
                "net": via.net,
                "layers": f"{dsn.copper[0]},{dsn.copper[-1]}",
                "via_diameter": f"{setup.get('via_diameter', 0.6)}mm",
                "via_drill": f"{setup.get('via_drill', 0.3)}mm",
            },
        })
    return commands


# --------------------------------------------------------------------------


def find_fastroute(explicit: str | None) -> str:
    here = Path(__file__).resolve().parent
    for candidate in (
        explicit,
        os.environ.get("FASTROUTE"),
        shutil.which("fastroute"),
        here / "fastroute",
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise SystemExit("fastroute not found: pass --fastroute, set FASTROUTE, or put it on PATH")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("project", type=Path, help="the .snxprj")
    ap.add_argument("board", help="the .snxpcb, relative to the project folder")
    ap.add_argument("--signex-cli")
    ap.add_argument("--fastroute")
    ap.add_argument("--max-time", type=int, default=120, help="seconds fastroute may run")
    ap.add_argument("--work-dir", type=Path, help="keep the .dsn/.ses here")
    ap.add_argument("--dry-run", action="store_true", help="route, but change nothing in Signex")
    ap.add_argument("--fastroute-arg", action="append", default=[], help="passed to fastroute")
    args = ap.parse_args(argv)

    project = args.project.resolve()
    cli = find_signex_cli(args.signex_cli)
    fastroute = find_fastroute(args.fastroute)

    board, mode = read_board(cli, project, args.board)
    name = Path(args.board).stem
    dsn = write_dsn(board, name)

    work = args.work_dir or Path(tempfile.mkdtemp(prefix="fastroute-signex-"))
    work.mkdir(parents=True, exist_ok=True)
    dsn_path, ses_path = work / f"{name}.dsn", work / f"{name}.ses"
    report_path = work / f"{name}.report.json"
    dsn_path.write_text(dsn.text)
    print(f"[fastroute-signex] {mode} run; DSN written to {dsn_path}", file=sys.stderr)

    cmd = [fastroute, "-de", str(dsn_path), "-do", str(ses_path),
           f"--max-time={args.max_time}", f"--report={report_path}", *args.fastroute_arg]
    print("[fastroute-signex] " + " ".join(cmd), file=sys.stderr)
    routed = subprocess.run(cmd)
    if not ses_path.is_file():
        print(f"[fastroute-signex] fastroute wrote no session (exit {routed.returncode})", file=sys.stderr)
        return 1

    wires, vias = read_ses(ses_path.read_text())
    commands = edit_commands(board, args.board, wires, vias, dsn)
    summary = {"mode": mode, "wires": len(wires), "vias": len(vias), "commands": len(commands),
               "dsn": str(dsn_path), "ses": str(ses_path)}
    if report_path.is_file():
        try:
            report = json.loads(report_path.read_text())
            summary["unrouted"] = report.get("unrouted_count", report.get("unrouted"))
        except (ValueError, OSError):
            pass

    if args.dry_run or not commands:
        print(json.dumps(summary))
        return 0

    extra = ["--keep-going"]
    if mode == "headless":
        commands = [{"id": "open_document", "args": {"path": args.board}}] + commands
        commands.append({"id": "save_document", "args": {"document": args.board}})
        extra.append("--save")
    results = run_signex(cli, project, commands, extra)
    (work / "signex-results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in results))
    refused = [r for r in results if r.get("status") not in ("ok", "answered", "applied", "ran")]
    summary["applied"] = len(results) - len(refused)
    summary["refused"] = len(refused)
    for r in refused[:10]:
        print(f"[fastroute-signex] refused: {r.get('id')}: {r.get('error') or r.get('reason') or r}", file=sys.stderr)
    print(json.dumps(summary))
    return 0 if not refused else 1


if __name__ == "__main__":
    sys.exit(main())
