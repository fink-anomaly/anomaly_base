(() => {
	const form = document.getElementById('notification-settings-form');
	if (!form) return;

	const fields = form.querySelector('[data-settings-fields]');
	const filterFields = form.querySelector('[data-filter-fields]');
	const retry = form.querySelector('[data-settings-retry]');
	const status = document.getElementById('notification-settings-status');
	const count = form.elements.notification_count;
	const override = form.elements.custom_filter;
	const years = form.elements.ztf_years;
	const latitude = form.elements.min_abs_galactic_latitude;
	const endpoint = '/user/notification-settings';

	function showFilterFields() {
		filterFields.hidden = !override.checked;
		filterFields.disabled = !override.checked;
	}

	async function load() {
		retry.hidden = true;
		fields.disabled = true;
		status.textContent = 'Loading notification settings…';
		try {
			const response = await fetch(endpoint, {headers: {'Authorization': token_}, cache: 'no-store'});
			if (!response.ok) throw new Error();
			const settings = await response.json();
			count.value = settings.notification_count ?? '';
			override.checked = settings.filter !== null;
			years.value = settings.filter?.ztf_years.join(', ') ?? '';
			latitude.value = settings.filter?.min_abs_galactic_latitude ?? '';
			showFilterFields();
			fields.disabled = false;
			status.textContent = '';
		} catch {
			status.textContent = 'Could not load notification settings.';
			retry.hidden = false;
		}
	}

	override.addEventListener('change', showFilterFields);
	years.addEventListener('input', () => years.setCustomValidity(''));
	retry.addEventListener('click', load);
	form.addEventListener('submit', async (event) => {
		event.preventDefault();

		const yearValues = years.value.trim() ? years.value.split(',').map(value => value.trim()) : [];
		if (override.checked && yearValues.some(value => !/^20[0-9]{2}$/.test(value))) {
			years.setCustomValidity('Enter four-digit years from 2000 to 2099, separated by commas.');
			years.reportValidity();
			return;
		}

		const preferences = {
			notification_count: count.value === '' ? null : count.valueAsNumber,
			filter: override.checked ? {
				ztf_years: [...new Set(yearValues.map(Number))],
				min_abs_galactic_latitude: latitude.value === '' ? null : latitude.valueAsNumber,
			} : null,
		};

		fields.disabled = true;
		status.textContent = 'Saving…';
		try {
			const response = await fetch(endpoint, {
				method: 'PUT',
				headers: {'Authorization': token_, 'Content-Type': 'application/json'},
				body: JSON.stringify(preferences),
			});
			if (!response.ok) throw new Error();
			status.textContent = 'Saved. Fink will use these settings on its next run.';
		} catch {
			status.textContent = 'Could not save notification settings. Try again.';
		} finally {
			fields.disabled = false;
		}
	});

	load();
})();
