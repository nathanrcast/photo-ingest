// Drives engine.js in headless Chrome against the fake server.
//   node tests/browser/run.mjs          card upload, reload halfway, files vanishing
//   node tests/browser/run.mjs --big    also a sparse file (BIG_GB, default 2), with memory figures
// CHROME_PATH overrides the browser; scratch files go under $CLAUDE_JOB_DIR/tmp or the temp dir.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { appendFile, mkdir, mkdtemp, open, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";

import { CHUNK, FakeServer, idOf, idOfDigests, sha256 } from "../js/fake-server.js";

const STATIC = new URL("../../photo_ingest/static/", import.meta.url);
const MB = 1024 * 1024;

function chromePath() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const base = join(homedir(), ".cache/ms-playwright/chromium_headless_shell-1234");
  const found = readdirSync(base)
    .map((d) => join(base, d, "chrome-headless-shell"))
    .find(existsSync);
  if (!found) throw new Error("set CHROME_PATH to a chrome-headless-shell binary");
  return found;
}

const PAGE = `<!doctype html><meta charset="utf-8"><input type="file" id="card" webkitdirectory>
<script type="module" src="/page.js"></script>`;

const PAGE_JS = `
import { IngestSession } from "/static/engine.js";
const input = document.querySelector("#card");
window.prepare = async () => {
  window.session = new IngestSession({ files: input.files, profileId: 1 });
  window.progress = null;
  session.addEventListener("progress", (e) => (window.progress = e.detail));
  const plan = await session.prepare();
  window.ids = plan.days.flatMap((d) => d.files).filter((f) => f.selected).map((f) => f.id);
};
window.upload = async () => {
  try {
    return { report: await session.run(ids) };
  } catch (e) {
    return { code: e.code, message: e.message };
  }
};
window.ready = true;
`;

let fake = new FakeServer();
let chunkDelay = 0;
let serving = 0;

const server = createServer(async (req, res) => {
  serving++;
  res.once("close", () => serving--);
  const parts = [];
  for await (const part of req) parts.push(part);
  const reply = (status, type, body = "") => {
    res.writeHead(status, {
      "Content-Type": type,
      "Content-Security-Policy":
        "default-src 'self'; img-src 'self' blob: data:; worker-src 'self'; " +
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    });
    res.end(body);
  };
  if (req.url === "/") return reply(200, "text/html", PAGE);
  if (req.url === "/page.js") return reply(200, "text/javascript", PAGE_JS);
  const asset = req.url.match(/^\/static\/([\w-]+\.js)$/);
  if (asset) return reply(200, "text/javascript", readFileSync(new URL(asset[1], STATIC)));
  if (!req.url.startsWith("/api/")) return reply(404, "text/plain");
  if (chunkDelay && req.url.includes("/chunks/")) await new Promise((r) => setTimeout(r, chunkDelay));
  if (req.destroyed && !req.complete) return;
  const out = fake.handle(req.method, req.url, req.headers, Buffer.concat(parts));
  reply(out.status, "application/json", out.status === 204 ? "" : JSON.stringify(out.json));
});

class CDP {
  #id = 0;
  #waiting = new Map();
  dialogs = [];

  static async connect(url) {
    const cdp = new CDP();
    cdp.ws = new WebSocket(url);
    await new Promise((resolve, reject) => {
      cdp.ws.onopen = resolve;
      cdp.ws.onerror = () => reject(new Error("cannot connect to Chrome"));
    });
    cdp.ws.onmessage = ({ data }) => cdp.#receive(JSON.parse(data));
    const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
    cdp.sessionId = (await cdp.send("Target.attachToTarget", { targetId, flatten: true })).sessionId;
    await cdp.send("Page.enable");
    return cdp;
  }

  #receive(msg) {
    if (msg.method === "Page.javascriptDialogOpening") {
      this.dialogs.push(msg.params.type);
      this.send("Page.handleJavaScriptDialog", { accept: true });
    }
    const waiting = this.#waiting.get(msg.id);
    if (!waiting) return;
    this.#waiting.delete(msg.id);
    if (msg.error) waiting.reject(new Error(msg.error.message));
    else waiting.resolve(msg.result);
  }

  send(method, params = {}) {
    const id = ++this.#id;
    this.ws.send(JSON.stringify({ id, method, params, sessionId: this.sessionId }));
    return new Promise((resolve, reject) => this.#waiting.set(id, { resolve, reject }));
  }

  async eval(expression, { userGesture = false } = {}) {
    const { result, exceptionDetails } = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  }

  async until(expression) {
    for (let i = 0; i < 400; i++) {
      if (await this.eval(expression).catch(() => false)) return;
      await new Promise((r) => setTimeout(r, 25));
    }
    throw new Error(`timed out waiting for ${expression}`);
  }

  async choose(folder, origin) {
    await this.send("Page.navigate", { url: origin });
    await this.until("window.ready === true && !document.querySelector('#card').files.length");
    await this.pick(folder);
  }

  async pick(folder) {
    const { root } = await this.send("DOM.getDocument");
    const { nodeId } = await this.send("DOM.querySelector", { nodeId: root.nodeId, selector: "#card" });
    await this.send("DOM.setFileInputFiles", { nodeId, files: [folder] });
    await this.until("document.querySelector('#card').files.length > 0");
  }
}

async function launch(profile) {
  const child = spawn(
    chromePath(),
    ["--no-sandbox", "--remote-debugging-port=0", `--user-data-dir=${profile}`],
    { stdio: ["ignore", "ignore", "pipe"] },
  );
  const url = await new Promise((resolve, reject) => {
    let log = "";
    child.stderr.on("data", (d) => {
      log += d;
      const m = log.match(/DevTools listening on (ws:\S+)/);
      if (m) resolve(m[1]);
    });
    child.on("error", reject);
    child.on("exit", () => reject(new Error(`Chrome exited:\n${log}`)));
  });
  return { child, url };
}

async function makeFile(root, path, size) {
  const full = join(root, path);
  await mkdir(dirname(full), { recursive: true });
  await writeFile(full, randomBytes(size));
}

const CARD = {
  "DCIM/100MSDCF/DSA00001.ARW": 40 * MB + 17,
  "DCIM/100MSDCF/DSA00002.ARW": CHUNK + 1,
  "DCIM/100MSDCF/DSA00003.ARW": CHUNK,
  "DCIM/100MSDCF/DSA00004.ARW": 3 * MB,
  "DCIM/100MSDCF/DSA00005.ARW": 2 * MB,
  "DCIM/100MSDCF/DSA00006.JPG": 500_000,
  "DCIM/100MSDCF/DSA00007.ARW": 20 * MB,
  "DCIM/100MSDCF/DSA00008.ARW": 100,
  "PRIVATE/M4ROOT/CLIP/C0001.MP4": 35 * MB,
  "PRIVATE/M4ROOT/CLIP/C0001M01.XML": 1200,
};

async function makeCard(root) {
  for (const [path, size] of Object.entries(CARD)) await makeFile(root, path, size);
}

function checkBytes(folder) {
  const files = [...fake.last.files.values()];
  assert.equal(files.length, Object.keys(CARD).length);
  for (const f of files) {
    if (f.status !== "imported") continue;
    const disk = readFileSync(join(dirname(folder), f.path));
    assert.ok(disk.equals(f.data), `${f.path} differs from the card`);
  }
}

async function cardUpload(cdp, folder, origin) {
  fake = new FakeServer();
  fake.needHash.add("DSA00001.ARW");
  await cdp.choose(folder, origin);
  await cdp.eval("prepare()");
  const disk = readFileSync(join(folder, "DCIM/100MSDCF/DSA00001.ARW"));
  assert.equal(fake.file("DSA00001.ARW").hash, idOf(disk), "content ID for comparing");
  const { report, code, message } = await cdp.eval("upload()");
  assert.equal(code, undefined, message);
  assert.equal(report.counts.imported, Object.keys(CARD).length);
  assert.equal(report.safe_to_format, true);
  checkBytes(folder);
  console.log(`ok card upload: ${report.counts.imported} files, ${report.bytes_imported} bytes, identical`);
}

async function reloadHalfway(cdp, folder, origin) {
  fake = new FakeServer();
  chunkDelay = 150;
  await cdp.choose(folder, origin);
  await cdp.eval("prepare()");
  cdp.dialogs.length = 0;
  await cdp.eval("void upload()", { userGesture: true });
  const files = () => [...fake.last.files.values()];
  const imported = () => files().filter((f) => f.status === "imported");
  const halfSent = () => files().find((f) => f.part?.next > 0);
  while (imported().length < 3 || !halfSent()) await new Promise((r) => setTimeout(r, 10));
  await cdp.send("Page.reload");
  await cdp.until("window.ready === true && !window.session");
  // a finish sent before the reload can still land, so count only once the server is quiet
  do await new Promise((r) => setTimeout(r, 300));
  while (serving);
  const before = imported().map((f) => f.path);
  const half = halfSent()?.path;
  checkBytes(folder);
  const first = fake.last;
  chunkDelay = 0;
  await cdp.pick(folder);
  await cdp.eval("prepare()");
  assert.notEqual(fake.last, first);
  const { report, code, message } = await cdp.eval("upload()");
  assert.equal(code, undefined, message);
  assert.equal(report.counts.already, before.length);
  assert.equal(report.counts.imported, Object.keys(CARD).length - before.length);
  assert.equal(report.safe_to_format, true);
  checkBytes(folder);
  assert.ok(cdp.dialogs.includes("beforeunload"), "no warning before leaving");
  console.log(
    `ok reload halfway: ${before.length} files done, ${half ?? "none"} half sent; ` +
      `second run skipped ${report.counts.already}, imported ${report.counts.imported}, identical; tab-close warning shown`,
  );
}

async function vanishingFiles(cdp, scratch, origin) {
  const folder = join(scratch, "vanish", "CARD");
  for (const n of [1, 2, 3, 4]) await makeFile(folder, `DCIM/A${n}.ARW`, MB);
  let out;
  // one at a time: the card check reads a single neighbour, so two bad files side by side look like a pulled card
  for (const harm of [
    () => appendFile(join(folder, "DCIM/A1.ARW"), "edited"),
    () => rm(join(folder, "DCIM/A2.ARW")),
  ]) {
    fake = new FakeServer();
    await cdp.choose(folder, origin);
    await cdp.eval("prepare()");
    await new Promise((r) => setTimeout(r, 50));
    await harm();
    out = await cdp.eval("upload()");
    assert.equal(out.code, undefined, out.message);
    assert.equal(out.report.counts.failed, 1);
    assert.ok(out.report.counts.imported >= 2);
  }

  fake = new FakeServer();
  await cdp.choose(folder, origin);
  await cdp.eval("prepare()");
  await rm(folder, { recursive: true });
  out = await cdp.eval("upload()");
  assert.equal(out.code, "card_removed", JSON.stringify(out));
  console.log("ok a changed and a deleted file fail alone; a deleted folder stops with card_removed");
}

function processTree(rootPid) {
  const procs = [];
  for (const pid of readdirSync("/proc").filter((d) => /^\d+$/.test(d))) {
    try {
      const status = readFileSync(`/proc/${pid}/status`, "utf8");
      procs.push({
        pid: Number(pid),
        ppid: Number(status.match(/^PPid:\s+(\d+)/m)[1]),
        rss: Number(status.match(/^VmRSS:\s+(\d+)/m)?.[1] ?? 0) * 1024,
        cmd: readFileSync(`/proc/${pid}/cmdline`, "utf8"),
      });
    } catch {
      // exited while we were looking
    }
  }
  const tree = new Set([rootPid]);
  for (let grew = true; grew; ) {
    grew = false;
    for (const p of procs) {
      if (tree.has(p.ppid) && !tree.has(p.pid)) grew = !!tree.add(p.pid);
    }
  }
  return procs.filter((p) => tree.has(p.pid));
}

async function sample(cdp, pid) {
  const heap = await cdp.send("Runtime.getHeapUsage");
  const procs = processTree(pid);
  const sum = (list) => list.reduce((n, p) => n + p.rss, 0);
  return {
    heap: heap.usedSize,
    buffers: heap.backingStorageSize ?? 0,
    renderer: sum(procs.filter((p) => p.cmd.includes("--type=renderer"))),
    total: sum(procs),
  };
}

async function bigFile(cdp, chrome, scratch, origin) {
  const size = Number(process.env.BIG_GB ?? 2) * 1024 * MB;
  const folder = join(scratch, "big", "CARD");
  await mkdir(join(folder, "PRIVATE/M4ROOT/CLIP"), { recursive: true });
  const path = join(folder, "PRIVATE/M4ROOT/CLIP/C0001.MP4");
  const handle = await open(path, "w");
  await handle.truncate(size);
  await handle.close();
  fake = new FakeServer();
  fake.keep = false;
  await cdp.choose(folder, origin);
  await cdp.eval("prepare()");

  const show = (s) =>
    `JS heap ${(s.heap / MB).toFixed(1)}, buffers ${(s.buffers / MB).toFixed(1)}, ` +
    `renderer RSS ${(s.renderer / MB).toFixed(0)}, all Chrome RSS ${(s.total / MB).toFixed(0)} MB`;
  const start = await sample(cdp, chrome.pid);
  console.log(`   before:  ${show(start)}`);
  const peak = { ...start };
  const quarters = [{}, {}, {}, {}];
  let done = false;
  const began = Date.now();
  const upload = cdp.eval("upload()").finally(() => (done = true));
  while (!done) {
    const s = await sample(cdp, chrome.pid);
    const sent = (await cdp.eval("window.progress?.bytesDone ?? 0")) / size;
    const quarter = quarters[Math.min(3, Math.floor(sent * 4))];
    for (const key of Object.keys(s)) {
      peak[key] = Math.max(peak[key], s[key]);
      quarter[key] = Math.max(quarter[key] ?? 0, s[key]);
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  const { report, code, message } = await upload;
  assert.equal(code, undefined, message);
  assert.equal(report.counts.imported, 1);
  const zero = sha256(Buffer.alloc(CHUNK));
  assert.equal(fake.file("C0001.MP4").content_id, idOfDigests(Array(size / CHUNK).fill(zero)));
  quarters.forEach((q, i) => q.heap && console.log(`   peak ${i + 1}/4: ${show(q)}`));
  console.log(`   peak:    ${show(peak)}`);
  // Dead buffers wait for Chrome's GC (about 1 GB at the worst), so this only catches memory that is never freed.
  assert.ok(peak.buffers < 1536 * MB, "JS buffers grew with the file");
  assert.ok(peak.renderer - start.renderer < 3072 * MB, "renderer memory grew with the file");
  console.log(`ok ${size / 1024 / MB} GB file uploaded in ${((Date.now() - began) / 1000).toFixed(1)} s, content ID matches`);
}

const base = process.env.CLAUDE_JOB_DIR ? join(process.env.CLAUDE_JOB_DIR, "tmp") : tmpdir();
await mkdir(base, { recursive: true });
const scratch = await mkdtemp(join(base, "photo-ingest-browser-"));
let chrome;
try {
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const origin = `http://localhost:${server.address().port}/`;
  const folder = join(scratch, "card", "CARD");
  await makeCard(folder);
  const launched = await launch(join(scratch, "profile"));
  chrome = launched.child;
  const cdp = await CDP.connect(launched.url);
  await cardUpload(cdp, folder, origin);
  await reloadHalfway(cdp, folder, origin);
  await vanishingFiles(cdp, scratch, origin);
  if (process.argv.includes("--big")) await bigFile(cdp, chrome, scratch, origin);
  cdp.ws.close();
} finally {
  if (chrome && chrome.exitCode === null) {
    const exited = new Promise((r) => chrome.once("exit", r));
    chrome.kill();
    await exited;
  }
  server.closeAllConnections();
  server.close();
  await rm(scratch, { recursive: true, force: true, maxRetries: 5 });
}
