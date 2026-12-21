// Tests für die Cache-Logik (shared.js) und die Auswertung der Module (modules.js)
// in public/scripts.
// Ohne Abhängigkeiten: node --test tests/frontend.test.js
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '../public/scripts/shared.js'), 'utf8');
const URL = '/api/modules';
const KEY = 'swr_' + URL;
const MINUTE = 60 * 1000;

// Lädt shared.js mit nachgebautem localStorage und fetch
function load(store, respond) {
    const requests = [];
    const context = {
        console: { error() {} },
        document: { addEventListener() {} },
        localStorage: {
            getItem: (k) => (k in store ? store[k] : null),
            setItem: (k, v) => { store[k] = v; },
            removeItem: (k) => { delete store[k]; }
        },
        fetch: (url) => {
            requests.push(url);
            const { status = 200, data, fetchedAt } = respond(url);
            return Promise.resolve({
                ok: status === 200, status,
                headers: { get: (h) => (h === 'X-Fetched-At' && fetchedAt) || null },
                json: () => Promise.resolve(data)
            });
        }
    };
    vm.runInNewContext(SOURCE, context);
    return { context, requests };
}

function run(context, onData, opts) {
    const events = [];
    return context.fetchSWR(URL,
        (data, fresh, at) => { events.push(['data', data, fresh, at]); if (onData) onData(data); },
        (err, hadCache) => events.push(['error', err.message, hadCache]),
        () => events.push(['loading']),
        opts).then(() => events);
}

const utc = (ms) => new Date(ms).toISOString().slice(0, 19).replace('T', ' ');
const now = Math.floor(Date.now() / 1000) * 1000;
const entry = (data, ageMs, fetchedAt) =>
    JSON.stringify({ data, timestamp: now - ageMs, fetchedAt });

test('zeigt den Datenstand des Servers, nicht den Zeitpunkt des Requests', async () => {
    const fetchedAt = now - 12 * MINUTE;
    const { context } = load({}, () => ({ data: ['neu'], fetchedAt: utc(fetchedAt) }));
    const events = await run(context);
    assert.deepEqual(events, [['loading'], ['data', ['neu'], true, fetchedAt]]);
});

test('manueller Refresh umgeht den Edge-Cache und füllt den normalen Eintrag', async () => {
    const store = { [KEY]: entry(['alt'], 0, now - MINUTE) };
    const { context, requests } = load(store, () => ({ data: ['neu'], fetchedAt: utc(now) }));
    await run(context, null, { force: true });
    assert.deepEqual(requests, [URL + '?refresh=1']);
    assert.deepEqual(JSON.parse(store[KEY]).data, ['neu']);
});

test('ältere Edge-Antwort überschreibt keinen neueren Stand', async () => {
    const store = { [KEY]: entry(['neu'], 6 * MINUTE, now - 6 * MINUTE) };
    const { context } = load(store, () => ({ data: ['alt'], fetchedAt: utc(now - 14 * MINUTE) }));
    const events = await run(context);
    assert.deepEqual(events.at(-1), ['data', ['neu'], true, now - 6 * MINUTE]);
    assert.deepEqual(JSON.parse(store[KEY]).data, ['neu']);
});

test('unpassender Cache-Eintrag wird verworfen und neu geladen', async () => {
    for (const age of [0, 10 * MINUTE]) {
        const store = { [KEY]: entry({ foo: 1 }, age) };
        const { context, requests } = load(store, () => ({ data: ['neu'], fetchedAt: utc(now) }));
        const events = await run(context, (data) => data.map((x) => x));
        assert.deepEqual(events.slice(1), [['loading'], ['data', ['neu'], true, now]]);
        assert.equal(requests.length, 1);
        assert.deepEqual(JSON.parse(store[KEY]).data, ['neu']);
    }
});

test('Fehler wird gemeldet, alte Daten bleiben stehen', async () => {
    const store = { [KEY]: entry(['alt'], 10 * MINUTE, now - 10 * MINUTE) };
    const { context } = load(store, () => ({ status: 500 }));
    const events = await run(context);
    assert.deepEqual(events.map((e) => e[0]), ['data', 'error']);
    assert.equal(events[1][2], true);
    assert.deepEqual(JSON.parse(store[KEY]).data, ['alt']);
});

// modules.js: nur die Auswertung, ohne DOM
const modules = {};
vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, '../public/scripts/modules.js'), 'utf8'), modules);
// Objekte aus dem vm-Kontext haben einen anderen Prototyp
const plain = (value) => JSON.parse(JSON.stringify(value));

const mod = (status, serverVersion, forgeVersion, extra) =>
    ({ name: 'm', deprecated: false, status, serverVersion, forgeVersion, ...extra });

test('splitVersion trennt an der ersten abweichenden Stelle', () => {
    for (const [from, to, same, changed, major] of [
        ['6.4.1', '6.6.1', '6.', '6.1', false],
        ['11.3.2', '11.3.10', '11.3.', '10', false],
        ['1.10.0', '11.0.0', '', '11.0.0', true],
        ['1.4.0-0-9', '1.4.0-0-13', '1.4.0-0-', '13', false],
        ['6.0', '6.0.1', '6.0.', '1', false],
        ['6.0.0', '6.0.0', '6.0.0', '', false],
    ]) {
        assert.deepEqual(plain(modules.splitVersion(from, to)), { same, changed, major }, from + ' ' + to);
    }
});

test('moduleKind unterscheidet Major-Update, Update und Fehler', () => {
    assert.equal(modules.moduleKind(mod('outdated', '8.1.0', '9.0.0')), 'major');
    assert.equal(modules.moduleKind(mod('outdated', '8.1.0', '8.2.0')), 'update');
    // Gedeckelt mit neuerer erlaubter Version: Sprung auf 2.x ist nicht möglich
    assert.equal(modules.moduleKind(
        mod('outdated', '1.2.3', '2.1.2', { allowedVersion: '1.3.0' })), 'update');
    assert.equal(modules.moduleKind(mod('capped', '1.2.3', '2.1.2')), 'capped');
    assert.equal(modules.moduleKind(mod('current', '1.0.0', '1.0.0')), 'current');
    assert.equal(modules.moduleKind(mod('error', '1.0.0', '')), 'error');
    assert.equal(modules.moduleKind(mod('unknown', '1.0.0', '')), 'error');
    const deprecated = mod('current', '1.0.0', '1.0.0', { deprecated: true });
    assert.equal(modules.moduleKind(deprecated), 'error');
    assert.equal(modules.moduleStatusText(deprecated), 'Deprecated');
});

test('summarizeModules bewertet wie /api/system_status', () => {
    const current = mod('current', '1.0.0', '1.0.0');
    const outdated = mod('outdated', '1.0.0', '2.0.0');
    const failed = mod('error', '1.0.0', '');
    for (const [list, status, headline] of [
        [[], 'Warnung', 'Keine Module geprüft'],
        [[current], 'OK', 'Alle Module aktuell'],
        [[current, mod('capped', '1.0.0', '2.0.0')], 'OK', 'Keine offenen Updates'],
        [[current, outdated], 'Info', '1 von 2 Modulen hat ein Update'],
        [[outdated, outdated, failed], 'Warnung',
            '2 von 3 Modulen haben ein Update, 1 Check fehlgeschlagen'],
        [[current, mod('current', '1.0.0', '1.0.0', { deprecated: true })], 'Warnung',
            '1 Modul deprecated'],
    ]) {
        const summary = modules.summarizeModules(list);
        assert.deepEqual([summary.status, summary.headline], [status, headline]);
    }
});
