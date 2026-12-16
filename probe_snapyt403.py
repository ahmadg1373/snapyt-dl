#!/usr/bin/env python3
"""Inspect why SnapYT direct media URLs return 403 from GitHub runners.

Prints, for one video:
  - option list (kind/ext/label + URL host + query keys)
  - a matrix of fetch attempts with different headers (urllib, production path)
  - status + selected response headers + body snippet for each attempt
"""
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import runner_relay as snap

VID = sys.argv[1] if len(sys.argv) > 1 else "o2vsTXUSxTA"
BASE = snap.BASE
UA = snap.UA


def show(label, url, headers, rng="bytes=0-0"):
    h = dict(headers)
    if rng:
        h["Range"] = rng
    req = urllib.request.Request(url, headers=h)
    try:
        r = urllib.request.urlopen(req, timeout=40)
        body = r.read(200)
        print("ATTEMPT %-28s -> HTTP %s len=%s ct=%s cr=%s body=%r" % (
            label, r.status, r.headers.get("content-length"),
            r.headers.get("content-type"), r.headers.get("content-range"),
            body[:80]), flush=True)
        return r.status
    except urllib.error.HTTPError as he:
        body = he.read(400)
        keep = {k: he.headers.get(k) for k in (
            "server", "content-type", "content-length", "x-cache",
            "via", "cf-ray", "x-amz-request-id", "location", "retry-after")}
        keep = {k: v for k, v in keep.items() if v}
        print("ATTEMPT %-28s -> HTTP %s hdrs=%s body=%r" % (
            label, he.code, keep, body[:160]), flush=True)
        return he.code
    except Exception as e:
        print("ATTEMPT %-28s -> EXC %s %s" % (label, type(e).__name__, str(e)[:120]),
              flush=True)
        return 0


def main():
    watch = "https://www.youtube.com/watch?v=" + VID
    print("video:", VID, flush=True)

    # 1) Fetch the preview page, keep cookies, then call opts() the same way.
    enc = urllib.parse.quote(watch, safe="")
    page_url = BASE + "/video-preview/?q=" + enc
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            page_url, headers={"User-Agent": UA, "Accept": "text/html"}), timeout=60)
        page = r.read().decode("utf-8", "ignore")
        setc = r.headers.get_all("set-cookie") or []
        print("PAGE status=%s len=%d set-cookie=%s" % (r.status, len(page), setc), flush=True)
    except Exception as e:
        page = ""
        print("PAGE failed:", str(e)[:160], flush=True)

    O = snap.opts(watch)
    print("OPTS n=%d" % len(O), flush=True)
    for o in O:
        u = o["url"]
        p = urllib.parse.urlparse(u)
        qk = sorted(urllib.parse.parse_qs(p.query).keys())
        print("OPT kind=%-11s ext=%-4s label=%-22s host=%s path=%s qkeys=%s" % (
            o["kind"], o["ext"], o["label"][:22], p.netloc, p.path[:40], qk[:8]),
            flush=True)

    picture, audio, combined = snap.pick(O)
    if not picture:
        print("NO 720p option", flush=True)
        return 1
    url = picture["url"]
    p = urllib.parse.urlparse(url)
    print("URL host=%s query=%s" % (p.netloc, p.query[:300]), flush=True)

    base_h = {"User-Agent": UA}
    ref = snap.REF["Referer"]
    show("prod(ref+ua)", url, {**base_h, "Referer": ref})
    show("no-referer", url, base_h)
    show("referer=youtube", url, {**base_h, "Referer": "https://www.youtube.com/"})
    show("referer=origin", url, {**base_h, "Referer": BASE + "/"})
    show("full-browser", url, {
        **base_h, "Referer": ref,
        "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
        "Origin": BASE, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Site": "cross-site"})
    show("no-range", url, {**base_h, "Referer": ref}, rng=None)
    if audio:
        show("audio-prod", audio["url"], {**base_h, "Referer": ref})
    if combined:
        show("combined-prod", combined["url"], {**base_h, "Referer": ref})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
