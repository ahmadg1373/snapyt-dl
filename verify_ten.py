import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

TOKEN = os.environ.pop("RELAY_TOKEN")
ROWS = Path("batches/b23.tsv").read_text(encoding="utf-8-sig").splitlines()
SAMPLE = [*range(333, 342), 343]


def transfer(path):
    sent = 0
    connection = http.client.HTTPSConnection("snapyt-h1.chbkn.dev", timeout=45)
    try:
        with path.open("rb") as source:
            while data := source.read(1024 * 1024):
                connection.request("POST", "/speed", data, {"x-relay-token": TOKEN})
                response = connection.getresponse()
                if response.status != 200:
                    raise ValueError("HTTP_%d" % response.status)
                receipt = json.loads(response.read())
                if receipt.get("ok") is not True or receipt.get("bytes") != len(data):
                    raise ValueError("bad_receipt")
                sent += len(data)
    finally:
        connection.close()
    if sent != path.stat().st_size or not sent:
        raise ValueError("incomplete")
    return sent


def check(number):
    stage = "input"
    start = time.monotonic()
    result = {"row": number}
    try:
        video, name = ROWS[number - 1].split("\t")
        if not re.fullmatch(r"[\w-]{11}", video) or not name.endswith(".mp4"):
            raise ValueError("bad_row")
        stage = "download"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "video.mp4"
            proc = subprocess.run([
                "yt-dlp", "--ignore-config", "--no-playlist", "--no-progress",
                "--no-warnings", "--retries", "0", "--fragment-retries", "0",
                "--abort-on-unavailable-fragments", "--socket-timeout", "20",
                "-f", "bv[height=720][vcodec^=avc1]+ba[ext=m4a]/b[height=720][ext=mp4]",
                "--merge-output-format", "mp4", "-o", str(path),
                "https://www.youtube.com/watch?v=" + video
            ], capture_output=True, text=True, timeout=180)
            if proc.returncode:
                for reason in ("not a bot", "HTTP Error 429", "HTTP Error 403",
                               "Requested format is not available", "Video unavailable",
                               "Private video", "Sign in", "timed out"):
                    if reason.lower() in proc.stderr.lower():
                        raise ValueError(reason)
                raise ValueError("download_rc_%d" % proc.returncode)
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
            stage = "transfer"
            tick = time.monotonic()
            result["bytes"] = transfer(path)
            result["transfer_s"] = round(time.monotonic() - tick, 2)
            stage = "received"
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
            if any(item.get("error") in {"not a bot", "Sign in", "HTTP Error 429"} for item in group):
                print("::error::YouTube requires confirmation or has limited requests. Sample paused.")
                break
    received = sum(item["stage"] == "received" for item in results)
    print("RECEIVED", received, "FAILED", len(results) - received, "UNTESTED", SAMPLE[len(results):])
    return received == len(SAMPLE)


if __name__ == "__main__":
    raise SystemExit(int(not run_sample()))
