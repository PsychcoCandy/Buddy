(() => {
    const status = document.getElementById('cart-bootstrap-status');
    if (!status) return;
    const csrfToken = status.dataset.csrfToken || '';
    const bootstrap = async () => {
        const response = await fetch('/cart-bootstrap', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
            body: new URLSearchParams({csrf_token: csrfToken})
        });
        if (!response.ok) throw new Error('bootstrap failed');
        status.textContent = '';
    };
    const runBootstrap = () => {
        if (navigator.locks) {
            return navigator.locks.request('buddy-cart-bootstrap', bootstrap);
        }
        window.__buddyCartBootstrapPromise = (
            window.__buddyCartBootstrapPromise || Promise.resolve()
        ).then(bootstrap);
        return window.__buddyCartBootstrapPromise;
    };
    runBootstrap().catch(() => {
        // Initial GET already sets the browser cookie on plain HTTP and non-JS clients.
    });
})();
