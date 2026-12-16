#!/usr/bin/env python3
"""yt-dlp based downloader that runs OUTSIDE Iran and hands files to the Chabokan relay.

Env:
  TAG             batch name (pairs file is /app/<TAG>.tsv)
  K               parallel jobs (default 4)
  WORKROOT        scratch dir
  OUTDIR          log dir
  RELAY_URL       https endpoint of the Chabokan relay
  RELAY_TOKEN     relay shared secret
  FTP_DIR         target directory on FTP (default wrestling-ftp/UWW)
  SHARD/SHARDS    sharding
  CF, VNW         concurrent fragments / video connections (default 16)
  PROXY           optional proxy for yt-dlp
  DONE_NAMES      optional file of names already present on FTP
  DEADLINE        per-item soft deadline (seconds)
"""
import os
import re
import json
import time
import shutil
import threading
import subprocess
import urllib.parse
import urllib.request
import urllib.error
import http.client
from concurrent.futures import ThreadPoolExecutor

TAG = os.environ.get("TAG", "run")
K = int(os.environ.get("K", "4"))
PAIRS = os.environ.get("PAIRS", "/app/%s.tsv" % TAG)
DONE_NAMES = os.environ.get("DONE_NAMES", "")
WORKROOT = os.environ.get("WORKROOT", "/tmp/work")
OUTDIR = os.environ.get("OUTDIR", "/app/out")
SHARD = int(os.environ.get("SHARD", "0"))
SHARDS = max(1, int(os.environ.get("SHARDS", "1")))
CF = int(os.environ.get("CF", "16"))
PROXY = os.environ.get("PROXY", "")
DEADLINE = int(os.environ.get("DEADLINE", "1800"))

RELAY_URL = os.environ.get("RELAY_URL", "")
RELAY_TOKEN = os.environ.get("RELAY_TOKEN", "")
RELAY_TIMEOUT = int(os.environ.get("RELAY_TIMEOUT", "3600"))
RELAY_CHUNK = int(os.environ.get("RELAY_CHUNK_MB", "8")) * 1024 * 1024
FTP_DIR = os.environ.get("FTP_DIR", "wrestling-ftp/UWW")

UPLOG = os.path.join(OUTDIR, "%s_done.tsv" % TAG)
FAILLOG = os.path.join(OUTDIR, "%s_fail.tsv" % TAG)
RUNLOG = os.path.join(OUTDIR, "%s.log" % TAG)
LOCK = threading.Lock()
COUNTERS = {"ok": 0, "fail": 0, "bytes": 0, "secs": 0.0}


def log(line):
    with LOCK:
        try:
            os.makedirs(OUTDIR, exist_ok=True)
            with open(RUNLOG, "a") as fh:
                fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
        except Exception:
            pass
        print(line, flush=True)


def append(p, line):
    with LOCK:
        try:
            os.makedirs(OUTDIR, exist_ok=True)
            with open(p, "a") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def probe_ok(path):
    pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                         "stream=codec_type,duration", "-of", "csv=p=0", path],
                        capture_output=True, text=True).stdout
    durs = {}
    for ln in pr.splitlines():
        p = ln.split(",")
        if len(p) >= 2 and p[0] in ("video", "audio"):
            try:
                durs[p[0]] = float(p[1])
            except Exception:
                pass
    if "video" not in durs or "audio" not in durs:
        return None, "probe failed " + pr.replace("\n", " ")[:120]
    if abs(durs["video"] - durs["audio"]) > 10:
        return None, "duration mismatch v=%.1f a=%.1f" % (durs["video"], durs["audio"])
    if durs["video"] < 5:
        return None, "too short %.1fs" % durs["video"]
    return durs["video"], ""


def build(vid, name, wdir, jw):
    exe = shutil.which("yt-dlp")
    if not exe:
        jw("yt-dlp not installed")
        return None
    out = os.path.join(wdir, name)
    cmd = [exe, "--no-playlist", "--no-progress", "--no-warnings",
           "--concurrent-fragments", str(CF),
           "--retries", "10", "--fragment-retries", "20",
           "--socket-timeout", "30",
           "-f", "bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b",
           "--merge-output-format", "mp4", "-o", out]
    if os.path.exists("cookies.txt"):
        cmd += ["--cookies", "cookies.txt"]
    if PROXY:
        cmd += ["--proxy", PROXY]
    cmd.append("https://www.youtube.com/watch?v=" + vid)
    t0 = time.time()
    r = None
    for att in range(4):
        try:
            os.path.exists(out) and os.remove(out)
        except Exception:
            pass
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=DEADLINE + 600)
        if os.path.exists(out) and os.path.getsize(out) >= 200000:
            break
        err = (r.stderr or "")
        transient = ("Video unavailable" in err or "not a bot" in err
                     or "confirm you" in err or "HTTP Error 429" in err
                     or "Too Many Requests" in err or "timed out" in err.lower()
                     or "Failed to extract any player response" in err
                     or "This content isn't available" in err
                     or "This video is unavailable" in err
                     or "Please sign in" in err
                     or "HTTP Error 403" in err
                     or "Unable to download API page" in err)
        msg = "yt-dlp failed rc=%d %.0fs %s" % (r.returncode, time.time() - t0, err[-800:])
        jw(msg)
        log("DLERR %s att=%d :: %s" % (name, att + 1, msg.replace("\n", " | ")[:400]))
        if not transient or att == 3:
            return None
        time.sleep(20 + 20 * att)
    secs = time.time() - t0
    if not os.path.exists(out) or os.path.getsize(out) < 200000:
        return None
    dur, err = probe_ok(out)
    if dur is None:
        jw("yt-dlp " + err)
        return None
    return (out, os.path.getsize(out), dur, secs)


def relay_put(path, name):
    if not RELAY_URL or not RELAY_TOKEN:
        raise RuntimeError("RELAY_URL/RELAY_TOKEN missing")
    size = os.path.getsize(path)
    u = urllib.parse.urlsplit(RELAY_URL)
    req_path = u.path or "/relay"

    def new_conn():
        if u.scheme == "https":
            return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=RELAY_TIMEOUT)
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=RELAY_TIMEOUT)

    hdrs_base = {
        "x-relay-token": RELAY_TOKEN,
        "x-name": urllib.parse.quote(name, safe=""),
        "x-dir": FTP_DIR,
        "content-type": "application/octet-stream",
    }
    # Chunked + resumable upload: each request carries x-offset/x-total. If the
    # link drops mid-chunk the relay answers 409 with its true offset and we
    # continue from there instead of restarting the whole file.
    # One persistent TLS connection is reused across chunks so TCP keeps its
    # window grown; a fresh connection per chunk throttles badly on this path.
    offset = 0
    attempts = 0
    conn = None

    def drop_conn():
        nonlocal conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None

    with open(path, "rb") as fh:
        while offset < size:
            chunk_len = min(RELAY_CHUNK, size - offset)
            fh.seek(offset)
            data = fh.read(chunk_len)
            hdrs = dict(hdrs_base)
            hdrs["x-offset"] = str(offset)
            hdrs["x-total"] = str(size)
            hdrs["content-length"] = str(len(data))
            hdrs["connection"] = "keep-alive"
            try:
                if conn is None:
                    conn = new_conn()
                conn.request("POST", req_path, body=data, headers=hdrs)
                resp = conn.getresponse()
                code = resp.status
                body = resp.read().decode("utf-8", "ignore")
                if resp.will_close:
                    drop_conn()
                try:
                    j = json.loads(body)
                except Exception:
                    j = {}
                if code == 409 and "offset" in j:
                    offset = int(j["offset"])
                    continue
                if code != 200:
                    attempts += 1
                    if attempts > 60:
                        raise RuntimeError("relay %d %s" % (code, body[:200]))
                    if "offset" in j:
                        offset = int(j["offset"])
                    time.sleep(min(10, 1 + attempts))
                    continue
            except Exception as e:
                drop_conn()
                attempts += 1
                if attempts > 60:
                    raise RuntimeError(str(e)[:200])
                time.sleep(min(10, 1 + attempts))
                continue
            if not j.get("ok"):
                attempts += 1
                if attempts > 60:
                    raise RuntimeError("relay rejected " + str(j.get("err"))[:200])
                if "offset" in j:
                    offset = int(j["offset"])
                time.sleep(2)
                continue
            if j.get("partial"):
                offset = int(j.get("offset", offset + len(data)))
                continue
            if int(j.get("size", -1)) != size:
                raise RuntimeError("relay size mismatch %s vs %d" % (j.get("size"), size))
            drop_conn()
            return size
    drop_conn()
    return size


def _relay_base():
    return RELAY_URL.rsplit("/", 1)[0]


def relay_has(name, size, tries=1):
    """Ask the relay whether `name` already exists with exactly `size` bytes."""
    url = "%s/ls?token=%s&dir=%s" % (_relay_base(), urllib.parse.quote(RELAY_TOKEN, safe=""),
                                     urllib.parse.quote(FTP_DIR, safe=""))
    for _ in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=180) as r:
                j = json.loads(r.read().decode("utf-8", "ignore"))
            names = j.get("names") or {}
            return int(names.get(name, -1)) == int(size)
        except Exception:
            time.sleep(3)
    return False


def relay_deliver(path, name, jw):
    """Upload with verification. A broken pipe still counts if the file landed."""
    size = os.path.getsize(path)
    if relay_has(name, size):
        jw("already on FTP, skipping upload")
        return size
    last = None
    for att in range(4):
        try:
            return relay_put(path, name)
        except Exception as e:
            last = e
            jw("upload attempt %d failed: %s" % (att + 1, str(e)[:120]))
            if relay_has(name, size, tries=4):
                jw("verified on FTP after error (attempt %d)" % (att + 1))
                return size
            time.sleep(5 + 5 * att)
    raise RuntimeError(str(last)[:200])


def job(pair):
    vid, name = pair
    wdir = os.path.join(WORKROOT, re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80])
    shutil.rmtree(wdir, ignore_errors=True)
    os.makedirs(wdir, exist_ok=True)
    jlog = os.path.join(wdir, "job.log")

    def jw(m):
        try:
            with open(jlog, "a") as fh:
                fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), m))
        except Exception:
            pass

    t0 = time.time()
    info = None
    try:
        info = build(vid, name, wdir, jw)
    except Exception as e:
        jw("EXC " + str(e)[:200])
    if not info:
        append(FAILLOG, "FAILDL\t%s\t%s" % (name, vid))
        log("FAILDL %s" % name)
        with LOCK:
            COUNTERS["fail"] += 1
        shutil.rmtree(wdir, ignore_errors=True)
        return
    out, size, dur, secs = info
    mbps = size / 1048576.0 / max(secs, 0.001)
    log("BUILT %s %dMB dur=%.0fs in %.0fs (%.1f MB/s)" % (name, size // 1048576, dur, secs, mbps))
    try:
        relay_deliver(out, name, jw)
        append(UPLOG, "%s\t%d" % (name, size))
        with LOCK:
            COUNTERS["ok"] += 1
            COUNTERS["bytes"] += size
            COUNTERS["secs"] += secs
        log("DONE %s total %.0fs" % (name, time.time() - t0))
    except Exception as e:
        append(FAILLOG, "UPFAIL\t%s\t%s" % (name, str(e)[:160]))
        log("UPFAIL %s %s" % (name, str(e)[:160]))
        with LOCK:
            COUNTERS["fail"] += 1
    shutil.rmtree(wdir, ignore_errors=True)


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    shutil.rmtree(WORKROOT, ignore_errors=True)
    os.makedirs(WORKROOT, exist_ok=True)
    done = set()
    if DONE_NAMES and os.path.exists(DONE_NAMES):
        for line in open(DONE_NAMES, encoding="utf-8-sig"):
            s = line.strip()
            if s:
                done.add(s)
    pairs = []
    for line in open(PAIRS, encoding="utf-8-sig"):
        line = line.rstrip("\n").replace("\ufeff", "")
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        pairs.append((parts[0].strip(), parts[1].strip()))
    todo = [p for p in pairs if p[1] not in done]
    if SHARDS > 1:
        todo = [p for i, p in enumerate(todo) if i % SHARDS == SHARD]
    log("RUN-START pairs=%d todo=%d K=%d cf=%d shard=%d/%d relay=%s cookies=%s deno=%s" % (
        len(pairs), len(todo), K, CF, SHARD, SHARDS, RELAY_URL, os.path.exists("cookies.txt"),
        shutil.which("deno")))

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=K) as ex:
        list(ex.map(job, todo))
    el = time.time() - t0
    rate = COUNTERS["ok"] / el * 3600 if el else 0
    log("RUN-END ok=%d fail=%d gb=%.1f elapsed=%.0fs rate=%.0f files/h avg=%.1f MB/s" % (
        COUNTERS["ok"], COUNTERS["fail"], COUNTERS["bytes"] / 1073741824.0, el, rate,
        (COUNTERS["bytes"] / 1048576.0 / max(COUNTERS["secs"], 0.001))))
    print("::notice title=Summary::ok=%d fail=%d rate=%.0f/h" % (
        COUNTERS["ok"], COUNTERS["fail"], rate))


if __name__ == "__main__":
    main()
