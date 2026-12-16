import concurrent.futures
import urllib.error
import runner_relay as snap
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

ROWS = Path("batches/b23.tsv").read_text(encoding="utf-8-sig").splitlines()
SAMPLE = [*range(333, 342), 343]


def fetch(option, directory, filename):
    url = option["url"]
    if not url.startswith("https://"):
        raise ValueError("invalid_media_url")
    proc = subprocess.run([
        "aria2c", "--no-conf", "--max-tries=1", "--timeout=25", "--connect-timeout=10",
        "-x16", "-s16", "-k1M", "--file-allocation=none", "--user-agent=" + snap.UA,
        "--referer=" + snap.REF["Referer"], "-d", directory, "-o", filename, "--", url
    ], capture_output=True, timeout=150)
    if proc.returncode:
        for status in ("429", "403", "503"):
            if ("status=" + status).encode() in proc.stdout + proc.stderr:
                raise ValueError("HTTP_" + status)
        raise ValueError("aria2_" + str(proc.returncode))
    return str(Path(directory) / filename)


def check(number):
    stage = "input"
    start = time.monotonic()
    result = {"row": number}
    try:
        video, name = ROWS[number - 1].split("\t")
        if not re.fullmatch(r"[\w-]{11}", video) or not name.endswith(".mp4"):
            raise ValueError("bad_row")
        stage = "snapyt"
        options = snap.opts("https://www.youtube.com/watch?v=" + video)
        picture, audio, combined = snap.pick(options)
        if not options:
            raise ValueError("no_options")
        if not picture or snap.res_of(picture["label"]) != 720:
            raise ValueError("no_720p")
        if not (audio or combined):
            raise ValueError("no_audio")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "video.mp4"
            stage = "video"
            source = fetch(picture, directory, "v.mp4")
            stage = "audio"
            sound = fetch(audio or combined, directory, "a.mp4")
            stage = "mux"
            subprocess.run(["ffmpeg", "-v", "error", "-i", source, "-i", sound,
                            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(path)],
                           capture_output=True, check=True, timeout=60)
            result["download_s"] = round(time.monotonic() - start, 2)
            stage = "quality"
            streams = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)
            ], timeout=30))["streams"]
            tracks = {item["codec_type"]: item for item in streams}
            picture, sound = tracks["video"], tracks["audio"]
            if picture["height"] != 720 or picture["codec_name"] != "h264" or sound["codec_name"] != "aac":
                raise ValueError("wrong_tracks")
            for field, threshold in (("start_time", 0.1), ("duration", 0.25)):
                if abs(float(picture[field]) - float(sound[field])) > threshold:
                    raise ValueError("mismatch_" + field)
            result["bytes"] = path.stat().st_size
            stage = "verified"
    except urllib.error.HTTPError as error:
        result["error"] = "HTTP_" + str(error.code)
    except Exception as error:
        result["error"] = str(error)[:80] if type(error) is ValueError else type(error).__name__
    result["stage"] = stage
    result["elapsed"] = round(time.monotonic() - start, 2)
    print("SAMPLE " + json.dumps(result), flush=True)
    return result


def run_sample():
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(SAMPLE), 4):
            group = list(pool.map(check, SAMPLE[start:start + 4]))
            results.extend(group)
            if any(item.get("error") in {"HTTP_403", "HTTP_429", "HTTP_503"} for item in group):
                print("::error::SnapYT or media host refused the request. Sample stopped.")
                break
    received = sum(item["stage"] == "verified" for item in results)
    print("VERIFIED", received, "FAILED", len(results) - received, "UNTESTED", SAMPLE[len(results):])
    return received == len(SAMPLE)


if __name__ == "__main__":
    raise SystemExit(int(not run_sample()))
