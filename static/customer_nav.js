(() => {
    const STORAGE_PREFIX = 'buddy_saved_orders:';
    const MAX_SAVED_ORDERS = 5;

    const nav = document.querySelector('nav.navbar[data-shop-subdomain]');
    const myOrdersNav = document.getElementById('my-orders-nav');
    const saveEl = document.getElementById('order-tracking-save');

    const isSafeRelativePath = (url) =>
        typeof url === 'string' && url.startsWith('/') && !url.startsWith('//');

    const getStorageKey = (subdomain) =>
        subdomain ? `${STORAGE_PREFIX}${subdomain}` : '';

    const loadSavedOrders = (storageKey) => {
        if (!storageKey) return [];
        try {
            const raw = window.localStorage.getItem(storageKey);
            if (!raw) return [];
            const parsed = JSON.parse(raw);
            if (!Array.isArray(parsed)) return [];
            const seenUrls = new Set();
            const clean = [];
            parsed.forEach((item) => {
                if (!item || typeof item !== 'object') return;
                const orderNumber = String(item.orderNumber || '').trim();
                const trackingUrl = item.trackingUrl;
                if (!orderNumber || !isSafeRelativePath(trackingUrl) || seenUrls.has(trackingUrl)) {
                    return;
                }
                seenUrls.add(trackingUrl);
                clean.push({ orderNumber, trackingUrl });
            });
            return clean.slice(0, MAX_SAVED_ORDERS);
        } catch (_err) {
            return [];
        }
    };

    const saveOrder = (storageKey, orderNumber, trackingUrl) => {
        if (!storageKey || !orderNumber || !isSafeRelativePath(trackingUrl)) return;
        const normalizedNumber = String(orderNumber).trim();
        if (!normalizedNumber) return;
        try {
            const existing = loadSavedOrders(storageKey).filter(
                (item) =>
                    item.trackingUrl !== trackingUrl &&
                    item.orderNumber !== normalizedNumber
            );
            const updated = [
                { orderNumber: normalizedNumber, trackingUrl },
                ...existing,
            ].slice(0, MAX_SAVED_ORDERS);
            window.localStorage.setItem(storageKey, JSON.stringify(updated));
        } catch (_err) {
            // Ignore storage access errors (e.g. private browsing / restricted storage).
        }
    };

    if (saveEl) {
        const saveSubdomain = (saveEl.dataset.shopSubdomain || '').trim();
        const saveKey = getStorageKey(saveSubdomain || (nav ? (nav.dataset.shopSubdomain || '').trim() : ''));
        saveOrder(
            saveKey,
            saveEl.dataset.orderNumber,
            saveEl.dataset.trackingUrl
        );
    }

    if (!nav || !myOrdersNav) return;

    const shopSubdomain = (nav.dataset.shopSubdomain || '').trim();
    const storageKey = getStorageKey(shopSubdomain);
    const savedOrders = loadSavedOrders(storageKey);

    if (savedOrders.length === 0) {
        myOrdersNav.hidden = true;
        return;
    }

    const isActiveNav = (myOrdersNav.dataset.activeNav || '') === 'my_orders';

    const toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.id = 'my-orders-toggle';
    toggleBtn.className = isActiveNav ? 'nav-link-btn is-active' : 'nav-link-btn';
    toggleBtn.setAttribute('aria-expanded', 'false');
    toggleBtn.setAttribute('aria-controls', 'my-orders-menu');
    if (isActiveNav) {
        toggleBtn.setAttribute('aria-current', 'page');
    }

    const labelSpan = document.createElement('span');
    labelSpan.textContent = 'My Orders';
    toggleBtn.appendChild(labelSpan);

    const createSvgEl = (tag) =>
        typeof document.createElementNS === 'function'
            ? document.createElementNS('http://www.w3.org/2000/svg', tag)
            : document.createElement(tag);

    const caret = createSvgEl('svg');
    caret.setAttribute('class', 'icon-sm my-orders-caret');
    caret.setAttribute('viewBox', '0 0 24 24');
    caret.setAttribute('fill', 'none');
    caret.setAttribute('stroke', 'currentColor');
    caret.setAttribute('stroke-width', '2');
    caret.setAttribute('stroke-linecap', 'round');
    caret.setAttribute('stroke-linejoin', 'round');
    caret.setAttribute('aria-hidden', 'true');
    caret.setAttribute('focusable', 'false');
    const caretPath = createSvgEl('path');
    caretPath.setAttribute('d', 'm6 9 6 6 6-6');
    caret.appendChild(caretPath);
    toggleBtn.appendChild(caret);

    const menu = document.createElement('div');
    menu.id = 'my-orders-menu';
    menu.className = 'my-orders-menu';
    menu.setAttribute('role', 'region');
    menu.setAttribute('aria-label', 'Saved orders');
    menu.hidden = true;

    const currentPath =
        window.location && typeof window.location.pathname === 'string'
            ? window.location.pathname
            : '';

    savedOrders.forEach((item) => {
        const link = document.createElement('a');
        link.href = item.trackingUrl;
        link.className = 'my-orders-item';
        link.textContent = `Order #${item.orderNumber}`;
        if (currentPath && currentPath === item.trackingUrl) {
            link.classList.add('is-active');
            link.setAttribute('aria-current', 'page');
        }
        menu.appendChild(link);
    });

    myOrdersNav.textContent = '';
    myOrdersNav.appendChild(toggleBtn);
    myOrdersNav.appendChild(menu);
    myOrdersNav.hidden = false;

    const setMenuOpen = (open, restoreFocus = false) => {
        menu.hidden = !open;
        toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (!open && restoreFocus) {
            toggleBtn.focus();
        }
    };

    toggleBtn.addEventListener('click', (event) => {
        if (event && typeof event.stopPropagation === 'function') {
            event.stopPropagation();
        }
        setMenuOpen(menu.hidden, false);
    });

    document.addEventListener('click', (event) => {
        if (menu.hidden) return;
        if (event && event.target && myOrdersNav.contains(event.target)) return;
        setMenuOpen(false, false);
    });

    document.addEventListener('keydown', (event) => {
        if (event && event.key === 'Escape' && !menu.hidden) {
            setMenuOpen(false, true);
        }
    });
})();
