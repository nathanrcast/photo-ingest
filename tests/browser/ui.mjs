// Drives the real app in headless Chrome: login, people, import, verdict.
//   node tests/browser/ui.mjs
// SHOTS=<dir> also writes screenshots. CHROME_PATH overrides the browser;
// scratch files go under $CLAUDE_JOB_DIR/tmp or the temp dir.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { cp, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = fileURLToPath(new URL("../..", import.meta.url));
const PASSWORD = "ui-test-password";
const SHOTS = process.env.SHOTS;
const MB = 1024 * 1024;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const SERVE = `
import sys
from dataclasses import replace
import waitress
from photo_ingest import config
from photo_ingest.app import create_app
app = create_app(replace(config.from_env(), min_free_bytes=0))
waitress.serve(app, host="127.0.0.1", port=int(sys.argv[1]), threads=12,
               max_request_body_size=config.CHUNK_SIZE + 2 * 1024 * 1024)
`;

const MAKE_CARD = `
import io, os, sys
from datetime import datetime
from pathlib import Path
from PIL import Image, ImageDraw
from tests.test_media import XML, jpeg, mp4, seconds_1904, tiff

card = Path(sys.argv[1])
dcim = card / "DCIM/100MSDCF"
clips = card / "PRIVATE/M4ROOT/CLIP"

def scene(n, portrait=False):
    w, h = (320, 480) if portrait else (480, 320)
    img = Image.new("RGB", (w, h), ((40 + 47 * n) % 200, (110 + 29 * n) % 200, (160 + 61 * n) % 220))
    d = ImageDraw.Draw(img)
    d.rectangle([0, h * 2 // 3, w, h], fill=(40, 90 + 7 * n % 90, 50))
    d.ellipse([w - 110, 30, w - 40, 100], fill=(250, 220, 90))
    d.polygon([(w // 2, h // 5), (w // 2 - 60, h * 2 // 3), (w // 2 + 60, h * 2 // 3)], fill=(235, 235, 240))
    return img

def jpg(img, exif=None):
    out = io.BytesIO()
    img.save(out, "JPEG", **({"exif": exif} if exif else {}))
    return out.getvalue()

def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = datetime(2026, 12, 20, 12).timestamp()
    os.utime(path, (stamp, stamp))

def arw(n, date, orientation=1):
    img = scene(n, orientation == 6)
    if orientation == 6:
        img = img.transpose(Image.Transpose.ROTATE_90)
    preview = jpg(img)
    head = tiff(date=date, orientation=orientation, preview=(0, len(preview)))
    head = tiff(date=date, orientation=orientation, preview=(len(head), len(preview)))
    write(dcim / f"DSA{n:05}.ARW", head + preview + bytes(1000 + n))

def camera_jpg(n, date, orientation=1):
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x8769] = {0x9003: date}
    img = scene(n, orientation == 8)
    if orientation == 8:
        img = img.transpose(Image.Transpose.ROTATE_270)
    write(dcim / f"DSA{n:05}.JPG", jpg(img, exif))

arw(1, "2026:12:26 09:00:00")
camera_jpg(1, "2026:12:26 09:00:00")
arw(2, "2026:12:26 09:05:00", 6)
camera_jpg(3, "2026:12:26 09:07:00", 8)
arw(4, "2026:12:26 09:09:00")
for n in range(10, 26):
    arw(n, f"2026:12:20 10:{n}:00")
write(dcim / "DSC_0030.JPG", jpg(scene(30)))
write(dcim / "IMG_0031.HEIC", b"no reader for this one" * 50)
arw(99, "1970:01:01 00:00:00")
write(dcim / "NOTES.TXT", b"not a photo")
write(clips / "C0001.MP4", mp4(seconds_1904(2026, 12, 25, 18, 0, 0), padding=24 * 1024 * 1024))
write(card / "PRIVATE/M4ROOT/THMBNL/C0001T01.JPG", jpg(scene(5)))
# its date sits at the end of the file and is not believable, which shows only after the upload
write(clips / "C0002.MP4", mp4(seconds_1904(1999, 6, 1, 18, 0, 0), padding=600 * 1024))
write(clips / "C0001M01.XML", XML.replace(b"2024-12-07T10:09:58", b"2026-12-25T11:00:00"))
write(card / "PRIVATE/M4ROOT/MEDIAPRO.XML", b"<x/>")
`;

function chromePath() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const base = join(homedir(), ".cache/ms-playwright/chromium_headless_shell-1234");
  const found = readdirSync(base)
    .map((d) => join(base, d, "chrome-headless-shell"))
    .find(existsSync);
  if (!found) throw new Error("set CHROME_PATH to a chrome-headless-shell binary");
  return found;
}

// The CDP client of run.mjs, plus collection of console errors and CSP violations.
class CDP {
  #id = 0;
  #waiting = new Map();
  errors = [];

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
    for (const domain of ["Page", "Runtime", "Log"]) await cdp.send(`${domain}.enable`);
    // by default Chrome copies every 16 MB upload body into its events, which freezes the page for seconds
    await cdp.send("Network.enable", { maxPostDataSize: 1024 });
    return cdp;
  }

  #receive(msg) {
    const { method, params } = msg;
    if (method === "Page.javascriptDialogOpening") this.send("Page.handleJavaScriptDialog", { accept: true });
    if (method === "Runtime.exceptionThrown") {
      this.errors.push(params.exceptionDetails.exception?.description ?? params.exceptionDetails.text);
    }
    if (method === "Runtime.consoleAPICalled" && ["error", "warning", "assert"].includes(params.type)) {
      this.errors.push(params.args.map((a) => a.value ?? a.description).join(" "));
    }
    // includes CSP violations and failed requests
    if (method === "Log.entryAdded" && ["error", "warning"].includes(params.entry.level)) {
      this.errors.push(`${params.entry.text} ${params.entry.url ?? ""}`);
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

  async eval(expression) {
    const { result, exceptionDetails } = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  }

  async until(expression) {
    for (let i = 0; i < 600; i++) {
      if (await this.eval(expression).catch(() => false)) return;
      await sleep(25);
    }
    const text = await this.eval("document.body.innerText").catch(() => "");
    throw new Error(`timed out waiting for ${expression}\n${text}`);
  }

  see(selector) {
    return this.until(`!!document.querySelector(${JSON.stringify(selector)})`);
  }

  async click(selector) {
    await this.see(selector);
    await this.eval(`document.querySelector(${JSON.stringify(selector)}).click()`);
  }

  async type(selector, value) {
    await this.see(selector);
    await this.eval(`document.querySelector(${JSON.stringify(selector)}).value = ${JSON.stringify(value)}`);
  }

  text(selector) {
    return this.eval(`document.querySelector(${JSON.stringify(selector)})?.textContent ?? ""`);
  }

  async pick(folder) {
    await this.see("#card:not(:disabled)");
    const { root } = await this.send("DOM.getDocument");
    const { nodeId } = await this.send("DOM.querySelector", { nodeId: root.nodeId, selector: "#card" });
    await this.send("DOM.setFileInputFiles", { nodeId, files: [folder] });
  }

  async size(width, height) {
    await this.send("Emulation.setDeviceMetricsOverride", {
      width, height, deviceScaleFactor: 1, mobile: width < 500,
    });
  }

  async theme(value) {
    await this.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value }] });
  }
}

const SIZES = [["desktop", 1280, 900], ["phone", 390, 844]];

async function shot(cdp, name, { themes = ["dark"], full = false } = {}) {
  if (!SHOTS) return;
  await mkdir(SHOTS, { recursive: true });
  for (const theme of themes) {
    for (const [device, width, height] of SIZES) {
      await cdp.theme(theme);
      await cdp.size(width, height);
      await sleep(250);
      const capture = async (file) => {
        const { data } = await cdp.send("Page.captureScreenshot", { format: "png" });
        await writeFile(join(SHOTS, file), Buffer.from(data, "base64"));
      };
      const overflow = await cdp.eval("document.documentElement.scrollWidth - document.documentElement.clientWidth");
      assert.ok(overflow <= 0, `${name} scrolls sideways by ${overflow}px at ${width}`);
      await capture(`${name}-${device}-${theme}.png`);
      if (full) {
        await cdp.size(width, await cdp.eval("document.documentElement.scrollHeight"));
        await sleep(600);
        await capture(`${name}-${device}-${theme}-full.png`);
        await cdp.size(width, height);
      }
    }
  }
  await cdp.theme("dark");
  await cdp.size(1280, 900);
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

const freePort = () => new Promise((resolve) => {
  const probe = createServer().listen(0, "127.0.0.1", () => {
    const { port } = probe.address();
    probe.close(() => resolve(port));
  });
});

async function serve(scratch) {
  const python = execFileSync("uv", ["run", "python", "-c", "import sys; print(sys.executable)"], { cwd: REPO })
    .toString().trim();
  const port = await freePort();
  const child = spawn(python, ["-c", SERVE, String(port)], {
    cwd: REPO,
    stdio: ["ignore", "ignore", "pipe"],
    env: {
      ...process.env,
      PHOTO_INGEST_LIBRARY: join(scratch, "library"),
      PHOTO_INGEST_STATE: join(scratch, "state"),
      PHOTO_INGEST_PASSWORD: PASSWORD,
      PHOTO_INGEST_COOKIE_SECURE: "0",
      PHOTO_INGEST_HOSTS: "localhost",
      PHOTO_INGEST_SEED_NAME: "",
    },
  });
  let log = "";
  child.stderr.on("data", (d) => (log += d));
  const origin = `http://localhost:${port}`;
  for (let i = 0; ; i++) {
    if (await fetch(`http://127.0.0.1:${port}/login`, { headers: { Host: "localhost" } }).then(() => true, () => false)) break;
    if (i > 200 || child.exitCode !== null) throw new Error(`server did not start:\n${log}`);
    await sleep(50);
  }
  return { child, origin, python, log: () => log };
}

const stop = async (child) => {
  if (!child || child.exitCode !== null) return;
  const exited = new Promise((r) => child.once("exit", r));
  child.kill();
  await exited;
};

const onDisk = (folder) => (existsSync(folder) ? readdirSync(folder).sort() : []);
const same = (a, b) => assert.ok(readFileSync(a).equals(readFileSync(b)), `${b} differs from the card`);

async function addPerson(cdp, name, folder, screenshot) {
  await cdp.type("#add-name", name);
  await cdp.click("#choose-folder");
  await cdp.see("dialog .folder");
  await cdp.type("#new-folder", folder);
  await cdp.click("dialog form button");
  await cdp.until(`document.querySelector("dialog .crumb[aria-current]")?.textContent === ${JSON.stringify(folder)}`);
  if (screenshot) {
    await cdp.click("dialog .crumb");
    await cdp.until(`document.querySelectorAll("dialog .folder").length > 2`);
    await shot(cdp, "folders");
    await cdp.eval(`[...document.querySelectorAll("dialog .folder")].find((b) => b.textContent === ${JSON.stringify(folder)}).click()`);
    await cdp.until("!document.querySelector('#use-folder').disabled");
  }
  await cdp.click("#use-folder");
  await cdp.until(`document.querySelector(".chosen-folder").textContent === ${JSON.stringify(folder)}`);
  await cdp.click("#add-person");
  await cdp.until(`[...document.querySelectorAll(".rows .person-name")].some((e) => e.textContent === ${JSON.stringify(name)})`);
}

async function chooseCard(cdp, card, expect) {
  await cdp.pick(card);
  await cdp.see(expect);
}

async function run(cdp, { origin, scratch }) {
  const card = join(scratch, "card", "CARD");
  const library = join(scratch, "library");
  const photos = join(library, "Photos", "2026");
  const dcim = join(card, "DCIM/100MSDCF");

  await cdp.size(1280, 900);
  await cdp.theme("dark");
  await cdp.send("Page.navigate", { url: `${origin}/` });
  await cdp.type("input[name=password]", PASSWORD);
  await shot(cdp, "login", { themes: ["dark", "light"] });
  await cdp.click("main form button");

  await cdp.until("location.pathname === '/people' && !!document.querySelector('.rows .empty')");
  await shot(cdp, "people-empty");
  await addPerson(cdp, "Alex", "Photos", true);
  await addPerson(cdp, "Sam", "Sam Photos");
  await shot(cdp, "people");
  console.log("ok login, empty start goes to People, two people added through the folder browser");

  await cdp.send("Page.navigate", { url: `${origin}/` });
  await cdp.see("#card:disabled");
  await cdp.eval("document.querySelector('input[name=person]').click()");
  await shot(cdp, "start", { themes: ["dark", "light"] });
  await chooseCard(cdp, card, ".check-step");

  const heading = await cdp.text("h1");
  assert.match(heading, /^\d+ new photos and videos for Alex$/);
  assert.equal(await cdp.text(".big-dest"), "Photos/2026/…");
  assert.equal(await cdp.eval("[...document.querySelectorAll('.day')].map((d) => d.dataset.day ?? 'held').join()"),
    "held,2026-12-26,2026-12-25,2026-12-20");
  assert.match(await cdp.text(".unsupported summary"), /Not imported: 1 file/);
  await cdp.until("document.querySelectorAll('.day[data-day=\"2026-12-26\"] .tile.has-image').length === 4");
  assert.equal(await cdp.eval("document.querySelector('.tile[data-name=\"DSA00002.ARW\"] canvas').className"), "o6");
  assert.equal(await cdp.eval("document.querySelector('.tile[data-name=\"DSA00003.JPG\"] canvas').className"), "");
  await shot(cdp, "check", { themes: ["dark", "light"], full: true });

  // one photo, then a whole day
  const before = await cdp.text("#import");
  const day = '.day[data-day="2026-12-26"]';
  await cdp.click(`${day} .tile[data-name="DSA00004.ARW"]`);
  assert.equal(await cdp.eval(`document.querySelector('${day} .day-box').indeterminate`), true);
  await cdp.click(`${day} .tile[data-name="DSA00004.ARW"]`);
  assert.equal(await cdp.text("#import"), before);
  await cdp.click('.day[data-day="2026-12-20"] .day-box');
  assert.notEqual(await cdp.text("#import"), before);
  assert.match(await cdp.text(".bar-text"), /19 new files not selected/);
  await shot(cdp, "check-deselected");

  await cdp.send("Network.emulateNetworkConditions", {
    offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: (SHOTS ? 2.5 : 12) * MB,
  });
  await cdp.click("#import");
  await cdp.until("document.querySelector('.import-step progress')?.value > 0.3");
  assert.ok(await cdp.eval("document.body.classList.contains('busy')"));
  await shot(cdp, "importing");
  await cdp.send("Network.emulateNetworkConditions", {
    offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1,
  });
  await cdp.see(".result-step");
  assert.equal(await cdp.text("h1"), "Not safe to format yet");
  const reasons = () => cdp.eval("[...document.querySelectorAll('.reason')].map((r) => r.dataset.reason).join()");
  assert.equal(await reasons(), "left,held,unsupported");
  await shot(cdp, "result-not-safe", { themes: ["dark", "light"], full: true });
  assert.deepEqual(onDisk(join(photos, "2026-12-26")),
    ["DSA00001.ARW", "DSA00001.JPG", "DSA00002.ARW", "DSA00003.JPG", "DSA00004.ARW"]);
  for (const name of onDisk(join(photos, "2026-12-26"))) same(join(dcim, name), join(photos, "2026-12-26", name));
  same(join(card, "PRIVATE/M4ROOT/CLIP/C0001.MP4"), join(photos, "2026-12-25", "C0001.MP4"));
  assert.deepEqual(onDisk(join(photos, "2026-12-20")), []);
  console.log("ok check, deselect a day, import: files identical on disk, NOT safe");

  await cdp.click("#another");
  await cdp.until("document.querySelector('input[name=person]:checked')?.value === '1'");
  await chooseCard(cdp, card, ".check-step");
  assert.match(await cdp.text('.day[data-day="2026-12-26"] .facts'), /Nothing new.*5 already on the NAS/);
  const skippedDay = '.day[data-day="2026-12-20"]';
  assert.match(await cdp.text(`${skippedDay} .facts`), /skipped before/);
  assert.equal(await cdp.eval(`document.querySelector('${skippedDay} .day-box').checked`), false);
  await cdp.eval(`document.querySelector('${skippedDay}').scrollIntoView()`);
  await cdp.until(`document.querySelector('${skippedDay} .tile .mark')?.textContent === 'Skipped before'`);
  assert.equal(await cdp.eval(`document.querySelector('${skippedDay} .tile').getAttribute('aria-pressed')`), "false");
  await shot(cdp, "check-second");
  await cdp.click(`${skippedDay} .day-box`);
  await cdp.type(".held input[type=date]", "2026-12-19");
  await cdp.click(".held form button");
  await cdp.until("!document.querySelector('.held') && !!document.querySelector('.day[data-day=\"2026-12-19\"]')");
  await cdp.click("#import");
  await cdp.see(".result-step");
  assert.equal(await reasons(), "held,unsupported");
  assert.equal(onDisk(join(photos, "2026-12-20")).length, 18);
  await shot(cdp, "result-late-date");
  await cdp.type(".reason input[type=date]", "2026-12-18");
  await cdp.click(".reason form button");
  await cdp.see(".check-step .day[data-day=\"2026-12-18\"]");
  await cdp.click("#import");
  await cdp.see(".result-step");
  assert.equal(await reasons(), "unsupported");
  assert.equal(await cdp.text("h1"), "Not safe to format yet");
  same(join(card, "PRIVATE/M4ROOT/CLIP/C0002.MP4"), join(photos, "2026-12-18", "C0002.MP4"));
  same(join(dcim, "DSA00099.ARW"), join(photos, "2026-12-19", "DSA00099.ARW"));
  console.log("ok the rest imported, held and late video dates set, only the unsupported file blocks");

  await rm(join(dcim, "NOTES.TXT"));
  await cdp.click("#another");
  await chooseCard(cdp, card, ".result-step");
  assert.equal(await cdp.text("h1"), "Safe to format");
  await shot(cdp, "result-safe", { themes: ["dark", "light"] });
  console.log("ok a card with nothing new goes straight to the result: Safe to format");

  await rm(join(photos, "2026-12-26", "DSA00002.ARW"));
  await cdp.click("#another");
  await chooseCard(cdp, card, ".result-step");
  assert.equal(await reasons(), "removed");
  await cdp.click("#review");
  await cdp.click(".again-box");
  await shot(cdp, "check-removed");
  await cdp.click("#import");
  await cdp.until("document.querySelector('h1')?.textContent === 'Safe to format'");
  same(join(dcim, "DSA00002.ARW"), join(photos, "2026-12-26", "DSA00002.ARW"));
  console.log("ok a removed file is listed, imported again on request, and safe");

  // a part of a card, then a card pulled before the import
  const part = join(scratch, "part", "Folder");
  await cp(dcim, join(part, "inner"), { recursive: true });
  await cdp.click("#another");
  await chooseCard(cdp, part, ".result-step");
  assert.equal(await reasons(), "not-card");
  assert.equal(await cdp.text("h1"), "Not safe to format yet");

  await cdp.click("#another");
  await cdp.see(".start-step");
  await cdp.eval("document.querySelectorAll('input[name=person]')[1].click()");
  const pulled = join(scratch, "pulled", "CARD");
  await cp(card, pulled, { recursive: true, preserveTimestamps: true });
  await chooseCard(cdp, pulled, ".check-step");
  assert.match(await cdp.text(".alert.warning"), /already imported for Alex/);
  await shot(cdp, "check-warning");
  assert.deepEqual(cdp.errors, []);
  await rm(pulled, { recursive: true });
  await cdp.click("#import");
  await cdp.until("document.querySelector('h1')?.textContent === 'The import stopped'");
  assert.match(await cdp.text(".alert.error"), /choose it again/);
  await shot(cdp, "stopped");

  // the same person carries on from the stopped screen, cancels, then finishes
  const throttle = (uploadThroughput) => cdp.send("Network.emulateNetworkConditions", {
    offline: false, latency: 0, downloadThroughput: -1, uploadThroughput,
  });
  await chooseCard(cdp, card, ".check-step");
  await cdp.click("#change-person");
  await cdp.see("#same-card");
  assert.equal(await cdp.eval("document.querySelector('input[name=person]:checked').value"), "2");
  await cdp.click("#same-card");
  await cdp.see(".check-step");
  await throttle(8 * MB);
  await cdp.eval("document.querySelector('#import').click(); document.querySelector('#cancel').click()");
  await cdp.see(".result-step");
  await throttle(-1);
  assert.match(await reasons(), /^unfinished,/);
  assert.equal(await cdp.text("#retry"), "Import the remaining files");
  await cdp.click("#retry");
  await cdp.until("!!document.querySelector('.result-step') && !document.querySelector('#retry')");
  assert.equal(await reasons(), "held");
  assert.equal(onDisk(join(library, "Sam Photos", "2026", "2026-12-20")).length, 18);
  console.log("ok part of a card is never safe; wrong-person warning; pulled card, change person, cancel and resume");

  // thumbnails of the pulled card can no longer be read; nothing else may have complained
  assert.deepEqual(cdp.errors.filter((e) => !/ERR_FILE_NOT_FOUND blob:/.test(e)), []);
  console.log("ok no console errors or CSP violations");
}

const base = process.env.CLAUDE_JOB_DIR ? join(process.env.CLAUDE_JOB_DIR, "tmp") : tmpdir();
await mkdir(base, { recursive: true });
const scratch = await mkdtemp(join(base, "photo-ingest-ui-"));
let server, chrome;
const began = Date.now();
try {
  for (const name of ["library/Documents", "library/Home videos", "state"]) {
    await mkdir(join(scratch, name), { recursive: true });
  }
  server = await serve(scratch);
  execFileSync(server.python, ["-c", MAKE_CARD, join(scratch, "card", "CARD")], { cwd: REPO });
  const launched = await launch(join(scratch, "profile"));
  chrome = launched.child;
  const cdp = await CDP.connect(launched.url);
  await run(cdp, { origin: server.origin, scratch });
  cdp.ws.close();
  console.log(`done in ${((Date.now() - began) / 1000).toFixed(1)} s`);
} catch (e) {
  if (server) console.error(server.log().slice(-3000));
  throw e;
} finally {
  await stop(chrome);
  await stop(server?.child);
  await rm(scratch, { recursive: true, force: true, maxRetries: 5 });
}
