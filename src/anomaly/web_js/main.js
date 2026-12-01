/*
	Astral by HTML5 UP
	html5up.net | @ajlkn
	Free for personal and commercial use under the CCA 3.0 license (html5up.net/license)
*/

(() => {
	const main = document.getElementById('main');
	if (!main) return;
	const panels = [...main.querySelectorAll(':scope > .panel')];
	const navLinks = document.querySelectorAll('#nav > a');
	let tnsOpener;

	function showPanel() {
		const requestedId = window.location.hash.slice(1);
		const selected = panels.find((panel) => panel.id === requestedId)
			|| document.getElementById(main.dataset.defaultPanel) || panels[0];
		panels.forEach((panel) => { panel.hidden = panel !== selected; });
		const guide = selected.querySelector('iframe[data-src]');
		if (guide) {
			guide.src = guide.dataset.src;
			guide.removeAttribute('data-src');
		}
		navLinks.forEach((link) => {
			const active = link.hash === '#' + selected.id;
			link.classList.toggle('active', active);
			if (active) link.setAttribute('aria-current', 'page');
			else link.removeAttribute('aria-current');
		});
		if (selected.id === 'notifications' && tnsOpener?.isConnected) {
			tnsOpener.focus();
			tnsOpener.scrollIntoView({block: 'center'});
		} else {
			window.scrollTo(0, 0);
			if (selected.id === 'TNS') selected.querySelector('h2').focus({preventScroll: true});
		}
		if (selected.id !== 'TNS') tnsOpener = null;
	}

	window.addEventListener('hashchange', showPanel);
	showPanel();
	document.body.classList.remove('is-preload');

	const tiles = document.getElementById('tiles');
	if (!tiles) return;
	const notificationStatus = document.getElementById('notification-status');

	tiles.addEventListener('click', async (event) => {
		const button = event.target.closest('button[data-tag], button[data-action]');
		if (!button) return;

		const tile = button.closest('.tile');
		const {id, ztfId, candidId} = tile.dataset;
		const {tag, action} = button.dataset;
		if (action === 'tns') {
			tnsOpener = button;
			document.getElementById('object_id').value = ztfId;
			document.getElementById('remarks').value = 'Data provided by ZTF and processed by Fink';
			window.location.hash = '#TNS';
			return;
		}
		if (!tag && action !== 'remove') return;

		const status = tile.querySelector('.tile-status');
		const buttons = [...tile.querySelectorAll('.tile-actions button')];
		buttons.forEach((control) => { control.disabled = true; });
		let savedTag = tile.dataset.savedTag;
		status.textContent = tag ? 'Saving label…' : 'Removing notification…';
		try {
			if (tag) {
				if (!await saveReaction(ztfId, candidId || null, tag)) throw new Error();
				tile.dataset.savedTag = savedTag = tag;
			}
			const response = await fetch(`/images/${encodeURIComponent(id)}`, {
				method: 'DELETE', headers: {'Authorization': token_}
			});
			if (!response.ok && response.status !== 404) throw new Error();
		} catch (error) {
			status.textContent = savedTag ? 'Label saved. Could not remove the notification. Retry removal.'
				: tag ? (error.message || 'Could not save the label. Try again.') : 'Could not remove the notification. Try again.';
			buttons.forEach((control) => { control.disabled = Boolean(savedTag && control.dataset.tag); });
			if (savedTag) tile.querySelector('[data-action="remove"]').textContent = 'Retry removal';
			return;
		}

		const next = tile.nextElementSibling || tile.previousElementSibling;
		const focused = tile.contains(document.activeElement) || document.activeElement === document.body;
		tile.remove();
		const count = tiles.childElementCount;
		const result = savedTag ? `${ztfId} marked ${savedTag.toLowerCase()}.` : `${ztfId} removed.`;
		const remaining = count ? `${count} notification${count === 1 ? '' : 's'}` : 'No notifications.';
		notificationStatus.textContent = `${result} ${remaining}`;
		if (focused && !document.getElementById('notifications').hidden) {
			const focusTarget = next?.querySelector('[data-tag]:enabled, [data-action="remove"]:enabled')
				|| document.querySelector('#notifications h2');
			focusTarget.focus({preventScroll: true});
		}
	});
})();
