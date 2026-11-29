const notificationsPage = new URL('/#notifications', self.location.origin).href;

self.addEventListener('push', (event) => {
	let tag = 'anomaly-base-notifications';
	try {
		const payload = event.data?.json();
		if (typeof payload?.tag === 'string' && /^anomaly-[A-Za-z0-9_-]{1,64}$/.test(payload.tag)) {
			tag = payload.tag;
		}
	} catch {
		// Always show a visible notification, including on Safari.
	}
	event.waitUntil(self.registration.showNotification('Anomaly Base', {
		body: 'New notifications are ready to review.',
		tag,
	}));
});

self.addEventListener('notificationclick', (event) => {
	event.notification.close();
	event.waitUntil((async () => {
		const windows = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
		const cabinet = windows.find((client) => new URL(client.url).pathname === '/');
		if (cabinet) {
			try {
				const refreshed = await cabinet.navigate(notificationsPage);
				if (refreshed) {
					// A hash-only navigation can leave server-rendered cards stale.
					refreshed.postMessage({type: 'refresh-notifications'});
					await refreshed.focus();
					return;
				}
			} catch {
				// Open a new window if this window closed while navigating.
			}
		}
		await self.clients.openWindow(notificationsPage);
	})());
});
