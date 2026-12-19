/* Runtime IP switcher & auto-fallback state sync across cards, Status modal, Monitoring and SSH tools. */
(function () {
    const i18n = Object.assign({
        auto: 'Авто',
        manual: 'Вручную',
        main: 'основной',
        mesh: 'mesh',
        lan: 'LAN',
        direct: 'прямой',
        probing: 'Проверяю адреса…',
        switched: 'Активный IP:',
        probeDone: 'Проверка завершена',
        noneReachable: 'Ни один адрес не ответил',
        switchError: 'Не удалось переключить адрес',
        panelHint: 'Откроется через',
    }, window.SERVER_ADDRESS_I18N || {});

    const stateStore = new Map();       // serverId -> {mode, active_address, active_label, addresses, ...}
    const reachStore = new Map();       // serverId -> {ip: {reachable, latency_ms}}

    function labelText(label) {
        if (label === 'main') return i18n.main;
        if (label === 'mesh') return i18n.mesh;
        if (label === 'lan') return i18n.lan;
        if (label === 'direct') return i18n.direct;
        return label || '';
    }

    function findEntry(state, addr) {
        const list = (state && state.addresses) || [];
        return list.find(item => item.address === addr) || null;
    }

    function formatAddressWithTag(addr, entry, reach) {
        if (!addr) return '';
        const parts = [];
        if (entry && entry.label) parts.push(labelText(entry.label));
        if (reach) {
            if (reach.reachable) {
                parts.push(typeof reach.latency_ms === 'number' ? `${reach.latency_ms} ms` : 'OK');
            } else {
                parts.push('✕');
            }
        }
        return parts.length ? `${addr} (${parts.join(' · ')})` : addr;
    }

    function formatAutoLabel(state, reachMap) {
        const active = (state && state.active_address) || '';
        if (!active) return i18n.auto;
        const entry = findEntry(state, active);
        const reach = reachMap && reachMap[active];
        const tag = entry && !entry.is_main ? ` · ${labelText(entry.label)}` : '';
        const rtt = reach && reach.reachable && typeof reach.latency_ms === 'number' ? ` · ${reach.latency_ms} ms` : '';
        return `${i18n.auto} (${active}${tag}${rtt})`;
    }

    function storeState(serverId, patch) {
        const id = String(serverId);
        const prev = stateStore.get(id) || {};
        const next = Object.assign({}, prev, patch);
        if (next.active_address && next.addresses && !next.active_label) {
            const entry = findEntry(next, next.active_address);
            if (entry) next.active_label = entry.label;
        }
        stateStore.set(id, next);
        if (patch && patch.reachability) {
            reachStore.set(id, patch.reachability);
        }
        return next;
    }

    function getState(serverId) {
        return stateStore.get(String(serverId)) || null;
    }

    function getReachability(serverId) {
        return reachStore.get(String(serverId)) || null;
    }

    function rewriteUrlHostClient(baseUrl, addresses, targetAddress) {
        if (!baseUrl || !targetAddress) return baseUrl || '';
        try {
            const parsed = new URL(baseUrl);
            const host = (parsed.hostname || '').replace(/^\[|\]$/g, '').toLowerCase();
            const known = (addresses || []).map(item => String(item.address || '').toLowerCase());
            if (!known.includes(host) || host === targetAddress.toLowerCase()) return baseUrl;
            const formatted = targetAddress.includes(':') && !targetAddress.startsWith('[')
                ? `[${targetAddress}]` : targetAddress;
            parsed.hostname = formatted;
            return parsed.toString();
        } catch (_) {
            return baseUrl;
        }
    }

    function renderSelectSwitcher(root, state, reachMap) {
        const select = root.querySelector('.address-switcher-select');
        if (!select || !state || !state.addresses || !state.addresses.length) return;
        const currentValue = state.mode === 'manual' && state.preferred_address
            ? state.preferred_address : '';

        select.replaceChildren();
        const autoOpt = document.createElement('option');
        autoOpt.value = '';
        autoOpt.textContent = formatAutoLabel(state, reachMap);
        select.appendChild(autoOpt);

        state.addresses.forEach(entry => {
            const opt = document.createElement('option');
            opt.value = entry.address;
            opt.textContent = formatAddressWithTag(entry.address, entry, reachMap && reachMap[entry.address]);
            select.appendChild(opt);
        });
        select.value = currentValue;
        root.dataset.activeAddress = state.active_address || '';
        root.dataset.addressMode = state.mode || 'auto';
    }

    function renderCardBar(bar, state, reachMap) {
        if (!bar || !state) return;
        const active = state.active_address || '';
        const mode = state.mode || 'auto';

        const autoBtn = bar.querySelector('[data-address-choice="auto"]');
        if (autoBtn) {
            autoBtn.classList.toggle('is-active', mode === 'auto');
            autoBtn.setAttribute('aria-pressed', mode === 'auto' ? 'true' : 'false');
        }

        bar.querySelectorAll('[data-address-choice]:not([data-address-choice="auto"])').forEach(btn => {
            const addr = btn.getAttribute('data-address-choice');
            const isSelected = mode === 'manual' && addr === active;
            const isAutoActive = mode === 'auto' && addr === active;
            btn.classList.toggle('is-active', isSelected);
            btn.classList.toggle('is-auto-active', isAutoActive);
            btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');

            const dot = btn.querySelector('.card-address-dot');
            const rtt = btn.querySelector('.card-address-rtt');
            const info = reachMap && reachMap[addr];
            if (dot) {
                dot.classList.remove('is-ok', 'is-down');
                if (info) dot.classList.add(info.reachable ? 'is-ok' : 'is-down');
            }
            if (rtt) {
                if (info && info.reachable && typeof info.latency_ms === 'number') {
                    rtt.textContent = `${info.latency_ms}ms`;
                    rtt.hidden = false;
                } else if (info && !info.reachable) {
                    rtt.textContent = '✕';
                    rtt.hidden = false;
                } else {
                    rtt.textContent = '';
                    rtt.hidden = true;
                }
            }
        });
    }

    function syncCardDom(serverId, state, extraPayload) {
        const id = String(serverId);
        const items = document.querySelectorAll(`.server-board-item[data-server-id="${CSS.escape(id)}"]`);
        if (!items.length || !state) return;
        const active = state.active_address || '';
        const entry = findEntry(state, active);
        const reachMap = getReachability(id);

        items.forEach(item => {
            item.dataset.activeIp = active;
            item.dataset.addressMode = state.mode || 'auto';

            // Compact card IP + tag
            item.querySelectorAll('.js-card-active-ip').forEach(el => {
                el.textContent = active;
            });
            item.querySelectorAll('.js-card-active-tag').forEach(el => {
                if (entry && !entry.is_main) {
                    el.textContent = labelText(entry.label);
                    el.hidden = false;
                } else {
                    el.textContent = '';
                    el.hidden = true;
                }
            });

            // Status button attribute
            item.querySelectorAll('.btn-show-stats').forEach(btn => {
                btn.setAttribute('data-server-ip', active);
            });

            // Card pill bar
            item.querySelectorAll('[data-card-address-bar]').forEach(bar => {
                renderCardBar(bar, state, reachMap);
            });

            // SSH commands
            const sshCmds = extraPayload && extraPayload.ssh_commands;
            if (sshCmds) {
                if (sshCmds.login) {
                    const loginBtn = item.querySelector('[data-ssh-login-btn]');
                    const loginText = item.querySelector('[data-ssh-login-cmd]');
                    if (loginBtn) loginBtn.setAttribute('data-copy-value', sshCmds.login);
                    if (loginText) loginText.textContent = sshCmds.login;
                }
                if (sshCmds.root) {
                    const rootBtn = item.querySelector('[data-ssh-root-btn]');
                    const rootText = item.querySelector('[data-ssh-root-cmd]');
                    if (rootBtn) rootBtn.setAttribute('data-copy-value', sshCmds.root);
                    if (rootText) rootText.textContent = sshCmds.root;
                }
            }

            // Panel URL
            const panelLink = item.querySelector('[data-panel-link]');
            if (panelLink) {
                const baseUrl = panelLink.getAttribute('data-base-panel-url') || '';
                const nextUrl = (extraPayload && extraPayload.panel_url)
                    || rewriteUrlHostClient(baseUrl, state.addresses, active);
                if (nextUrl) panelLink.href = nextUrl;
                const panelHint = item.querySelector('[data-panel-url-hint]');
                if (panelHint) {
                    if (nextUrl && baseUrl && nextUrl !== baseUrl) {
                        panelHint.textContent = `${i18n.panelHint} ${active}`;
                        panelHint.hidden = false;
                    } else {
                        panelHint.textContent = '';
                        panelHint.hidden = true;
                    }
                }
            }

            // Check IP / IP owner links
            const checkBtn = item.querySelector('[data-check-ip-btn]');
            if (checkBtn && active) {
                checkBtn.setAttribute('data-check-ip', active);
            }
            const ownerLink = item.querySelector('[data-ip-owner-link]');
            if (ownerLink && active) {
                const tpl = ownerLink.getAttribute('data-url-template') || '';
                if (tpl) ownerLink.href = tpl.replace('{ip}', encodeURIComponent(active));
            }
        });
    }

    function syncAllWidgets(serverId, payload) {
        const id = String(serverId);
        const state = storeState(id, payload);
        const reachMap = getReachability(id);
        document.querySelectorAll(`[data-address-switcher][data-server-id="${CSS.escape(id)}"]`).forEach(root => {
            renderSelectSwitcher(root, state, reachMap);
        });
        syncCardDom(id, state, payload);
        window.dispatchEvent(new CustomEvent('server-address-changed', {
            detail: Object.assign({}, payload, {server_id: id, state, reachability: reachMap}),
        }));
        return state;
    }

    async function setAddress(serverId, value, options = {}) {
        const id = String(serverId);
        const isAuto = !value || value === 'auto';
        const body = isAuto
            ? {mode: 'auto', probe: options.probe !== false}
            : {address: value};
        const response = await fetch(`/api/server/${encodeURIComponent(id)}/address`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', Accept: 'application/json'},
            body: JSON.stringify(body),
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            throw new Error((data && data.error) || i18n.switchError);
        }
        syncAllWidgets(id, data);
        return data;
    }

    async function probe(serverId) {
        const id = String(serverId);
        const response = await fetch(`/api/server/${encodeURIComponent(id)}/address?probe=1`, {
            cache: 'no-store',
            headers: {Accept: 'application/json'},
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            throw new Error((data && data.error) || i18n.switchError);
        }
        syncAllWidgets(id, data);
        return data;
    }

    async function fetchState(serverId) {
        const id = String(serverId);
        const response = await fetch(`/api/server/${encodeURIComponent(id)}/address`, {
            cache: 'no-store',
            headers: {Accept: 'application/json'},
        });
        const data = await response.json();
        if (!response.ok || !data.success) return null;
        syncAllWidgets(id, data);
        return data;
    }

    function notifyActive(serverId, activeAddress, addressMode) {
        if (!serverId || !activeAddress) return;
        const id = String(serverId);
        const prev = getState(id) || {};
        const entry = findEntry(prev, activeAddress);
        const changed = prev.active_address !== activeAddress || (addressMode && prev.mode !== addressMode);
        const patch = {
            active_address: activeAddress,
            active_label: entry ? entry.label : (prev.active_label || 'main'),
        };
        if (addressMode) {
            patch.mode = addressMode;
            patch.preferred_address = addressMode === 'manual' ? activeAddress : null;
        }
        const next = storeState(id, patch);
        const reachMap = getReachability(id);
        document.querySelectorAll(`[data-address-switcher][data-server-id="${CSS.escape(id)}"]`).forEach(root => {
            renderSelectSwitcher(root, next, reachMap);
        });
        syncCardDom(id, next, null);
        if (changed) {
            // Refresh SSH commands & rewritten panel URL if a card exists on the page
            if (document.querySelector(`.server-board-item[data-server-id="${CSS.escape(id)}"]`)) {
                fetchState(id).catch(() => {});
            }
            window.dispatchEvent(new CustomEvent('server-address-synced', {
                detail: {server_id: id, state: next},
            }));
        }
    }

    function bindSwitcher(root) {
        if (root.dataset.addressBound) return;
        root.dataset.addressBound = '1';
        const serverId = root.dataset.serverId;
        if (!serverId) return;
        try {
            const initial = JSON.parse(root.dataset.state || '{}');
            if (initial && initial.addresses) {
                const state = storeState(serverId, initial);
                renderSelectSwitcher(root, state, getReachability(serverId));
            }
        } catch (_) {}

        const select = root.querySelector('.address-switcher-select');
        const probeBtn = root.querySelector('.address-switcher-probe');
        const statusEl = root.querySelector('.address-switcher-status');

        function setBusy(busy, msg) {
            if (select) select.disabled = busy;
            if (probeBtn) {
                probeBtn.disabled = busy;
                probeBtn.classList.toggle('is-probing', busy);
            }
            if (statusEl && msg !== undefined) statusEl.textContent = msg;
        }

        if (select) {
            select.addEventListener('change', async () => {
                const chosen = select.value;
                setBusy(true, chosen ? '' : i18n.probing);
                try {
                    const data = await setAddress(serverId, chosen, {probe: !chosen});
                    setBusy(false, '');
                    if (!chosen && data.reachability) {
                        const anyOk = Object.values(data.reachability).some(item => item && item.reachable);
                        if (!anyOk && statusEl) statusEl.textContent = i18n.noneReachable;
                    }
                } catch (err) {
                    setBusy(false, err.message || i18n.switchError);
                    const state = getState(serverId);
                    if (state) renderSelectSwitcher(root, state, getReachability(serverId));
                }
            });
        }

        if (probeBtn) {
            probeBtn.addEventListener('click', async () => {
                setBusy(true, i18n.probing);
                try {
                    const data = await probe(serverId);
                    const anyOk = data.reachability && Object.values(data.reachability).some(item => item && item.reachable);
                    setBusy(false, anyOk ? '' : i18n.noneReachable);
                } catch (err) {
                    setBusy(false, err.message || i18n.switchError);
                }
            });
        }
    }

    function bindCardBar(bar) {
        if (bar.dataset.addressBound) return;
        bar.dataset.addressBound = '1';
        const serverId = bar.dataset.serverId;
        if (!serverId) return;
        try {
            const initial = JSON.parse(bar.dataset.state || '{}');
            if (initial && initial.addresses) {
                const state = storeState(serverId, initial);
                renderCardBar(bar, state, getReachability(serverId));
            }
        } catch (_) {}

        const statusEl = bar.querySelector('.card-address-status');
        const setBusy = (busy, msg) => {
            bar.querySelectorAll('button').forEach(btn => { btn.disabled = busy; });
            const probeBtn = bar.querySelector('[data-address-probe]');
            if (probeBtn) probeBtn.classList.toggle('is-probing', busy);
            if (statusEl && msg !== undefined) statusEl.textContent = msg;
        };

        bar.addEventListener('click', async event => {
            const probeBtn = event.target.closest('[data-address-probe]');
            if (probeBtn) {
                event.stopPropagation();
                setBusy(true, i18n.probing);
                try {
                    const data = await probe(serverId);
                    const anyOk = data.reachability && Object.values(data.reachability).some(item => item && item.reachable);
                    setBusy(false, anyOk ? '' : i18n.noneReachable);
                } catch (err) {
                    setBusy(false, err.message || i18n.switchError);
                }
                return;
            }
            const choiceBtn = event.target.closest('[data-address-choice]');
            if (!choiceBtn) return;
            event.stopPropagation();
            const choice = choiceBtn.getAttribute('data-address-choice');
            setBusy(true, choice === 'auto' ? i18n.probing : '');
            try {
                const data = await setAddress(serverId, choice === 'auto' ? '' : choice, {probe: choice === 'auto'});
                const anyOk = !data.reachability || Object.values(data.reachability).some(item => item && item.reachable);
                setBusy(false, anyOk ? '' : i18n.noneReachable);
            } catch (err) {
                setBusy(false, err.message || i18n.switchError);
            }
        });
    }

    function init() {
        document.querySelectorAll('.server-board-item[data-address-state]').forEach(item => {
            try {
                const state = JSON.parse(item.dataset.addressState || '{}');
                if (state && state.addresses) storeState(item.dataset.serverId, state);
            } catch (_) {}
        });
        document.querySelectorAll('[data-address-switcher]').forEach(bindSwitcher);
        document.querySelectorAll('[data-card-address-bar]').forEach(bindCardBar);
    }

    document.addEventListener('DOMContentLoaded', init);

    window.ServerAddress = {
        i18n,
        labelText,
        formatAddressWithTag,
        formatAutoLabel,
        getState,
        getReachability,
        storeState,
        setAddress,
        probe,
        fetchState,
        notifyActive,
        renderSelectSwitcher,
        bindSwitcher,
        init,
    };
})();
