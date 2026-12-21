// Tests für die Cache-Logik in public/scripts/shared.js.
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
