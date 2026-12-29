// Shows that something waits, and never what. Nothing is cached: the page always comes from DQX.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  event.waitUntil(
    self.registration.showNotification("DQX", {
      body: "有事要你看一下。",
      icon: "/icon-192.png",
      badge: "/icon-192.png",
      tag: "dqx",
      renotify: true,
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((open) => {
      const page = open.find((client) => "focus" in client);
      return page ? page.focus() : self.clients.openWindow("/");
    }),
  );
});
