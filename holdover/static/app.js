// Times arrive in UTC so the page works without this; here they become local.
const minutes = new Intl.DateTimeFormat([], { hour: "2-digit", minute: "2-digit" });
const seconds = new Intl.DateTimeFormat([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const day = new Intl.DateTimeFormat([], { day: "numeric", month: "short" });
const full = new Intl.DateTimeFormat([], { dateStyle: "full", timeStyle: "long" });

function localTimes(root) {
  const today = new Date().toDateString();
  for (const element of root.querySelectorAll("time[datetime]")) {
    const moment = new Date(element.dateTime);
    const time = ("seconds" in element.dataset ? seconds : minutes).format(moment);
    const short = "bare" in element.dataset || moment.toDateString() === today;
    element.textContent = short ? time : `${day.format(moment)}, ${time}`;
    element.title = full.format(moment); // includes the time zone
  }
}

localTimes(document);

// Live updates replace part of the page. Keep whatever the reader had opened or closed.
let wasOpen = new Map();
document.addEventListener("htmx:beforeSwap", (event) => {
  const details = event.target.querySelectorAll("details[id]");
  wasOpen = new Map([...details].map((each) => [each.id, each.open]));
});
document.addEventListener("htmx:afterSwap", (event) => {
  localTimes(document);
  for (const [id, open] of wasOpen) {
    const details = document.getElementById(id);
    if (details) details.open = open;
  }
  wasOpen.clear();
  // If nobody is left at the chosen level, go back to showing everyone.
  if (shownLevel) showLevel(document.querySelector(`[data-shows="${shownLevel}"]`) ? shownLevel : "");
});

// If we lose the server, say so, rather than show old news as if it were current.
const offline = document.getElementById("offline");
let lastHeard = new Date();
document.addEventListener("htmx:afterOnLoad", () => {
  lastHeard = new Date();
  offline.hidden = true;
});
for (const failure of ["htmx:sendError", "htmx:responseError"]) {
  document.addEventListener(failure, () => {
    offline.textContent =
      `Can’t reach Holdover. This page shows how things were at ${seconds.format(lastHeard)}.`;
    offline.hidden = false;
  });
}

async function copy(button, text) {
  const words = button.textContent;
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Could not copy";
  }
  setTimeout(() => (button.textContent = words), 1500);
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const { opens, copies, copiesFrom, shows } = button.dataset;
  if (opens) document.getElementById(opens).showModal();
  if ("closes" in button.dataset) button.closest("dialog").close();
  if (copies) copy(button, copies);
  if (copiesFrom) copy(button, document.getElementById(copiesFrom).textContent);
  if (shows !== undefined) showLevel(shows);
});

let shownLevel = "";
function showLevel(shows) {
  shownLevel = shows;
  for (const chip of document.querySelectorAll("[data-shows]")) {
    chip.setAttribute("aria-pressed", String(chip.dataset.shows === shows));
  }
  for (const row of document.querySelectorAll("[data-level]")) {
    row.hidden = shows !== "" && row.dataset.level !== shows;
  }
  // Sorted customers are folded away. Open them if that is what was asked for.
  const settled = document.querySelector(".settled");
  if (settled) {
    settled.hidden = !settled.querySelector("[data-level]:not([hidden])");
    settled.open = shows !== "" && !settled.hidden;
  }
}

// Choosing events to send again. The dialog sits outside the form, so carry the choices over.
const picking = document.querySelector(".picking");
if (picking) {
  const boxes = [...picking.querySelectorAll("input[name=event]")];
  const all = picking.querySelector("[data-picks-all]");
  const again = picking.querySelector("[data-opens=send-picked]");
  const dialog = document.querySelector("#send-picked form");
  const leave = document.querySelector("#leave form");
  picking.addEventListener("change", (event) => {
    if (event.target === all) boxes.forEach((box) => (box.checked = all.checked));
    const picked = boxes.filter((box) => box.checked);
    all.checked = picked.length === boxes.length;
    all.indeterminate = picked.length > 0 && !all.checked;
    again.disabled = !picked.length;
    picking.querySelector("[data-picked-count]").textContent =
      picked.length ? `${picked.length} selected` : "Select all";
    dialog.querySelector("h2").textContent =
      picked.length === 1 ? "Send this event again?" : `Send these ${picked.length} events again?`;
    for (const form of [dialog, leave].filter(Boolean)) {
      form.querySelectorAll("input[name=event]").forEach((old) => old.remove());
      for (const { value } of picked) {
        form.append(Object.assign(document.createElement("input"), { type: "hidden", name: "event", value }));
      }
    }
    const onlyPicked = leave?.querySelector("[data-picked-only]");
    if (onlyPicked) {
      onlyPicked.disabled = !picked.length;
      onlyPicked.checked = picked.length > 0;
    }
  });
}

document.addEventListener("focusin", (event) => {
  if (event.target.matches("input[readonly]")) event.target.select();
});

document.addEventListener("change", (event) => {
  event.target.closest("[data-submits-itself]")?.requestSubmit();
});

// "/" goes to search, as it does in many tools.
document.addEventListener("keydown", (event) => {
  const typing = event.target.closest("input:not([type=checkbox], [type=radio]), select, textarea");
  const find = document.getElementById("find");
  if (event.key === "/" && !typing && find && !event.metaKey && !event.ctrlKey) {
    event.preventDefault();
    find.select();
    find.focus();
  }
});
