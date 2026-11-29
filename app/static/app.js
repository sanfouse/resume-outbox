"use strict";

const drawer = document.querySelector("#drawer");
const body = document.querySelector("#panel-body");

let currentPanel = "";
let panelRequest = 0;
let refreshRequest = 0;
let polling = false;
let toastTimer;
let revision = JSON.parse(
  document.querySelector("#workspace").dataset.revision,
);

function notify(message, problem = false) {
  if (!message) return;
  if (drawer.open) {
    const note = body.querySelector(".panel-error");
    if (note) {
      note.textContent = message;
      note.hidden = false;
      if (problem) note.scrollIntoView({ block: "nearest" });
      return;
    }
  }
  const toast = document.querySelector("#toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (toast.hidden = true), problem ? 9000 : 4200);
}

function localTimes(root) {
  for (const el of root.querySelectorAll("time[data-time]")) {
    const date = new Date(Number(el.dataset.time) * 1000);
    el.dateTime = date.toISOString();
    el.textContent = new Intl.DateTimeFormat("ru-RU", {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }
}

async function post(url, data) {
  const r = await fetch(url, {
    method: "POST",
    body: data,
    headers: {
      "X-Local-Token": document.querySelector("meta[name=local-token]").content,
    },
  });
  if (!r.headers.get("content-type")?.includes("application/json")) {
    throw new Error("Сервис временно недоступен. Повторите действие.");
  }
  const answer = await r.json();
  if (!r.ok)
    throw new Error(answer.error || "Обновите страницу и повторите действие.");
  return answer;
}

async function openPanel(name, item = "") {
  const seq = ++panelRequest;
  const response = await fetch(
    "/panel/" + encodeURIComponent(name) + "?item=" + (Number(item) || 0),
  );
  if (!response.ok) throw new Error("Не удалось открыть настройки.");
  const html = await response.text();
  if (seq !== panelRequest) return;
  currentPanel = name;
  body.innerHTML = html;
  if (!drawer.open) drawer.showModal();
  drawer.scrollTop = 0;
  if (name === "account") startVisibleQr();
}

function startVisibleQr() {
  const form = body.querySelector("form[data-auto-qr]");
  if (!drawer.open || document.hidden || !form) return;
  form.removeAttribute("data-auto-qr");
  form.requestSubmit();
}

async function refreshAccountPart(id) {
  const previous = document.getElementById(id);
  if (!drawer.open || currentPanel !== "account" || !previous) return;
  const r = await fetch("/panel/account");
  if (!r.ok) throw new Error("Не удалось обновить состояние подключения.");
  const doc = new DOMParser().parseFromString(await r.text(), "text/html");
  if (!previous.isConnected || !drawer.open) return;
  previous.replaceWith(doc.getElementById(id));
  if (id === "telegram-login") startVisibleQr();
}

function selection() {
  const list = [...document.querySelectorAll(".select-item")];
  const selected = list.filter((el) => el.checked).length;
  const all = document.querySelector("#select-all");
  if (!all) return;
  all.disabled = !list.length;
  all.checked = !!list.length && selected === list.length;
  all.indeterminate = selected > 0 && selected < list.length;
  const button = document.querySelector("#bulk-send button");
  button.disabled = !selected;
  button.textContent = selected
    ? "Отправить выбранные (" + selected + ")"
    : "Отправить выбранные";
}

async function refresh() {
  const seq = ++refreshRequest;
  const r = await fetch(location.pathname + location.search);
  if (!r.ok) throw new Error("Не удалось обновить очередь.");
  const doc = new DOMParser().parseFromString(await r.text(), "text/html");
  if (seq !== refreshRequest) return;
  const workspace = doc.querySelector("#workspace");
  if (!workspace) return;
  const filter = document.querySelector("#status-filter[open]");
  const incomingFilter = workspace.querySelector("#status-filter");
  const filterFocus = filter?.contains(document.activeElement) && document.activeElement.id;
  if (filter && incomingFilter) {
    incomingFilter.open = true;
    const checkedStatuses = new FormData(filter.querySelector("form")).getAll("status");
    for (const box of incomingFilter.querySelectorAll('input[name="status"]'))
      box.checked = checkedStatuses.includes(box.value);
  }
  const checked = new Set(
    [...document.querySelectorAll(".select-item:checked")].map(
      (el) => el.value,
    ),
  );
  const expanded = new Set(
    [...document.querySelectorAll(".card details[open]")].map(
      (el) => el.closest("article").dataset.id,
    ),
  );
  document.querySelector("meta[name=local-token]").content = doc.querySelector(
    "meta[name=local-token]",
  ).content;
  document.querySelector("#workspace").replaceWith(workspace);
  if (filterFocus) document.getElementById(filterFocus)?.focus({ preventScroll: true });
  document
    .querySelector("#account-button")
    .replaceWith(doc.querySelector("#account-button"));
  revision = JSON.parse(workspace.dataset.revision);
  for (const el of workspace.querySelectorAll(".select-item"))
    el.checked = checked.has(el.value);
  for (const el of workspace.querySelectorAll(".card details"))
    el.open = expanded.has(el.closest("article").dataset.id);
  localTimes(workspace);
  selection();
}

async function loadDialogs(button) {
  button.disabled = true;
  try {
    const data = await post("/dialogs", new FormData());
    const root = document.querySelector("#dialog-list");
    if (!root) return;
    root.replaceChildren();
    const options = document.createElement("div");
    options.className = "dialog-options";
    for (const [id, title] of data.dialogs) {
      const label = document.createElement("label");
      const input = Object.assign(document.createElement("input"), {
        type: "checkbox",
        name: "dialog",
        value: id,
      });
      label.append(input, document.createTextNode(title));
      options.append(label);
    }
    root.append(options);
    if (!data.dialogs.length)
      root.textContent = "Доступных групп и каналов нет.";
  } finally {
    button.disabled = false;
  }
}

function fillGoChats(button) {
  const field = button.form.elements.namedItem("refs");
  const existing = [
    ...field.value.split(/\r?\n/),
    ...Array.from(body.querySelectorAll(".source-list [data-username]"), (el) => el.dataset.username),
  ];
  const prefix = /^(?:(?:https?:\/\/)?(?:t\.me|telegram\.me)\/|@)/i;
  const usernames = new Set(
    existing.map((ref) => ref.trim().replace(prefix, "").replace(/\/$/, "").toLowerCase()),
  );
  const added = button.dataset.goChats.split(" ").filter(
    (ref) => !usernames.has(ref.slice(1).toLowerCase()),
  );
  if (added.length) {
    field.value = [field.value.trimEnd(), ...added].filter(Boolean).join("\n");
  }
  notify(added.length
    ? `В поле добавлено адресов: ${added.length}. Проверьте список и нажмите «Добавить чаты».`
    : "Все адреса из подборки уже в списке.");
}

document.addEventListener("click", async (ev) => {
  const button = ev.target.closest("button");
  if (ev.target === drawer || button?.hasAttribute("data-close")) {
    drawer.close();
    return;
  }
  try {
    if (button?.dataset.panel)
      await openPanel(button.dataset.panel, button.dataset.item);
    if (button?.id === "load-dialogs") await loadDialogs(button);
    if (button?.hasAttribute("data-go-chats")) fillGoChats(button);
  } catch (err) {
    notify(err.message, true);
  }
});
drawer.addEventListener("close", () => {
  currentPanel = "";
  ++panelRequest;
});
document.addEventListener("change", (ev) => {
  if (ev.target.id === "select-all") {
    for (const item of document.querySelectorAll(".select-item"))
      item.checked = ev.target.checked;
  }
  if (ev.target.matches("#select-all,.select-item")) selection();
});
document.addEventListener("submit", async (ev) => {
  const form = ev.target;
  if (form.method !== "post") return;
  ev.preventDefault();
  const button = ev.submitter || form.querySelector("button");
  if (button.disabled) return;
  const data = new FormData(form);
  button.disabled = true;
  if (form.action.endsWith("/account/qr")) {
    button.dataset.label = button.textContent;
    button.textContent = "Подключение…";
  }
  try {
    const result = await post(form.action, data);
    if (result.close && drawer.open) drawer.close();
    if (result.panel) await openPanel(result.panel);
    if (result.account_part) await refreshAccountPart(result.account_part);
    await refresh();
    notify(result.message);
  } catch (err) {
    notify(err.message, true);
  } finally {
    button.disabled = false;
    if (button.dataset.label) button.textContent = button.dataset.label;
    selection();
  }
});

setInterval(async () => {
  if (document.hidden || polling) return;
  polling = true;
  try {
    const r = await fetch("/signals");
    if (!r.ok) return;
    const data = await r.json();
    if (JSON.stringify(revision) !== JSON.stringify(data.revision))
      await refresh();
    if (
      drawer.open &&
      currentPanel === "account" &&
      body.querySelector("#telegram-login")?.dataset.revision !== data.auth
    )
      await refreshAccountPart("telegram-login");
    if (currentPanel === "account") startVisibleQr();
  } catch {
    /* The next poll recovers after a local restart. */
  } finally {
    polling = false;
  }
}, 2200);

localTimes(document);
selection();
if (location.hash === "#account") openPanel("account").catch(err => notify(err.message, true));
