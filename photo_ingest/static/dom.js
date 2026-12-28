// Everything from the server or the card reaches the page through textContent.
export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

const ICONS = {
  warning: "M12 3 2 21h20L12 3Zm0 6v6m0 3v.5",
  error: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 5v5m0 3v.5",
  info: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 8v5m0-8v.5",
  check: "M4 12.5 9.5 18 20 7",
  folder: "M3 6h6l2 2h10v11H3V6Z",
};

export function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

export function notice(kind, ...content) {
  return h("div", { class: `alert ${kind}` }, icon(kind), h("div", {}, ...content));
}

const number = new Intl.NumberFormat("en-US");
export const count = (n) => number.format(n);
export const plural = (n, one, many = `${one}s`) => `${count(n)} ${n === 1 ? one : many}`;

export function bytes(n) {
  if (n < 1000) return `${n} B`;
  let value = n;
  let unit = 0;
  while (value >= 999.5 && unit < 4) {
    value /= 1000;
    unit++;
  }
  return `${value.toFixed(value < 9.95 ? 1 : 0)} ${["B", "KB", "MB", "GB", "TB"][unit]}`;
}

export function longDate(day) {
  const [y, m, d] = day.slice(0, 10).split("-").map(Number);
  const date = new Date(2000, m - 1, d);
  date.setFullYear(y);
  return date.toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric", year: "numeric" });
}

export function announce(text) {
  const region = document.getElementById("status");
  if (region) region.textContent = text;
}

export class ApiError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

export async function api(method, url, json) {
  const headers = method === "GET" ? {} : { "X-Photo-Ingest": "1" };
  if (json !== undefined) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(url, { method, headers, body: json === undefined ? undefined : JSON.stringify(json) });
  } catch {
    throw new ApiError("network", "The server cannot be reached. Check the network and try again.");
  }
  if (res.status === 401) throw new ApiError("login", "You have been signed out.");
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new ApiError("server", data?.error || `The server reported an error (${res.status}).`);
  return data;
}

export const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1) + (/[.!?]$/.test(text) ? "" : ".");

export function errorNotice(error, next) {
  return h(
    "div",
    { class: "alert error", role: "alert" },
    icon("error"),
    h(
      "div",
      {},
      h("p", { text: sentence(error.message || String(error)) }),
      error.code === "login" ? h("p", {}, h("a", { href: "/login", text: "Log in again" })) : next && h("p", { text: next }),
    ),
  );
}
