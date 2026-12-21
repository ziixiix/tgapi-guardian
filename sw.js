// sw.js — Service Worker：接收推送通知并在点击时打开面板
// TG接码 / TG守护 service worker: shows push notifications and opens
// the panel when one is tapped. The payload carries only a title and a
// short body — never a verification code, a password, or a secret.
self.addEventListener("push", function (event) {
  var data = { title: "TG守护", body: "有新的守护提醒，请打开面板查看", tag: "tg-guard", url: "/admin/guard" };
  try {
    if (event.data) {
      var incoming = event.data.json();
      if (incoming.title) data.title = incoming.title;
      if (incoming.body) data.body = incoming.body;
      if (incoming.tag) data.tag = incoming.tag;
      if (incoming.url) data.url = incoming.url;
    }
  } catch (e) { /* keep the defaults */ }
  var options = {
    body: data.body,
    icon: "/icon-192.png",
    badge: "/icon-192.png",
    tag: data.tag,
    data: { url: data.url }
  };
  event.waitUntil(self.registration.showNotification(data.title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || "/admin/guard";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
      for (var i = 0; i < list.length; i++) {
        var client = list[i];
        if ("focus" in client) {
          client.navigate(url);
          return client.focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(url);
    })
  );
});
