# fastroute for Signex (prototype)

Autoroutes a [Signex](https://github.com/alplabai/signex) board with fastroute.

fastroute and Signex stay **separate programs**: the bridge reaches Signex only
through `signex-cli` (JSON Lines) and fastroute only through Specctra files.
Nothing of fastroute is linked into Signex and nothing of Signex into this
bridge, so fastroute's GPL-3.0 and Signex's FSL-1.1-ALv2 do not meet.

```
fastroute_signex.py ─► signex-cli run: open_document, read_document (board as JSON)
                    ─► board.dsn ─► fastroute -de board.dsn -do board.ses
                    ◄─ board.ses
                    ─► signex-cli run: place_board_track / place_board_via (+ save when headless)
```

## Run

```sh
python3 fastroute_signex.py path/to/project.snxprj board.snxpcb \
    --signex-cli /path/to/signex-cli --fastroute /path/to/fastroute --max-time 120
```

- `signex-cli` and `fastroute` are also found through `SIGNEX_CLI` / `FASTROUTE`
  or `PATH`.
- With the project **closed** in Signex the run is headless and saves the board.
- With the project **open** in Signex, turn on Preferences › System › General ›
  "Allow agent connections"; the tracks then land in the open window, unsaved,
  so you can review them and save or undo. Under the default agent permission
  mode (Manual) the window asks before the first edit: answer **Allow for this
  session** once and the rest of the run goes through; with the project's mode
  set to Auto-edit it is not asked.
- From Signex's menu: list the bridge under `external_tools` in Signex's
  `prefs.json` (Tools ▸ External Tools, see Signex's `docs/MENU_BAR.md`):

  ```json
  "external_tools": [
    { "name": "Autoroute with fastroute",
      "command": ["python3", "/path/to/fastroute_signex.py", "{project}", "{document}",
                  "--fastroute", "/path/to/fastroute"] }
  ]
  ```
- `--dry-run` routes and prints the summary without changing the board;
  `--work-dir` keeps the `.dsn`, `.ses` and fastroute's JSON report.
- Existing tracks and vias are passed to fastroute as fixed wiring: only what is
  still unrouted is routed. A copper pour becomes a plane of its net.

## Checked on

Attached to a running Signex (the project open, Auto-edit): the tracks and
vias land in the open board, unsaved, and the file on disk is untouched.

Headless, the five real boards of Signex's test corpus
(`crates/signex-types/tests/corpus/pcb/real/`), with their routing removed:
every board fully routed (Signex `board_status`: 0 unrouted nets) and Signex's
own `check_drc` reports no finding.

| Board | Layers | Tracks | Vias |
|---|---|---|---|
| mcu-breakout-tqfp32 | 2 | 83 | 3 |
| sensor-4layer | 4 | 54 | 2 |
| usb-c-power-input | 2 | 33 | 7 |
| linear-regulator | 2 | 23 | 4 |
| mixed-tht-smd | 2 | 23 | 1 |

## Not carried over yet

- Net classes and per-class widths/clearances (only the board's setup rules).
- Keepout areas, differential pairs, length groups, blind/buried vias.
- Round-rect and chamfered pads are given to the router as their bounding
  rectangle (slightly more room than needed).
- Each routed wire is one `place_board_track` command, so one undo step each.
