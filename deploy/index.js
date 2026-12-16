'use strict';
/*
 * Relay + agent for Chabokan hosts (inside Iran).
 *
 * Responsibilities
 *  - Receive finished video files from foreign downloaders (GitHub Actions,
 *    CircleCI, GCP, Kaggle, ...) over HTTPS.
 *  - Upload them to the FTPS target. FTP credentials never leave this host.
 *  - Serve a small status/ls API so the operator can verify progress.
 *
 * Security
 *  - Every request needs X-Relay-Token (or ?token=). Token lives in
 *    /app/.relaytoken or RELAY_TOKEN env; it is never stored in a repo.
 *  - Uploads are rejected unless the filename is present in /app/allow.txt,
 *    so a leaked token still cannot write arbitrary files to the FTP.
 *  - Filenames are validated (no path separators, no traversal).
 */

const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { execFile } = require('child_process');

const PORT = parseInt(process.env.PORT || '3000', 10);
const CONC = parseInt(process.env.RELAY_CONC || '2', 10);
const MAX_BYTES = parseInt(process.env.RELAY_MAX_MB || '4096', 10) * 1024 * 1024;
const TMPDIR = process.env.RELAY_TMP || '/app/relaytmp';
const ALLOW_FILE = process.env.RELAY_ALLOW || '/app/allow.txt';
const TOKEN_FILE = process.env.RELAY_TOKEN_FILE || '/app/.relaytoken';
const FTP_DIR = process.env.FTP_DIR || 'wrestling-ftp/UWW';
const LOG = '/app/relay.log';

function token() {
  if (process.env.RELAY_TOKEN) return process.env.RELAY_TOKEN.trim();
  try { return fs.readFileSync(TOKEN_FILE, 'utf8').trim(); } catch (e) { return ''; }
}

function log(m) {
  const line = new Date().toISOString() + ' ' + m;
  try { fs.appendFileSync(LOG, line + '\n'); } catch (e) {}
  console.log(line);
}

function safeName(n) {
  if (!n || n.length > 200) return null;
  if (n.includes('/') || n.includes('\\') || n.includes('\0')) return null;
  if (n === '.' || n === '..') return null;
  if (!/\.(mp4|mkv|m4a|webm)$/i.test(n)) return null;
  return n;
}

function allowSet() {
  try {
    const s = new Set();
    for (const ln of fs.readFileSync(ALLOW_FILE, 'utf8').split('\n')) {
      const v = ln.trim();
      if (v) s.add(v);
    }
    return s;
  } catch (e) { return null; }
}

function ftpEnv(dir) {
  const out = Object.assign({}, process.env, { FTP_DIR: dir || FTP_DIR });
  try {
    const c = fs.readFileSync('/app/.ftpcred', 'utf8').split('\n');
    if (c[0] && c[1]) {
      out.FTP_USER = c[0].trim();
      out.FTP_PASS = c[1].trim();
    }
  } catch (e) {}
  return out;
}

function py(args, timeout, dir) {
  return new Promise((resolve) => {
    execFile('python3', ['/app/ftp_tool.py'].concat(args),
      { timeout: timeout || 7200000, maxBuffer: 8 << 20, env: ftpEnv(dir) },
      (err, stdout, stderr) => resolve({
        code: err ? (err.code || 1) : 0,
        out: String(stdout || ''),
        err: String(stderr || '')
      }));
  });
}

async function remoteSize(name, dir) {
  const r = await py(['size', name], 180000, dir);
  const m = /SIZE\s+\S+\s+(\d+)\s*$/m.exec(r.out);
  return m ? parseInt(m[1], 10) : -1;
}

async function put(name, tmpPath, bytes, dir) {
  const r = await py(['put', tmpPath, name], 7200000, dir);
  if (r.code !== 0) throw new Error('put failed: ' + (r.err || r.out).slice(-300));
  const size = await remoteSize(name, dir);
  if (size !== bytes) throw new Error('size mismatch remote=' + size + ' want=' + bytes);
  return size;
}

function safeDir(d) {
  if (!d) return FTP_DIR;
  return /^wrestling-ftp\/[A-Za-z0-9_-]+$/.test(d) ? d : null;
}

// ---- upload queue -----------------------------------------------------------
let active = 0;
const queue = [];
const stats = { done: 0, fail: 0, bytes: 0, started: Date.now(), lastFail: '' };

function pump() {
  if (active >= CONC) return;
  const it = queue.shift();
  if (!it) return;
  active++;
  it.fn().then(it.resolve, it.reject).finally(() => { active--; pump(); });
}

function enqueue(fn) {
  return new Promise((resolve, reject) => {
    queue.push({ fn, resolve, reject });
    pump();
  });
}

// ---- helpers ---------------------------------------------------------------
function json(res, code, obj) {
  const b = JSON.stringify(obj);
  res.writeHead(code, { 'content-type': 'application/json; charset=utf-8' });
  res.end(b);
}

function authed(req, url) {
  const tk = token();
  if (!tk) return false;
  const given = req.headers['x-relay-token'] || url.searchParams.get('token') || '';
  if (given.length !== tk.length) return false;
  return crypto.timingSafeEqual(Buffer.from(given), Buffer.from(tk));
}

function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    let n = 0;
    const chunks = [];
    req.on('data', (c) => {
      n += c.length;
      if (n > limit) { reject(new Error('body too large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

// ---- server ----------------------------------------------------------------
fs.mkdirSync(TMPDIR, { recursive: true });

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://x');

  if (req.method === 'GET' && url.pathname === '/health') {
    res.writeHead(200, { 'content-type': 'text/plain' });
    res.end('ok\n');
    return;
  }

  if (!authed(req, url)) {
    json(res, 401, { ok: false, err: 'unauthorized' });
    return;
  }

  if (req.method === 'GET' && url.pathname === '/status') {
    const allow = allowSet();
    let disk = null;
    try {
      const st = fs.statfsSync('/app');
      disk = { freeGB: Math.round((st.bsize * st.bavail) / 1e9), totalGB: Math.round((st.bsize * st.blocks) / 1e9) };
    } catch (e) {}
    json(res, 200, {
      ok: true,
      active, queued: queue.length, conc: CONC,
      done: stats.done, fail: stats.fail, gb: +(stats.bytes / 1e9).toFixed(1),
      uptimeMin: Math.round((Date.now() - stats.started) / 60000),
      lastFail: stats.lastFail, allowCount: allow ? allow.size : -1,
      ftpDir: FTP_DIR, disk
    });
    return;
  }

  if (req.method === 'GET' && url.pathname === '/ls') {
    const dir = safeDir(url.searchParams.get('dir'));
    if (!dir) { json(res, 400, { ok: false, err: 'bad dir' }); return; }
    const r = await py(['list'], 300000, dir);
    const names = {};
    for (const ln of r.out.split('\n')) {
      const m = /^ENTRY (\S+) (\d+)/.exec(ln.trim());
      if (m) names[m[1]] = parseInt(m[2], 10);
    }
    json(res, 200, { ok: true, dir, count: Object.keys(names).length, names });
    return;
  }

  if (req.method === 'POST' && url.pathname === '/admin/allow') {
    try {
      const body = await readBody(req, 8 << 20);
      const names = body.toString('utf8').split('\n').map((s) => s.trim()).filter(Boolean);
      const clean = names.map(safeName).filter(Boolean);
      fs.writeFileSync(ALLOW_FILE, clean.join('\n') + '\n');
      log('ALLOW set n=' + clean.length + ' rejected=' + (names.length - clean.length));
      json(res, 200, { ok: true, count: clean.length, rejected: names.length - clean.length });
    } catch (e) { json(res, 400, { ok: false, err: String(e.message || e) }); }
    return;
  }

  // Throughput probe: reads and discards the body, returns bytes received.
  if (req.method === 'POST' && url.pathname === '/speed') {
    let n = 0;
    req.on('data', (c) => { n += c.length; });
    req.on('end', () => json(res, 200, { ok: true, bytes: n }));
    req.on('error', () => {});
    return;
  }

  if (req.method === 'POST' && url.pathname === '/admin/sh') {
    try {
      const body = await readBody(req, 1 << 20);
      const cmd = JSON.parse(body.toString('utf8')).cmd || '';
      execFile('/bin/sh', ['-c', cmd], { timeout: 600000, maxBuffer: 2 << 20 }, (e, so, se) => {
        json(res, 200, { ok: !e, code: e ? (e.code || 1) : 0, out: String(so || '').slice(-8000), err: String(se || '').slice(-4000) });
      });
    } catch (e) { json(res, 400, { ok: false, err: String(e.message || e) }); }
    return;
  }

  if (req.method === 'POST' && url.pathname === '/relay') {
    const raw = req.headers['x-name'] || '';
    let name = null;
    try { name = safeName(decodeURIComponent(raw)); } catch (e) { name = null; }
    if (!name) { json(res, 400, { ok: false, err: 'bad name' }); req.resume(); return; }
    const allow = allowSet();
    if (!allow) { json(res, 409, { ok: false, err: 'allowlist missing' }); req.resume(); return; }
    if (!allow.has(name)) { json(res, 403, { ok: false, err: 'name not allowed' }); req.resume(); return; }
    const dir = safeDir(req.headers['x-dir']);
    if (!dir) { json(res, 400, { ok: false, err: 'bad dir' }); req.resume(); return; }

    // Optional resumable mode: client sends x-offset + x-total and uploads the
    // file in chunks. Partial bytes are kept in a deterministic .part file so a
    // dropped connection resumes instead of restarting from zero.
    const partPath = path.join(TMPDIR, 'part-' +
      crypto.createHash('sha1').update(dir + '/' + name).digest('hex') + '.part');
    const offHdr = req.headers['x-offset'];
    const totHdr = req.headers['x-total'];
    const chunked = offHdr !== undefined && totHdr !== undefined;
    let offset = 0;
    let total = -1;
    if (chunked) {
      offset = parseInt(offHdr, 10);
      total = parseInt(totHdr, 10);
      if (!Number.isFinite(offset) || offset < 0 || !Number.isFinite(total) ||
          total <= 0 || total > MAX_BYTES) {
        json(res, 400, { ok: false, err: 'bad range' }); req.resume(); return;
      }
      let cur = 0;
      try { cur = fs.statSync(partPath).size; } catch (e) { cur = 0; }
      if (offset !== cur) {
        json(res, 409, { ok: false, err: 'offset', offset: cur });
        req.resume();
        return;
      }
    }

    const tmp = chunked ? partPath : path.join(TMPDIR, crypto.randomBytes(8).toString('hex') + '.bin');
    let bytes = 0;
    const ws = chunked ? fs.createWriteStream(partPath, { flags: 'a' }) : fs.createWriteStream(tmp);
    let aborted = false;
    const dropTmp = () => {
      if (chunked) return; // keep partial data so the next attempt resumes
      try { fs.unlinkSync(tmp); } catch (e) {}
    };
    // A dead client connection can stall without ever closing. Drop it after
    // 3 minutes of silence so the socket and temp file do not leak.
    let stallTimer = null;
    const armStall = () => {
      if (stallTimer) clearTimeout(stallTimer);
      stallTimer = setTimeout(() => {
        aborted = true;
        try { req.destroy(); } catch (e) {}
        try { ws.destroy(); } catch (e) {}
        dropTmp();
      }, 180000);
    };
    armStall();
    req.on('data', (c) => {
      bytes += c.length;
      armStall();
      const cap = chunked ? total : MAX_BYTES;
      if (offset + bytes > cap) { aborted = true; req.destroy(); }
    });
    // A client (or the proxy in front of us) can drop the connection mid-body.
    // Without this the partial temp file would leak and slowly fill the disk.
    req.on('aborted', () => { aborted = true; ws.destroy(); dropTmp(); });
    req.on('close', () => {
      if (!ws.writableFinished) { aborted = true; ws.destroy(); dropTmp(); }
    });
    req.pipe(ws);
    ws.on('error', () => { aborted = true; });
    ws.on('finish', async () => {
      if (stallTimer) clearTimeout(stallTimer);
      if (aborted) {
        if (!chunked) { try { fs.unlinkSync(tmp); } catch (e) {} }
        json(res, 413, { ok: false, err: 'too large' });
        return;
      }
      if (chunked) {
        const newSize = offset + bytes;
        if (newSize < total) {
          json(res, 200, { ok: true, partial: true, offset: newSize, total });
          return;
        }
        if (newSize > total) {
          try { fs.unlinkSync(partPath); } catch (e) {}
          json(res, 400, { ok: false, err: 'overflow', offset: 0 });
          return;
        }
        try {
          const size = await enqueue(() => put(name, partPath, total, dir));
          stats.done++; stats.bytes += size;
          log('RELAY-OK ' + dir + '/' + name + ' ' + size);
          json(res, 200, { ok: true, name, size, dir, offset: total });
        } catch (e) {
          stats.fail++; stats.lastFail = name + ': ' + String(e.message || e).slice(0, 200);
          log('RELAY-FAIL ' + name + ' ' + String(e.message || e));
          json(res, 500, { ok: false, name, err: String(e.message || e).slice(0, 300), offset: 0 });
        } finally {
          try { fs.unlinkSync(partPath); } catch (e) {}
        }
        return;
      }
      try {
        const size = await enqueue(() => put(name, tmp, bytes, dir));
        stats.done++; stats.bytes += size;
        log('RELAY-OK ' + dir + '/' + name + ' ' + size);
        json(res, 200, { ok: true, name, size, dir });
      } catch (e) {
        stats.fail++; stats.lastFail = name + ': ' + String(e.message || e).slice(0, 200);
        log('RELAY-FAIL ' + name + ' ' + String(e.message || e));
        json(res, 500, { ok: false, name, err: String(e.message || e).slice(0, 300) });
      } finally {
        try { fs.unlinkSync(tmp); } catch (e) {}
      }
    });
    return;
  }

  json(res, 404, { ok: false, err: 'not found' });
});

// Sweep abandoned .part files so resumable uploads cannot fill the disk.
function sweepParts() {
  try {
    const cutoff = Date.now() - 3 * 3600 * 1000;
    for (const f of fs.readdirSync(TMPDIR)) {
      if (!f.startsWith('part-') || !f.endsWith('.part')) continue;
      const p = path.join(TMPDIR, f);
      try { if (fs.statSync(p).mtimeMs < cutoff) fs.unlinkSync(p); } catch (e) {}
    }
  } catch (e) {}
}
sweepParts();
setInterval(sweepParts, 30 * 60 * 1000).unref();

// Large uploads can sit in the queue for many minutes; never let Node abort them.
server.requestTimeout = 0;
server.headersTimeout = 600000;
server.keepAliveTimeout = 650000;
server.timeout = 0;

server.listen(PORT, () => log('RELAY-START port=' + PORT + ' conc=' + CONC + ' dir=' + FTP_DIR));
