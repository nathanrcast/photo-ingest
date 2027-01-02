// The check step: what is on the card, what will be imported and where it goes.
import { bytes, count, h, icon, longDate, notice, plural } from "./dom.js";
import { Thumbs } from "./thumbs.js";

const FIRST = 12;
const ON_NAS = new Set(["already", "imported"]);
export const isFresh = (f) => f.status === "new" || f.status === "failed";
const isSkipped = (f) => f.status === "new" && !f.selected;
const selectable = (f) => isFresh(f) || f.status === "removed";
export const isMedia = (f) => !/\.xml$/i.test(f.name);
const extension = (name) => name.slice(name.lastIndexOf(".") + 1).toUpperCase();
const sizeOf = (files) => files.reduce((n, f) => n + f.size, 0);
const allFiles = (plan) => [...plan.days, ...plan.held].flatMap((g) => g.files);

// RAW+JPG pairs and a clip with its XML share a tile.
function pairs(files) {
  const groups = new Map();
  for (const f of files) {
    const folder = f.path.slice(0, f.path.lastIndexOf("/"));
    const stem = f.name.replace(/(M\d\d)?\.xml$|\.[^.]*$/i, "");
    const key = `${folder}/${stem}`.toLowerCase();
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(f);
  }
  const rank = (files) => (files.some(isFresh) ? 0 : files.some(selectable) ? 1 : 2);
  const lead = (f) => (!isMedia(f) ? 2 : f.preview ? 0 : 1);
  return [...groups.values()]
    .map((group) => group.sort((a, b) => lead(a) - lead(b)))
    .sort((a, b) => rank(a) - rank(b) || String(a[0].captured_at).localeCompare(String(b[0].captured_at))
      || a[0].name.localeCompare(b[0].name));
}

function destination(plan) {
  if (plan.days.length === 1) return plan.days[0].dest;
  const years = new Set(plan.days.map((d) => d.day.slice(0, 4)));
  const folder = plan.profile.folder;
  return years.size === 1 ? `${folder}/${[...years][0]}/…` : `${folder}/…`;
}

// choices holds what the person ticked or unticked, so it survives a new plan.
const isChosen = (f, choices) => selectable(f) && (choices.get(f.id) ?? (isFresh(f) && !isSkipped(f)));

export function selectedIds(plan, choices) {
  return allFiles(plan).filter((f) => isChosen(f, choices)).map((f) => f.id);
}

export function checkView({ plan, session, choices, onImport, onChangePerson, onSetDate }) {
  const thumbs = new Thumbs(session);
  const isOn = (f) => isChosen(f, choices);
  const dayViews = [];

  const barText = h("p", { class: "bar-text" });
  const importButton = h("button", { type: "button", class: "btn primary big", id: "import" });
  importButton.addEventListener("click", () => onImport(selectedIds(plan, choices)));

  function updateBar() {
    const ids = new Set(selectedIds(plan, choices));
    const files = allFiles(plan).filter((f) => ids.has(f.id));
    importButton.textContent = files.length
      ? `Import ${plural(files.length, "file")}, ${bytes(sizeOf(files))}`
      : "Continue without importing";
    const left = allFiles(plan).filter((f) => isFresh(f) && !ids.has(f.id)).length;
    const held = plan.held.reduce((n, g) => n + g.files.length, late.length);
    barText.textContent = [
      left && `${plural(left, "new file")} not selected`,
      held && `${plural(held, "file")} waiting for a date`,
    ].filter(Boolean).join(" · ");
  }

  function tile(files, onToggle) {
    const [first] = files;
    const choosable = files.some(selectable);
    const types = [...new Set(files.filter(isMedia).map((f) => (/\.(mp4|mov|mts|avi)$/i.test(f.name) ? extension(f.name)
      : /\.(jpe?g|heic)$/i.test(f.name) ? extension(f.name).replace("JPEG", "JPG") : "RAW")))];
    const kind = types.sort().reverse().join("+") || extension(first.name);
    const renamed = files.find((f) => f.renamed && selectable(f));
    const mark = !choosable
      ? files.every((f) => ON_NAS.has(f.status)) ? "On NAS" : "Needs a date"
      : files.some((f) => f.status === "removed") ? "Removed"
        : files.some((f) => f.status === "failed") ? "Failed before"
          : files.some((f) => ON_NAS.has(f.status)) ? "Partly on NAS"
            : files.some(isSkipped) ? "Skipped before" : null;
    const element = h(
      choosable ? "button" : "div",
      {
        class: `tile${choosable ? "" : mark === "On NAS" ? " fixed done" : " fixed"}`,
        type: choosable ? "button" : null,
        title: files.map((f) => f.name).join(", "),
        "data-name": first.name,
      },
      h("span", { class: "placeholder" }, h("span", { class: "name", text: first.name }), h("span", { text: kind })),
      h("span", { class: "kind", text: kind }),
      mark && h("span", { class: "mark", text: mark }),
      renamed && h("span", { class: "rename", text: `Saved as ${renamed.dest.split("/").pop()}` }),
      choosable && h("span", { class: "tick" }, icon("check")),
    );
    if (choosable) {
      element.addEventListener("click", () => {
        const targets = files.filter(selectable);
        const on = !targets.every(isOn);
        for (const f of targets) choices.set(f.id, on);
        onToggle();
      });
    }
    element.paint = () => {
      if (!choosable) return;
      const on = files.filter(selectable).every(isOn);
      element.setAttribute("aria-pressed", String(on));
      element.setAttribute("aria-label", [first.name, kind, mark, on ? "selected" : "not selected"].filter(Boolean).join(", "));
    };
    element.paint();
    thumbs.observe(element, first);
    return element;
  }

  // Tiles are built only when their grid comes near the screen.
  function grid(files, onToggle, first = FIRST) {
    const groups = pairs(files);
    const box = h("div", { class: "grid" });
    const more = groups.length > first
      ? h("button", { type: "button", class: "btn quiet show-all", text: `Show all ${count(groups.length)}` })
      : null;
    let built = 0;
    const build = (to) => {
      box.append(...groups.slice(built, to).map((g) => tile(g, onToggle)));
      built = Math.max(built, Math.min(to, groups.length));
    };
    more?.addEventListener("click", () => {
      const next = built;
      build(groups.length);
      more.remove();
      box.children[next]?.focus?.();
    });
    const watcher = new IntersectionObserver((entries) => {
      if (!entries.some((e) => e.isIntersecting)) return;
      watcher.disconnect();
      box.style.minHeight = "";
      build(first);
    }, { rootMargin: "600px 0px" });
    // holds the space, so that grids further down stay far away until scrolled to
    box.style.minHeight = `${Math.ceil(Math.min(groups.length, first) / 6) * 140}px`;
    watcher.observe(box);
    return { box, more, paint: () => { for (const el of box.children) el.paint(); } };
  }

  function daySection({ day, dest, files }) {
    const fresh = files.filter(isFresh);
    const removed = files.filter((f) => f.status === "removed");
    const already = files.filter((f) => ON_NAS.has(f.status)).length;
    const skipped = files.filter((f) => isSkipped(f) && isMedia(f)).length;
    const guessed = files.filter((f) => f.date_source === "mtime" && selectable(f) && isMedia(f)).length;
    const title = longDate(day);
    const dayBox = fresh.length ? h("input", { type: "checkbox", class: "day-box" }) : null;
    const againBox = removed.length ? h("input", { type: "checkbox", class: "again-box" }) : null;

    const paint = () => {
      for (const [box, group] of [[dayBox, fresh], [againBox, removed]]) {
        if (!box) continue;
        const on = group.filter(isOn).length;
        box.checked = on === group.length;
        box.indeterminate = on > 0 && on < group.length;
      }
      view.paint();
      updateBar();
    };
    const view = grid(files, () => paint());
    for (const [box, group] of [[dayBox, fresh], [againBox, removed]]) {
      box?.addEventListener("change", () => {
        for (const f of group) choices.set(f.id, box.checked);
        paint();
      });
    }

    const facts = [
      fresh.length ? `${count(fresh.filter(isMedia).length)} new, ${bytes(sizeOf(fresh))}` : "Nothing new",
      skipped && `${count(skipped)} skipped before`,
      already && `${count(already)} already on the NAS`,
      removed.length && `${count(removed.length)} removed since import`,
    ].filter(Boolean).join(" · ");
    const heading = h("h2", { text: title });
    const section = h(
      "section",
      { class: "day", "data-day": day },
      h("div", { class: "day-head" },
        dayBox ? h("label", { class: "check" }, dayBox, heading) : heading,
        h("p", { class: "facts", text: facts }),
        h("p", { class: "dest" }, icon("folder"), h("span", { text: dest }))),
      guessed ? notice("info", h("p", { text: `Date guessed from the file time for ${plural(guessed, "file")}.` })) : null,
      againBox && h("label", { class: "check again" }, againBox,
        h("span", { text: `Import them again (${plural(removed.length, "file")} removed since import)` })),
      view.box,
      view.more,
    );
    dayViews.push(paint);
    return section;
  }

  // a video can turn out to have no usable date only once it was sent; the plan still lists it under a day
  const late = plan.days.flatMap((d) => d.files).filter((f) => f.status === "held");

  function heldSection() {
    const undated = [...plan.held, ...[...Map.groupBy(late, (f) => String(f.captured_at).slice(0, 10))]
      .map(([camera_date, files]) => ({ camera_date, files }))];
    const groups = undated.map((group, index) => {
      const input = h("input", { type: "date", id: `held-${index}`, min: "2000-01-01", required: true });
      const button = h("button", { type: "submit", class: "btn", text: "Apply" });
      const form = h("form", { class: "date-form" },
        h("label", { class: "field", for: input.id }, "Date these were taken"), input, button);
      form.addEventListener("submit", (e) => {
        e.preventDefault();
        button.disabled = true;
        button.textContent = "Applying…";
        onSetDate(group.files.map((f) => f.id), input.value).finally(() => {
          button.disabled = false;
          button.textContent = "Apply";
        });
      });
      const view = grid(group.files, () => {}, 6);
      return h("div", { class: "held-group" },
        h("p", { class: "facts", text: `Camera date: ${longDate(group.camera_date)} · ${plural(group.files.length, "file")}` }),
        view.box, view.more, form);
    });
    return groups.length
      ? h("section", { class: "day held" }, h("h2", { text: "These files have no usable date" }), ...groups)
      : null;
  }

  const fresh = allFiles(plan).filter((f) => isFresh(f) && isMedia(f)).length;
  const problem = h("div", { class: "problem" });
  const heading = h(
    "h1",
    { tabindex: "-1" },
    fresh ? `${count(fresh)} new ${fresh === 1 ? "photo or video" : "photos and videos"} for ` : "No new photos or videos for ",
    h("strong", { text: plan.profile.name }),
  );
  const element = h(
    "div",
    { class: "check-step" },
    h("div", { class: "summary" },
      heading,
      plan.days.length ? h("p", { class: "dest big-dest" }, icon("folder"), h("span", { text: destination(plan) })) : null,
      h("button", { type: "button", class: "btn quiet", id: "change-person", text: "Change person", onclick: onChangePerson }),
      ...plan.warnings.map((w) => notice("warning", h("p", {}, h("strong", { text: "Check the person. " }), w))),
      !plan.is_card && notice("info", h("p", {
        text: "This is not the whole card, so the page will not be able to say that the card is safe to format. "
          + "For that, choose the card itself: if you picked a folder such as DCIM or PRIVATE, go one level up.",
      }))),
    heldSection(),
    ...plan.days.map((d) => ({ ...d, files: d.files.filter((f) => f.status !== "held") }))
      .filter((d) => d.files.length)
      .reverse()
      .map(daySection),
    plan.unsupported.length
      ? h("details", { class: "unsupported" },
        h("summary", { text: `Not imported: ${plural(plan.unsupported.length, "file")}` }),
        h("ul", {}, plan.unsupported.map((f) => h("li", { text: `${f.path}${f.reason ? ` (${f.reason})` : ""}` }))))
      : null,
    h("div", { class: "bar" }, problem, h("div", { class: "bar-row" }, barText, importButton)),
  );
  for (const paint of dayViews) paint();
  updateBar();

  return { element, problem, importButton, close: () => thumbs.close() };
}
