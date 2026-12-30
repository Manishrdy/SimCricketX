(() => {
    const collection = document.querySelector('.grounds-collection');
    if (!collection) return;
    const $ = selector => collection.querySelector(selector);
    const $$ = selector => Array.from(collection.querySelectorAll(selector));
    const search = $('.grounds-search');
    const grounds = $$('[data-ground]').map(el => ({ el, home: el.parentElement, words: ' ' + el.dataset.search }));
    const groups = $$('.ground-group').map(el => ({ el, open: false }));
    const flat = $('.ground-flat');
    const expand = $('.grounds-expand');
    const country = $('#ground-country'), pitch = $('#ground-pitch'), sort = $('#ground-sort');
    const byName = new Intl.Collator('en', { sensitivity: 'base' });
    const name = ground => ground.el.querySelector('.ground-row-main a').textContent;
    const orders = {
        name: (a, b) => byName.compare(name(a), name(b)),
        short: (a, b) => a.el.dataset.size - b.el.dataset.size || orders.name(a, b),
        long: (a, b) => b.el.dataset.size - a.el.dataset.size || orders.name(a, b),
    };
    let filtering = false, flatOrder, saving;

    // Mirrors search_words() in services/stadiums.py.
    const fold = text => text.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
        .replace(/['’]/g, '').replace(/[^a-z0-9]+/g, ' ').trim();

    const visibleGroups = () => groups.filter(group => !group.el.hidden);
    const allOpen = () => visibleGroups().length > 0 && visibleGroups().every(group => group.el.open);
    const labelExpand = () => { if (expand) expand.textContent = allOpen() ? 'Collapse all' : 'Expand all'; };

    function remember() {
        const url = new URL(location.href);
        for (const [key, value] of [['q', $('#ground-query').value.trim()], ['country', country?.value], ['pitch', pitch?.value]]) {
            if (value) url.searchParams.set(key, value); else url.searchParams.delete(key);
        }
        // Without this, adding a first ground would switch tabs on reload.
        url.searchParams.set('kind', collection.dataset.kind);
        // Browsers cap how often this may run, so apply() waits for a typing pause.
        clearTimeout(saving);
        history.replaceState({ ...history.state, groundSort: sort?.value || '',
            groundsOpen: groups.filter(group => group.open).map(group => group.el.dataset.country) }, '', url.href);
    }

    function apply() {
        const terms = fold($('#ground-query').value).split(' ').filter(Boolean);
        const wasFiltering = filtering;
        // A country picked from the menu should open, like any other filter.
        filtering = Boolean(terms.length || country?.value || pitch?.value);
        let shown = 0;
        const counts = new Map();
        for (const ground of grounds) {
            const data = ground.el.dataset;
            const match = terms.every(term => ground.words.includes(' ' + term))
                && (!country?.value || country.value === data.country)
                && (!pitch?.value || pitch.value === data.pitch);
            ground.el.hidden = !match;
            if (match) {
                shown++;
                counts.set(data.country, (counts.get(data.country) || 0) + 1);
            }
        }
        const order = orders[sort?.value];
        if (flat && order !== flatOrder) {
            flatOrder = order;
            if (order) flat.append(...[...grounds].sort(order).map(ground => ground.el));
            else for (const ground of grounds) ground.home.append(ground.el);
        }
        if (flat) flat.hidden = !order || !shown;
        for (const group of groups) {
            const count = counts.get(group.el.dataset.country) || 0;
            group.el.hidden = Boolean(order) || !count;
            group.el.querySelector('.ground-group-count').textContent = count;
            if (filtering) group.el.open = true;
            else if (wasFiltering) group.el.open = group.open;
        }
        if (expand) expand.hidden = Boolean(order) || !shown;
        labelExpand();
        $('[data-results]').textContent = `${shown} ${shown === 1 ? 'stadium' : 'stadiums'}`;
        $('.grounds-reset').hidden = !filtering;
        $('[data-no-results]').hidden = shown > 0;
        clearTimeout(saving);
        saving = setTimeout(remember, 300);
    }

    function clear() {
        for (const field of [$('#ground-query'), country, pitch]) if (field) field.value = '';
        apply();
        $('#ground-query').focus();
    }

    async function add(form) {
        const button = form.querySelector('button');
        const status = form.querySelector('.ground-add-status');
        if (button.disabled) return;
        const label = button.textContent;
        button.disabled = true;
        button.textContent = 'Adding…';
        status.classList.add('sr-only');
        status.textContent = '';
        const fields = new FormData(form);
        try {
            const response = await fetch(form.dataset.adoptUrl, { method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': fields.get('csrf_token') },
                body: JSON.stringify({ revision: Number(fields.get('revision')) }) });
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'Unable to add stadium.');
            // An older private ground turns into a different card once adopted.
            if (collection.dataset.kind === 'custom') return location.reload();
            // Update in place, so the search, open countries and scroll survive.
            button.textContent = '✓ Added';
            button.setAttribute('aria-label', button.getAttribute('aria-label').replace(/^(?:Add|Reactivate) (.*) (?:to|in) My stadiums$/, '$1 is in My stadiums'));
            const count = $('[data-count="custom"]');
            count.textContent = Number(count.textContent) + 1;
            $('.grounds-update-status').textContent = label.includes('Reactivate')
                ? 'Stadium reactivated with your saved settings.' : 'Stadium added to My stadiums.';
        } catch (error) {
            status.classList.remove('sr-only');
            status.textContent = error.message || 'Unable to add stadium. Please try again.';
            button.textContent = label;
            button.disabled = false;
        }
    }

    collection.addEventListener('submit', event => {
        if (event.target.matches('.ground-add-form')) {
            event.preventDefault();
            return add(event.target);
        }
        if (event.target.matches('.grounds-search')) {
            event.preventDefault();
            apply();
        }
    });
    if (!search) return;

    search.addEventListener('input', apply);
    collection.addEventListener('click', event => {
        if (event.target.closest('.grounds-reset, .grounds-reset-button')) {
            event.preventDefault();
            clear();
        } else if (expand && event.target.closest('.grounds-expand')) {
            const open = !allOpen();
            for (const group of visibleGroups()) {
                group.el.open = open;
                if (!filtering) group.open = open;
            }
            labelExpand();
            remember();
        } else {
            const summary = event.target.closest('.ground-group > summary');
            if (!summary) return;
            // The click lands before <details> toggles, so the new state is the opposite.
            const group = groups.find(item => item.el === summary.parentElement);
            if (!filtering) group.open = !group.el.open;
            remember();
            setTimeout(labelExpand);
        }
    });

    window.addEventListener('pagehide', remember);
    $$('[data-js-only]').forEach(el => { el.hidden = false; });
    $$('[data-no-js]').forEach(el => { el.hidden = true; });
    // Coming back from a stadium page: restore the view that was left.
    const opened = history.state?.groundsOpen || [];
    for (const group of groups) {
        group.open = opened.includes(group.el.dataset.country);
        group.el.open = group.open;
    }
    if (sort) sort.value = history.state?.groundSort || '';
    apply();
})();
