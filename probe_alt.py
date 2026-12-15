#!/usr/bin/env python3
"""Probe third-party YouTube front-ends (no cookies, no yt-dlp) for 720p sources.

Usage: python probe_alt.py <video_id>
Prints one line per endpoint:  OK/FAIL  endpoint  detail
"""
import json
import sys
import time
import urllib.error
import urllib.request

VID = sys.argv[1] if len(sys.argv) > 1 else "zC6PrNvrZFc"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def fetch(url, timeout=25, data=None, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def head_size(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            cr = r.headers.get("content-range")
            if cr:
                return int(cr.split("/")[-1])
            return int(r.headers.get("content-length") or 0)
    except Exception:
        return 0


def report(kind, name, ok, detail):
    print("%-4s %-10s %-40s %s" % ("OK" if ok else "FAIL", kind, name[:40], detail[:160]), flush=True)


def try_invidious():
    names = []
    try:
        st, body = fetch("https://api.invidious.io/instances.json?sort_by=health", 30)
        for row in json.loads(body):
            host, meta = row[0], row[1]
            if meta.get("type") != "https" or meta.get("api") is False:
                continue
            names.append(host)
    except Exception as e:
        print("invidious instance list failed:", str(e)[:120], flush=True)
        names = ["inv.nadeko.net", "invidious.nerdvpn.de", "yewtu.be", "invidious.f5.si"]
    for host in names[:14]:
        try:
            st, body = fetch("https://%s/api/v1/videos/%s" % (host, VID), 25)
            j = json.loads(body)
            fs = j.get("formatStreams") or []
            best = None
            for f in fs:
                if f.get("itag") == "22":
                    best = f
                    break
            if not best:
                for f in fs:
                    if "720p" in (f.get("resolution") or ""):
                        best = f
                        break
            if best:
                sz = head_size(best.get("url", ""))
                report("invidious", host, sz > 100000, "720 itag=%s size=%d" % (best.get("itag"), sz))
            else:
                report("invidious", host, False, "no 720p formatStreams=%d" % len(fs))
        except Exception as e:
            report("invidious", host, False, type(e).__name__ + " " + str(e)[:100])


def try_piped():
    hosts = ["pipedapi.kavin.rocks", "pipedapi.adminforge.de", "api.piped.private.coffee",
             "pipedapi.reallyaweso.me", "pipedapi.drgns.space"]
    for host in hosts:
        try:
            st, body = fetch("https://%s/streams/%s" % (host, VID), 25)
            j = json.loads(body)
            vs = j.get("videoStreams") or []
            best = None
            for v in vs:
                if v.get("height") == 720 and "avc" in (v.get("codec") or ""):
                    best = v
                    break
            if not best:
                for v in vs:
                    if v.get("height") == 720:
                        best = v
                        break
            if best:
                report("piped", host, True, "720 codec=%s mime=%s" % (best.get("codec"), best.get("mimeType")))
            else:
                report("piped", host, False, "no 720 videoStreams=%d" % len(vs))
        except Exception as e:
            report("piped", host, False, type(e).__name__ + " " + str(e)[:100])


def try_cobalt():
    hosts = ["https://api.cobalt.tools", "https://co.wuk.sh", "https://cobalt-api.kwiatekmiki.com"]
    payload = json.dumps({"url": "https://www.youtube.com/watch?v=" + VID,
                          "videoQuality": "720"}).encode()
    for host in hosts:
        try:
            st, body = fetch(host + "/", 30, data=payload,
                             headers={"Content-Type": "application/json",
                                      "Accept": "application/json"})
            j = json.loads(body)
            report("cobalt", host, j.get("status") in ("tunnel", "redirect", "stream"),
                   "status=%s %s" % (j.get("status"), str(j)[:90]))
        except urllib.error.HTTPError as he:
            report("cobalt", host, False, "HTTP %d %s" % (he.code, he.read()[:90]))
        except Exception as e:
            report("cobalt", host, False, type(e).__name__ + " " + str(e)[:100])


if __name__ == "__main__":
    t0 = time.time()
    print("video:", VID, flush=True)
    try_piped()
    try_invidious()
    try_cobalt()
    print("elapsed %.0fs" % (time.time() - t0))
