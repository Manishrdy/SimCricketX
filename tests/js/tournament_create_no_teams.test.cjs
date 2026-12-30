const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const template = fs.readFileSync(
    path.resolve(__dirname, '../../templates/tournaments/create.html'),
    'utf8'
);

// The ids a render actually contains. With no teams, each `{% if teams %}`
// body is dropped (keeping any `{% else %}` body); with teams, the reverse.
function renderedIds(hasTeams) {
    const markup = template.replace(/\{% for stadium in stadium_choices\(\) %\}[\s\S]*?\{% endfor %\}/g, '').replace(
        /\{% if teams %\}([\s\S]*?)(?:\{% else %\}([\s\S]*?))?\{% endif %\}/g,
        (_, ifBody, elseBody = '') => (hasTeams ? ifBody : elseBody)
    );
    return new Set([...markup.matchAll(/\bid="([^"{]+)"/g)].map(m => m[1]));
}

function fakeElement() {
    return {
        value: '',
        textContent: '',
        innerHTML: '',
        disabled: false,
        style: {},
        classList: { add() {}, remove() {}, toggle() {} },
    };
}

// Runs the page script and its DOMContentLoaded handler against a document
// holding only the elements the given render would produce.
function loadPage(hasTeams, checkedTeams = 0, cards = [], formats = {}) {
    const script = template.match(
        /<script>\s*\/\/ Team format availability map[\s\S]*?<\/script>/
    )[0]
        .replace(/^<script>|<\/script>$/g, '')
        .replace('{{ team_formats_json | safe }}', JSON.stringify(formats))
        .replace('{{ format_labels | tojson }}', '{"T20": "T20"}');

    const elements = {};
    for (const id of renderedIds(hasTeams)) elements[id] = fakeElement();
    const ready = [];
    const context = {
        window: { addEventListener() {} },
        document: {
            getElementById: id => elements[id] || null,
            querySelector: () => null,
            querySelectorAll(selector) {
                if (selector === '.team-select-card') return cards;
                if (selector.startsWith('input[name="team_ids"]:checked')) {
                    return { length: checkedTeams };
                }
                return [];
            },
            addEventListener(type, fn) {
                if (type === 'DOMContentLoaded') ready.push(fn);
            },
        },
    };
    vm.runInNewContext(script, context);
    ready.forEach(fn => fn());
    return Object.assign(elements, { filter: context.filterTeamsByFormat });
}

test('the no-teams render really omits the mode section', () => {
    assert.ok(renderedIds(true).has('modeGrid'));
    assert.ok(!renderedIds(false).has('modeGrid'));
    assert.ok(renderedIds(false).has('teamCounter'));
});

test('page load does not throw for a user with no teams', () => {
    const elements = loadPage(false);
    assert.equal(elements.teamCounter.textContent, '0 selected');
});

test('with teams, the mode grid still shows its placeholder and then modes', () => {
    const idle = loadPage(true);
    assert.match(idle.modeGrid.innerHTML, /Select at least 2 teams/);
    assert.equal(idle.submitBtn.disabled, true);

    const picked = loadPage(true, 4);
    assert.match(picked.modeGrid.innerHTML, /data-mode="round_robin"/);
    assert.match(picked.modeGrid.innerHTML, /data-mode="ipl_style"/);
});

test('Hundred keeps T20 teams selectable and excludes teams with only List A squads', () => {
    const cards = ['1', '2'].map(value => {
        const checkbox = { value };
        return { style: {}, querySelector: () => checkbox, checkbox };
    });
    const page = loadPage(true, 0, cards, { 1: ['T20', 'Hundred'], 2: ['ListA'] });
    cards[0].checkbox.checked = true;
    page.filter('Hundred');
    assert.equal(page.selectedMatchFormat.value, 'Hundred');
    assert.equal(cards[0].style.display, '');
    assert.equal(cards[0].checkbox.disabled, false);
    assert.equal(cards[0].checkbox.checked, true);
    assert.equal(cards[1].style.display, 'none');
    assert.equal(cards[1].checkbox.disabled, true);
    assert.equal(page.noTeamsForFormat.style.display, 'none');
});
