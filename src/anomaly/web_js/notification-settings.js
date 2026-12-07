(() => {
	const displayForm = document.getElementById('notification-display-form');
	displayForm?.addEventListener('submit', async event => {
		event.preventDefault();
		const button = displayForm.querySelector('button');
		const status = displayForm.querySelector('[role="status"]');
		button.disabled = true;
		status.textContent = 'Saving…';
		try {
			const response = await fetch('/user/notification-settings/display', {
				method: 'PUT',
				headers: {'Authorization': token_, 'Content-Type': 'application/json'},
				body: JSON.stringify({
					days: displayForm.elements.days.valueAsNumber,
					columns: Number(displayForm.elements.columns.value),
				}),
			});
			if (!response.ok) throw new Error();
			history.replaceState(null, '', '#notifications');
			window.location.reload();
		} catch {
			status.textContent = 'Could not save the display settings. Try again.';
			button.disabled = false;
		}
	});

	const form = document.getElementById('notification-settings-form');
	if (!form) return;

	const fields = form.querySelector('[data-settings-fields]');
	const filterFields = form.querySelector('[data-filter-fields]');
	const sparkFields = form.querySelector('[data-spark-fields]');
	const presetFields = form.querySelector('[data-preset-fields]');
	const retry = form.querySelector('[data-settings-retry]');
	const status = document.getElementById('notification-settings-status');
	const count = form.elements.notification_count;
	const override = form.elements.custom_filter;
	const mode = form.elements.filter_mode;
	const expression = form.elements.expression;
	const years = form.elements.ztf_years;
	const latitude = form.elements.min_abs_galactic_latitude;
	const validation = document.getElementById('notification-filter-validation');
	const refresh = form.querySelector('[data-validation-refresh]');
	const endpoint = '/user/notification-settings';
	const outcomes = {
		needs_validation: 'Save this expression again so Anomaly Base can check it before sending it to Fink.',
		valid: 'Anomaly Base validated the saved expression in Spark.',
		syntax: 'Spark could not parse the saved expression. Fink uses the default filter.',
		unsupported: 'The saved expression uses a construct or function that Fink does not allow. Fink uses the default filter.',
		analysis: 'Fink could not resolve the saved expression on its alert schema. It uses the default filter.',
		execution: 'The saved expression failed on the night’s data. Fink uses the default filter.',
	};
	let savedExpression = '';

	function showFilterFields() {
		filterFields.hidden = !override.checked;
		filterFields.disabled = !override.checked;
		sparkFields.hidden = sparkFields.disabled = mode.value !== 'spark';
		presetFields.hidden = presetFields.disabled = mode.value !== 'fields';
	}

	async function showValidation() {
		const saved = savedExpression;
		refresh.hidden = !saved || expression.value.trim() !== saved;
		if (refresh.hidden) {
			validation.textContent = '';
			return;
		}
		refresh.disabled = true;
		let result;
		try {
			const response = await fetch(endpoint + '/validation', {headers: {'Authorization': token_}, cache: 'no-store'});
			if (!response.ok) throw new Error();
			result = (await response.json()).result;
		} catch {
			result = null;
		} finally {
			refresh.disabled = false;
		}
		if (savedExpression === saved && expression.value.trim() === saved) {
			validation.textContent = outcomes[result] ?? 'Could not load the Spark validation status.';
		}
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
			savedExpression = expression.value = settings.filter?.expression ?? '';
			mode.value = !settings.filter || savedExpression ? 'spark' : 'fields';
			years.value = settings.filter?.ztf_years?.join(', ') ?? '';
			latitude.value = settings.filter?.min_abs_galactic_latitude ?? '';
			showFilterFields();
			fields.disabled = false;
			status.textContent = '';
			showValidation();
		} catch {
			status.textContent = 'Could not load notification settings.';
			retry.hidden = false;
		}
	}

	override.addEventListener('change', showFilterFields);
	mode.addEventListener('change', showFilterFields);
	expression.addEventListener('input', () => {
		expression.setCustomValidity('');
		if (expression.value.trim() !== savedExpression) {
			validation.textContent = '';
			refresh.hidden = true;
		} else {
			showValidation();
		}
	});
	refresh.addEventListener('click', showValidation);
	years.addEventListener('input', () => years.setCustomValidity(''));
	retry.addEventListener('click', load);
	form.addEventListener('submit', async (event) => {
		event.preventDefault();

		const yearValues = years.value.trim() ? years.value.split(',').map(value => value.trim()) : [];
		const spark = override.checked && mode.value === 'spark';
		if (spark && !expression.value.trim()) {
			expression.setCustomValidity('Enter a Spark SQL condition.');
			expression.reportValidity();
			return;
		}
		if (override.checked && !spark && yearValues.some(value => !/^20[0-9]{2}$/.test(value))) {
			years.setCustomValidity('Enter four-digit years from 2000 to 2099, separated by commas.');
			years.reportValidity();
			return;
		}

		const preferences = {
			notification_count: count.value === '' ? null : count.valueAsNumber,
			filter: spark ? {expression: expression.value.trim()} : override.checked ? {
				ztf_years: [...new Set(yearValues.map(Number))],
				min_abs_galactic_latitude: latitude.value === '' ? null : latitude.valueAsNumber,
			} : null,
		};

		fields.disabled = true;
		status.textContent = spark ? 'Checking the expression in Spark…' : 'Saving…';
		try {
			const response = await fetch(endpoint, {
				method: 'PUT',
				headers: {'Authorization': token_, 'Content-Type': 'application/json'},
				body: JSON.stringify(preferences),
			});
			if (!response.ok) {
				const detail = (await response.json().catch(() => ({}))).detail;
				status.textContent = typeof detail === 'string'
					? detail + ' Your previous settings are still active.'
					: 'Could not save notification settings. Try again.';
				return;
			}
			savedExpression = (await response.json()).filter?.expression ?? '';
			status.textContent = spark ? 'Checked in Spark and saved.' : 'Notification settings saved.';
			showValidation();
		} catch {
			status.textContent = 'Could not save notification settings. Try again.';
		} finally {
			fields.disabled = false;
		}
	});

	load();
})();
