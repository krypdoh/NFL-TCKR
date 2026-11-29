"""Split All 2025 NFL Touchdown Songs.mp3 into audio/td/{Nick}.mp3 via timestamps.txt.

Requires ffmpeg on PATH. Re-run after editing timestamps.txt.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "All 2025 NFL Touchdown Songs.mp3")
STAMPS = os.path.join(HERE, "timestamps.txt")
OUT_DIR = os.path.join(HERE, "td")


def main():
    if not os.path.isfile(SRC):
        print(f"missing source: {SRC}", file=sys.stderr)
        return 1
    if not os.path.isfile(STAMPS):
        print(f"missing timestamps: {STAMPS}", file=sys.stderr)
        return 1
    entries = []
    with open(STAMPS, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^(\d+):(\d+)\s+(.+)$", line)
            if not m:
                continue
            mm, ss, full = int(m.group(1)), int(m.group(2)), m.group(3).strip()
            nick = full.split()[-1]
            entries.append((nick, mm * 60 + ss))
    total = float(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                SRC,
            ],
            text=True,
        ).strip()
    )
    os.makedirs(OUT_DIR, exist_ok=True)
    print(f"source {total:.1f}s → {len(entries)} clips in {OUT_DIR}")
    for i, (nick, start) in enumerate(entries):
        end = entries[i + 1][1] if i + 1 < len(entries) else total
        out = os.path.join(OUT_DIR, f"{nick}.mp3")
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            SRC,
            "-ss",
            f"{start:.3f}",
            "-to",
            f"{end:.3f}",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "3",
            out,
        ]
        r = subprocess.run(cmd)
        status = "OK" if r.returncode == 0 else "FAIL"
        print(f"{status:4} {nick:12} {start:6.1f}-{end:6.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
