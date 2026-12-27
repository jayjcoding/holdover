// Times arrive in UTC so the page works without this; here they become local.
const clock = new Intl.DateTimeFormat([], {
  hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short",
});
const full = new Intl.DateTimeFormat([], { dateStyle: "full", timeStyle: "long" });

function localTimes(root) {
  for (const element of root.querySelectorAll("time[datetime]")) {
    const moment = new Date(element.dateTime);
    element.textContent = clock.format(moment);
    element.title = full.format(moment);
  }
}

localTimes(document);
document.addEventListener("htmx:afterSwap", (event) => localTimes(event.target));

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
      `Can’t reach Holdover. This page shows how things were at ${clock.format(lastHeard)}.`;
    offline.hidden = false;
  });
}

document.addEventListener("focusin", (event) => {
  if (event.target.matches("input[readonly]")) event.target.select();
});
