const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const template = fs.readFileSync(path.resolve(__dirname, '../../templates/tournaments/create.html'), 'utf8');
const script = template.slice(template.indexOf('const assignments ='), template.indexOf('function updateCustomSeriesVisibility'));

function board(size) {
    const teams = Array.from({length:size}, (_, i) => ({
        value:String(i+1), closest:() => ({querySelector:() => ({textContent:'Club '+i})})
    }));
    const ipl = {};
    function element() {
        return {
            children:[], classList:{remove(){}}, setAttribute(){}, focus(){},
            replaceChildren(){ this.children = []; },
            append(...items){ this.children.push(...items); },
            add(item){ this.append(item); },
        };
    }
    const elements = {fillDraw:{}, clearDraw:{}, groupOptions:{}, groupCount:{value:'2'}, groupFormat:{value:'ipl_style', querySelector:()=>ipl},
        groupDraw:{}, drawStatus:{}, drawRules:{}, drawBoard:element(), submitBtn:{}};
    const context = {selectedMode:'groups', isSubmitting:false,
        Option:function(label, value){this.value = value;},
        document:{createElement:element, querySelectorAll:()=>teams, getElementById:id=>elements[id] || element()}};
    vm.runInNewContext(script, context);
    context.renderGroups();
    const zone = i => elements.drawBoard.children[i];
    function drop(id, target) {
        zone(target).ondrop({preventDefault(){}, dataTransfer:{getData:()=>String(id)}});
    }
    function menu(target) {
        const control = zone(0).children[1].children[1];
        control.value = String(target);
        control.onchange();
    }
    return {...elements, teams, ipl, context, zone, menu, drop};
}

test('drag and menus enforce capacity, reject foreign drops and recalculate after removal', () => {
    const b = board(7);
    assert.ok(b.submitBtn.disabled);
    b.drop(99, 1);
    for (let i=1; i<=4; i++) b.drop(i,1);
    b.drop(5,1);
    assert.match(b.drawStatus.textContent, /full/);
    for (let i=0; i<3; i++) b.menu(2);
    assert.deepEqual(JSON.parse(b.groupDraw.value).groups, [[1,2,3,4],[5,6,7]]);
    assert.match(b.drawStatus.textContent, /30 group matches/);
    b.drop(1,0);
    assert.ok(b.submitBtn.disabled);
    b.menu(1);
    b.teams.pop();
    b.context.renderGroups();
    assert.equal(b.groupDraw.value, '');
    b.menu(2);
    assert.deepEqual(JSON.parse(b.groupDraw.value).groups, [[1,2,3],[4,5,6]]);
    b.context.selectedMode = 'knockout';
    b.context.renderGroups();
    assert.ok(b.groupDraw.disabled && b.groupOptions.hidden);
});

test('switching counts clears IPL, releases excess teams and prevents imbalanced draws', () => {
    const b = board(12);
    for (let i=1; i<=12; i++) b.drop(i, i<=6 ? 1 : 2);
    b.groupCount.value = '3';
    b.context.renderGroups();
    assert.ok(b.ipl.hidden && b.ipl.disabled && b.submitBtn.disabled);
    assert.equal(b.groupFormat.value,'round_robin');
    for(let i=0; i<4; i++) b.menu(3);
    assert.match(b.drawStatus.textContent, /18 group matches/);
    b.groupCount.value = '4';
    b.groupFormat.value = 'double_round_robin';
    b.context.renderGroups();
    for(let i=0; i<3; i++) b.menu(4);
    assert.match(b.drawStatus.textContent, /24 group matches/);
    assert.equal(b.submitBtn.disabled, false);
    b.teams.pop();
    b.context.renderGroups();
    assert.match(b.drawStatus.textContent, /at least 12/);
    assert.ok(b.submitBtn.disabled);
});

test('all assigned still fails when sizes are 5, 5, 3', () => {
    const b = board(13);
    b.groupCount.value = '3';
    b.context.renderGroups();
    for(let i=1; i<=13; i++) b.drop(i, Math.ceil(i/5));
    assert.ok(b.submitBtn.disabled);
    assert.equal(b.groupDraw.value,'');
    b.drop(5,3);
    assert.equal(b.submitBtn.disabled,false);
});

test('auto-fill keeps manual choices, balances odd numbers and clear resets the draw', () => {
    const b = board(11);
    b.drop(1, 2);
    b.drop(2, 2);
    b.fillDraw.onclick();
    const {groups} = JSON.parse(b.groupDraw.value);
    assert.deepEqual(groups.map(g => g.length), [6, 5]);
    assert.deepEqual(groups[1].slice(0, 2), [1, 2]);
    assert.ok(b.fillDraw.disabled && !b.clearDraw.disabled);
    b.clearDraw.onclick();
    assert.equal(b.groupDraw.value, '');
    assert.ok(b.submitBtn.disabled && b.clearDraw.disabled);
    assert.equal(b.zone(0).children.length, 12);
    b.groupCount.value = '3';
    b.context.renderGroups();
    assert.ok(b.fillDraw.disabled);
});
