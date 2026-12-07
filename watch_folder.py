"""
watch_folder.py - Poll input/ every 5 seconds and run generate_video.py for each new JSON,
one at a time (oldest first).

- A file is only picked up once its size/mtime has been stable for one poll
  (so half-copied files are not read).
- On success generate_video.py moves the JSON to processed/.
- On failure the JSON is renamed to input/<name>.json.error and the log is kept in
  output/logs/, so the watcher never loops on a broken file.

Usage:  python watch_folder.py          (Ctrl+C to stop)
        python watch_folder.py --once   (process what is there now, then exit)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INPUT = ROOT / "input"
LOGS = ROOT / "output" / "logs"
INTERVAL = 5


def ts() -> str:
    return time.strftime("[%Y-%m-%d %H:%M:%S]")


def is_valid_json(p: Path) -> bool:
    try:
        json.loads(p.read_text(encoding="utf-8-sig"))
        return True
    except Exception:
        return False


def run_one(p: Path) -> bool:
    LOGS.mkdir(parents=True, exist_ok=True)
    log_file = LOGS / f"{p.stem}_{time.strftime('%Y%m%d_%H%M%S')}.log"
    print(f"{ts()} START {p.name}  (log: {log_file.relative_to(ROOT)})", flush=True)
    rel = p.relative_to(ROOT).as_posix()
    with open(log_file, "w", encoding="utf-8") as lf:
        proc = subprocess.Popen([sys.executable, "-u", "generate_video.py", rel], cwd=ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        for line in proc.stdout:  # tee to console + log
            print("   " + line, end="", flush=True)
            lf.write(line)
        proc.wait()
    if proc.returncode == 0:
        print(f"{ts()} OK    {p.name}", flush=True)
        return True
    print(f"{ts()} FAIL  {p.name} (exit {proc.returncode})", flush=True)
    if p.exists():
        p.rename(p.with_name(p.name + ".error"))
        print(f"{ts()}       renamed to {p.name}.error - fix it and rename back to .json to retry")
    return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="process current files then exit")
    ap.add_argument("--interval", type=int, default=INTERVAL)
    args = ap.parse_args()
    INPUT.mkdir(exist_ok=True)
    print(f"{ts()} watching {INPUT} every {args.interval}s  (Ctrl+C to stop)", flush=True)
    seen: dict[Path, tuple[int, float]] = {}
    try:
        while True:
            files = sorted(INPUT.glob("*.json"), key=lambda f: f.stat().st_mtime)
            ready = []
            for f in files:
                st = f.stat()
                sig = (st.st_size, st.st_mtime)
                if args.once or seen.get(f) == sig:   # stable since last poll
                    ready.append(f)
                seen[f] = sig
            for f in ready:
                if not f.exists():
                    continue
                if not is_valid_json(f):
                    print(f"{ts()} skip {f.name}: invalid JSON (still being written?)")
                    if args.once:
                        f.rename(f.with_name(f.name + ".error"))
                    continue
                run_one(f)
                seen.pop(f, None)
            seen = {k: v for k, v in seen.items() if k.exists()}
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\n{ts()} stopped")


if __name__ == "__main__":
    main()
