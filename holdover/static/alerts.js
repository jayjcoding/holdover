// "Notify this browser" in Setup. The words for each case are in the page, hidden until needed.
const area = document.getElementById("this-browser");
const notify = area.querySelector("[data-notify]");
const known = area.dataset.known.split(" ");

function show(name) {
  for (const each of area.querySelectorAll("[data-when]")) each.hidden = each.dataset.when !== name;
}

function bytes(text) {
  const plain = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(plain, (letter) => letter.charCodeAt(0));
}

async function fingerprint(text) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function look() {
  const onPhone = /iPhone|iPad/.test(navigator.userAgent);
  const installed = matchMedia("(display-mode: standalone)").matches;
  if (onPhone && !installed) return show("add-first");
  if (!("serviceWorker" in navigator && "PushManager" in window)) return show("unsupported");
  if (Notification.permission === "denied") return show("blocked");
  const worker = await navigator.serviceWorker.getRegistration("/");
  const current = await worker?.pushManager.getSubscription();
  show(current && known.includes(await fingerprint(current.endpoint)) ? "on" : "off");
}

async function turnOn() {
  // Ask first: Safari allows the question only straight after a tap.
  if ((await Notification.requestPermission()) !== "granted") return look();
  await navigator.serviceWorker.register("/sw.js");
  const worker = await navigator.serviceWorker.ready;
  const options = { userVisibleOnly: true, applicationServerKey: bytes(area.dataset.key) };
  let subscription;
  try {
    subscription = await worker.pushManager.subscribe(options);
  } catch (error) {
    if (error.name !== "InvalidStateError") throw error;
    // Signed up earlier with a key we no longer use.
    await (await worker.pushManager.getSubscription())?.unsubscribe();
    subscription = await worker.pushManager.subscribe(options);
  }
  const { endpoint, keys } = subscription.toJSON();
  const form = area.querySelector("form");
  form.elements.endpoint.value = endpoint;
  form.elements.p256dh.value = keys.p256dh;
  form.elements.auth.value = keys.auth;
  form.submit();
}

notify.addEventListener("click", async () => {
  notify.disabled = true;
  try {
    await turnOn();
  } catch {
    show("failed");
  }
  notify.disabled = false;
});

look().catch(() => show("failed"));
