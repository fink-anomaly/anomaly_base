(() => {
	const dialog = document.getElementById('notification-preview');
	if (!dialog) return;

	const canvas = dialog.querySelector('.viewer-canvas');
	const image = canvas.querySelector('img');
	const message = canvas.querySelector('.viewer-message');
	const title = dialog.querySelector('#viewer-object');
	const original = dialog.querySelector('#viewer-original');
	const selectors = [...dialog.querySelectorAll('[data-viewer-image]')];
	const zoomOut = dialog.querySelector('[data-viewer-action="out"]');
	const zoomIn = dialog.querySelector('[data-viewer-action="in"]');
	const fit = dialog.querySelector('[data-viewer-action="fit"]');
	const pointers = new Map();
	const maxScale = 8;
	const zoomStep = 1.5;

	let sources = [];
	let index = 0;
	let opener;
	let revision = 0;
	let ready = false;
	let scale = 1;
	let x = 0;
	let y = 0;
	let fittedWidth = 0;
	let fittedHeight = 0;
	let gesture;
	let lastTap;

	function clamp(number, min, max) {
		return Math.min(Math.max(number, min), max);
	}

	function render() {
		const limitX = Math.max(0, (fittedWidth * scale - canvas.clientWidth) / 2);
		const limitY = Math.max(0, (fittedHeight * scale - canvas.clientHeight) / 2);
		x = clamp(x, -limitX, limitX);
		y = clamp(y, -limitY, limitY);
		image.style.transform = `translate(${x}px, ${y}px) scale(${scale})`;
		canvas.toggleAttribute('data-zoomed', scale > 1);
		fit.textContent = scale === 1 ? 'Fit' : `${Math.round(scale * 100)}%`;
		fit.disabled = !ready;
		// Keep a focused zoom button in the tab order at either bound.
		zoomOut.setAttribute('aria-disabled', String(!ready || scale === 1));
		zoomIn.setAttribute('aria-disabled', String(!ready || scale === maxScale));
	}

	function fitImage() {
		if (!ready || !dialog.open) return;
		const ratio = Math.min(
			Math.max(1, canvas.clientWidth - 16) / image.naturalWidth,
			Math.max(1, canvas.clientHeight - 16) / image.naturalHeight
		);
		fittedWidth = image.naturalWidth * ratio;
		fittedHeight = image.naturalHeight * ratio;
		image.style.width = `${fittedWidth}px`;
		image.style.height = `${fittedHeight}px`;
		render();
	}

	function clearGesture() {
		pointers.clear();
		gesture = null;
		lastTap = null;
		canvas.removeAttribute('data-dragging');
	}

	async function selectImage(next) {
		const source = sources[next];
		if (!source) return;

		const selection = ++revision;
		index = next;
		ready = false;
		clearGesture();
		scale = 1;
		x = y = 0;
		image.hidden = true;
		image.alt = source.alt;
		image.toggleAttribute('data-cutout', index === 1);
		original.hidden = true;
		message.hidden = false;
		message.textContent = 'Loading image…';
		selectors.forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
		render();

		image.src = source.currentSrc || source.src;
		try {
			await image.decode();
		} catch {
			if (selection === revision) message.textContent = 'Could not load this image. Select it again to retry.';
			return;
		}
		if (selection !== revision) return;

		ready = true;
		fitImage();
		image.hidden = false;
		message.hidden = true;
		original.href = image.src;
		original.hidden = false;
	}

	function switchImage(direction) {
		const next = index + direction;
		if (sources[next]) selectImage(next);
	}

	function zoom(target, from = {x: 0, y: 0}, to = from) {
		if (!ready) return;
		const next = clamp(target, 1, maxScale);
		const ratio = next / scale;
		x = to.x - (from.x - x) * ratio;
		y = to.y - (from.y - y) * ratio;
		scale = next;
		render();
	}

	function point(event) {
		const rect = canvas.getBoundingClientRect();
		return {x: event.clientX - rect.left - rect.width / 2, y: event.clientY - rect.top - rect.height / 2};
	}

	function distance(a, b) {
		return Math.hypot(a.x - b.x, a.y - b.y);
	}

	function midpoint(a, b) {
		return {x: (a.x + b.x) / 2, y: (a.y + b.y) / 2};
	}

	const resizeObserver = new ResizeObserver(fitImage);

	document.getElementById('tiles').addEventListener('click', (event) => {
		const button = event.target.closest('.tile-preview');
		if (!button) return;
		const tile = button.closest('.tile');
		sources = [...tile.querySelectorAll('.tile-preview img')];
		opener = button;
		title.textContent = tile.dataset.ztfId;
		dialog.showModal();
		resizeObserver.observe(canvas);
		selectImage(sources.indexOf(button.querySelector('img')));
	});

	dialog.addEventListener('click', (event) => {
		const button = event.target.closest('button');
		if (!button) return;
		if (button.dataset.viewerImage !== undefined) {
			const next = Number(button.dataset.viewerImage);
			if (next !== index || !ready) selectImage(next);
		}
		switch (button.dataset.viewerAction) {
			case 'close': dialog.close(); break;
			case 'fit': zoom(1); break;
			case 'in': zoom(scale * zoomStep); break;
			case 'out': zoom(scale / zoomStep); break;
		}
	});

	dialog.addEventListener('close', () => {
		if (dialog.open) return;
		revision++;
		ready = false;
		resizeObserver.disconnect();
		clearGesture();
		image.removeAttribute('src');
		original.removeAttribute('href');
		sources = [];
		opener?.focus({preventScroll: true});
		opener = null;
	});

	dialog.addEventListener('keydown', (event) => {
		if (event.ctrlKey || event.altKey || event.metaKey) return;
		const step = 48;
		switch (event.key) {
			case 'ArrowLeft':
			case 'ArrowRight': {
				const direction = event.key === 'ArrowLeft' ? -1 : 1;
				if (event.shiftKey) x -= direction * step;
				else switchImage(direction);
				break;
			}
			case 'ArrowUp':
			case 'ArrowDown':
				if (!event.shiftKey) return;
				y += event.key === 'ArrowUp' ? step : -step;
				break;
			case '+':
			case '=': zoom(scale * zoomStep); break;
			case '-': zoom(scale / zoomStep); break;
			case '0': zoom(1); break;
			default: return;
		}
		event.preventDefault();
		render();
	});

	canvas.addEventListener('wheel', (event) => {
		if (!ready) return;
		event.preventDefault();
		const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? canvas.clientHeight : 1;
		zoom(scale * Math.exp(-event.deltaY * unit / 300), point(event));
	}, {passive: false});

	canvas.addEventListener('pointerdown', (event) => {
		if (!ready || (event.pointerType === 'mouse' && event.button !== 0) || pointers.size >= 2) return;
		const position = point(event);
		if (!pointers.size) gesture = {start: position, moved: false, pinch: false, atFit: scale === 1};
		else gesture.pinch = true;
		pointers.set(event.pointerId, position);
		canvas.setPointerCapture(event.pointerId);
	});

	canvas.addEventListener('pointermove', (event) => {
		const previous = pointers.get(event.pointerId);
		if (!previous) return;
		const position = point(event);
		pointers.set(event.pointerId, position);
		if (pointers.size === 2) {
			const other = [...pointers].find(([id]) => id !== event.pointerId)[1];
			const before = Math.max(distance(previous, other), 1);
			zoom(scale * distance(position, other) / before, midpoint(previous, other), midpoint(position, other));
		} else {
			gesture.moved ||= distance(gesture.start, position) > 10;
			if (scale > 1) {
				canvas.setAttribute('data-dragging', '');
				x += position.x - previous.x;
				y += position.y - previous.y;
				render();
			}
		}
	});

	function endPointer(event) {
		if (!pointers.delete(event.pointerId) || pointers.size) return;
		canvas.removeAttribute('data-dragging');
		const started = gesture;
		gesture = null;
		if (event.type !== 'pointerup' || started.pinch) {
			lastTap = null;
			return;
		}
		const position = point(event);
		const dx = position.x - started.start.x;
		const dy = position.y - started.start.y;
		if (started.moved || Math.hypot(dx, dy) > 10) {
			lastTap = null;
			if (event.pointerType === 'touch' && started.atFit && Math.abs(dx) > 44 && Math.abs(dx) > 1.5 * Math.abs(dy)) {
				switchImage(dx < 0 ? 1 : -1);
			}
			return;
		}
		const now = performance.now();
		if (lastTap?.type === event.pointerType && now - lastTap.time < 340 && distance(lastTap.position, position) < 28) {
			zoom(scale === 1 ? 2.5 : 1, position);
			lastTap = null;
		} else {
			lastTap = {time: now, position, type: event.pointerType};
		}
	}

	canvas.addEventListener('pointerup', endPointer);
	canvas.addEventListener('pointercancel', endPointer);
	canvas.addEventListener('lostpointercapture', endPointer);
})();
