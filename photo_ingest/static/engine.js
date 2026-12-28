const CHUNK_SIZE = 16 * 1024 * 1024;
const HEADER_SIZE = 256 * 1024;
const HEADER_LANES = 6;
const UPLOAD_LANES = 2;
// one file is read from the card while the server compares the other
const COMPARE_LANES = 2;
const CHUNK_RESENDS = 3;
const FILE_RESTARTS = 2;
const RETRY_MIN = 1000;
const RETRY_MAX = 30_000;
const OFFLINE_LIMIT = 5 * 60_000;
const SHORT_LIMIT = 30_000;
const REQUEST_TIMEOUT = 2 * 60_000;
// finish re-reads the whole file on the NAS before it answers
const FINISH_TIMEOUT = 20 * 60_000;
const PROGRESS_INTERVAL = 200;
const SPEED_WINDOW = 3000;
const CANCEL_GRACE = 10_000;

const STOPPED = Symbol("stopped");

export class IngestError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "IngestError";
    this.code = code;
  }
}

class ReadError extends Error {
  constructor(file, cause) {
    super("This file could not be read from the card.", { cause });
    this.file = file;
  }
}

// hash(buffer) hands the buffer back with its digest, because a worker takes ownership of it meanwhile.
function makeHasher(digest, Worker) {
  if (digest || !Worker) {
    const run = digest ?? ((data) => crypto.subtle.digest("SHA-256", data));
    return { hash: async (buffer) => ({ buffer, digest: await run(buffer) }), close() {} };
  }
  const waiting = new Map();
  let worker = null;
  let broken = null;
  let nextId = 0;
  // a worker that failed or was closed never answers again, so nothing may wait on it
  const stop = (message) => {
    broken ??= new Error(message);
    worker?.terminate();
    worker = null;
    for (const { reject } of waiting.values()) reject(broken);
    waiting.clear();
  };
  const start = () => {
    worker = new Worker(new URL("./hash-worker.js", import.meta.url), { type: "module" });
    worker.onmessage = ({ data }) => {
      const task = waiting.get(data.id);
      waiting.delete(data.id);
      if (data.error) task?.reject(new Error(data.error));
      else task?.resolve(data);
    };
    worker.onerror = worker.onmessageerror = () => stop("the hashing worker failed");
  };
  return {
    async hash(buffer) {
      if (broken) throw broken;
      if (!worker) start();
      return new Promise((resolve, reject) => {
        const id = ++nextId;
        waiting.set(id, { resolve, reject });
        worker.postMessage({ id, buffer }, [buffer]);
      });
    },
    close: () => stop("hashing stopped"),
  };
}

async function readRange(file, start, end) {
  const buffer = await file.slice(start, end).arrayBuffer();
  if (buffer.byteLength !== end - start) throw new DOMException("short read", "NotReadableError");
  return buffer;
}

async function finalId(digests, hasher) {
  const joined = new Uint8Array(digests.length * 32);
  digests.forEach((d, i) => joined.set(new Uint8Array(d), i * 32));
  const { digest } = await hasher.hash(joined.buffer);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function fileId(file, hasher, read, onBytes) {
  const digests = [];
  for (let start = 0; start < file.size; start += CHUNK_SIZE) {
    const end = Math.min(start + CHUNK_SIZE, file.size);
    const { digest } = await hasher.hash(await read(file, start, end));
    digests.push(digest);
    onBytes?.(end - start);
  }
  return finalId(digests, hasher);
}

export async function contentId(file, onBytes) {
  const hasher = makeHasher(undefined, globalThis.Worker);
  try {
    return await fileId(file, hasher, readRange, onBytes);
  } finally {
    hasher.close();
  }
}

const relPath = (file) => file.webkitRelativePath || file.name;

export class IngestSession extends EventTarget {
  #input;
  #profileId;
  #env;
  #sid = null;
  #files = new Map();
  #status = new Map();
  #hasher = null;
  #halt = null;
  #cancelled = false;
  #running = null;
  #queued = 0;
  #tail = Promise.resolve();
  #grace = null;
  #flights = new Set();
  #readWhole = new Set();
  #sleepers = new Set();
  #p = null;
  #meter = null;

  // env (tests only): { fetch, digest, Worker, now, setTimeout, clearTimeout, window, document, navigator }
  constructor({ files, profileId }, env = {}) {
    super();
    this.#input = Array.from(files);
    this.#profileId = profileId;
    this.#env = {
      fetch: (...a) => globalThis.fetch(...a),
      now: () => performance.now(),
      setTimeout: (...a) => globalThis.setTimeout(...a),
      clearTimeout: (t) => globalThis.clearTimeout(t),
      window: globalThis.window,
      document: globalThis.document,
      navigator: globalThis.navigator,
      Worker: globalThis.Worker,
      ...env,
    };
  }

  fileFor(id) {
    return this.#files.get(id);
  }

  previewUrl(file) {
    const source = this.fileFor(file.id);
    if (!source) return null;
    if (file.preview) {
      const { offset, length } = file.preview;
      return URL.createObjectURL(source.slice(offset, offset + length, "image/jpeg"));
    }
    return /\.jpe?g$/i.test(source.name) ? URL.createObjectURL(source) : null;
  }

  cancel() {
    if (!this.#running || this.#cancelled) return;
    this.#cancelled = true;
    this.#wake();
    // an upload gets a moment to finish its chunk; reading and comparing have nothing worth waiting for
    if (this.#running === "run") this.#grace = this.#env.setTimeout(() => this.#abortFlights(), CANCEL_GRACE);
    else this.#abortFlights();
  }

  async prepare() {
    return this.#serial("prepare", async () => {
      const files = this.#input.map((f) => ({ path: relPath(f), size: f.size, mtime_ms: f.lastModified }));
      const created = await this.#call("POST", "/api/sessions", { json: { profile_id: this.#profileId, files } });
      this.#sid = created.session_id;

      const byPath = new Map();
      for (const f of this.#input) {
        const same = byPath.get(relPath(f));
        if (same) same.push(f);
        else byPath.set(relPath(f), [f]);
      }
      this.#files = new Map();
      this.#status = new Map();
      this.#readWhole = new Set();
      for (const f of created.files) {
        this.#files.set(f.id, byPath.get(f.path)?.shift());
        this.#status.set(f.id, f.status);
      }

      const pending = created.files.filter((f) => f.status === "pending").map((f) => f.id);
      const headerBytes = (id) => Math.min(this.#files.get(id).size, HEADER_SIZE);
      this.#phase("reading", pending.length, pending.reduce((n, id) => n + headerBytes(id), 0));
      await this.#pool(pending, HEADER_LANES, (id) => this.#sendHeader(id));
      this.#flush();
      return this.#resolvePlan();
    });
  }

  async setDate(ids, date) {
    const fileIds = Array.from(ids);
    return this.#serial("setDate", async () => {
      await this.#call("POST", this.#url("dates"), { json: { file_ids: fileIds, date } });
      return this.#resolvePlan();
    });
  }

  async run(selectedIds) {
    const ids = Array.from(selectedIds);
    return this.#serial("run", async () => {
      const release = this.#guard();
      try {
        if (!this.#cancelled) {
          try {
            await this.#call("POST", this.#url("selection"), { json: { file_ids: ids } });
          } catch (e) {
            if (e !== STOPPED) throw e;
          }
          this.#phase("uploading", ids.length, ids.reduce((n, id) => n + (this.#files.get(id)?.size ?? 0), 0));
          await this.#pool(ids, UPLOAD_LANES, (id) => this.#uploadFile(id));
          this.#flush();
        }
        return await this.#call("GET", this.#url(), {
          budget: this.#cancelled ? SHORT_LIMIT : OFFLINE_LIMIT,
          interruptible: false,
        });
      } finally {
        release();
      }
    });
  }

  // The calls share the hasher and the progress state, so they run one after another.
  #serial(kind, work) {
    const start = () => this.#perform(kind, work);
    const result = this.#queued++ ? this.#tail.then(start) : start();
    const done = () => void this.#queued--;
    this.#tail = result.then(done, done);
    return result;
  }

  async #perform(kind, work) {
    this.#running = kind;
    this.#halt = null;
    this.#cancelled = false;
    this.#hasher = makeHasher(this.#env.digest, this.#env.Worker);
    const cancelled = () => new IngestError("cancelled", "The import was cancelled.");
    try {
      const result = await work();
      if (kind !== "run" && this.#cancelled) throw cancelled();
      return result;
    } catch (e) {
      if (this.#halt) throw this.#halt;
      if (kind !== "run" && this.#cancelled) throw cancelled();
      throw this.#stop(e);
    } finally {
      this.#env.clearTimeout(this.#grace);
      this.#env.clearTimeout(this.#meter?.trailing);
      this.#hasher.close();
      this.#running = null;
      this.#cancelled = false;
    }
  }

  #url(tail) {
    return `/api/sessions/${this.#sid}${tail ? `/${tail}` : ""}`;
  }

  get #stopped() {
    return this.#halt !== null || this.#cancelled;
  }

  #stop(error) {
    this.#halt ??= error instanceof IngestError
      ? error
      : new IngestError("server", `The import stopped unexpectedly: ${error?.message ?? error}`);
    this.#wake();
    this.#abortFlights();
    return this.#halt;
  }

  #wake() {
    for (const wake of [...this.#sleepers]) if (wake.interruptible) wake();
  }

  #abortFlights() {
    for (const flight of this.#flights) flight.abort();
  }

  #sleep(ms, interruptible) {
    return new Promise((resolve) => {
      let timer;
      const wake = () => {
        this.#env.clearTimeout(timer);
        this.#sleepers.delete(wake);
        resolve();
      };
      wake.interruptible = interruptible;
      this.#sleepers.add(wake);
      timer = this.#env.setTimeout(wake, ms);
    });
  }

  // Retries network errors and 5xx. Any other answer comes back as {status, data} for the caller to judge.
  async #request(method, url, opts = {}) {
    const { json, body, headers = {}, budget = OFFLINE_LIMIT, interruptible = true, timeout = REQUEST_TIMEOUT } = opts;
    const init = { method, credentials: "same-origin", headers: { ...headers } };
    if (method !== "GET") init.headers["X-Photo-Ingest"] = "1";
    if (json !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(json);
    } else if (body !== undefined) {
      init.headers["Content-Type"] = "application/octet-stream";
      init.body = body;
    }
    let since = null;
    let delay = RETRY_MIN;
    for (;;) {
      // a cancelled upload may still send the finish for a file whose chunks are all there
      if (interruptible && (this.#halt || (this.#cancelled && this.#running !== "run"))) {
        throw this.#halt ?? STOPPED;
      }
      let failure;
      const abort = new AbortController();
      if (interruptible) this.#flights.add(abort);
      const timer = this.#env.setTimeout(() => abort.abort(), timeout);
      try {
        const res = await this.#env.fetch(url, { ...init, signal: abort.signal });
        let data = null;
        if (res.status !== 204) {
          data = await res.json().catch((e) => {
            if (res.ok) throw e;
            return null;
          });
        }
        if (res.status === 401) {
          throw this.#stop(new IngestError("login", "You have been signed out. Sign in again, then restart the import."));
        }
        if (res.status === 507) {
          const message = data?.error || "The NAS does not have enough free space for this import.";
          throw this.#stop(new IngestError("no_space", message));
        }
        if (res.status < 500) return { status: res.status, data };
        failure = new IngestError("server", data?.error || `The server reported an error (${res.status}).`);
      } catch (e) {
        if (e instanceof IngestError) throw e;
        failure = new IngestError("network", "The server cannot be reached. Check the network and try again.");
      } finally {
        this.#env.clearTimeout(timer);
        this.#flights.delete(abort);
      }
      since ??= this.#env.now();
      if (interruptible && this.#stopped) throw this.#halt ?? STOPPED;
      if (this.#env.now() - since >= budget) {
        failure.exhausted = true;
        throw failure;
      }
      await this.#sleep(delay, interruptible);
      if (interruptible && this.#stopped) throw this.#halt ?? STOPPED;
      delay = Math.min(delay * 2, RETRY_MAX);
    }
  }

  #refused({ status, data }) {
    return new IngestError("server", data?.error || `The server refused the request (${status}).`);
  }

  async #call(method, url, opts) {
    const res = await this.#request(method, url, opts);
    if (res.status >= 300) throw this.#refused(res);
    return res.data;
  }

  #note(file) {
    if (!file || this.#status.get(file.id) === file.status) return;
    this.#status.set(file.id, file.status);
    this.dispatchEvent(new CustomEvent("file", { detail: file }));
  }

  async #read(file, start, end) {
    try {
      return await readRange(file, start, end);
    } catch (e) {
      throw new ReadError(file, e);
    }
  }

  // A pulled card makes every file unreadable; a damaged or changed file only itself.
  async #cardGone(file) {
    const at = this.#input.indexOf(file);
    const all = [...this.#input.slice(at + 1), ...this.#input.slice(0, at)].filter((f) => f.size > 0);
    // the system may still hold in cache what was read before, so ask for bytes it has most likely not seen
    const large = all.filter((f) => f.size > HEADER_SIZE);
    const others = [large.filter((f) => !this.#readWhole.has(f)), large, all].find((list) => list.length) ?? [];
    // neighbours can be bad together, so look in three places
    const probes = new Set([0, others.length >> 1, others.length - 1].map((i) => others[i]).filter(Boolean));
    for (const other of probes) {
      const start = other.size > HEADER_SIZE ? other.size - 1 : 0;
      try {
        await other.slice(start, start + 1).arrayBuffer();
        return false;
      } catch {
        // unreadable too
      }
    }
    return probes.size > 0;
  }

  // Gives up on one file. Throws if the whole import has to stop instead.
  async #giveUp(id, error) {
    if (error === STOPPED) return;
    if (this.#halt) throw this.#halt;
    if (error instanceof ReadError && (await this.#cardGone(error.file))) {
      throw this.#stop(new IngestError("card_removed", "The card can no longer be read. Put it back and choose it again."));
    }
    if (!(error instanceof ReadError || error instanceof IngestError)) throw error;
    // a request that used up its retries would do the same for every other file
    if (error.exhausted) this.#stop(error);
    let res;
    try {
      res = await this.#request("POST", this.#url(`files/${id}/fail`), {
        json: { reason: error.message },
        budget: SHORT_LIMIT,
        interruptible: false,
      });
    } catch (e) {
      // not even this gets through, so the remaining files would not either
      throw this.#stop(e);
    }
    if (res.status < 300) this.#note(res.data);
    if (this.#halt) throw this.#halt;
  }

  async #pool(items, lanes, work) {
    let next = 0;
    const lane = async () => {
      while (next < items.length && !this.#stopped) {
        try {
          await work(items[next++]);
        } catch (e) {
          if (e !== STOPPED) this.#stop(e);
        }
      }
    };
    await Promise.all(Array.from({ length: lanes }, lane));
    if (this.#halt) throw this.#halt;
  }

  async #sendHeader(id) {
    const file = this.#files.get(id);
    this.#p.current = relPath(file);
    const length = Math.min(file.size, HEADER_SIZE);
    try {
      const body = await this.#read(file, 0, length);
      this.#note(await this.#call("POST", this.#url(`files/${id}/header`), { body }));
      this.#advance(length);
    } catch (e) {
      await this.#giveUp(id, e);
      this.#p.bytesTotal -= length;
    }
    this.#p.filesDone++;
    this.#progress();
  }

  async #resolvePlan() {
    const hashed = new Set();
    const check = () => {
      if (this.#stopped) throw this.#halt ?? STOPPED;
    };
    for (;;) {
      check();
      const plan = await this.#call("GET", this.#url("plan"));
      for (const f of [...plan.days, ...plan.held].flatMap((g) => g.files).concat(plan.unsupported)) this.#note(f);
      const ids = plan.need_hash;
      if (!ids.length) return plan;
      if (ids.some((id) => hashed.has(id))) {
        throw new IngestError("server", "The server keeps asking to compare the same file. Start the import again.");
      }
      this.#phase("comparing", ids.length, ids.reduce((n, id) => n + this.#files.get(id).size, 0));
      for (const id of ids) hashed.add(id);
      await this.#pool(ids, COMPARE_LANES, (id) => this.#compare(id));
      this.#flush();
    }
  }

  async #compare(id) {
    const file = this.#files.get(id);
    this.#p.current = relPath(file);
    let read = 0;
    try {
      const next = (...range) => {
        if (this.#stopped) throw this.#halt ?? STOPPED;
        return this.#read(...range);
      };
      const content_id = await fileId(file, this.#hasher, next, (n) => {
        read += n;
        this.#advance(n);
      });
      this.#readWhole.add(file);
      this.#note(await this.#call("POST", this.#url(`files/${id}/hash`), { json: { content_id } }));
    } catch (e) {
      await this.#giveUp(id, e);
      this.#p.bytesDone -= read;
      this.#p.bytesTotal -= file.size;
    }
    this.#p.filesDone++;
    this.#progress();
  }

  async #uploadFile(id) {
    const file = this.#files.get(id);
    let sent = 0;
    const rewind = () => {
      this.#p.bytesDone -= sent;
      sent = 0;
      this.#progress();
    };
    try {
      if (!file) throw new IngestError("server", "This file is not part of the chosen folder.");
      let restarts = 0;
      for (;;) {
        this.#p.current = relPath(file);
        const digests = [];
        let refused = null;
        for (let index = 0, start = 0; start < file.size && !refused; index++, start += CHUNK_SIZE) {
          if (this.#stopped) return;
          const end = Math.min(start + CHUNK_SIZE, file.size);
          const chunk = await this.#hasher.hash(await this.#read(file, start, end));
          digests.push(chunk.digest);
          const headers = {
            "X-Chunk-SHA256": Array.from(new Uint8Array(chunk.digest), (b) => b.toString(16).padStart(2, "0")).join(""),
          };
          let res;
          for (let resends = 0; ; resends++) {
            res = await this.#request("PUT", this.#url(`files/${id}/chunks/${index}`), { body: chunk.buffer, headers });
            if (res.status !== 422 || resends === CHUNK_RESENDS || this.#stopped) break;
          }
          if (res.status === 409) refused = res;
          else if (res.status >= 300) throw this.#refused(res);
          else {
            sent += end - start;
            this.#advance(end - start);
          }
        }
        if (!refused) {
          this.#readWhole.add(file);
          const content_id = await finalId(digests, this.#hasher);
          const res = await this.#request("POST", this.#url(`files/${id}/finish`), {
            json: { content_id },
            timeout: FINISH_TIMEOUT,
          });
          if (res.status === 200) {
            this.#note(res.data);
            break;
          }
          if (res.status !== 409 && res.status !== 422) throw this.#refused(res);
          refused = res;
        }
        rewind();
        if (restarts++ === FILE_RESTARTS) throw this.#refused(refused);
      }
    } catch (e) {
      // a cancelled or halted import leaves the file as it is: it is not on the NAS and the report says so
      if (e === STOPPED || (this.#stopped && !(e instanceof ReadError))) return;
      await this.#giveUp(id, e);
      rewind();
      this.#p.bytesTotal -= file?.size ?? 0;
    }
    this.#p.filesDone++;
    this.#progress();
  }

  #phase(phase, filesTotal, bytesTotal) {
    this.#p = { phase, filesDone: 0, filesTotal, bytesDone: 0, bytesTotal, current: null };
    this.#env.clearTimeout(this.#meter?.trailing);
    this.#meter = {
      start: this.#env.now(),
      at: this.#env.now(),
      emitted: this.#meter?.emitted ?? -Infinity,
      moved: 0,
      seen: 0,
      speed: 0,
      trailing: null,
    };
    if (filesTotal) this.#progress();
  }

  #advance(bytes) {
    this.#p.bytesDone += bytes;
    this.#meter.moved += bytes;
    this.#progress();
  }

  #flush() {
    if (this.#p?.filesTotal) this.#progress(true);
  }

  #progress(force = false) {
    const meter = this.#meter;
    const now = this.#env.now();
    const wait = meter.emitted + PROGRESS_INTERVAL - now;
    if (!force && wait > 0) {
      meter.trailing ??= this.#env.setTimeout(() => {
        meter.trailing = null;
        this.#progress(true);
      }, wait);
      return;
    }
    this.#env.clearTimeout(meter.trailing);
    meter.trailing = null;
    const elapsed = now - meter.at;
    if (meter.speed === 0) {
      meter.speed = (meter.moved * 1000) / Math.max(now - meter.start, PROGRESS_INTERVAL);
    } else if (elapsed > 0) {
      const rate = ((meter.moved - meter.seen) * 1000) / elapsed;
      meter.speed += (rate - meter.speed) * (1 - Math.exp(-elapsed / SPEED_WINDOW));
    }
    meter.at = now;
    meter.seen = meter.moved;
    meter.emitted = now;
    const detail = { ...this.#p, bytesPerSecond: Math.round(meter.speed) };
    this.dispatchEvent(new CustomEvent("progress", { detail }));
  }

  // Screen wake lock and close-tab warning; returns the function that drops both.
  #guard() {
    const { window, document, navigator } = this.#env;
    let lock = null;
    let asking = false;
    let done = false;
    const acquire = async () => {
      if (done || asking || (lock && !lock.released) || !navigator?.wakeLock) return;
      asking = true;
      try {
        const got = await navigator.wakeLock.request("screen");
        if (done) got.release().catch(() => {});
        else lock = got;
      } catch {
        // refused (hidden tab, low battery): the import works without it
      } finally {
        asking = false;
      }
    };
    const visible = () => {
      if (document.visibilityState === "visible") acquire();
    };
    const warn = (e) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window?.addEventListener("beforeunload", warn);
    document?.addEventListener("visibilitychange", visible);
    acquire();
    return () => {
      done = true;
      window?.removeEventListener("beforeunload", warn);
      document?.removeEventListener("visibilitychange", visible);
      lock?.release().catch(() => {});
    };
  }
}
