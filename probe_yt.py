#!/usr/bin/env python3
"""Probe yt-dlp client configurations from a foreign (datacenter) IP.

Usage: python probe_yt.py <video_id> <config_name>

Environment:
  USE_COOKIES=1   -> add --cookies cookies.txt (if the file exists)
  POT_BASE=<url>  -> add youtubepot-bgutilhttp:base_url=<url>
"""
import os
import subprocess
import sys
import time

CONFIGS = {
    "default": [],
    "web_nopotoken": ["--extractor-args", "youtube:player_client=web;fetch_pot=never"],
    "web_embedded": ["--extractor-args", "youtube:player_client=web_embedded"],
    "tv_embedded": ["--extractor-args", "youtube:player_client=tv_embedded"],
    "android": ["--extractor-args", "youtube:player_client=android"],
    "ios": ["--extractor-args", "youtube:player_client=ios"],
    "mweb": ["--extractor-args", "youtube:player_client=mweb"],
    "web_music": ["--extractor-args", "youtube:player_client=web_music"],
    "tv": ["--extractor-args", "youtube:player_client=tv"],
    "android_vr": ["--extractor-args", "youtube:player_client=android_vr"],
    "web_safari": ["--extractor-args", "youtube:player_client=web_safari"],
    "web_pot": ["--extractor-args", "youtube:player_client=web"],
}


def main():
    vid = sys.argv[1]
    cfg = sys.argv[2]
    if cfg not in CONFIGS:
        print("unknown config", cfg)
        return 2
    extra = list(CONFIGS[cfg])
    if os.environ.get("USE_COOKIES") == "1" and os.path.exists("cookies.txt"):
        extra += ["--cookies", "cookies.txt"]
    if os.environ.get("POT_BASE"):
        extra += ["--extractor-args",
                  "youtubepot-bgutilhttp:base_url=" + os.environ["POT_BASE"]]
    cmd = [
        "yt-dlp", "--no-playlist", "--no-progress", "--no-warnings",
        "-f", "bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b",
        "--merge-output-format", "mp4", "-o", "out.mp4",
    ] + extra + ["https://www.youtube.com/watch?v=" + vid]
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True)
    size = os.path.getsize("out.mp4") if os.path.exists("out.mp4") else 0
    secs = time.time() - t0
    print("CFG=%s rc=%d size=%d secs=%.0f" % (cfg, r.returncode, size, secs))
    tail = (r.stderr or "").strip()[-700:]
    print("ERRTAIL:", tail.replace("\n", " | "))
    if size == 0:
        fl = subprocess.run(
            ["yt-dlp", "--no-playlist", "--no-warnings", "-F"] + extra +
            ["https://www.youtube.com/watch?v=" + vid],
            capture_output=True, text=True)
        print("FORMATS:")
        print((fl.stdout or "")[-2500:])
    with open("result.txt", "w") as fh:
        fh.write("CFG=%s rc=%d size=%d secs=%.0f\n%s\n" % (cfg, r.returncode, size, secs, tail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
