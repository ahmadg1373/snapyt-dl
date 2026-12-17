#!/usr/bin/env python3
"""Downloader that runs OUTSIDE Iran and hands files to the Chabokan relay.

Flow per item:  SnapYT (720p H.264 + AAC mux)  ->  POST to RELAY_URL  ->  done
Fallbacks:      SnapYT with fewer connections   ->  yt-dlp direct  ->  yt-dlp+proxy

No FTP credentials exist here. The relay (inside Iran) is the only writer.

Limit reporting: every SnapYT block/failure is timestamped. When enough
distinct blocks happen inside LIMIT_WINDOW seconds the run raises a LIMIT
alert immediately (file + stdout marker) and switches to the fallback chain.
"""
import os
import re
import sys
import json
import time
import html as H
import shutil
import threading
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

BASE = "https://www.snapyt.app"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
REF = {"Referer": BASE + "/video-preview/", "Accept": "*/*", "User-Agent": UA}

TAG = os.environ.get("TAG", "run")
K = int(os.environ.get("K", "3"))
PAIRS = os.environ.get("PAIRS", "/app/%s.tsv" % TAG)
DONE_NAMES = os.environ.get("DONE_NAMES", "")
WORKROOT = os.environ.get("WORKROOT", "/tmp/work")
OUTDIR = os.environ.get("OUTDIR", "/app/out")
CS = int(os.environ.get("CHUNK_MB", "4")) * 1024 * 1024
VNW = int(os.environ.get("VNW", "8"))
ANW = int(os.environ.get("ANW", "2"))
DEADLINE = int(os.environ.get("DEADLINE", "900"))
SHARD = int(os.environ.get("SHARD", "0"))
SHARDS = max(1, int(os.environ.get("SHARDS", "1")))

RELAY_URL = os.environ.get("RELAY_URL", "")
RELAY_TOKEN = os.environ.get("RELAY_TOKEN", "")
RELAY_TIMEOUT = int(os.environ.get("RELAY_TIMEOUT", "3600"))
UPCHUNK = int(os.environ.get("UPCHUNK_MB", "1")) * 1024 * 1024
UP_TRIES = int(os.environ.get("UP_TRIES", "15"))
FTP_DIR = os.environ.get("FTP_DIR", "wrestling-ftp/UWW")

LIMIT_N = int(os.environ.get("LIMIT_N", "6"))
LIMIT_WINDOW = int(os.environ.get("LIMIT_WINDOW", "150"))
LIMIT_COOLDOWN = int(os.environ.get("LIMIT_COOLDOWN", "600"))
PROXY = os.environ.get("PROXY", "")

UPLOG = os.path.join(OUTDIR, "%s_done.tsv" % TAG)
FAILLOG = os.path.join(OUTDIR, "%s_fail.tsv" % TAG)
SKIPLOG = os.path.join(OUTDIR, "%s_skip.tsv" % TAG)
RUNLOG = os.path.join(OUTDIR, "%s.log" % TAG)
LIMITLOG = os.path.join(OUTDIR, "%s_limit.txt" % TAG)

LOCK = threading.Lock()
RETRY = [0]
PAUSE = [0.0]
BLOCKS = []
LIMITED = [False]
LIMIT_UNTIL = [0.0]
SRC = [{"snapyt": 0, "ytdlp": 0}]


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


def raise_limit(reason):
    """Record a SnapYT limit and alert once, immediately."""
    LIMIT_UNTIL[0] = time.time() + LIMIT_COOLDOWN
    if LIMITED[0]:
        return
    LIMITED[0] = True
    msg = ("SNAPYT-LIMIT %s at %s (blocks=%d in %ds)"
           % (reason, time.strftime("%H:%M:%S"), len(BLOCKS), LIMIT_WINDOW))
    try:
        os.makedirs(OUTDIR, exist_ok=True)
        with open(LIMITLOG, "w") as fh:
            fh.write(msg + "\n")
    except Exception:
        pass
    log("LIMIT-ALERT " + msg)
    print("::error title=SnapYT limit::" + msg, flush=True)
    del BLOCKS[:]


def limited_now():
    return time.time() < LIMIT_UNTIL[0]


def note_block(key=None):
    now = time.time()
    BLOCKS.append((now, key))
    while BLOCKS and BLOCKS[0][0] < now - LIMIT_WINDOW:
        BLOCKS.pop(0)
    seen = set(k for _, k in BLOCKS)
    if len(seen) >= LIMIT_N:
        raise_limit("distinct blocks=%d" % len(seen))


def wait_pause():
    while True:
        left = PAUSE[0] - time.time()
        if left <= 0:
            return
        time.sleep(min(10, left))


def get(url, rng=None, timeout=600):
    h = dict(REF)
    if rng:
        h["Range"] = rng
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def opts(url):
    enc = urllib.parse.quote(url, safe="")
    u = BASE + "/video-preview/?q=" + enc
    d = urllib.request.urlopen(urllib.request.Request(
        u, headers={"User-Agent": UA, "Accept": "text/html"}), timeout=60
    ).read().decode("utf-8", "ignore")
    if "data-force" not in d:
        m = re.search(r'name="nonce" value="([^"]+)"', d)
        if m:
            body = ("action=vd_fresh_links&q=" + enc + "&nonce=" + m.group(1)).encode()
            d = urllib.request.urlopen(urllib.request.Request(
                BASE + "/wp-admin/admin-ajax.php", data=body,
                headers={"User-Agent": UA,
                         "Content-Type": "application/x-www-form-urlencoded",
                         "Referer": BASE + "/video-preview/"}),
                timeout=120).read().decode("utf-8", "ignore")
    out = []
    for o in re.findall(r"<option[^>]*>", d):
        def g(k):
            m = re.search(r'%s="([^"]*)"' % k, o)
            return m.group(1) if m else ""
        f = g("data-force")
        if f:
            out.append({"kind": g("data-kind"), "ext": g("data-ext"),
                        "label": g("data-label"), "url": H.unescape(f)})
    return out


def size_of(url, tries=5):
    for _ in range(tries):
        wait_pause()
        try:
            r = get(url, "bytes=0-0", 30)
            cr = r.headers.get("content-range")
            if r.status == 206 and cr:
                return int(cr.split("/")[-1])
            cl = r.headers.get("content-length")
            if r.status == 200 and cl:
                return int(cl)
        except Exception:
            pass
        time.sleep(2)
    return 0


def chunk(url, out, total, nw=4, attempts=7):
    pdir = out + ".parts"
    os.makedirs(pdir, exist_ok=True)
    nch = (total + CS - 1) // CS
    q = list(range(nch))
    ql = threading.Lock()
    bad = [False]

    def run():
        while True:
            with ql:
                if not q:
                    return
                i = q.pop(0)
            a = i * CS
            b = min(total - 1, a + CS - 1)
            w = b - a + 1
            p = "%s/%05d" % (pdir, i)
            ok = False
            for att in range(attempts):
                if bad[0]:
                    return
                if os.path.exists(p) and os.path.getsize(p) == w:
                    ok = True
                    break
                wait_pause()
                try:
                    r = get(url, "bytes=%d-%d" % (a, b), 120)
                    data = r.read()
                    if len(data) == w:
                        with open(p, "wb") as fh:
                            fh.write(data)
                        ok = True
                        break
                except urllib.error.HTTPError as he:
                    if he.code == 416:
                        bad[0] = True
                        return
                    with LOCK:
                        RETRY[0] += 1
                except Exception:
                    with LOCK:
                        RETRY[0] += 1
                time.sleep(min(2 + 3 * att, 12))
            if not ok and not bad[0]:
                note_block(url)

    ths = [threading.Thread(target=run) for _ in range(max(1, nw))]
    [t.start() for t in ths]
    [t.join() for t in ths]
    if bad[0]:
        return 0
    with open(out, "wb") as o:
        for i in range(nch):
            p = "%s/%05d" % (pdir, i)
            w = min(total - 1, (i + 1) * CS - 1) - i * CS + 1
            if not os.path.exists(p) or os.path.getsize(p) != w:
                return 0
            with open(p, "rb") as src:
                shutil.copyfileobj(src, o, 1 << 20)
    shutil.rmtree(pdir, ignore_errors=True)
    return os.path.getsize(out)


def dl(vid, selector, out, nw, jw, tries=4):
    for t in range(tries):
        wait_pause()
        try:
            O = opts("https://www.youtube.com/watch?v=" + vid)
        except Exception as e:
            jw("opts err " + str(e)[:100])
            note_block(vid + "|opts")
            time.sleep(5)
            continue
        opt = selector(O)
        if not opt:
            jw("no option try %d" % (t + 1))
            note_block(vid + "|noopt")
            time.sleep(5)
            continue
        total = size_of(opt["url"])
        if not total:
            note_block(vid + "|size")
            continue
        meta = out + ".total"
        if os.path.exists(meta):
            try:
                if open(meta).read().strip() != str(total):
                    shutil.rmtree(out + ".parts", ignore_errors=True)
            except Exception:
                pass
        with open(meta, "w") as fh:
            fh.write(str(total))
        got = chunk(opt["url"], out, total, nw)
        if got == total:
            return total
        note_block(vid + "|chunk")
        jw("incomplete try %d got=%d want=%d" % (t + 1, got, total))
        time.sleep(4)
    return 0


def res_of(label):
    m = re.search(r"(\d{3,4})p", label)
    return int(m.group(1)) if m else 0


def pick(O):
    vids = [o for o in O if o["kind"] == "video-only" and o["ext"] == "mp4"]
    chosen = None
    for target in (720, 480, 360, 240):
        cand = [o for o in vids if res_of(o["label"]) == target]
        if not cand:
            continue
        avc = [o for o in cand if "AV1" not in o["label"].upper()]
        base = avc or cand
        plain = [o for o in base if re.match(r"^\s*\d+p\s", o["label"])]
        chosen = (plain or base)[0]
        break
    auds = [o for o in O if o["kind"] == "audio-only" and o["ext"] == "m4a"]
    a129 = [o for o in auds if re.search(r"1[23]\d kbps", o["label"])]
    audio = (a129 or auds or [None])[0]
    prog = [o for o in O if o["kind"] == "video+audio" and o["ext"] == "mp4"]
    return chosen, audio, (prog[0] if prog else None)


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


def build_snapyt(vid, name, wdir, jw, vnw=None):
    video = None
    for attempt in range(5):
        try:
            O = opts("https://www.youtube.com/watch?v=" + vid)
        except Exception as e:
            jw("opts error " + str(e)[:120])
            note_block(vid + "|opts")
            O = []
        video, _, _ = pick(O)
        if video and res_of(video["label"]) >= 720:
            break
        jw("no 720p yet (attempt %d)" % (attempt + 1))
        time.sleep(6)
    if not video:
        jw("no video option")
        return None
    if res_of(video["label"]) < 720:
        jw("no 720p available (best=%s)" % video["label"])
        return None
    jw("pick %s" % video["label"])
    vp = os.path.join(wdir, "v.mp4")
    ap = os.path.join(wdir, "a.m4a")
    vs = dl(vid, lambda O: pick(O)[0], vp, vnw or VNW, jw)
    jw("vsize %d" % vs)
    if not vs:
        return None
    as_ = dl(vid, lambda O: pick(O)[1], ap, ANW, jw, tries=3)
    jw("asize %d" % as_)
    if not as_:
        pp = os.path.join(wdir, "p.mp4")
        ps = dl(vid, lambda O: pick(O)[2], pp, 4, jw, tries=3)
        jw("psize %d" % ps)
        if not ps:
            return None
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", pp,
                        "-vn", "-c:a", "copy", ap])
        if not os.path.exists(ap) or os.path.getsize(ap) == 0:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", pp,
                            "-vn", "-c:a", "aac", "-b:a", "128k", ap])
        try:
            os.remove(pp)
        except Exception:
            pass
    out = os.path.join(wdir, name)
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", vp,
                        "-i", ap, "-c", "copy", "-movflags", "+faststart", out],
                       capture_output=True, text=True)
    if not os.path.exists(out) or os.path.getsize(out) < 200000:
        jw("mux failed " + (r.stderr or "")[-200:])
        return None
    dur, err = probe_ok(out)
    if dur is None:
        jw(err)
        return None
    for p in (vp, ap):
        try:
            os.remove(p)
        except Exception:
            pass
    return (out, video["label"], dur)


def build_ytdlp(vid, name, wdir, jw, proxy=""):
    exe = shutil.which("yt-dlp")
    if not exe:
        jw("yt-dlp not installed")
        return None
    out = os.path.join(wdir, name)
    cmd = [exe, "--no-playlist", "--no-progress", "--no-warnings",
           "-f", "bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/b[height<=720]/bv*[height<=720]+ba",
           "--merge-output-format", "mp4", "-o", out]
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append("https://www.youtube.com/watch?v=" + vid)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if not os.path.exists(out) or os.path.getsize(out) < 200000:
        jw("yt-dlp failed " + (r.stderr or "")[-200:])
        return None
    dur, err = probe_ok(out)
    if dur is None:
        jw("yt-dlp " + err)
        return None
    return (out, "yt-dlp", dur)


def _relay_post(data, name, offset, total, timeout):
    hdrs = {
        "x-relay-token": RELAY_TOKEN,
        "x-name": urllib.parse.quote(name, safe=""),
        "x-dir": FTP_DIR,
        "content-type": "application/octet-stream",
        "content-length": str(len(data)),
        "x-offset": str(offset),
        "x-total": str(total),
    }
    req = urllib.request.Request(RELAY_URL, data=data, headers=hdrs, method="POST")
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as he:
        return he.code, he.read().decode("utf-8", "ignore")


def relay_put(path, name):
    """Resumable chunked upload: short requests survive gateway timeouts."""
    if not RELAY_URL or not RELAY_TOKEN:
        raise RuntimeError("RELAY_URL/RELAY_TOKEN missing")
    size = os.path.getsize(path)
    offset = 0
    fails = 0
    with open(path, "rb") as fh:
        while offset < size:
            fh.seek(offset)
            data = fh.read(min(UPCHUNK, size - offset))
            try:
                code, body = _relay_post(data, name, offset, size, 300)
            except Exception as e:
                code, body = 0, str(e)[:200]
            try:
                j = json.loads(body)
            except Exception:
                j = {}
            if code == 200 and j.get("ok"):
                if j.get("partial"):
                    offset = int(j.get("offset", offset + len(data)))
                    fails = 0
                    continue
                if int(j.get("size", -1)) != size:
                    raise RuntimeError("relay size mismatch %s vs %d" % (j.get("size"), size))
                return size
            if code == 409 and isinstance(j.get("offset"), int):
                offset = j["offset"]
                fails = 0
                continue
            fails += 1
            if fails >= UP_TRIES:
                raise RuntimeError("relay upload failed after %d tries: %s %s" % (
                    fails, code, body[:200]))
            time.sleep(min(2 + fails, 15))
    raise RuntimeError("relay upload ended without confirmation")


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
    jw("START vid=%s" % vid)
    info = None

    att = 0
    while not info and att < 4 and time.time() - t0 < DEADLINE:
        if limited_now():
            wait = min(LIMIT_UNTIL[0] - time.time(), DEADLINE - (time.time() - t0))
            if wait <= 0:
                jw("cooldown exceeds deadline")
                break
            jw("snapyt cooling down %.0fs" % wait)
            time.sleep(min(wait, 60))
            continue
        try:
            info = build_snapyt(vid, name, wdir, jw)
        except Exception as e:
            jw("EXC " + str(e)[:200])
            info = None
        if info:
            SRC[0]["snapyt"] += 1
            break
        att += 1
        jw("snapyt attempt %d failed" % att)
        time.sleep(4)

    if not info and os.environ.get("YTDLP_FALLBACK") == "1":
        jw("fallback: yt-dlp")
        try:
            info = build_ytdlp(vid, name, wdir, jw, PROXY)
        except Exception as e:
            jw("ytdlp EXC " + str(e)[:200])
            info = None
        if info:
            SRC[0]["ytdlp"] += 1

    if not info:
        append(FAILLOG, "FAILDL\t%s\t%s" % (name, vid))
        log("FAILDL %s" % name)
        shutil.rmtree(wdir, ignore_errors=True)
        return

    out = info[0]
    size = os.path.getsize(out)
    log("BUILT %s %d %s dur=%.0fs in %.0fs retries=%d" % (
        name, size, info[1], info[2], time.time() - t0, RETRY[0]))
    try:
        relay_put(out, name)
        append(UPLOG, "%s\t%d" % (name, size))
        log("DONE %s %d in %.0fs" % (name, size, time.time() - t0))
    except Exception as e:
        append(FAILLOG, "UPFAIL\t%s\t%s" % (name, str(e)[:160]))
        log("UPFAIL %s %s" % (name, str(e)[:160]))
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
    log("RUN-START total=%d preskip=%d todo=%d K=%d shard=%d/%d relay=%s" % (
        len(pairs), len(pairs) - len(todo), len(todo), K, SHARD, SHARDS, RELAY_URL))

    def safe_job(p):
        try:
            job(p)
        except Exception as e:
            append(FAILLOG, "EXC\t%s\t%s" % (p[1], str(e)[:120]))
            log("JOB-EXC %s %s" % (p[1], str(e)[:120]))

    with ThreadPoolExecutor(max_workers=K) as ex:
        list(ex.map(safe_job, todo))

    def cnt(p):
        return sum(1 for _ in open(p)) if os.path.exists(p) else 0
    up, fl, sk = cnt(UPLOG), cnt(FAILLOG), cnt(SKIPLOG)
    log("RUN-END done=%d fail=%d skip=%d snapyt=%d ytdlp=%d limited=%s" % (
        up, fl, sk, SRC[0]["snapyt"], SRC[0]["ytdlp"], LIMITED[0]))
    print("::notice title=Summary::done=%d fail=%d snapyt=%d ytdlp=%d limited=%s"
          % (up, fl, SRC[0]["snapyt"], SRC[0]["ytdlp"], LIMITED[0]))


if __name__ == "__main__":
    main()
