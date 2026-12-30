const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('templates/match_setup.html', 'utf8');
const pitches = source.slice(source.indexOf('    function populatePitchOptions('), source.indexOf('    const STADIUM_FIXTURE_ID'));
const overrides = source.slice(source.indexOf('    function stadiumOverrides()'), source.indexOf('    function initializeStadium('));
const preview = source.slice(source.indexOf('    function updateStadiumPreview()'), source.indexOf('    // --- STEP 2: CONDITIONS ---'));
function setup() {
    const pitch = {value:'Green', options:[], appendChild(option) {this.options.push(option);}, set innerHTML(v) {this.options=[];}};
    const nodes = {'pitch-select':pitch, 'stadium-select':{value:'a'}, 'match-format-value':{value:'T20'}, 'stadium-preview':{textContent:''}};
    const stadium = (id, t20, fc) => ({id, pitch_defaults:{T20:t20,FC:fc}, dimensions_m:{straight_a:65,straight_b:70,square_a:60,square_b:62}, outfield_speed:1.04, average_temperature_c:30});
    const context = {document:{getElementById(id){return nodes[id];},createElement(){return {};}},
        TEAMS:[{pitch_preference:'Hard'}],selectedTeamIndices:[0],
        STADIUM_DATA:[stadium('a','Flat','Dry'),stadium('b','Green','Hard')],
        PITCH_CONDITIONS:{T20:['Green','Hard','Flat','Dry'].map(key=>({key})), FC:['Green','Hard','Flat','Dry'].map(key=>({key}))}};
    vm.createContext(context);
    vm.runInContext(pitches+overrides+preview,context);
    return {context,nodes,pitch};
}
test('format and stadium changes replace a previous pitch override with the correct default', () => {
    const {context,nodes,pitch}=setup();
    context.populatePitchOptions('T20'); assert.equal(pitch.value,'Flat');
    pitch.value='Green'; nodes['match-format-value'].value='FC';
    context.populatePitchOptions('FC'); assert.equal(pitch.value,'Dry');
    nodes['stadium-select'].value='b'; context.populatePitchOptions('FC');
    assert.equal(pitch.value,'Hard');
    assert.equal(pitch.options.some(option=>option.value===''),false);
});
test('the payload contains only the effective pitch override and the preview uses fixed values', () => {
    const {context,nodes,pitch}=setup();
    context.populatePitchOptions('T20');
    assert.deepEqual(JSON.parse(JSON.stringify(context.stadiumOverrides())),{pitch:'Flat'});
    assert.match(nodes['stadium-preview'].textContent,/65\/70 m straight, 60\/62 m square/);
    assert.match(nodes['stadium-preview'].textContent,/30°C/);
    nodes['stadium-select'].value=''; assert.deepEqual(JSON.parse(JSON.stringify(context.stadiumOverrides())),{});
});
test('legacy setup keeps its chosen pitch across format option refresh',()=>{
    const {context,nodes,pitch}=setup(); nodes['stadium-select'].value='';
    pitch.value='Green';context.populatePitchOptions('FC');assert.equal(pitch.value,'Green');
});

const initialize = source.slice(source.indexOf('    function initializeStadium('), source.indexOf('    function updateStadiumPreview('));
function venueSetup(previous, records) {
    const select = {value:'', disabled:true, options:[{value:''}, ...records.map(s => ({value:s.id}))]};
    const nodes = {'stadium-select':select, 'stadium-conditions':{}, 'venue-display':{}, 'match-format-value':{value:'T20'}};
    const context = {TOURNAMENT_STADIUM_POOL:null, STADIUM_FIXTURE_ID:previous, STADIUM_DATA:records,
        document:{getElementById:id=>nodes[id]}, populatePitchOptions(){}, updateStadiumPreview(){}, updateConditionsSummary(){}};
    vm.createContext(context);
    vm.runInContext(initialize, context);
    return {context, select, nodes};
}
test('replay preselects its previous venue but permits a new stadium', () => {
    const {context, select, nodes} = venueSetup('previous', [
        {id:'previous', name:'Previous ground', schema_version:3},
        {id:'home', name:'Home ground', schema_version:3},
    ]);
    context.initializeStadium({stadium_id:'home', venue_mode:'stadium'});
    assert.equal(select.value, 'previous');
    assert.equal(select.disabled, false);
    select.value = 'home'; select.onchange();
    assert.equal(nodes['venue-display'].value, 'Home ground');
});
test('unavailable previous venues fall back to the home ground', () => {
    const {context, select} = venueSetup('retired', [{id:'home', schema_version:3}]);
    context.initializeStadium({stadium_id:'home', venue_mode:'stadium'});
    assert.equal(select.value, 'home');
    assert.equal(select.disabled, false);
});
test('legacy home and previous links stay selectable while unrelated legacy venues stay hidden', () => {
    const {context, select} = venueSetup('previous', ['previous','home','unrelated'].map(id=>({id,schema_version:2})));
    context.initializeStadium({stadium_id:'home', venue_mode:'stadium'});
    assert.equal(select.disabled, false);
    for (const id of ['previous','home']) {
        const option = select.options.find(o=>o.value===id);
        assert.equal(option.hidden, false);
        assert.equal(option.disabled, false);
    }
    assert.equal(select.options.find(o=>o.value==='unrelated').hidden, true);
});

test('restricted pool never falls back to an unselected home ground', () => {
    const {context, select} = venueSetup('retired', [{id:'allowed', schema_version:3}]);
    context.TOURNAMENT_STADIUM_POOL = ['retired', 'allowed'];
    context.initializeStadium({stadium_id:'outside', venue_mode:'stadium'});
    assert.equal(select.value, 'allowed');
    assert.equal(select.options[0].disabled, true);
});
test('legacy grounds are selectable, except the home team\'s own, which "Use home ground" covers', () => {
    const {context, select} = venueSetup(null, [
        {id:'own', kind:'legacy', schema_version:2, team_id:1}, {id:'other', kind:'legacy', schema_version:2, team_id:2}]);
    const hidden = id => select.options.find(o => o.value === id).hidden;
    context.initializeStadium({id:1, stadium_id:null, venue_mode:'legacy', home_ground:'Own'});
    assert.equal(hidden('own'), true); assert.equal(hidden('other'), false);
    assert.equal(select.value, '');
    context.TOURNAMENT_STADIUM_POOL = ['own', 'other'];
    context.initializeStadium({id:1, stadium_id:null, venue_mode:'legacy', home_ground:'Own'});
    assert.equal(hidden('own'), false); assert.equal(select.value, 'own');
});
