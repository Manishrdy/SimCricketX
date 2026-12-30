/* Admin · Unverified users cleanup console */
(() => {
    const root = document.getElementById('uv');
    if (!root) return;

    const API = root.dataset.api;
    const CSRF = root.dataset.csrf;
    const USER_URL = root.dataset.userUrl;
    const TOAST_KEY = 'uv-cleanup-result';
    const TYPE_TO_CONFIRM_OVER = 5;

    const $ = (sel, el = root) => el.querySelector(sel);
    const $$ = (sel, el = root) => Array.from(el.querySelectorAll(sel));
    const el = (tag, cls, text) => {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text != null) node.textContent = text;
        return node;
    };
    const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;

    const form = $('#uv-form');
    const customWrap = $('.uv-custom');
    const customInput = $('#uv-custom-days');
    const refreshBtn = $('.uv-refresh');
    const status = $('.uv-status');
    const domainsBox = $('.uv-domains');
    const toolbar = $('.uv-toolbar');
    const allBox = $('#uv-all');
    const visibleHint = $('.uv-visible-hint');
    const search = $('#uv-search');
    const sortBtn = $('.uv-sort');
    const list = $('#uv-list');
    const bulkbar = $('.uv-bulkbar');
    const bulkCount = $('.uv-bulk-count strong');
    const modal = $('#uv-modal');
    const toast = $('.uv-toast');
    const bars = $$('.uv-bar');
    const kpis = $$('.uv-kpi[data-kpi-mode]');

    const state = {
        users: [],          // last preview (server order: oldest first)
        selected: new Set(),
        newestFirst: false,
        lastClicked: null,
        query: { mode: 'within', days: 7 },
        token: 0,
    };

    /* ── KPI count-up ─────────────────────────────────────────────── */
    const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!reduceMotion) {
        for (const node of $$('[data-countup]')) {
            const target = Number(node.dataset.countup) || 0;
            if (target < 2) continue;
            const start = performance.now();
            const tick = now => {
                const p = Math.min(1, (now - start) / 700);
                node.textContent = Math.round(target * (1 - Math.pow(1 - p, 3))).toLocaleString();
                if (p < 1) requestAnimationFrame(tick);
            };
            requestAnimationFrame(tick);
        }
    }

    /* ── Query handling ───────────────────────────────────────────── */
    function readQuery() {
        const mode = form.elements.mode.value;
        const preset = form.elements.days.value;
        const isCustom = preset === 'custom';
        customWrap.hidden = !isCustom;
        let days = Number(isCustom ? customInput.value : preset);
        const valid = Number.isInteger(days) && days >= 1;
        customInput.setAttribute('aria-invalid', String(isCustom && customInput.value !== '' && !valid));
        return valid ? { mode, days } : null;
    }

    function describeWindow({ mode, days }) {
        const span = days === 1 ? '24 hours' : plural(days, 'day');
        return mode === 'within' ? `registered in the last ${span}` : `registered more than ${span} ago`;
    }

    function highlightBars(query) {
        for (const bar of bars) {
            const d = Number(bar.dataset.days);
            const inWindow = query && (query.mode === 'within' ? d <= query.days : d > query.days);
            bar.classList.toggle('is-dim', Boolean(query) && !inWindow);
            bar.classList.toggle('is-selected', Boolean(query) && query.mode === 'within' && d === query.days);
        }
        for (const kpi of kpis) {
            const match = Boolean(query) && kpi.dataset.kpiMode === query.mode && Number(kpi.dataset.kpiDays) === query.days;
            kpi.classList.toggle('is-active', match);
            kpi.setAttribute('aria-pressed', String(match));
        }
    }

    function applyQuery(mode, days) {
        form.elements.mode.value = mode;
        const preset = $$('input[name=days]', form).find(r => r.value === String(days));
        if (preset) {
            preset.checked = true;
            customWrap.hidden = true;
        } else {
            $$('input[name=days]', form).find(r => r.value === 'custom').checked = true;
            customInput.value = days;
            customWrap.hidden = false;
        }
    }

    async function api(body) {
        const response = await fetch(API, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': CSRF },
            body: JSON.stringify(body),
        });
        let data = {};
        try { data = await response.json(); } catch { /* non-JSON error page */ }
        if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
        return data;
    }

    const windowBody = q => (q.mode === 'within' ? { last_days: q.days } : { min_days: q.days });

    /* ── Preview ──────────────────────────────────────────────────── */
    async function preview() {
        const query = readQuery();
        highlightBars(query);
        state.selected.clear();
        state.lastClicked = null;
        if (!query) {
            renderMessage('fa-keyboard', 'Enter a number of days', 'Custom windows need a whole number of at least 1.');
            status.textContent = '';
            domainsBox.replaceChildren();
            toolbar.hidden = true;
            syncSelection();
            return;
        }
        state.query = query;
        const token = ++state.token;
        refreshBtn.classList.add('is-spinning');
        status.classList.remove('is-error');
        status.textContent = 'Checking accounts…';
        renderSkeleton();
        try {
            const data = await api(windowBody(query));
            if (token !== state.token) return;   // a newer request superseded this one
            state.users = data.users || [];
            renderAll();
        } catch (err) {
            if (token !== state.token) return;
            state.users = [];
            toolbar.hidden = true;
            domainsBox.replaceChildren();
            status.classList.add('is-error');
            status.textContent = 'Could not load users.';
            renderMessage('fa-plug-circle-exclamation', 'Preview unavailable',
                `${err.message}. Check your session and try again.`, true);
            syncSelection();
        } finally {
            if (token === state.token) refreshBtn.classList.remove('is-spinning');
        }
    }

    let debounce;
    const schedulePreview = (delay = 220) => {
        clearTimeout(debounce);
        debounce = setTimeout(preview, delay);
    };

    /* ── Rendering ────────────────────────────────────────────────── */
    function renderSkeleton() {
        const rows = Array.from({ length: 5 }, () => {
            const row = el('div', 'uv-row uv-skel');
            row.append(el('span', 'uv-box'), el('span', 'uv-avatar'));
            const id = el('span', 'uv-id');
            const a = el('span', 'sk'); a.style.width = `${40 + Math.random() * 30}%`;
            const b = el('span', 'sk'); b.style.width = '28%'; b.style.height = '8px';
            id.append(a, b);
            const age = el('span', 'uv-age'); const c = el('span', 'sk'); c.style.width = '70%'; age.append(c);
            row.append(id, age);
            return row;
        });
        list.replaceChildren(...rows);
    }

    function renderMessage(icon, title, text, isError = false) {
        const box = el('div', 'uv-empty' + (isError ? ' is-error' : ''));
        const ic = el('div', 'uv-empty-icon');
        ic.append(el('i', `fas ${icon}`));
        box.append(ic, el('h3', null, title), el('p', null, text));
        list.replaceChildren(box);
    }

    function hue(text) {
        let h = 0;
        for (const ch of text) h = (h * 31 + ch.charCodeAt(0)) % 360;
        return h;
    }

    function initials(email) {
        const local = email.split('@')[0].replace(/[^a-z0-9]+/gi, ' ').trim();
        const parts = local.split(' ').filter(Boolean);
        return ((parts[0]?.[0] || email[0]) + (parts[1]?.[0] || parts[0]?.[1] || '')).toUpperCase();
    }

    function tone(days) {
        if (days < 2) return ['fresh', 'Fresh'];
        if (days < 30) return ['pending', 'Pending'];
        return ['stale', 'Stale'];
    }

    const dateFmt = new Intl.DateTimeFormat(undefined, {
        day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC',
    });

    function emailNode(email, needle) {
        const node = el('span', 'uv-email');
        node.title = email;
        const at = email.indexOf('@');
        const parts = [[email.slice(0, at), ''], [email.slice(at), 'at']];
        for (const [text, cls] of parts) {
            const span = cls ? el('span', cls) : document.createDocumentFragment();
            const idx = needle ? text.toLowerCase().indexOf(needle) : -1;
            if (idx < 0) {
                span.append(text);
            } else {
                span.append(text.slice(0, idx), el('mark', null, text.slice(idx, idx + needle.length)), text.slice(idx + needle.length));
            }
            node.append(span);
        }
        return node;
    }

    function visibleUsers() {
        const needle = search.value.trim().toLowerCase();
        let rows = needle ? state.users.filter(u => u.email.includes(needle)) : state.users.slice();
        if (state.newestFirst) rows.reverse();
        return rows;
    }

    function renderAll() {
        const total = state.users.length;
        const q = state.query;
        if (!total) {
            toolbar.hidden = true;
            domainsBox.replaceChildren();
            status.innerHTML = '';
            status.append('No unverified accounts ', el('strong', null, describeWindow(q)), '.');
            renderMessage('fa-circle-check', 'All clear',
                `Nobody ${describeWindow(q)} is waiting on email verification. Try a wider window.`);
            syncSelection();
            return;
        }
        toolbar.hidden = false;
        status.replaceChildren(el('strong', null, plural(total, 'account')), ` ${describeWindow(q)}`);
        renderDomains();
        renderRows();
    }

    function renderDomains() {
        const counts = new Map();
        for (const { email } of state.users) {
            const d = email.slice(email.indexOf('@') + 1);
            counts.set(d, (counts.get(d) || 0) + 1);
        }
        const top = [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 4);
        const current = search.value.trim().toLowerCase();
        domainsBox.replaceChildren(...(counts.size > 1 || top[0]?.[1] > 1 ? top : []).map(([domain, n]) => {
            const chip = el('button', 'uv-domain-chip');
            chip.type = 'button';
            chip.dataset.domain = domain;
            chip.classList.toggle('is-active', current === '@' + domain);
            chip.title = `Filter to @${domain}`;
            chip.append('@' + domain, el('b', null, String(n)));
            return chip;
        }));
    }

    function renderRows() {
        const rows = visibleUsers();
        const needle = search.value.trim().toLowerCase();
        const maxDays = Math.max(1, ...state.users.map(u => u.days_since_registration));
        if (!rows.length) {
            renderMessage('fa-magnifying-glass', 'No matches', `No account in this window contains “${search.value.trim()}”.`);
        } else {
            list.replaceChildren(...rows.map((u, i) => {
                const [toneKey, toneLabel] = tone(u.days_since_registration);
                const row = el('label', 'uv-row');
                row.dataset.tone = toneKey;
                row.dataset.email = u.email;
                row.style.setProperty('--i', i);

                const box = el('input');
                box.type = 'checkbox';
                box.value = u.email;
                box.checked = state.selected.has(u.email);
                box.setAttribute('aria-label', `Select ${u.email}`);

                const avatar = el('span', 'uv-avatar', initials(u.email));
                avatar.style.setProperty('--hue', hue(u.email));
                avatar.setAttribute('aria-hidden', 'true');

                const id = el('span', 'uv-id');
                const joined = el('time', 'uv-meta', `Joined ${dateFmt.format(new Date(u.created_at))} UTC`);
                joined.dateTime = u.created_at;
                id.append(emailNode(u.email, needle), joined);

                const age = el('span', 'uv-age');
                const d = u.days_since_registration;
                age.append(d === 0 ? 'Today' : `${plural(d, 'day')} ago`);
                const track = el('span', 'uv-age-track');
                const fill = el('i');
                fill.style.setProperty('--w', `${Math.max(4, (d / maxDays) * 100)}%`);
                track.append(fill);
                age.append(track);

                const tag = el('span', 'uv-tag', toneLabel);
                const open = el('a', 'uv-open');
                open.href = USER_URL.replace('__EMAIL__', encodeURIComponent(u.email));
                open.title = 'Open user workspace';
                open.setAttribute('aria-label', `Open ${u.email}`);
                open.append(el('i', 'fas fa-arrow-up-right-from-square'));

                row.append(box, el('span', 'uv-box'), avatar, id, age, tag, open);
                return row;
            }));
        }
        syncSelection();
    }

    /* ── Selection ────────────────────────────────────────────────── */
    function syncSelection() {
        const boxes = $$('input[type=checkbox]', list);
        const checked = boxes.filter(b => b.checked).length;
        allBox.checked = boxes.length > 0 && checked === boxes.length;
        allBox.indeterminate = checked > 0 && checked < boxes.length;
        const filtered = boxes.length !== state.users.length;
        visibleHint.textContent = filtered ? ` (${boxes.length} shown)` : ` (${boxes.length})`;
        const n = state.selected.size;
        bulkbar.hidden = n === 0;
        bulkCount.textContent = n;
        $('.uv-bulk-delete').lastChild.textContent = ` Delete ${n === 1 ? 'account' : plural(n, 'account')}`;
    }

    let shiftHeld = false;
    list.addEventListener('click', e => {
        if (e.target.closest('.uv-open')) return;           // let the link navigate
        if (!e.target.matches('input[type=checkbox]') || e.isTrusted) shiftHeld = e.shiftKey;
    });
    list.addEventListener('change', e => {
        const box = e.target;
        if (!box.matches('input[type=checkbox]')) return;
        const boxes = $$('input[type=checkbox]', list);
        const idx = boxes.indexOf(box);
        const next = box.checked;
        if (shiftHeld && state.lastClicked != null && idx >= 0) {
            const [a, b] = [Math.min(idx, state.lastClicked), Math.max(idx, state.lastClicked)];
            for (const b2 of boxes.slice(a, b + 1)) setChecked(b2, next);
        } else {
            setChecked(box, next);
        }
        shiftHeld = false;
        state.lastClicked = idx;
        syncSelection();
    });
    function setChecked(box, on) {
        box.checked = on;
        if (on) state.selected.add(box.value); else state.selected.delete(box.value);
    }
    allBox.addEventListener('change', () => {
        for (const box of $$('input[type=checkbox]', list)) setChecked(box, allBox.checked);
        syncSelection();
    });
    $('.uv-bulk-clear').addEventListener('click', () => {
        state.selected.clear();
        for (const box of $$('input[type=checkbox]', list)) box.checked = false;
        syncSelection();
    });

    /* ── Filters, search, sort ────────────────────────────────────── */
    form.addEventListener('change', e => {
        if (e.target.name === 'days' && e.target.value === 'custom') {
            customWrap.hidden = false;
            customInput.focus();
        }
        if (e.target !== customInput) schedulePreview(0);
    });
    customInput.addEventListener('input', () => schedulePreview(450));
    form.addEventListener('submit', e => { e.preventDefault(); preview(); });

    for (const bar of bars) {
        bar.addEventListener('click', () => {
            applyQuery('within', bar.dataset.days);
            preview();
            $('.uv-console').scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' });
        });
    }
    for (const kpi of kpis) {
        kpi.addEventListener('click', () => {
            applyQuery(kpi.dataset.kpiMode, kpi.dataset.kpiDays);
            preview();
            $('.uv-console').scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' });
        });
    }

    search.addEventListener('input', () => { state.lastClicked = null; renderDomains(); renderRows(); });
    domainsBox.addEventListener('click', e => {
        const chip = e.target.closest('.uv-domain-chip');
        if (!chip) return;
        const value = '@' + chip.dataset.domain;
        search.value = search.value.trim().toLowerCase() === value ? '' : value;
        search.dispatchEvent(new Event('input'));
    });
    sortBtn.addEventListener('click', () => {
        state.newestFirst = !state.newestFirst;
        sortBtn.querySelector('span').textContent = state.newestFirst ? 'Newest first' : 'Oldest first';
        sortBtn.querySelector('i').className = state.newestFirst ? 'fas fa-arrow-down-wide-short' : 'fas fa-arrow-up-wide-short';
        state.lastClicked = null;
        renderRows();
    });

    document.addEventListener('keydown', e => {
        const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName);
        if (e.key === '/' && !typing && !toolbar.hidden && !modal.open) {
            e.preventDefault();
            search.focus();
        } else if (e.key === 'Escape' && document.activeElement === search && search.value) {
            search.value = '';
            search.dispatchEvent(new Event('input'));
        }
    });

    /* ── Delete flow ──────────────────────────────────────────────── */
    const typedWrap = $('.uv-modal-typed', modal);
    const typedInput = $('input', typedWrap);
    const confirmBtn = $('.uv-modal-confirm', modal);

    function openConfirm() {
        const emails = state.users.map(u => u.email).filter(e => state.selected.has(e));
        if (!emails.length) return;
        const n = emails.length;
        $('.uv-modal-title', modal).textContent = n === 1 ? 'Delete this account permanently?' : `Delete ${n} accounts permanently?`;
        const items = emails.slice(0, 6).map(e => el('li', null, e));
        if (n > 6) items.push(el('li', 'more', `and ${plural(n - 6, 'more account')}`));
        $('.uv-modal-list', modal).replaceChildren(...items);
        const needsTyping = n > TYPE_TO_CONFIRM_OVER;
        typedWrap.hidden = !needsTyping;
        typedInput.value = '';
        confirmBtn.disabled = needsTyping;
        $('span', confirmBtn).textContent = n === 1 ? 'Delete account' : `Delete ${n} accounts`;
        modal.returnValue = '';
        modal.showModal();
        (needsTyping ? typedInput : $('.a-btn-secondary', modal)).focus();
        modal.dataset.emails = JSON.stringify(emails);
    }
    typedInput.addEventListener('input', () => {
        confirmBtn.disabled = typedInput.value.trim().toUpperCase() !== 'DELETE';
    });
    typedInput.addEventListener('keydown', e => {
        if (e.key !== 'Enter') return;
        e.preventDefault();   // implicit submit would pick the first (Cancel) button
        if (!confirmBtn.disabled) modal.close('confirm');
    });
    modal.addEventListener('click', e => { if (e.target === modal) modal.close('cancel'); });
    modal.addEventListener('close', () => {
        if (modal.returnValue === 'confirm') runDelete(JSON.parse(modal.dataset.emails || '[]'));
    });
    $('.uv-bulk-delete').addEventListener('click', openConfirm);

    async function runDelete(emails) {
        if (!emails.length) return;
        const btn = $('.uv-bulk-delete');
        btn.disabled = true;
        btn.querySelector('i').className = 'fas fa-circle-notch fa-spin';
        status.textContent = `Deleting ${plural(emails.length, 'account')}…`;
        try {
            const data = await api({ ...windowBody(state.query), emails, confirm: true });
            const failed = data.failed || [];
            const skipped = emails.length - data.count - failed.length;
            sessionStorage.setItem(TOAST_KEY, JSON.stringify({
                count: data.count, requested: emails.length, skipped, failed, query: state.query,
            }));
            location.reload();   // refresh KPIs and trend with server truth
        } catch (err) {
            btn.disabled = false;
            btn.querySelector('i').className = 'fas fa-trash-can';
            showToast('error', 'Deletion could not be confirmed',
                `${err.message}. The preview was refreshed so you can see which accounts remain.`);
            preview();
        }
    }

    /* ── Toast ────────────────────────────────────────────────────── */
    let toastTimer;
    function showToast(kind, title, text) {
        const icon = { success: 'fa-circle-check', warn: 'fa-triangle-exclamation', error: 'fa-circle-xmark' }[kind];
        toast.className = 'uv-toast' + (kind === 'success' ? '' : ` is-${kind}`);
        const body = el('div');
        body.append(el('strong', null, title), el('p', null, text));
        const close = el('button', null);
        close.type = 'button';
        close.setAttribute('aria-label', 'Dismiss');
        close.append(el('i', 'fas fa-xmark'));
        close.onclick = () => { toast.hidden = true; };
        toast.replaceChildren(el('i', `fas ${icon}`), body, close);
        toast.hidden = false;
        clearTimeout(toastTimer);
        if (kind === 'success') toastTimer = setTimeout(() => { toast.hidden = true; }, 6000);
    }

    function restoreAfterReload() {
        const raw = sessionStorage.getItem(TOAST_KEY);
        if (!raw) return;
        sessionStorage.removeItem(TOAST_KEY);
        let r;
        try { r = JSON.parse(raw); } catch { return; }
        if (r.query) applyQuery(r.query.mode, r.query.days);
        const notes = [];
        if (r.skipped > 0) notes.push(`${plural(r.skipped, 'account')} skipped (verified or no longer eligible).`);
        if (r.failed?.length) notes.push(`Failed: ${r.failed.join(', ')}.`);
        const kind = r.failed?.length ? 'error' : r.skipped > 0 ? 'warn' : 'success';
        showToast(kind, `Deleted ${r.count} of ${plural(r.requested, 'account')}`,
            notes.join(' ') || 'The accounts and their data were removed.');
    }

    restoreAfterReload();
    preview();
})();
