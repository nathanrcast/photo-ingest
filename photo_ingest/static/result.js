// The result step. The verdict and every list come from the server's report.
import { count, h, icon, longDate, notice, plural } from "./dom.js";

const SHOWN = 10;

const GROUPS = [
  ["failed", "Failed", (f) => f.status === "failed"],
  ["unfinished", "Not imported yet", (f) => f.status === "new" && f.selected],
  ["left", "Not selected", (f) => f.status === "new" && !f.selected],
  ["removed", "Removed from the NAS since import", (f) => f.status === "removed"],
  ["held", "No usable date", (f) => f.status === "held"],
  ["unsupported", "Not a type that is imported", (f) => f.status === "unsupported"],
  ["other", "Not checked", () => true],
];

export const retryIds = (report) => report.blocking
  .filter((f) => f.status === "failed" || (f.status === "new" && f.selected))
  .map((f) => f.id);

function names(files, withReason) {
  const item = (f) => h("li", {}, h("span", { class: "file-name", text: f.name }),
    withReason && f.reason ? h("span", { class: "why", text: f.reason }) : null);
  const list = h("ul", { class: "files" }, files.slice(0, SHOWN).map(item));
  if (files.length <= SHOWN) return [list];
  const more = h("button", { type: "button", class: "btn quiet", text: `Show all ${count(files.length)}` });
  more.addEventListener("click", () => {
    list.append(...files.slice(SHOWN).map(item));
    more.remove();
  });
  return [list, more];
}

function dateForms(files, onSetDate) {
  const byDay = Map.groupBy(files, (f) => String(f.captured_at).slice(0, 10));
  return [...byDay].map(([day, group], index) => {
    const input = h("input", { type: "date", id: `late-${index}`, min: "2000-01-01", required: true });
    const button = h("button", { type: "submit", class: "btn", text: "Apply" });
    const form = h("form", { class: "date-form" },
      h("label", { class: "field", for: input.id },
        /^\d{4}/.test(day) ? `Date taken (camera says ${longDate(day)})` : "Date these were taken"),
      input, button);
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      button.disabled = true;
      onSetDate(group.map((f) => f.id), input.value).finally(() => (button.disabled = false));
    });
    return form;
  });
}

export function resultView({ report, warnings, onRetry, onReview, onSetDate, onAnother }) {
  const { counts, blocking, safe_to_format: safe } = report;
  const onNas = counts.imported + counts.already;
  const problem = h("div", { class: "problem" });
  const summary = [
    `${plural(counts.imported, "file")} imported now`,
    `${count(counts.already)} already there`,
  ].join(" · ");

  let title;
  let body;
  if (safe) {
    title = "Safe to format";
    body = [h("p", { text: `All ${plural(onNas, "file")} on the card ${onNas === 1 ? "is" : "are"} on the NAS, verified.` }),
      h("p", { class: "facts", text: summary })];
  } else {
    title = "Not safe to format yet";
    const lead = blocking.length
      ? `${plural(blocking.length, "file")} on the card ${blocking.length === 1 ? "is" : "are"} not on the NAS.`
      : !report.is_card ? "This was not the whole card." : "No photos or videos were found on the card.";
    body = [h("p", { text: lead }), h("p", { class: "facts", text: summary })];
  }

  let rest = blocking;
  const groups = [];
  for (const [key, label, match] of GROUPS) {
    const files = rest.filter(match);
    if (!files.length) continue;
    rest = rest.filter((f) => !files.includes(f));
    groups.push(h("section", { class: "reason", "data-reason": key },
      h("h2", { text: `${label}: ${plural(files.length, "file")}` }),
      ...names(files, key === "failed"),
      ...(key === "held" ? dateForms(files, onSetDate) : [])));
  }
  if (!report.is_card) {
    groups.push(h("section", { class: "reason", "data-reason": "not-card" },
      h("h2", { text: "Not the whole card" }),
      h("p", { text: "Choose the card itself to find out whether it can be formatted. If you picked a folder such as DCIM or PRIVATE, go one level up." })));
  }

  const retry = retryIds(report);
  const failed = blocking.some((f) => f.status === "failed");
  // a file that vanished during this import can only be picked up by choosing the card again
  const reviewable = blocking.some((f) => (f.status === "removed" && f.reason !== "no longer on the NAS")
    || (f.status === "new" && !f.selected));

  const element = h(
    "div",
    { class: "result-step" },
    h("div", { class: `verdict ${safe ? "safe" : "unsafe"}` },
      icon(safe ? "check" : "warning"),
      h("div", {}, h("h1", { tabindex: "-1", text: title }), ...body)),
    ...warnings.map((w) => notice("warning", h("p", { text: w }))),
    problem,
    h("div", { class: "actions" },
      retry.length ? h("button", {
        type: "button",
        class: "btn primary big",
        id: "retry",
        text: failed ? "Try failed files again" : "Import the remaining files",
        onclick: () => onRetry(retry),
      }) : null,
      reviewable ? h("button", {
        type: "button",
        class: `btn${retry.length ? "" : " primary big"}`,
        id: "review",
        text: "Back to the files",
        onclick: onReview,
      }) : null,
      h("button", {
        type: "button",
        class: `btn${retry.length || reviewable ? "" : " primary big"}`,
        id: "another",
        text: "Import another card",
        onclick: onAnother,
      })),
    ...groups,
  );
  return { element, title, problem };
}
