"""Idle CPU report of NOVA's window at every supported display scale (Windows manual
checklist, step 6.5, automated part).

Runs the existing probes, each in its own process with ``QT_SCALE_FACTOR`` set:
the idle orb alone (``orb_cpu_probe``) and the whole window on the Chat page, empty and
with a 20-message conversation (``window_cpu_probe``). Prints a table and, with
``--json``, writes every sample. The median of ``--runs`` samples is compared with
NOVA's 2 % idle target.

Usage:
    python -m tests.gui.cpu_report [--scales 1,1.25,1.5,2] [--runs 5] [--seconds 5]
                                   [--json FILE] [--observational]

Exit code: 0 when every median is under the target, 1 when one is not, 2 when a probe
could not run. ``--observational`` reports the same numbers but always exits 0 unless
a probe failed (for runs on a busy desktop, where numbers are noisy).

Limits: the probes render on Qt's offscreen platform, so they measure NOVA's own work
(timers, painting, layout) but not the Windows compositor; other programs running at the
same time add noise. Task Manager on an otherwise idle PC remains the manual check.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TARGET_PERCENT = 2.0
SCALES = ("1", "1.25", "1.5", "2")
# name, module, extra arguments, the CPU field in the probe's JSON line
PROBES = (
    ("orb", "tests.gui.orb_cpu_probe", (), "animating_cpu"),
    ("window-empty", "tests.gui.window_cpu_probe", ("empty",), "cpu"),
    ("window-conversation", "tests.gui.window_cpu_probe", ("conversation",), "cpu"),
)


def run_probe(module: str, seconds: str, extra: tuple[str, ...], scale: str) -> dict[str, object]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NOVA_", "QT_"))}
    env["QT_SCALE_FACTOR"] = scale
    result = subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, "-m", module, seconds, *extra],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode != 0:
        message = f"{module} {extra} at {scale}: exit {result.returncode}"
        raise RuntimeError(f"{message}\n{result.stderr}")
    data: dict[str, object] = json.loads(result.stdout.strip().splitlines()[-1])
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--scales", default=",".join(SCALES))
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--seconds", default="5")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--observational", action="store_true")
    args = parser.parse_args(argv)
    scales = [s.strip() for s in args.scales.split(",") if s.strip()]

    rows: list[dict[str, object]] = []
    print(f"NOVA idle CPU, target < {TARGET_PERCENT} %, median of {args.runs} x {args.seconds} s")
    print(f"{'scale':>6}  {'probe':<20} {'median %':>9}  {'samples %':<36} {'dpr':>5}  result")
    try:
        for scale in scales:
            for name, module, extra, field in PROBES:
                samples = [run_probe(module, args.seconds, extra, scale) for _ in range(args.runs)]
                values = [float(s[field]) for s in samples]  # type: ignore[arg-type]
                median = statistics.median(values)
                dprs = {float(s["dpr"]) for s in samples}  # type: ignore[arg-type]
                ok = median < TARGET_PERCENT
                rows.append(
                    {
                        "scale": scale,
                        "probe": name,
                        "median_percent": round(median, 3),
                        "samples_percent": [round(v, 3) for v in values],
                        "device_pixel_ratio": sorted(dprs),
                        "under_target": ok,
                        "raw": samples,
                    }
                )
                shown = ", ".join(f"{v:.2f}" for v in values)
                print(
                    f"{float(scale) * 100:>5.0f}%  {name:<20} {median:>9.2f}  {shown:<36} "
                    f"{max(dprs):>5.2f}  {'under target' if ok else 'OVER TARGET'}",
                    flush=True,
                )
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, KeyError) as exc:
        print(f"PROBE FAILED: {exc}", file=sys.stderr)
        return 2
    finally:
        if args.json is not None:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            report = {
                "target_percent": TARGET_PERCENT,
                "runs": args.runs,
                "seconds": float(args.seconds),
                "observational": args.observational,
                "platform": "offscreen (NOVA's own work; not the Windows compositor)",
                "results": rows,
            }
            args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    over = [r for r in rows if not r["under_target"]]
    if args.observational:
        print("Observational run: numbers may be noisy while other programs are running.")
        return 0
    if over:
        print(f"{len(over)} median(s) over the target.")
    else:
        print("All medians under the target.")
    return 0 if not over else 1


if __name__ == "__main__":
    sys.exit(main())
