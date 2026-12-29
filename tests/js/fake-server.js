// In-memory stand-in for the import session API in docs/api.md.
import { createHash, randomBytes } from "node:crypto";

export const CHUNK = 16 * 1024 * 1024;
export const HEADER = 256 * 1024;
const KNOWN = /\.(arw|nef|cr2|cr3|dng|orf|rw2|raf|jpe?g|heic|mp4|mov|mts|avi|xml)$/i;
const IGNORED = /(^|\/)(\._[^/]*|\.DS_Store)$/;
const ON_NAS = ["already", "imported"];

export const sha256 = (data) => createHash("sha256").update(data).digest();
export const idOfDigests = (digests) => sha256(Buffer.concat(digests)).toString("hex");
export function idOf(data) {
  const digests = [];
  for (let i = 0; i < data.length; i += CHUNK) digests.push(sha256(data.subarray(i, i + CHUNK)));
  return idOfDigests(digests);
}

export class FakeServer {
  ledger = [];
  sessions = new Map();
  log = [];
  // names whose status after the header is need_hash / held / already after hashing
  needHash = new Set();
  held = new Set();
  duplicates = new Set();
  preview = null;
  keep = true;

  handle(method, url, headers, body) {
    const path = new URL(url, "http://fake").pathname;
    const head = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
    this.log.push({ method, path, headers: head, size: body?.length ?? 0 });
    if (method !== "GET" && head["x-photo-ingest"] !== "1") return fail(403, "missing header");
    const json = () => JSON.parse(body.toString());
    if (method === "POST" && path === "/api/sessions") return this.create(json());
    const m = path.match(/^\/api\/sessions\/([0-9a-f]{32})(?:\/(.*))?$/);
    const s = m && this.sessions.get(m[1]);
    if (!s) return fail(404, "no such session");
    const tail = m[2] ?? "";
    if (method === "GET" && tail === "") return ok(this.report(s));
    if (method === "GET" && tail === "plan") return this.plan(s);
    if (tail === "dates") {
      const { file_ids, date } = json();
      for (const id of file_ids) {
        const f = s.files.get(id);
        if (f?.status !== "held") return fail(400, "not held");
        Object.assign(f, { captured_at: `${date}T00:00:00`, date_source: "manual" });
        this.settle(f, this.needHash.has(f.name) ? "need_hash" : "new");
      }
      return this.plan(s);
    }
    if (tail === "selection") {
      const { file_ids } = json();
      if (file_ids.some((id) => !["new", "removed", "failed"].includes(s.files.get(id)?.status))) {
        return fail(400, "file cannot be selected");
      }
      for (const f of s.files.values()) f.selected = file_ids.includes(f.id);
      return ok({ files: file_ids.length, bytes: file_ids.reduce((n, id) => n + s.files.get(id).size, 0) });
    }
    const fm = tail.match(/^files\/(\d+)\/(header|hash|finish|fail|chunks\/(\d+))$/);
    const f = fm && s.files.get(Number(fm[1]));
    if (!f) return fail(404, "no such file");
    const [, , action, index] = fm;
    if (action === "header") {
      if (body.length !== Math.min(f.size, HEADER)) return fail(400, "wrong header length");
      f.header = Buffer.from(body);
      f.captured_at = "2026-12-26T12:48:39";
      f.date_source = "exif";
      f.preview = this.preview && /\.arw$/i.test(f.name) ? this.preview : null;
      this.settle(f, this.held.has(f.name) ? "held" : this.needHash.has(f.name) ? "need_hash" : "new");
      return ok(view(f));
    }
    if (action === "hash") {
      f.hash = json().content_id;
      this.settle(f, this.duplicates.has(f.name) ? "already" : "new");
      return ok(view(f));
    }
    if (action === "fail") {
      f.reason = json().reason;
      f.status = "failed";
      f.part = null;
      return ok(view(f));
    }
    if (action === "finish") {
      if (f.status === "imported") return ok(view(f));
      const digests = f.part?.digests ?? (f.size === 0 ? [] : null);
      const content_id = json().content_id;
      const size = f.part?.size ?? 0;
      if (!digests || size !== f.size || idOfDigests(digests) !== content_id) {
        f.part = null;
        return fail(422, "verification failed");
      }
      f.data = this.keep ? Buffer.concat(f.part?.data ?? []) : null;
      f.content_id = content_id;
      f.part = null;
      f.status = "imported";
      this.ledger.push({ name: f.name, size: f.size, mtime_ms: f.mtime_ms, content_id });
      return ok(view(f));
    }
    const i = Number(index);
    if (!f.selected) return fail(409, "file is not selected");
    if (i === 0) f.part = { next: 0, size: 0, digests: [], data: [] };
    if (!f.part || f.part.next !== i) return fail(409, "wrong chunk order");
    const digest = sha256(body);
    if (digest.toString("hex") !== head["x-chunk-sha256"]) return fail(422, "chunk hash mismatch");
    f.part.next++;
    f.part.size += body.length;
    f.part.digests.push(digest);
    if (this.keep) f.part.data.push(Buffer.from(body));
    return { status: 204 };
  }

  create({ files }) {
    const sid = randomBytes(16).toString("hex");
    const s = {
      sid,
      isCard: files.some((f) => /(^|\/)(DCIM|PRIVATE|M4ROOT)\//.test(f.path)),
      files: new Map(),
    };
    let id = 0;
    for (const { path, size, mtime_ms } of files) {
      if (IGNORED.test(path)) continue;
      const name = path.split("/").pop();
      const known = this.ledger.some(
        (l) => l.name === name && l.size === size && Math.abs(l.mtime_ms - mtime_ms) <= 2000,
      );
      const status = known ? "already" : KNOWN.test(name) ? "pending" : "unsupported";
      s.files.set(++id, {
        id, path, name, size, mtime_ms, status, selected: false, captured_at: null, date_source: null,
        model: null, orientation: 1, preview: null, dest: null, renamed: false, reason: null,
      });
    }
    this.sessions.set(sid, s);
    this.last = s;
    return {
      status: 201,
      json: {
        session_id: sid,
        is_card: s.isCard,
        files: [...s.files.values()].map(({ id, path, status }) => ({ id, path, status })),
      },
    };
  }

  settle(f, status) {
    f.status = status;
    f.selected = status === "new";
    f.dest = status === "held" ? null : `Photos/2026/2026-12-26/${f.name}`;
  }

  plan(s) {
    const files = [...s.files.values()];
    if (files.some((f) => f.status === "pending")) return fail(409, "headers missing");
    const inDay = files.filter((f) => ["new", "already", "removed", "imported"].includes(f.status));
    const held = files.filter((f) => f.status === "held");
    return ok({
      session_id: s.sid,
      is_card: s.isCard,
      profile: { id: 1, name: "Test", folder: "Photos" },
      need_hash: files.filter((f) => f.status === "need_hash").map((f) => f.id),
      warnings: [],
      days: inDay.length ? [{ day: "2026-12-26", dest: "Photos/2026/2026-12-26", files: inDay.map(view) }] : [],
      held: held.length ? [{ camera_date: "1970-01-01", files: held.map(view) }] : [],
      unsupported: files.filter((f) => f.status === "unsupported").map(view),
    });
  }

  report(s) {
    const files = [...s.files.values()];
    const counts = { imported: 0, already: 0, removed: 0, held: 0, failed: 0, unsupported: 0, new: 0 };
    for (const f of files) counts[f.status] = (counts[f.status] ?? 0) + 1;
    const blocking = files.filter((f) => !ON_NAS.includes(f.status));
    return {
      session_id: s.sid,
      is_card: s.isCard,
      profile: { id: 1, name: "Test", folder: "Photos" },
      counts,
      bytes_imported: files.reduce((n, f) => n + (f.status === "imported" ? f.size : 0), 0),
      safe_to_format: s.isCard && blocking.length === 0,
      blocking: blocking.map(view),
    };
  }

  file(name) {
    return [...this.last.files.values()].find((f) => f.name === name);
  }
}

function view({ header, part, data, hash, content_id, mtime_ms, ...file }) {
  return file;
}

const ok = (json) => ({ status: 200, json });
const fail = (status, error) => ({ status, json: { error } });
