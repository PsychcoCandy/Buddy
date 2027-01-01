(() => {
    const COLLAPSE_KEY = 'buddy_staff_rail_collapsed';
    const layout = document.getElementById('staff-layout');
    if (!layout) return;

    const rail = document.getElementById('staff-rail');
    const collapseBtn = document.getElementById('rail-collapse-btn');
    const menuToggleBtn = document.getElementById('staff-menu-toggle');
    const closeBtn = document.getElementById('rail-close-btn');
    const backdrop = document.getElementById('staff-drawer-backdrop');

    const loadCollapsedPref = () => {
        try {
            return window.localStorage.getItem(COLLAPSE_KEY) === 'true';
        } catch (_err) {
            return false;
        }
    };

    const saveCollapsedPref = (collapsed) => {
        try {
            window.localStorage.setItem(COLLAPSE_KEY, collapsed ? 'true' : 'false');
        } catch (_err) {
            // Ignore restricted storage environments.
        }
    };

    const applyCollapsedState = (collapsed) => {
        layout.classList.toggle('is-collapsed', collapsed);
        if (collapseBtn) {
            collapseBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
            const label = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
            collapseBtn.setAttribute('aria-label', label);
            collapseBtn.setAttribute('title', label);
        }
    };

    applyCollapsedState(loadCollapsedPref());
    if (typeof window.requestAnimationFrame === 'function') {
        window.requestAnimationFrame(() => layout.classList.add('rail-ready'));
    } else {
        layout.classList.add('rail-ready');
    }

    if (collapseBtn) {
        collapseBtn.addEventListener('click', () => {
            const nextCollapsed = !layout.classList.contains('is-collapsed');
            applyCollapsedState(nextCollapsed);
            saveCollapsedPref(nextCollapsed);
        });
    }

    const setDrawerOpen = (open, restoreFocus = false) => {
        layout.classList.toggle('is-drawer-open', open);
        document.body.classList.toggle('drawer-open', open);
        if (backdrop) {
            backdrop.hidden = !open;
        }
        if (menuToggleBtn) {
            menuToggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        }
        if (open) {
            if (closeBtn) {
                closeBtn.focus();
            }
        } else if (restoreFocus && menuToggleBtn) {
            menuToggleBtn.focus();
        }
    };

    if (menuToggleBtn) {
        menuToggleBtn.addEventListener('click', () => {
            const isOpen = layout.classList.contains('is-drawer-open');
            setDrawerOpen(!isOpen, false);
        });
    }

    if (closeBtn) {
        closeBtn.addEventListener('click', () => setDrawerOpen(false, true));
    }

    if (backdrop) {
        backdrop.addEventListener('click', () => setDrawerOpen(false, true));
    }

    if (rail) {
        rail.querySelectorAll('a.rail-link').forEach((link) => {
            link.addEventListener('click', () => {
                if (layout.classList.contains('is-drawer-open')) {
                    setDrawerOpen(false, false);
                }
            });
        });
    }

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && layout.classList.contains('is-drawer-open')) {
            setDrawerOpen(false, true);
        }
    });

    if (typeof window.matchMedia === 'function') {
        const desktopMq = window.matchMedia('(min-width: 769px)');
        const handleDesktopSwitch = (e) => {
            if (e.matches && layout.classList.contains('is-drawer-open')) {
                setDrawerOpen(false, false);
            }
        };
        if (typeof desktopMq.addEventListener === 'function') {
            desktopMq.addEventListener('change', handleDesktopSwitch);
        } else if (typeof desktopMq.addListener === 'function') {
            desktopMq.addListener(handleDesktopSwitch);
        }
    }
})();
