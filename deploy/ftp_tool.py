#!/usr/bin/env python3
import ftplib, ssl, sys, time, os, json, socket

_orig_gai = socket.getaddrinfo
def _gai_v4(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_gai(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _gai_v4

HOST = os.environ.get("FTP_HOST", "5.239.244.220")
PORT = int(os.environ.get("FTP_PORT", "21"))
USER = os.environ.get("FTP_USER", "")
PASS = os.environ.get("FTP_PASS", "")
DIR  = os.environ.get("FTP_DIR", "wrestling-ftp/WWE")

log = open("/app/ftp.log", "a", buffering=1)
def L(*a):
    m = " ".join(str(x) for x in a)
    log.write(m + "\n")
    print(m, flush=True)

def connect(timeout=60, tls=True):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    f = ftplib.FTP_TLS(context=ctx) if tls else ftplib.FTP()
    f.connect(HOST, PORT, timeout=timeout)
    f.encoding = "utf-8"
    f.login(USER, PASS)
    if tls:
        try:
            f.prot_p()
        except Exception as e:
            L("PROT-P-FAIL", e)
            raise
    if DIR:
        f.cwd(DIR)
    return f

class Gen:
    def __init__(self, total=None, seconds=None, chunk=1 << 20):
        self.total = total
        self.seconds = seconds
        self.sent = 0
        self.t0 = time.time()
        self.chunk = chunk
    def read(self, n):
        if self.seconds is not None and time.time() - self.t0 >= self.seconds:
            return b""
        if self.total is not None and self.sent >= self.total:
            return b""
        k = min(n, self.chunk)
        if self.total is not None:
            k = min(k, self.total - self.sent)
        if k <= 0:
            return b""
        self.sent += k
        return b"\0" * k

def cmd_labels():
    print(json.dumps(["probe|seconds", "put|local|remote", "list", "dele|name", "raw|cmd..."], ensure_ascii=False))

def main():
    if len(sys.argv) < 2:
        cmd_labels(); return
    op = sys.argv[1]
    if op == "probe":
        secs = float(sys.argv[2]) if len(sys.argv) > 2 else 15.0
        name = sys.argv[3] if len(sys.argv) > 3 else "hlprobe_%d.tmp" % int(time.time())
        f = connect()
        L("PROBE-START", name, "secs", secs)
        g = Gen(seconds=secs)
        t0 = time.time()
        f.storbinary("STOR " + name, g, blocksize=1 << 18)
        el = time.time() - t0
        L("PROBE-RESULT bytes=%d secs=%.1f MBps=%.3f" % (g.sent, el, g.sent / el / 1e6))
        try:
            f.delete(name); L("PROBE-TEMP-DELETED", name)
        except Exception as e:
            L("PROBE-DELETE-FAIL", e)
        try: f.quit()
        except Exception: pass
        return
    if op == "put":
        local, remote = sys.argv[2], sys.argv[3]
        size = os.path.getsize(local)
        f = connect()
        t0 = time.time()
        with open(local, "rb") as fh:
            f.storbinary("STOR " + remote, fh, blocksize=1 << 18)
        el = time.time() - t0
        L("PUT-DONE file=%s bytes=%d secs=%.1f MBps=%.3f" % (remote, size, el, size / el / 1e6))
        try:
            L("PUT-SIZE-REMOTE", f.size(remote))
        except Exception as e:
            L("PUT-SIZE-FAIL", e)
        try: f.quit()
        except Exception: pass
        return
    if op == "list":
        f = connect()
        entries = []
        try:
            for name, facts in f.mlsd():
                if name in (".", ".."):
                    continue
                entries.append((name, facts.get("size"), facts.get("modify")))
        except Exception as e:
            L("MLSD-FAIL", e)
            lines = []
            f.retrlines("LIST", lines.append)
            entries = [("RAW:" + l, "", "") for l in lines]
        for e in entries:
            L("ENTRY", e[0], e[1], e[2])
        L("LIST-COUNT", len(entries))
        try: f.quit()
        except Exception: pass
        return
    if op == "dele":
        f = connect()
        f.delete(sys.argv[2])
        L("DELE-OK", sys.argv[2])
        try: f.quit()
        except Exception: pass
        return
    if op == "raw":
        f = connect()
        for c in sys.argv[2:]:
            r = f.sendcmd(c)
            L("RAW", c, "->", r)
        try: f.quit()
        except Exception: pass
        return
    if op == "size":
        f = connect()
        L("SIZE", sys.argv[2], f.size(sys.argv[2]))
        try: f.quit()
        except Exception: pass
        return
    print("unknown op", op)

if __name__ == "__main__":
    main()
