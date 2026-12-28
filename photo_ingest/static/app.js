import { api, announce, bytes, count, errorNotice, h, plural } from "./dom.js";
import { IngestSession } from "./engine.js";
import { checkView, isFresh } from "./check.js";
import { resultView } from "./result.js";

const PERSON_KEY = "photo-ingest-profile";
const NEXT_STEP = {
  card_removed: "Files already imported are kept, and it continues where it stopped.",
  network: "When the network is back, choose the card again. It continues where it stopped.",
  server: "Choose the card again. It continues where it stopped.",
  no_space: "Free up space on the NAS, or select fewer files.",
};

const app = document.getElementById("app");
let profiles = [];
let chosen = null;
let cardFiles = null;
let current = null; // { session, plan, choices }
let view = null;

function show(element, { busy = false, say } = {}) {
  view?.close?.();
  view = null;
  document.body.classList.toggle("busy", busy);
  app.replaceChildren(element);
  window.scrollTo(0, 0);
  const heading = element.querySelector("h1");
  heading?.focus({ preventScroll: true });
  announce(say ?? heading?.textContent ?? "");
}

function storedPerson() {
  try {
    return Number(localStorage.getItem(PERSON_KEY));
  } catch {
    return 0;
  }
}

function remember(id) {
  try {
    localStorage.setItem(PERSON_KEY, String(id));
  } catch {
    // nothing to remember it in
  }
}

function cardPicker(text, primary, onPick) {
  const input = h("input", { type: "file", id: "card", class: "visually-hidden", webkitdirectory: true });
  const label = h("label", { for: "card", class: `btn big${primary ? " primary" : ""}`, text });
  input.addEventListener("change", () => {
    if (input.files.length) onPick(Array.from(input.files));
  });
  return { input, element: h("span", { class: "picker" }, input, label) };
}

async function start(problem) {
  current = null;
  try {
    profiles = (await api("GET", "/api/profiles")).profiles;
  } catch (e) {
    return show(h("div", { class: "narrow" }, h("h1", { tabindex: "-1", text: "Cannot start" }),
      errorNotice(e), h("button", { type: "button", class: "btn", text: "Try again", onclick: () => start() })));
  }
  if (!profiles.length) return location.replace("/people");

  const usable = profiles.filter((p) => !p.missing);
  chosen = usable.find((p) => p.id === (chosen?.id ?? storedPerson())) ?? (usable.length === 1 ? usable[0] : null);

  const picker = cardPicker("Choose card", !cardFiles, (files) => {
    cardFiles = files;
    read();
  });
  const again = cardFiles
    ? h("button", { type: "button", class: "btn primary big", id: "same-card", text: "Continue with this card", onclick: read })
    : null;
  const hint = h("p", { class: "facts", id: "pick-hint" });
  const enable = () => {
    picker.input.disabled = !chosen;
    if (again) again.disabled = !chosen;
    hint.textContent = chosen
      ? "Choose the card itself, not a folder in it."
      : "First choose whose photos these are.";
  };

  const people = profiles.map((p) => {
    const radio = h("input", {
      type: "radio",
      name: "person",
      value: p.id,
      class: "visually-hidden",
      disabled: p.missing,
      checked: chosen?.id === p.id,
    });
    radio.addEventListener("change", () => {
      chosen = p;
      remember(p.id);
      enable();
    });
    return h("label", { class: "person" }, radio,
      h("span", { class: "person-name", text: p.name }),
      h("span", { class: "person-folder", text: p.folder }),
      p.missing ? h("span", { class: "person-note", text: "Folder is missing on the NAS" }) : null,
      p.warning ? h("span", { class: "person-note", text: p.warning }) : null);
  });

  enable();
  show(h("div", { class: "start-step narrow" },
    h("h1", { tabindex: "-1", text: "Import photos from a card" }),
    problem,
    h("fieldset", {}, h("legend", { text: "Whose photos are these?" }), h("div", { class: "people" }, people)),
    h("div", { class: "actions" }, again, picker.element),
    hint));
}

function progressParts() {
  const bar = h("progress", { max: 1, value: 0 });
  const detail = h("p", { class: "numbers" });
  return { bar, detail };
}

async function read() {
  remember(chosen.id);
  const session = new IngestSession({ files: cardFiles, profileId: chosen.id });
  const choices = new Map();
  current = { session, plan: null, choices };

  const { bar, detail } = progressParts();
  const what = h("p", { class: "phase", text: `Looking at ${plural(cardFiles.length, "file")}` });
  show(h("div", { class: "reading-step narrow" },
    h("h1", { tabindex: "-1", text: "Reading the card" }),
    what, bar, detail,
    h("button", { type: "button", class: "btn", id: "stop-reading", text: "Start over", onclick: () => session.cancel() })),
    { busy: true });

  let phase = null;
  session.addEventListener("progress", ({ detail: p }) => {
    if (current?.session !== session || p.phase === "uploading") return;
    if (p.phase !== phase) {
      phase = p.phase;
      what.textContent = phase === "reading" ? "Reading dates" : "Comparing with photos already on the NAS";
      announce(what.textContent);
    }
    bar.value = p.bytesTotal ? p.bytesDone / p.bytesTotal : 0;
    const read = phase === "comparing" ? ` · ${bytes(p.bytesDone)} of ${bytes(p.bytesTotal)}` : "";
    detail.textContent = `${count(p.filesDone)} of ${plural(p.filesTotal, "file")}${read}`;
  });
  session.addEventListener("file", ({ detail: file }) => {
    for (const group of [...(current?.plan?.days ?? []), ...(current?.plan?.held ?? [])]) {
      const known = group.files.find((f) => f.id === file.id);
      if (known) Object.assign(known, file);
    }
  });

  try {
    current.plan = await session.prepare();
  } catch (e) {
    return start(e.code === "cancelled" ? null : errorNotice(e, NEXT_STEP[e.code]));
  }
  const files = current.plan.days.flatMap((d) => d.files);
  // with nothing to import or date, the question left is whether the card can be formatted
  if (!files.some(isFresh) && !current.plan.held.length) return upload([], "Checking the card");
  check();
}

function check() {
  const { session, plan, choices } = current;
  const next = checkView({
    plan,
    session,
    choices,
    onImport: (ids) => upload(ids),
    onChangePerson: () => start(),
    onSetDate: (ids, date) => setDate(ids, date, next.problem),
  });
  show(next.element);
  view = next;
}

async function setDate(ids, date, problem) {
  problem.replaceChildren();
  try {
    current.plan = await current.session.setDate(ids, date);
  } catch (e) {
    problem.replaceChildren(errorNotice(e, NEXT_STEP[e.code]));
    return;
  }
  check();
  announce("Date applied.");
}

function duration(seconds) {
  if (seconds < 50) return "less than a minute left";
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `about ${plural(Math.max(1, minutes), "minute")} left` : `about ${(minutes / 60).toFixed(1)} hours left`;
}

async function upload(ids, title = ids.length ? "Importing" : "Checking the card") {
  const { session, plan } = current;
  const { bar, detail } = progressParts();
  const speed = h("p", { class: "numbers facts" });
  const file = h("p", { class: "current" });
  const cancel = h("button", { type: "button", class: "btn", id: "cancel", text: "Cancel" });
  cancel.addEventListener("click", () => {
    cancel.disabled = true;
    cancel.textContent = "Stopping…";
    announce("Stopping the import.");
    session.cancel();
  });
  show(h("div", { class: "import-step narrow" },
    h("h1", { tabindex: "-1", text: title }),
    ids.length ? h("p", { class: "facts" }, "For ", h("strong", { text: plan.profile.name })) : null,
    ids.length ? [bar, detail, speed, file, h("p", { text: "Keep this tab open until it finishes." }), cancel] : null),
    { busy: true });

  let samples = [];
  let steady = false;
  const onProgress = ({ detail: p }) => {
    if (p.phase !== "uploading") return;
    bar.value = p.bytesTotal ? p.bytesDone / p.bytesTotal : 0;
    detail.textContent = `${count(p.filesDone)} of ${plural(p.filesTotal, "file")} · ${bytes(p.bytesDone)} of ${bytes(p.bytesTotal)}`;
    const now = performance.now();
    samples = [...samples.filter((s) => now - s.at < 5000), { at: now, speed: p.bytesPerSecond }];
    const speeds = samples.map((s) => s.speed);
    // a time estimate appears once the speed has held for a few seconds, and then stays
    steady ||= now - samples[0].at > 4000 && Math.min(...speeds) > 0.7 * Math.max(...speeds);
    const left = steady && p.bytesPerSecond > 0 ? duration((p.bytesTotal - p.bytesDone) / p.bytesPerSecond) : null;
    const sent = p.bytesDone >= p.bytesTotal;
    speed.textContent = sent ? "Verifying on the NAS" : [`${bytes(p.bytesPerSecond)}/s`, left].filter(Boolean).join(" · ");
    file.textContent = p.current?.split("/").pop() ?? "";
  };
  session.addEventListener("progress", onProgress);
  let report;
  try {
    report = await session.run(ids);
  } catch (e) {
    if (e.code === "no_space") {
      check();
      view.problem.replaceChildren(errorNotice(e, NEXT_STEP.no_space));
      return;
    }
    return interrupted(e);
  } finally {
    session.removeEventListener("progress", onProgress);
  }
  result(report);
}

function interrupted(error) {
  const picker = cardPicker("Choose card", true, (files) => {
    cardFiles = files;
    read();
  });
  current = null;
  cardFiles = null;
  show(h("div", { class: "narrow" },
    h("h1", { tabindex: "-1", text: "The import stopped" }),
    errorNotice(error, NEXT_STEP[error.code]),
    h("div", { class: "actions" }, error.code === "login" ? null : picker.element,
      h("button", { type: "button", class: "btn", text: "Start over", onclick: () => start() }))));
}

// Brings the plan up to date with the report, for going back to the files.
function sync(plan, report) {
  const blocking = new Map(report.blocking.map((f) => [f.id, f]));
  for (const f of [...plan.days, ...plan.held].flatMap((g) => g.files)) {
    if (blocking.has(f.id)) Object.assign(f, blocking.get(f.id));
    else if (f.status !== "imported") f.status = "already";
  }
  plan.held = plan.held.filter((g) => g.files.some((f) => !["already", "imported"].includes(f.status)));
}

function result(report) {
  const { plan } = current;
  sync(plan, report);
  const next = resultView({
    report,
    warnings: plan.warnings,
    onRetry: (ids) => upload(ids),
    onReview: check,
    onSetDate: (ids, date) => setDate(ids, date, next.problem),
    onAnother: () => {
      cardFiles = null;
      start();
    },
  });
  show(next.element, { say: next.title });
}

start();
