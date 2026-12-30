// Runs in the background, so alerts arrive with the page closed. It keeps nothing and caches nothing.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let alert = { title: "Holdover", body: "Something needs you.", link: "/", topic: "holdover" };
  try {
    alert = event.data.json();
  } catch {
    // Browsers insist that every push shows something, so show the plain words above.
  }
  event.waitUntil(
    self.registration.showNotification(alert.title, {
      body: alert.body,
      tag: alert.topic, // "is back" replaces "is down"
      renotify: true,
      icon: "/static/icon-192.png",
      data: alert.link,
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const address = new URL(event.notification.data || "/", self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window" }).then(async (pages) => {
      const page = pages.find((each) => "navigate" in each);
      if (!page) return self.clients.openWindow(address);
      await page.focus();
      return page.navigate(address);
    }),
  );
});
