import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import test from "node:test";

import { contentId, IngestError, IngestSession } from "../../photo_ingest/static/engine.js";
import { CHUNK, FakeServer, HEADER, idOf } from "./fake-server.js";

function card(name, data, path = `CARD/DCIM/100MSDCF/${name}`) {
  const file = new File([data], name, { lastModified: 1766778519000 });
  Object.defineProperty(file, "webkitRelativePath", { value: path });
  file.bytes = data;
  return file;
}

function unreadable(file) {
  file.slice = () => ({
    arrayBuffer: async () => {
      throw new DOMException("gone", "NotReadableError");
    },
  });
}

// Reads and hashes finish on other threads in real time, so the clock must not move while one is pending.
let working = 0;
for (const [proto, name] of [[Blob.prototype, "arrayBuffer"], [SubtleCrypto.prototype, "digest"]]) {
  const real = proto[name];
  proto[name] = async function (...args) {
    working++;
    try {
      return await real.apply(this, args);
    } finally {
      working--;
    }
  };
}

class Clock {
  time = 0;
  timers = new Map();
  delays = [];
  #id = 0;
  now = () => this.time;
  setTimeout = (fn, ms) => {
    this.delays.push(ms);
    this.timers.set(++this.#id, { fn, at: this.time + ms });
    return this.#id;
  };
  clearTimeout = (id) => this.timers.delete(id);

  async run(promise) {
    let settled = false;
    promise.then(() => (settled = true), () => (settled = true));
    for (;;) {
      // a new timer also starts the count again, or a request could time out the moment it is sent
      for (let quiet = 0, last = this.#id; quiet < 20 && !settled; quiet++) {
        await new Promise((r) => setImmediate(r));
        if (working || last !== this.#id) quiet = -1;
        last = this.#id;
      }
      if (settled) return promise;
      const next = [...this.timers].sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) continue;
      this.timers.delete(next[0]);
      this.time = Math.max(this.time, next[1].at);
      next[1].fn();
    }
  }
}

class Target extends EventTarget {
  listeners = new Set();
  addEventListener(type, fn) {
    this.listeners.add(type);
    super.addEventListener(type, fn);
  }
  removeEventListener(type, fn) {
    this.listeners.delete(type);
    super.removeEventListener(type, fn);
  }
}

// fault(request) returns "offline", a {status} to answer instead, or nothing.
function setup(files, { server = new FakeServer(), fault, Worker } = {}) {
  const clock = new Clock();
  const window = new Target();
  const document = new Target();
  document.visibilityState = "visible";
  const locks = [];
  const navigator = {
    wakeLock: {
      request: async () => {
        const lock = { released: false, release: async () => void (lock.released = true) };
        locks.push(lock);
        return lock;
      },
    },
  };
  const active = { header: 0, chunks: 0, maxHeader: 0, maxChunks: 0 };
  const env = {
    now: clock.now,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    window,
    document,
    navigator,
    Worker,
    fetch: async (url, init) => {
      assert.equal(init.credentials, "same-origin");
      const kind = url.endsWith("/header") ? "header" : url.includes("/chunks/") ? "chunks" : null;
      if (kind) {
        active[kind]++;
        const key = kind === "header" ? "maxHeader" : "maxChunks";
        active[key] = Math.max(active[key], active[kind]);
      }
      const body = init.body === undefined ? null : Buffer.from(init.body.slice(0));
      await new Promise((r) => setImmediate(r));
      if (kind) active[kind]--;
      init.signal.throwIfAborted();
      const forced = fault?.({ method: init.method, url, body, clock });
      if (forced === "offline") throw new TypeError("fetch failed");
      if (forced === "hang") {
        init.signal.throwIfAborted();
        await new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason)));
      }
      const res = forced ?? server.handle(init.method, url, init.headers, body);
      return new Response(res.status === 204 ? null : JSON.stringify(res.json ?? {}), { status: res.status });
    },
  };
  const session = new IngestSession({ files, profileId: 1 }, env);
  const events = { progress: [], file: [] };
  session.addEventListener("progress", (e) => events.progress.push({ ...e.detail, at: clock.time }));
  session.addEventListener("file", (e) => events.file.push(e.detail));
  const go = async () => {
    const plan = await clock.run(session.prepare());
    const ids = plan.days.flatMap((d) => d.files).filter((f) => f.selected).map((f) => f.id);
    return clock.run(session.run(ids));
  };
  const clean = () => {
    assert.deepEqual([...window.listeners, ...document.listeners], []);
    assert.ok(locks.every((l) => l.released), "wake lock released");
    assert.equal(clock.timers.size, 0, "timers left behind");
  };
  return { server, session, clock, env, events, locks, window, document, active, go, clean };
}

const rejectsWith = (promise, code) =>
  assert.rejects(promise, (e) => e instanceof IngestError && e.code === code && e.message.length > 0);
const count = (server, pattern) => server.log.filter((r) => pattern.test(r.path)).length;
const small = (n) => Array.from({ length: n }, (_, i) => card(`DSA${String(i).padStart(5, "0")}.ARW`, randomBytes(1000 + i)));

test("content ID vectors from docs/api.md", async () => {
  const id = (data) => contentId(new File([data], "x"));
  assert.equal(await id(""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
  assert.equal(await id("abc"), "4f8b42c22dd3729b519ba6f68d2da7cc5b2d606d05daed5ad5128cc03e6c6358");
  let seen = 0;
  const big = new File([new Uint8Array(CHUNK + 1)], "z");
  assert.equal(
    await contentId(big, (n) => (seen += n)),
    "9463cfd27faaf44cdf117dd645b6e53aecad93c7d54d779112fdc67c990f5197",
  );
  assert.equal(seen, CHUNK + 1);
});

test("happy path: headers, hashes, held date, upload, report", async () => {
  const video = card("C0001.MP4", randomBytes(CHUNK + 1234), "CARD/PRIVATE/M4ROOT/CLIP/C0001.MP4");
  const raws = small(10);
  const jpg = card("DSA09000.JPG", randomBytes(500));
  const old = card("DSA09001.ARW", randomBytes(300));
  const known = card("DSA09002.ARW", randomBytes(300));
  const same = card("DSA09003.ARW", randomBytes(700));
  const odd = card("notes.txt", randomBytes(10));
  const server = new FakeServer();
  server.ledger.push({ name: known.name, size: known.size, mtime_ms: known.lastModified });
  server.held.add(old.name);
  server.needHash.add(same.name).add(old.name);
  server.duplicates.add(same.name);
  server.preview = { offset: 10, length: 20 };
  const t = setup([...raws, video, jpg, old, known, same, odd, card("._x", "x")], { server });

  let plan = await t.clock.run(t.session.prepare());
  assert.deepEqual(plan.need_hash, []);
  assert.equal(server.file(same.name).hash, idOf(same.bytes));
  assert.equal(count(server, /\/header$/), 14, "only pending files send a header");
  assert.equal(t.active.maxHeader, 6);

  plan = await t.clock.run(t.session.setDate([server.file(old.name).id], "2026-12-26"));
  assert.equal(server.file(old.name).hash, idOf(old.bytes), "hashes asked after a date are sent");
  assert.deepEqual(plan.held, []);

  const files = plan.days[0].files;
  const raw = files.find((f) => f.name === raws[0].name);
  assert.equal(t.session.fileFor(raw.id), raws[0]);
  const url = t.session.previewUrl(raw);
  const blob = await (await fetch(url)).blob();
  assert.equal(blob.type, "image/jpeg");
  assert.deepEqual(Buffer.from(await blob.arrayBuffer()), raws[0].bytes.subarray(10, 30));
  URL.revokeObjectURL(url);
  assert.ok(t.session.previewUrl(files.find((f) => f.name === jpg.name)).startsWith("blob:"));
  assert.equal(t.session.previewUrl(files.find((f) => f.name === video.name)), null);

  const selected = files.filter((f) => f.selected);
  t.events.progress.length = 0;
  const report = await t.clock.run(t.session.run(selected.map((f) => f.id)));
  assert.equal(report.counts.imported, 13);
  assert.deepEqual(report, JSON.parse(JSON.stringify(server.report(server.last))));
  assert.ok(t.active.maxChunks <= 2);
  for (const f of [...raws, video, jpg, old]) assert.deepEqual(server.file(f.name).data, f.bytes, f.name);
  assert.ok(t.events.file.some((f) => f.status === "imported" && f.name === video.name));

  const last = t.events.progress.at(-1);
  const total = selected.reduce((n, f) => n + f.size, 0);
  assert.deepEqual([last.phase, last.filesDone, last.filesTotal], ["uploading", 13, 13]);
  assert.deepEqual([last.bytesDone, last.bytesTotal], [total, total]);
  assert.equal(typeof last.current, "string");
  t.clean();
});

test("progress is throttled to about five a second", async () => {
  const t = setup(small(40), {
    fault: ({ url, clock }) => void (url.includes("/chunks/") && (clock.time += 50)),
  });
  await t.go();
  const times = t.events.progress.filter((p) => p.phase === "uploading").map((p) => p.at);
  assert.ok(times.length > 3);
  for (let i = 1; i < times.length - 1; i++) assert.ok(times[i] - times[i - 1] >= 200);
  assert.ok(t.events.progress.at(-1).bytesPerSecond > 0);
});

test("422 on a chunk resends it, at most three times", async () => {
  const [a, b] = small(2);
  let bad = 3;
  const t = setup([a, b], {
    fault: ({ url }) => {
      if (url.endsWith("/files/1/chunks/0") && bad-- > 0) return { status: 422 };
      if (url.endsWith("/files/2/chunks/0")) return { status: 422 };
    },
  });
  const report = await t.go();
  const puts = t.server.log.filter((r) => r.path.endsWith("/files/1/chunks/0")).length;
  assert.equal(puts, 1, "three answers were forced, the fourth try reached the server");
  assert.equal(t.server.file(a.name).status, "imported");
  assert.equal(t.server.file(b.name).status, "failed");
  assert.equal(report.counts.failed, 1);
  t.clean();
});

test("422 or 409 on finish restarts the file, at most twice", async () => {
  const good = card("A.ARW", randomBytes(CHUNK + 10));
  const bad = card("B.ARW", randomBytes(100));
  let once = true;
  let finishes = 0;
  const t = setup([good, bad], {
    fault: ({ url }) => {
      if (url.endsWith("/files/1/finish") && once) {
        once = false;
        return { status: 422 };
      }
      if (url.endsWith("/files/2/finish")) {
        finishes++;
        return { status: 409 };
      }
    },
  });
  const report = await t.go();
  assert.equal(count(t.server, /\/files\/1\/chunks\/0$/), 2);
  assert.deepEqual(t.server.file("A.ARW").data, good.bytes);
  assert.equal(finishes, 3);
  assert.equal(t.server.file("B.ARW").status, "failed");
  assert.equal(report.safe_to_format, false);
  const done = t.events.progress.filter((p) => p.phase === "uploading").map((p) => p.bytesDone);
  assert.equal(done.at(-1), good.size);
  t.clean();
});

test("bytesDone goes back down when a file restarts", async () => {
  let once = true;
  const t = setup([card("A.ARW", randomBytes(CHUNK + 10))], {
    fault: ({ url, clock }) => {
      clock.time += 500;
      if (url.endsWith("/chunks/1") && once) {
        once = false;
        return { status: 409 };
      }
    },
  });
  await t.go();
  const done = t.events.progress.filter((p) => p.phase === "uploading").map((p) => p.bytesDone);
  assert.ok(done.some((v, i) => i && v < done[i - 1]), String(done));
  assert.equal(done.at(-1), CHUNK + 10);
});

test("offline, then back: backoff and recovery", async () => {
  const files = small(3);
  let until = null;
  const t = setup(files, {
    fault: ({ url, clock }) => {
      if (url.includes("/chunks/")) until ??= clock.time + 4 * 60_000;
      if (until !== null && clock.time < until) return "offline";
    },
  });
  const report = await t.go();
  assert.equal(report.counts.imported, 3);
  const backoff = t.clock.delays.filter((d) => d >= 1000 && d <= 30_000);
  assert.deepEqual(backoff.filter((_, i) => i % 2 === 0).slice(0, 7), [1000, 2000, 4000, 8000, 16000, 30000, 30000]);
  assert.ok(t.clock.time >= 4 * 60_000);
  t.clean();
});

test("5xx is retried", async () => {
  let n = 3;
  const t = setup(small(1), { fault: ({ url }) => (url.endsWith("/finish") && n-- > 0 ? { status: 502 } : undefined) });
  assert.equal((await t.go()).counts.imported, 1);
});

test("offline for good rejects with network after about five minutes", async () => {
  let down = false;
  const t = setup(small(20), { fault: ({ url }) => ((down ||= url.includes("/chunks/")) ? "offline" : undefined) });
  await rejectsWith(t.go(), "network");
  assert.ok(t.clock.time >= 5 * 60_000 && t.clock.time < 8 * 60_000, String(t.clock.time));
  t.clean();
});

test("one failed file does not stop the others", async () => {
  const t = setup(small(5), {
    fault: ({ url }) => (url.endsWith("/files/2/chunks/0") ? { status: 400, json: { error: "no" } } : undefined),
  });
  const report = await t.go();
  assert.equal(report.counts.imported, 4);
  assert.equal(report.counts.failed, 1);
  assert.equal(t.server.file("DSA00001.ARW").reason, "no");
  assert.equal(t.events.progress.at(-1).filesDone, 5);
  t.clean();
});

test("a file that cannot be read fails alone", async () => {
  const files = small(4);
  const t = setup(files);
  const plan = await t.clock.run(t.session.prepare());
  unreadable(files[1]);
  const report = await t.clock.run(t.session.run(plan.days[0].files.map((f) => f.id)));
  assert.equal(report.counts.imported, 3);
  assert.equal(report.counts.failed, 1);
  t.clean();
});

test("two unreadable neighbours are not a pulled card", async () => {
  const files = small(5);
  const t = setup(files);
  const plan = await t.clock.run(t.session.prepare());
  unreadable(files[1]);
  unreadable(files[2]);
  const report = await t.clock.run(t.session.run(plan.days[0].files.map((f) => f.id)));
  assert.equal(report.counts.imported, 3);
  assert.equal(report.counts.failed, 2);
  t.clean();
});

test("card removed stops everything, while uploading or reading", async () => {
  const files = small(10);
  const t = setup(files);
  const plan = await t.clock.run(t.session.prepare());
  files.forEach(unreadable);
  await rejectsWith(t.clock.run(t.session.run(plan.days[0].files.map((f) => f.id))), "card_removed");
  assert.equal(count(t.server, /\/chunks\//), 0);
  t.clean();

  const gone = small(10);
  gone.forEach(unreadable);
  const u = setup(gone);
  await rejectsWith(u.clock.run(u.session.prepare()), "card_removed");
  u.clean();
});

test("cancel stops after the current chunks and resolves to the report", async () => {
  const files = [card("A.ARW", randomBytes(3 * CHUNK)), card("B.ARW", randomBytes(3 * CHUNK)), ...small(2)];
  let t;
  t = setup(files, { fault: ({ url }) => void (url.endsWith("/chunks/1") && t.session.cancel()) });
  const report = await t.go();
  assert.equal(report.counts.imported, 0);
  assert.equal(report.counts.failed, 0);
  assert.equal(count(t.server, /\/chunks\/2$/), 0);
  assert.equal(count(t.server, /\/(finish|fail)$/), 0);
  t.clean();
});

test("cancel while offline does not wait out the backoff", async () => {
  let t;
  let down = false;
  t = setup(small(2), {
    fault: ({ url }) => {
      if (url.includes("/chunks/")) {
        t.session.cancel();
        down = true;
        return "offline";
      }
    },
  });
  const report = await t.go();
  assert.ok(down);
  assert.equal(report.counts.imported, 0);
  assert.ok(t.clock.time < 5000, String(t.clock.time));
  t.clean();
});

for (const [status, code] of [[401, "login"], [507, "no_space"]]) {
  test(`${status} becomes ${code} and releases everything`, async () => {
    const t = setup(small(5), { fault: ({ url }) => (url.includes("/chunks/") ? { status } : undefined) });
    await rejectsWith(t.go(), code);
    assert.equal(count(t.server, /\/fail$/), 0);
    t.clean();
    const u = setup(small(1), { fault: () => ({ status }) });
    await rejectsWith(u.clock.run(u.session.prepare()), code);
  });
}

test("every non-GET call carries the CSRF header", async () => {
  const t = setup(small(2));
  await t.go();
  assert.ok(t.server.log.every((r) => (r.method === "GET") !== (r.headers["x-photo-ingest"] === "1")));
});

test("wake lock is re-requested on visibility change and the tab close is guarded", async () => {
  let t;
  let checked = false;
  t = setup(small(1), {
    fault: ({ url }) => {
      if (!url.includes("/chunks/")) return;
      const event = new Event("beforeunload", { cancelable: true });
      t.window.dispatchEvent(event);
      assert.ok(event.defaultPrevented);
      t.locks[0].released = true;
      t.document.dispatchEvent(new Event("visibilitychange"));
      checked = true;
    },
  });
  await t.go();
  assert.ok(checked);
  assert.equal(t.locks.length, 2);
  t.clean();
});

test("a server that keeps asking for the same hash is not looped on", async () => {
  const server = new FakeServer();
  server.needHash.add("DSA00000.ARW");
  const t = setup(small(1), {
    server,
    fault: ({ url }) => (url.endsWith("/hash") ? { status: 200, json: { id: 1, status: "need_hash" } } : undefined),
  });
  await rejectsWith(t.clock.run(t.session.prepare()), "server");
});

// onPost(worker, message) decides what a posted buffer gets back.
function fakeWorker(onPost) {
  const all = [];
  return class FakeWorker {
    static all = all;
    terminated = false;
    constructor() {
      all.push(this);
    }
    postMessage(message) {
      onPost(this, message);
    }
    terminate() {
      this.terminated = true;
    }
  };
}

const planIds = (plan) => plan.days.flatMap((d) => d.files).map((f) => f.id);

for (const event of ["onerror", "onmessageerror"]) {
  test(`after a worker ${event} no hash waits forever`, async () => {
    const [a, b] = small(2);
    let failed;
    const died = new Promise((r) => (failed = r));
    // a dead worker never answers again
    const Worker = fakeWorker((worker) => {
      if (worker.dead) return;
      worker.dead = true;
      setImmediate(() => {
        worker[event]({});
        failed();
      });
    });
    const t = setup([a, b], { Worker });
    const plan = await t.clock.run(t.session.prepare());
    const slice = b.slice.bind(b);
    b.slice = (...range) => ({ arrayBuffer: () => died.then(() => slice(...range).arrayBuffer()) });
    await rejectsWith(t.clock.run(t.session.run(planIds(plan))), "server");
    assert.equal(Worker.all.length, 1);
    assert.ok(Worker.all[0].terminated);
    t.clean();
  });
}

test("a lasting 5xx stops the run, keeps the server's words and fails that one file", async () => {
  const t = setup(small(20), {
    fault: ({ url }) =>
      url.includes("/chunks/") ? { status: 503, json: { error: "that person's folder is missing" } } : undefined,
  });
  await assert.rejects(t.go(), (e) => e.code === "server" && e.message === "that person's folder is missing");
  assert.equal(count(t.server, /\/fail$/), 1);
  assert.ok(t.clock.time < 7 * 60_000, String(t.clock.time));
  t.clean();
});

test("507 keeps the server's words", async () => {
  const t = setup(small(1), {
    fault: ({ url }) => (url.endsWith("/selection") ? { status: 507, json: { error: "pool 99% full" } } : undefined),
  });
  await assert.rejects(t.go(), (e) => e.code === "no_space" && e.message === "pool 99% full");
});

test("a halt aborts the other lane's request at once", async () => {
  const t = setup(small(2), {
    fault: ({ url }) => {
      if (url.endsWith("/files/1/chunks/0")) return "hang";
      if (url.endsWith("/files/2/chunks/0")) return { status: 401 };
    },
  });
  await rejectsWith(t.go(), "login");
  assert.ok(t.clock.time < 1000, String(t.clock.time));
  t.clean();
});

for (const stuck of ["chunks/0", "finish"]) {
  test(`cancel aborts a ${stuck} that does not come back after ten seconds`, async () => {
    let t;
    t = setup(small(2), {
      fault: ({ url }) => {
        if (!url.endsWith(stuck)) return;
        setImmediate(() => t.session.cancel());
        return "hang";
      },
    });
    const report = await t.go();
    assert.equal(report.counts.imported, 0);
    assert.ok(t.clock.time >= 10_000 && t.clock.time < 12_000, String(t.clock.time));
    t.clean();
  });
}

test("cancel rejects prepare and setDate, and does nothing when idle", async () => {
  const files = small(12);
  const server = new FakeServer();
  server.held.add(files[0].name);
  let cancelOn = "/header";
  let t;
  t = setup(files, {
    server,
    fault: ({ url }) => {
      if (!cancelOn || !url.endsWith(cancelOn)) return;
      t.session.cancel();
      return "hang";
    },
  });
  await rejectsWith(t.clock.run(t.session.prepare()), "cancelled");
  assert.equal(count(server, /\/plan$/), 0);
  assert.equal(count(server, /\/fail$/), 0);

  cancelOn = null;
  t.session.cancel();
  const plan = await t.clock.run(t.session.prepare());

  cancelOn = "/dates";
  await rejectsWith(t.clock.run(t.session.setDate([server.file(files[0].name).id], "2026-12-26")), "cancelled");

  cancelOn = null;
  t.session.cancel();
  const report = await t.clock.run(t.session.run(planIds(plan)));
  assert.equal(report.counts.imported, 11);
  assert.ok(t.clock.time < 1000, String(t.clock.time));
  t.clean();
});

test("the next file is read while the server compares the last one", async () => {
  const files = small(4);
  const server = new FakeServer();
  for (const f of files) server.needHash.add(f.name);
  const reads = new Map(files.map((f) => [f, 0]));
  for (const f of files) {
    const slice = f.slice.bind(f);
    f.slice = (...range) => (reads.set(f, reads.get(f) + 1), slice(...range));
  }
  let compared = null;
  const t = setup(files, {
    server,
    fault: ({ url }) => {
      if (url.endsWith("/hash")) compared ??= [...reads.values()].filter((n) => n === 2).length;
    },
  });
  await t.clock.run(t.session.prepare());
  assert.equal(compared, 2);
  assert.equal(count(server, /\/hash$/), 4);
  assert.deepEqual([...reads.values()], [2, 2, 2, 2]);
  const last = t.events.progress.filter((p) => p.phase === "comparing").at(-1);
  assert.deepEqual([last.filesDone, last.bytesDone], [4, last.bytesTotal]);
  t.clean();
});

test("cancel while comparing stops reading", async () => {
  const big = card("A.ARW", randomBytes(3 * CHUNK));
  const server = new FakeServer();
  server.needHash.add(big.name);
  const t = setup([big], { server });
  let chunks = 0;
  const slice = big.slice.bind(big);
  big.slice = (start, end) => {
    if (end - start === CHUNK && ++chunks === 1) t.session.cancel();
    return slice(start, end);
  };
  await rejectsWith(t.clock.run(t.session.prepare()), "cancelled");
  assert.equal(chunks, 1);
  assert.equal(count(server, /\/hash$/), 0);
  t.clean();
});

test("overlapping calls run one after another and leave no worker", async () => {
  const files = small(3);
  const server = new FakeServer();
  server.needHash.add(files[0].name);
  server.held.add(files[1].name);
  server.needHash.add(files[1].name);
  const Worker = fakeWorker(async (worker, { id, buffer }) => {
    assert.equal(Worker.all.filter((w) => !w.terminated).length, 1);
    const digest = await crypto.subtle.digest("SHA-256", buffer);
    worker.onmessage({ data: { id, buffer, digest } });
  });
  const t = setup(files, { server, Worker });
  const calls = [t.session.prepare(), t.session.setDate([2], "2026-12-26"), t.session.run([1, 2, 3])];
  const [, , report] = await t.clock.run(Promise.all(calls));
  assert.equal(report.counts.imported, 3);
  const order = server.log.map((r) => r.path.split("/").at(-1));
  assert.ok(order.indexOf("dates") > order.indexOf("plan"));
  assert.ok(order.indexOf("selection") > order.lastIndexOf("hash"));
  assert.equal(Worker.all.length, 3);
  assert.ok(Worker.all.every((w) => w.terminated));
  t.clean();
});

test("a card whose file starts are still cached counts as removed", async () => {
  const files = Array.from({ length: 4 }, (_, i) => card(`B${i}.ARW`, randomBytes(HEADER + 100)));
  const t = setup(files);
  const plan = await t.clock.run(t.session.prepare());
  for (const file of files) {
    const slice = file.slice.bind(file);
    file.slice = (start, end) => {
      if (end <= HEADER) return slice(start, end);
      return {
        arrayBuffer: async () => {
          throw new DOMException("gone", "NotFoundError");
        },
      };
    };
  }
  await rejectsWith(t.clock.run(t.session.run(planIds(plan))), "card_removed");
});
