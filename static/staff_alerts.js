(() => {
    const POLL_INTERVAL_MS = 15000;
    const NEW_IDS_URL = '/current-orders/new-ids';
    const SOUND_PREF_KEY = 'buddy_staff_sound_enabled';
    const ANNOUNCED_KEY_PREFIX = 'buddy_staff_announced_orders:';
    const MAX_ANNOUNCED_IDS = 200;

    const layout = document.getElementById('staff-layout');
    if (!layout) return;

    const shopId = (layout.dataset.shopId || '').trim();
    const announcedKey = shopId ? `${ANNOUNCED_KEY_PREFIX}${shopId}` : '';

    const soundToggle = document.getElementById('sound-toggle');
    const soundLabel = document.getElementById('sound-toggle-label');
    const soundSwitchState = document.getElementById('sound-switch-state');
    const pageSoundStatus = document.getElementById('sound-status');
    const globalSoundPrompt = document.getElementById('staff-sound-prompt');

    const alertBanner = document.getElementById('staff-new-order-banner');
    const alertBannerText = document.getElementById('staff-new-order-text');
    const alertDismissBtn = document.getElementById('staff-new-order-dismiss');

    const soundStatusEl = pageSoundStatus || globalSoundPrompt;
    if (pageSoundStatus && globalSoundPrompt) {
        globalSoundPrompt.hidden = true;
    }

    const loadSoundPreference = () => {
        try {
            return window.localStorage.getItem(SOUND_PREF_KEY) !== 'false';
        } catch (_err) {
            return true;
        }
    };

    const saveSoundPreference = (enabled) => {
        try {
            window.localStorage.setItem(SOUND_PREF_KEY, enabled ? 'true' : 'false');
        } catch (_err) {
            // Ignore restricted storage environments.
        }
    };

    let soundEnabled = loadSoundPreference();
    let audioBlocked = false;
    let audioCtx = null;
    let stateChangeBound = false;
    let memoryAnnounced = null;

    const updateSoundUI = () => {
        if (soundToggle) {
            soundToggle.setAttribute('aria-checked', soundEnabled ? 'true' : 'false');
        }
        if (soundSwitchState) {
            soundSwitchState.textContent = soundEnabled ? 'On' : 'Off';
        }
        if (!soundStatusEl) return;
        if (!soundEnabled || !audioBlocked) {
            soundStatusEl.hidden = true;
            if (soundStatusEl === pageSoundStatus) {
                soundStatusEl.textContent = '';
                soundStatusEl.classList.remove('is-blocked');
                soundStatusEl.removeAttribute('role');
                soundStatusEl.removeAttribute('tabindex');
            }
            return;
        }
        soundStatusEl.hidden = false;
        soundStatusEl.textContent = 'Tap anywhere to turn on sound';
        soundStatusEl.classList.add('is-blocked');
        soundStatusEl.setAttribute('role', 'button');
        soundStatusEl.setAttribute('tabindex', '0');
    };

    const setAudioBlocked = (blocked) => {
        if (audioBlocked === blocked) return;
        audioBlocked = blocked;
        updateSoundUI();
    };

    const bindAudioStateListener = (ctx) => {
        if (!ctx || stateChangeBound) return;
        stateChangeBound = true;
        if (typeof ctx.addEventListener === 'function') {
            ctx.addEventListener('statechange', () => {
                if (!soundEnabled) return;
                setAudioBlocked(ctx.state !== 'running');
            });
        }
    };

    const tryStartAudioContextSync = (fromUserGesture) => {
        const AudioCtor = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtor) {
            setAudioBlocked(true);
            return { ctx: null, ready: false };
        }
        try {
            if (!audioCtx) {
                audioCtx = new AudioCtor();
                bindAudioStateListener(audioCtx);
            }
        } catch (_err) {
            setAudioBlocked(true);
            return { ctx: null, ready: false };
        }
        if (audioCtx.state === 'running') {
            setAudioBlocked(false);
            return { ctx: audioCtx, ready: true };
        }
        if (!fromUserGesture) {
            setAudioBlocked(true);
        }
        return { ctx: audioCtx, ready: false };
    };

    const ensureAudioContext = (fromUserGesture = false) => {
        const { ctx, ready } = tryStartAudioContextSync(fromUserGesture);
        if (ready) {
            return Promise.resolve(ctx);
        }
        if (!ctx || typeof ctx.resume !== 'function') {
            setAudioBlocked(true);
            return Promise.resolve(null);
        }

        let settled = false;
        let pendingTimer = null;
        if (fromUserGesture && typeof window.setTimeout === 'function') {
            pendingTimer = window.setTimeout(() => {
                if (!settled && soundEnabled && (!audioCtx || audioCtx.state !== 'running')) {
                    setAudioBlocked(true);
                }
            }, 300);
        }

        try {
            return Promise.resolve(ctx.resume())
                .then(() => {
                    settled = true;
                    if (pendingTimer !== null && typeof window.clearTimeout === 'function') {
                        window.clearTimeout(pendingTimer);
                    }
                    if (!soundEnabled) return null;
                    if (audioCtx && audioCtx.state === 'running') {
                        setAudioBlocked(false);
                        return audioCtx;
                    }
                    setAudioBlocked(true);
                    return null;
                })
                .catch(() => {
                    settled = true;
                    if (pendingTimer !== null && typeof window.clearTimeout === 'function') {
                        window.clearTimeout(pendingTimer);
                    }
                    if (soundEnabled) {
                        setAudioBlocked(true);
                    }
                    return null;
                });
        } catch (_err) {
            settled = true;
            if (pendingTimer !== null && typeof window.clearTimeout === 'function') {
                window.clearTimeout(pendingTimer);
            }
            setAudioBlocked(true);
            return Promise.resolve(null);
        }
    };

    const playBellRing = (ctx) => {
        if (!soundEnabled || !ctx || ctx.state !== 'running') {
            if (soundEnabled) setAudioBlocked(true);
            return false;
        }
        try {
            const now = ctx.currentTime;
            const ringDuration = 1.05;
            const strikeInterval = 0.046;
            const strikeDecay = 0.038;

            const masterGain = ctx.createGain();
            masterGain.gain.setValueAtTime(0.65, now);
            masterGain.gain.setValueAtTime(0.65, now + 0.74);
            masterGain.gain.exponentialRampToValueAtTime(0.001, now + 1.02);
            masterGain.connect(ctx.destination);

            [
                { freq: 1567.98, offset: 0, peak: 0.9 },
                { freq: 2093.0, offset: strikeInterval / 2, peak: 0.85 },
            ].forEach(({ freq, offset, peak }) => {
                const osc = ctx.createOscillator();
                const bellGain = ctx.createGain();
                osc.type = 'triangle';
                osc.frequency.setValueAtTime(freq, now);

                if (offset > 0) {
                    bellGain.gain.setValueAtTime(0.12, now);
                }
                for (let t = offset; t < 0.94; t += strikeInterval) {
                    bellGain.gain.setValueAtTime(peak, now + t);
                    bellGain.gain.exponentialRampToValueAtTime(0.12, now + t + strikeDecay);
                }

                osc.connect(bellGain);
                bellGain.connect(masterGain);
                osc.start(now);
                osc.stop(now + ringDuration);
            });
            setAudioBlocked(false);
            return true;
        } catch (_err) {
            setAudioBlocked(true);
            return false;
        }
    };

    const playAlertSound = (fromUserGesture = false) => {
        if (!soundEnabled) return Promise.resolve(false);
        const { ctx, ready } = tryStartAudioContextSync(fromUserGesture);
        if (ready) {
            return Promise.resolve(playBellRing(ctx));
        }
        return ensureAudioContext(fromUserGesture).then((resumedCtx) => {
            if (!soundEnabled) return false;
            if (!resumedCtx || resumedCtx.state !== 'running') {
                setAudioBlocked(true);
                return false;
            }
            return playBellRing(resumedCtx);
        });
    };

    const unlockBlockedAudio = (playConfirmation) => {
        if (!soundEnabled || !audioBlocked) return;
        if (playConfirmation) {
            playAlertSound(true);
            return;
        }
        ensureAudioContext(true);
    };

    if (soundToggle) {
        soundToggle.addEventListener('click', () => {
            soundEnabled = !soundEnabled;
            saveSoundPreference(soundEnabled);
            if (!soundEnabled) {
                audioBlocked = false;
                updateSoundUI();
                return;
            }
            audioBlocked = false;
            updateSoundUI();
            playAlertSound(true);
        });
    }

    if (soundStatusEl) {
        soundStatusEl.addEventListener('click', () => {
            unlockBlockedAudio(true);
        });

        soundStatusEl.addEventListener('keydown', (event) => {
            if (!soundEnabled || !audioBlocked) return;
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                unlockBlockedAudio(true);
            }
        });
    }

    const isTargetWithin = (el, target) =>
        Boolean(el && (target === el || (typeof el.contains === 'function' && el.contains(target))));

    const handlePageGestureForSound = (event) => {
        if (!soundEnabled || !audioBlocked) return;
        const target = event ? event.target : null;
        if (
            target &&
            (isTargetWithin(soundToggle, target) ||
                isTargetWithin(soundLabel, target) ||
                isTargetWithin(soundStatusEl, target))
        ) {
            return;
        }
        unlockBlockedAudio(false);
    };

    document.addEventListener('click', handlePageGestureForSound);
    document.addEventListener('touchstart', handlePageGestureForSound, { passive: true });
    document.addEventListener('keydown', handlePageGestureForSound);

    if (typeof window.addEventListener === 'function') {
        window.addEventListener('storage', (event) => {
            if (!event || event.key !== SOUND_PREF_KEY) return;
            soundEnabled = event.newValue !== 'false';
            if (!soundEnabled) {
                audioBlocked = false;
                updateSoundUI();
                return;
            }
            updateSoundUI();
            ensureAudioContext(false);
        });
    }

    updateSoundUI();
    if (soundEnabled) {
        ensureAudioContext(false);
    }

    const loadAnnouncedIds = () => {
        if (announcedKey) {
            try {
                const raw = window.localStorage.getItem(announcedKey);
                if (raw === null) return null;
                const parsed = JSON.parse(raw);
                if (!Array.isArray(parsed)) return null;
                return parsed
                    .map((val) => Number(val))
                    .filter((num) => Number.isInteger(num) && num > 0);
            } catch (_err) {
                // Fall back to in-memory tracking if storage is blocked.
            }
        }
        return memoryAnnounced;
    };

    const saveAnnouncedIds = (idsList) => {
        const deduped = [];
        const seen = new Set();
        idsList.forEach((id) => {
            const num = Number(id);
            if (Number.isInteger(num) && num > 0 && !seen.has(num)) {
                seen.add(num);
                deduped.push(num);
            }
        });
        const bounded = deduped.slice(-MAX_ANNOUNCED_IDS);
        memoryAnnounced = bounded;
        if (announcedKey) {
            try {
                window.localStorage.setItem(announcedKey, JSON.stringify(bounded));
            } catch (_err) {
                // Ignore restricted storage environments.
            }
        }
    };

    const showNewOrderBanner = (newlyArrived) => {
        if (!alertBanner || !alertBannerText || !newlyArrived.length) return;
        const primaryId = newlyArrived[0];
        alertBannerText.textContent =
            newlyArrived.length > 1
                ? `New order #${primaryId} (+${newlyArrived.length - 1} more)`
                : `New order #${primaryId}`;
        alertBanner.hidden = false;
    };

    if (alertDismissBtn && alertBanner) {
        alertDismissBtn.addEventListener('click', () => {
            alertBanner.hidden = true;
        });
    }

    let pollInFlight = false;
    const pollNewOrderIds = async () => {
        if (pollInFlight) return;
        pollInFlight = true;
        try {
            const response = await fetch(NEW_IDS_URL, {
                credentials: 'same-origin',
                headers: { Accept: 'application/json' },
            });
            const contentType = response.headers.get('content-type') || '';
            if (!response.ok || !contentType.includes('application/json')) {
                return;
            }
            const data = await response.json();
            if (!data || !Array.isArray(data.order_ids)) {
                return;
            }

            const currentNewIds = data.order_ids
                .map((val) => Number(val))
                .filter((num) => Number.isInteger(num) && num > 0);

            const existingList = loadAnnouncedIds();
            if (existingList === null) {
                saveAnnouncedIds(currentNewIds.slice().reverse());
                return;
            }

            const knownSet = new Set(existingList);
            const newlyArrived = currentNewIds.filter((id) => !knownSet.has(id));
            if (newlyArrived.length === 0) {
                return;
            }

            saveAnnouncedIds([...existingList, ...newlyArrived.slice().reverse()]);
            showNewOrderBanner(newlyArrived);
            playAlertSound(false);
        } catch (_err) {
            // Keep existing form state and retry on the next 15s interval.
        } finally {
            pollInFlight = false;
        }
    };

    pollNewOrderIds();
    setInterval(pollNewOrderIds, POLL_INTERVAL_MS);
})();
