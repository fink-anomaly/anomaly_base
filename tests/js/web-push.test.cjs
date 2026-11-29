const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../src/anomaly/notification-worker.js'), 'utf8');

function worker(windows = []) {
	const listeners = {};
	const calls = [];
	const self = {
		location: {origin: 'https://anomaly.example'},
		registration: {
			async showNotification(title, options) { calls.push({title, options}); }
		},
		clients: {
			async matchAll() { return windows; },
			async openWindow(url) { calls.push(url); },
		},
		addEventListener(name, callback) { listeners[name] = callback; },
	};
	vm.runInNewContext(source, {self, URL});
	async function invoke(event, data) {
		let pending;
		listeners[event]({...data, waitUntil(result) { pending = result; }});
		await pending;
	}
	return {invoke, calls};
}

test('shows a visible notification even without a window or a parseable payload', async () => {
	const {invoke, calls} = worker();
	await invoke('push', {data: {json() { throw new Error('invalid'); }}});
	assert.equal(calls[0].title, 'Anomaly Base');
	assert.equal(calls[0].options.tag, 'anomaly-base-notifications');
	await invoke('push', {data: {json() { return {tag: 'anomaly-card1'}; }}});
	assert.equal(calls[1].options.tag, 'anomaly-card1');
});

test('clicking an alert opens Notifications when the cabinet is closed', async () => {
	const {invoke, calls} = worker();
	await invoke('notificationclick', {notification: {close() { calls.push('close'); }}});
	assert.deepEqual(calls, ['close', 'https://anomaly.example/#notifications']);
});

test('clicking an alert refreshes and focuses an existing cabinet', async () => {
	const actions = [];
	const existing = {
		url: 'https://anomaly.example/#Settings',
		async navigate(url) { actions.push(url); return this; },
		postMessage(payload) { actions.push(payload.type); },
		async focus() { actions.push('focus'); },
	};
	const {invoke, calls} = worker([existing]);
	await invoke('notificationclick', {notification: {close() {}}});
	assert.deepEqual(actions, ['https://anomaly.example/#notifications', 'refresh-notifications', 'focus']);
	assert.deepEqual(calls, []);
});

test('opts in from the button and unregisters the current device', async () => {
	const page = fs.readFileSync(path.join(__dirname, '../../src/anomaly/static/assets/js/web-push.js'), 'utf8');
	const {webcrypto} = require('node:crypto');
	const calls = [];
	const handlers = {};
	const button = {disabled: true, addEventListener(name, callback) { handlers[name] = callback; }};
	const status = {};
	const endpoint = 'https://fcm.googleapis.com/fcm/send/fixture';
	let current;
	const subscription = {
		endpoint,
		toJSON() { return {endpoint, keys: {auth: 'fixture-auth', p256dh: 'fixture-key'}}; },
		async unsubscribe() { current = null; return true; },
	};
	const pushManager = {
		async getSubscription() { return current; },
		async subscribe(options) {
			calls.push({subscribe: options.userVisibleOnly});
			current = subscription;
			return current;
		},
	};
	const registration = {active: {scriptURL: 'https://anomaly.example/notification-worker.js'}, pushManager};
	vm.runInNewContext(page, {
		document: {getElementById(id) { return id === 'web-push-toggle' ? button : status; }},
		window: {isSecureContext: true, PushManager: {}, Notification: {}},
		Notification: {permission: 'default'},
		navigator: {
			userAgent: 'Android fixture',
			serviceWorker: {addEventListener() {}, async register() {}, ready: Promise.resolve(registration)},
		},
		token_: 'Bearer fixture',
		crypto: webcrypto,
		TextEncoder,
		atob,
		URL,
		async fetch(url, options) {
			calls.push({url, options});
			if (url.endsWith('/config')) return {ok: true, async json() { return {application_server_key: 'AA'}; }};
			if (options.method === 'DELETE') return {ok: true, status: 204};
			return {ok: true, status: 201, async json() { return {}; }};
		},
	});
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(button.disabled, false);
	assert.equal(calls.length, 1);
	await handlers.click();
	assert.deepEqual(calls[1], {subscribe: true});
	assert.equal(calls[2].url, '/user/web-push/subscriptions');
	assert.deepEqual(JSON.parse(calls[2].options.body), subscription.toJSON());
	assert.equal(button.textContent, 'Disable notifications');

	await handlers.click();
	assert.match(calls[3].url, /^\/user\/web-push\/subscriptions\/[a-f0-9]{64}$/);
	assert.equal(calls[3].options.method, 'DELETE');
	assert.equal(current, null);
	assert.equal(button.textContent, 'Enable notifications');
});
