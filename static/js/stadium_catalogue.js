(() => {
    const collection = document.querySelector('.grounds-collection');
    if (!collection) return;
    const $ = selector => collection.querySelector(selector);
    const $$ = selector => Array.from(collection.querySelectorAll(selector));
    const search = $('.grounds-search');
    const grounds = $$('[data-ground]').map(el => ({ el, home: el.parentElement, words: ' ' + el.dataset.search }));
    const groups = $$('.ground-group');
    const gallery = $('.country-gallery'), groupList = $('.ground-groups');
    const flat = $('.ground-flat');
    const country = $('#ground-country'), pitch = $('#ground-pitch'), sort = $('#ground-sort');
    const byName = new Intl.Collator('en', { sensitivity: 'base' });
    const name = ground => ground.el.querySelector('.ground-row-main a').textContent;
    const orders = {
        name: (a, b) => byName.compare(name(a), name(b)),
        short: (a, b) => a.el.dataset.size - b.el.dataset.size || orders.name(a, b),
        long: (a, b) => b.el.dataset.size - a.el.dataset.size || orders.name(a, b),
    };
    let placed = '', saving;

    // Mirrors search_words() in services/stadiums.py.
    const fold = text => text.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
        .replace(/['’]/g, '').replace(/[^a-z0-9]+/g, ' ').trim();

    function remember() {
        const url = new URL(location.href);
        for (const [key, value] of [['q', $('#ground-query').value.trim()], ['country', country?.value], ['pitch', pitch?.value]]) {
            if (value) url.searchParams.set(key, value); else url.searchParams.delete(key);
        }
        // Without this, adding a first ground would switch tabs on reload.
        url.searchParams.set('kind', collection.dataset.kind);
        // Browsers cap how often this may run, so apply() waits for a typing pause.
        clearTimeout(saving);
        history.replaceState({ ...history.state, groundSort: sort?.value || '', groundScroll: scrollY }, '', url.href);
    }

    // Put rows in the chosen order: within the open country, or in one flat list.
    function place() {
        const order = orders[sort?.value], inCountry = Boolean(country?.value);
        const key = order ? `${sort.value} ${inCountry}` : '';
        if (key === placed) return;
        placed = key;
        const list = order ? [...grounds].sort(order) : grounds;
        for (const ground of list) (order && !inCountry ? flat : ground.home).append(ground.el);
    }

    function apply() {
        const terms = fold($('#ground-query').value).split(' ').filter(Boolean);
        const filtering = Boolean(terms.length || country?.value || pitch?.value);
        let shown = 0;
        const counts = new Map(), cities = new Set();
        for (const ground of grounds) {
            const data = ground.el.dataset;
            const match = terms.every(term => ground.words.includes(' ' + term))
                && (!country?.value || country.value === data.country)
                && (!pitch?.value || pitch.value === data.pitch);
            ground.el.hidden = !match;
            if (match) {
                shown++;
                counts.set(data.country, (counts.get(data.country) || 0) + 1);
                cities.add(data.city);
            }
        }
        let summary = `${shown} ${shown === 1 ? 'stadium' : 'stadiums'}`;
        if (gallery) {
            place();
            const sorted = Boolean(sort.value) && !country.value;
            const view = country.value ? 'country' : filtering || sorted ? 'results' : 'gallery';
            groupList.dataset.view = view;
            gallery.hidden = view !== 'gallery';
            groupList.hidden = view === 'gallery' || sorted || !shown;
            flat.hidden = !sorted || !shown;
            for (const group of groups) {
                const count = counts.get(group.dataset.country) || 0;
                group.hidden = !count;
                group.querySelector('.ground-group-count').textContent = count;
                if (view !== 'country' || !count) continue;
                for (const pin of group.querySelectorAll('.map-pin')) pin.classList.toggle('is-off', !cities.has(pin.dataset.city));
            }
            if (view === 'gallery') summary += ` in ${groups.length} countries and regions`;
        }
        $('[data-results]').textContent = summary;
        $('.grounds-reset').hidden = !filtering;
        $('[data-no-results]').hidden = shown > 0;
        clearTimeout(saving);
        saving = setTimeout(remember, 300);
    }

    // Each country is its own history entry, so Back returns to the gallery.
    function openCountry(name) {
        remember();
        country.value = name;
        apply();
        clearTimeout(saving);
        const url = new URL(location.href);
        url.searchParams.set('kind', 'official');
        url.searchParams.set('country', name);
        history.pushState({ groundSort: sort.value, fromGallery: true }, '', url.href);
        groupList.scrollIntoView();
        groups.find(group => group.dataset.country === name).querySelector('h2').focus({ preventScroll: true });
    }

    function focusCard(name) {
        $$('.country-card').find(card => card.dataset.country === name)?.focus({ preventScroll: true });
    }

    function closeCountry() {
        if (history.state?.fromGallery) return history.back();
        const name = country.value;
        for (const field of [$('#ground-query'), country, pitch, sort]) field.value = '';
        apply();
        const card = $$('.country-card').find(item => item.dataset.country === name);
        card?.scrollIntoView({ block: 'center' });
        focusCard(name);
    }

    // Link a city's marker with its rows.
    function highlight(group, city) {
        const caption = group.querySelector('figcaption');
        if (!caption) return;
        for (const el of group.querySelectorAll('[data-city]')) el.classList.toggle('is-active', Boolean(city) && el.dataset.city === city);
        const pin = city && Array.from(group.querySelectorAll('.map-pin')).find(el => el.dataset.city === city);
        const count = Number(pin?.dataset.count);
        caption.textContent = pin ? `${city} · ${count} ${count === 1 ? 'stadium' : 'stadiums'}` : caption.dataset.default;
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
            // Update in place, so the search, open country and scroll survive.
            button.textContent = '✓ Added';
            button.setAttribute('aria-label', button.getAttribute('aria-label').replace(/^(?:Add|Reactivate) (.*) (?:to|in) My stadiums$/, '$1 is in My stadiums'));
            const count = $('[data-count="custom"]');
            count.textContent = Number(count.textContent) + 1;
            const name = form.closest?.('[data-ground]')?.dataset.country;
            const badge = $$('.country-card').find(card => card.dataset.country === name)?.querySelector('.country-card-added');
            if (badge) {
                badge.dataset.added = Number(badge.dataset.added) + 1;
                badge.textContent = `${badge.dataset.added} added`;
                badge.hidden = false;
            }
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
            return;
        }
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const card = event.target.closest('.country-card');
        if (card) {
            event.preventDefault();
            openCountry(card.dataset.country);
        } else if (event.target.closest('.ground-back')) {
            event.preventDefault();
            closeCountry();
        } else {
            const pin = event.target.closest('.map-pin:not(.is-off)');
            if (!pin) return;
            const group = pin.closest('.ground-group');
            highlight(group, pin.dataset.city);
            Array.from(group.querySelectorAll('.ground-row')).find(row => !row.hidden && row.dataset.city === pin.dataset.city)
                ?.scrollIntoView({ block: 'nearest', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
        }
    });
    for (const [enter, leave] of [['mouseover', 'mouseout'], ['focusin', 'focusout']]) {
        groupList?.addEventListener(enter, event => {
            const target = event.target.closest('.map-pin, .ground-row');
            if (target) highlight(target.closest('.ground-group'), target.dataset.city);
        });
        groupList?.addEventListener(leave, event => {
            const target = event.target.closest('.map-pin, .ground-row');
            if (target && !target.contains(event.relatedTarget)) highlight(target.closest('.ground-group'), '');
        });
    }

    window.addEventListener('popstate', () => {
        if (!gallery) return;
        clearTimeout(saving);
        const params = new URL(location.href).searchParams, left = country.value;
        $('#ground-query').value = params.get('q') || '';
        country.value = params.get('country') || '';
        pitch.value = params.get('pitch') || '';
        sort.value = history.state?.groundSort || '';
        const scroll = history.state?.groundScroll;
        apply();
        if (scroll !== undefined) scrollTo(0, scroll);
        if (left && !country.value) focusCard(left);
    });
    window.addEventListener('pagehide', remember);
    $$('[data-js-only]').forEach(el => { el.hidden = false; });
    $$('[data-no-js]').forEach(el => { el.hidden = true; });
    // Coming back from a stadium page: restore the view that was left.
    if (sort) sort.value = history.state?.groundSort || '';
    apply();
})();
