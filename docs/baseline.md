# Stock Helium baseline — Phase 1 health gate reference

Measured against the installed stock Helium (not the fork) as the reference
every later task's `tools/health_check.py` run is compared against.

## Environment

- Binary: `C:\Program Files\imput\Helium\Application\chrome.exe` — Helium 0.23.1.1 (Chromium 159.0.8154.58)
- Machine: Windows 11, single 1920x1080 display (~144–165 Hz; rAF tick rates below reflect that)
- Launch: scratch profile, `--remote-debugging-port=9222`, `about:blank`, uBlock Origin present in scratch profile
- Command: `python tools/health_check.py --port 9222 --pid <main-pid>`

## Health results

| Run | Window state | raf_ticks_per_sec | timers_live | cdp_ok | screenshot bytes |
|-----|--------------|------------------:|-------------|--------|-----------------:|
| A — stock defaults | foreground, visible | 125.0 | true | true | 6260 |
| B — `--disable-backgrounding-occluded-windows` | foreground, visible | 144.67 | true | true | 6260 |
| (occluded observation) | occluded behind other apps | 0.0 | false | true | 6260 |

- Runs A and B are the canonical baseline: a rendering stock Helium ticks rAF at
  125–145/s and keeps timer chains live.
- The occluded observation is stock behavior this fork must eliminate: when the
  window is covered by other apps, native window occlusion marks the page
  hidden — rAF drops to 0 and setTimeout chains throttle. This is why
  `CalculateNativeWinOcclusion` gets a default-off patch in Task 2.
- rAF rate varies with sampling (125 vs 144.7 across runs on the same panel).

## Health gate bar (used by Tasks 2–6)

`raf_ticks_per_sec >= 100` (baseline − 20%), `timers_live == true`, `cdp_ok == true`,
plus the per-task window-surface assertions on `health_check.py`'s `windows` output.

## Idle RAM (working set, all browser processes of the instance)

- Run A: ~633 MB across 9 processes (about:blank only)
- Run B: ~787 MB across 8 processes
- Working sets are counted per process and include shared pages, so the total
  over-counts true private usage; use it only for run-to-run comparison.
- Canonical idle figure: **~633 MB** (stock defaults run).

## Window inventory (stock, run A, main process)

| hwnd | class | flags | owner | affinity | rect |
|------|-------|-------|------:|---------:|------|
| main browser window | Chrome_WidgetWin_1 | WINDOWEDGE | 0 | 0 | on-screen (192,76 → 1728,1036) |
| helper | Chrome_WidgetWin_0 | TOOLWINDOW | 0 | 0 | 0,0 → 0,0 |
| helper | Chrome_WidgetWin_0 | WINDOWEDGE | 0 | 0 | 52,84 → 1492,849 |

Stock Helium: no `WS_EX_TOOLWINDOW` on the main window, no owner window, no
display affinity, on-screen rect. Task 2's patch must flip all four for the
main browser window (while DevTools windows stay exempt).

## Raw health JSON

Run A (canonical):

```json
{"raf_ticks_per_sec": 125.0, "timers_live": true, "cdp_ok": true,
 "screenshot_png_bytes": 6260,
 "windows": [{"hwnd": 986076, "pid": 4604, "class": "Chrome_WidgetWin_1",
              "title": "about:blank - Helium", "ex_style": 2097408,
              "flags": ["WINDOWEDGE"], "owner": 0, "affinity": 0,
              "rect": [192, 76, 1728, 1036]}]}
```

Run B:

```json
{"raf_ticks_per_sec": 144.67, "timers_live": true, "cdp_ok": true,
 "screenshot_png_bytes": 6260}
```
