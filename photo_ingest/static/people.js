import { ApiError, announce, api, errorNotice, h, icon, notice, sentence } from "./dom.js";

const app = document.getElementById("app");
const list = h("ul", { class: "rows" });
const problem = h("div", { class: "problem" });
let folder = "";

function dialog(title, ...content) {
  const id = "dialog-title";
  const element = h("dialog", { "aria-labelledby": id }, h("h2", { id, text: title }), ...content);
  element.addEventListener("close", () => element.remove());
  document.body.append(element);
  element.showModal();
  return element;
}

// Runs a change and shows a refusal inside `where`. Resolves to true when it worked.
async function attempt(where, work) {
  where.replaceChildren();
  try {
    await work();
    return true;
  } catch (e) {
    if (!(e instanceof ApiError)) throw e;
    where.replaceChildren(errorNotice(e));
    return false;
  }
}

function folderDialog(start) {
  const crumbs = h("nav", { class: "crumbs", "aria-label": "Current folder" });
  const folders = h("ul", { class: "folders" });
  const trouble = h("div", { class: "problem" });
  const use = h("button", { type: "button", class: "btn primary", id: "use-folder", text: "Use this folder" });
  const nameInput = h("input", { type: "text", id: "new-folder", autocomplete: "off", required: true });
  const create = h("form", { class: "date-form" },
    h("label", { class: "field", for: "new-folder" }, "New folder"), nameInput,
    h("button", { type: "submit", class: "btn", text: "Create" }));
  let path = "";

  return new Promise((resolve) => {
    const element = dialog("Choose a folder", crumbs, folders, trouble, create,
      h("div", { class: "actions end" },
        h("button", { type: "button", class: "btn", text: "Cancel", onclick: () => element.close() }), use));
    let chosen = null;
    element.addEventListener("close", () => resolve(chosen));
    use.addEventListener("click", () => {
      chosen = path;
      element.close();
    });

    const open = (target) => attempt(trouble, async () => {
      const data = await api("GET", `/api/folders?path=${encodeURIComponent(target)}`);
      path = data.path;
      const parts = path ? path.split("/") : [];
      crumbs.replaceChildren(...["Library", ...parts].flatMap((part, i) => [
        i ? h("span", { "aria-hidden": "true", text: "/" }) : null,
        h("button", {
          type: "button",
          class: "crumb",
          text: part,
          "aria-current": i === parts.length ? "location" : null,
          onclick: () => open(parts.slice(0, i).join("/")),
        }),
      ]).filter(Boolean));
      folders.replaceChildren(...data.folders.map((f) => h("li", {},
        h("button", { type: "button", class: "folder", onclick: () => open(f.path) }, icon("folder"),
          h("span", { text: f.name })))));
      if (!data.folders.length) folders.append(h("li", { class: "facts empty", text: "No folders in here." }));
      use.disabled = !path;
      announce(`Folder ${path || "Library"}`);
    });

    create.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = nameInput.value.trim();
      await attempt(trouble, async () => {
        if (name.includes("/")) throw new ApiError("server", "A folder name cannot contain a slash.");
        const made = await api("POST", "/api/folders", { path: path ? `${path}/${name}` : name });
        nameInput.value = "";
        await open(made.path);
      });
    });

    open(start).then((ok) => ok || open(""));
  });
}

function rename(person) {
  const input = h("input", { type: "text", id: "rename", value: person.name, maxlength: 40, required: true });
  const trouble = h("div", { class: "problem" });
  const form = h("form", { class: "stack" },
    h("label", { class: "field", for: "rename" }, "Name", input), trouble,
    h("div", { class: "actions end" },
      h("button", { type: "button", class: "btn", text: "Cancel", onclick: () => element.close() }),
      h("button", { type: "submit", class: "btn primary", text: "Save" })));
  const element = dialog(`Rename ${person.name}`, form);
  input.select();
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (await attempt(trouble, () => api("PATCH", `/api/profiles/${person.id}`, { name: input.value }))) {
      element.close();
      await load();
    }
  });
}

async function moveFolder(person) {
  const parent = person.folder.slice(0, Math.max(0, person.folder.lastIndexOf("/")));
  const picked = await folderDialog(parent);
  if (picked === null) return;
  if (await attempt(problem, () => api("PATCH", `/api/profiles/${person.id}`, { folder: picked }))) await load();
}

function remove(person) {
  const trouble = h("div", { class: "problem" });
  const element = dialog(`Remove ${person.name}?`,
    h("p", { text: `Photos stay where they are, in ${person.folder}. Only the name is removed from this page.` }),
    trouble,
    h("div", { class: "actions end" },
      h("button", { type: "button", class: "btn", text: "Cancel", autofocus: true, onclick: () => element.close() }),
      h("button", {
        type: "button",
        class: "btn danger",
        id: "confirm-remove",
        text: "Remove",
        onclick: async () => {
          if (await attempt(trouble, () => api("DELETE", `/api/profiles/${person.id}`))) {
            element.close();
            await load();
          }
        },
      })));
}

async function load() {
  await attempt(problem, async () => {
    const { profiles } = await api("GET", "/api/profiles");
    list.replaceChildren(...profiles.map((p) => h("li", {},
      h("div", { class: "who" },
        h("span", { class: "person-name", text: p.name }),
        h("span", { class: "dest" }, icon("folder"), h("span", { text: p.folder })),
        p.missing ? notice("warning", h("p", { text: "This folder is missing on the NAS." })) : null,
        p.warning ? notice("warning", h("p", { text: sentence(p.warning) })) : null),
      h("div", { class: "row-actions" },
        h("button", { type: "button", class: "btn", text: "Rename", "aria-label": `Rename ${p.name}`, onclick: () => rename(p) }),
        h("button", { type: "button", class: "btn", text: "Change folder", "aria-label": `Change folder of ${p.name}`, onclick: () => moveFolder(p) }),
        h("button", { type: "button", class: "btn", text: "Remove", "aria-label": `Remove ${p.name}`, onclick: () => remove(p) })))));
    if (!profiles.length) {
      list.append(h("li", { class: "facts empty", text: "Nobody yet. Add the first person below." }));
    }
  });
}

const nameInput = h("input", { type: "text", id: "add-name", maxlength: 40, autocomplete: "off", required: true });
const chosenFolder = h("span", { class: "chosen-folder", text: "No folder chosen" });
const addTrouble = h("div", { class: "problem" });
const addForm = h("form", { class: "stack add" },
  h("h2", { text: "Add a person" }),
  h("label", { class: "field", for: "add-name" }, "Name", nameInput),
  h("div", { class: "folder-choice" },
    h("button", {
      type: "button",
      class: "btn",
      id: "choose-folder",
      text: "Choose folder",
      onclick: async () => {
        const picked = await folderDialog(folder);
        if (picked === null) return;
        folder = picked;
        chosenFolder.textContent = picked;
        addTrouble.replaceChildren();
      },
    }),
    chosenFolder),
  addTrouble,
  h("button", { type: "submit", class: "btn primary", id: "add-person", text: "Add person" }));

addForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = nameInput.value;
  const added = await attempt(addTrouble, async () => {
    if (!folder) throw new ApiError("server", "Choose a folder for their photos first.");
    await api("POST", "/api/profiles", { name, folder });
  });
  if (!added) return;
  addForm.reset();
  folder = "";
  chosenFolder.textContent = "No folder chosen";
  await load();
  announce(`${name} added.`);
});

app.append(h("div", { class: "narrow" }, h("h1", { tabindex: "-1", text: "People" }), problem, list, addForm));
load();
