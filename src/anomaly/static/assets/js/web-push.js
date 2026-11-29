(() => {
	const button = document.getElementById('web-push-toggle');
	if (!button) return;

	const status = document.getElementById('web-push-status');
	const api = '/user/web-push';
	const worker = '/notification-worker.js';
	let registration;
	let applicationServerKey;
	let active = false;

	const supported = window.isSecureContext && 'serviceWorker' in navigator &&
		'PushManager' in window && 'Notification' in window;
	const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
		(navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
	if (supported) {
		navigator.serviceWorker.addEventListener('message', (event) => {
			if (event.data?.type === 'refresh-notifications' && typeof event.source?.scriptURL === 'string' &&
				new URL(event.source.scriptURL).pathname === worker && window.location.hash === '#notifications') {
				window.location.reload();
			}
		});
	}

	async function request(path, options = {}) {
		const response = await fetch(api + path, {
			...options,
			headers: {'Authorization': token_, ...options.headers},
			cache: 'no-store',
		});
		if (!response.ok) throw new Error('Web Push request failed.');
		return response.status === 204 ? null : response.json();
	}

	function decodeKey(value) {
		const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
		return Uint8Array.from(atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, '=')), char => char.charCodeAt(0));
	}

	async function deviceId(subscription) {
		const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(subscription.endpoint));
		return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
	}

	async function removeFromServer(subscription) {
		await request('/subscriptions/' + await deviceId(subscription), {method: 'DELETE'});
	}

	window.releaseWebPush = async () => {
		if (!supported) return;
		try {
			const current = registration || await navigator.serviceWorker.getRegistration('/');
			if (!current?.active || new URL(current.active.scriptURL).pathname !== worker) return;
			const subscription = await current.pushManager.getSubscription();
			if (subscription) await Promise.allSettled([removeFromServer(subscription), subscription.unsubscribe()]);
		} catch {
			// Signing out should remain available if the browser has lost its registration.
		}
	};

	function render() {
		button.textContent = active ? 'Disable notifications' : 'Enable notifications';
		button.disabled = !active && Notification.permission === 'denied';
		status.textContent = active ? 'Notifications are enabled for this device.'
			: button.disabled ? 'Allow notifications in your browser or device settings.'
			: 'Get an alert when new notifications arrive, even with the cabinet closed.';
	}

	async function initialize() {
		if (ios && !navigator.standalone && !window.matchMedia('(display-mode: standalone)').matches) {
			status.textContent = 'On iPhone or iPad, add Anomaly Base to your Home Screen, then open it there to enable notifications.';
			return;
		}
		if (!supported) {
			status.textContent = 'This browser does not support Web Push on this connection.';
			return;
		}
		try {
			const config = await request('/config');
			if (!config.application_server_key) {
				status.textContent = 'Web Push is currently unavailable on this server.';
				return;
			}
			applicationServerKey = decodeKey(config.application_server_key);
			await navigator.serviceWorker.register(worker);
			registration = await navigator.serviceWorker.ready;
			const existing = await registration.pushManager.getSubscription();
			active = Boolean(existing && (await request('/subscriptions/' + await deviceId(existing))).subscribed);
			render();
		} catch {
			status.textContent = 'Could not set up Web Push. Reload the page to try again.';
		}
	}

	button.addEventListener('click', async () => {
		button.disabled = true;
		try {
			if (active) {
				const subscription = await registration.pushManager.getSubscription();
				if (subscription) {
					await removeFromServer(subscription);
					await subscription.unsubscribe().catch(() => false);
				}
				active = false;
			} else {
				// Safari requires subscribe() to start in this user gesture.
				const subscription = await registration.pushManager.subscribe({userVisibleOnly: true, applicationServerKey});
				const {endpoint, keys} = subscription.toJSON();
				await request('/subscriptions', {
					method: 'POST',
					headers: {'Content-Type': 'application/json'},
					body: JSON.stringify({endpoint, keys}),
				});
				active = true;
			}
			render();
		} catch {
			render();
			if (!button.disabled) status.textContent = 'Could not update notifications on this device. Try again.';
		}
	});

	initialize();
})();
