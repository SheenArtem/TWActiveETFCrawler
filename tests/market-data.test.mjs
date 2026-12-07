import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const docs = new URL('../docs/', import.meta.url);
let instance = 0;

// Each scenario has a fresh module cache. The production entry points still fetch
// the ordinary Pages URLs; the test supplies JSON or reads the checked-in edition.
async function model(t, files) {
    const requests = [];
    t.mock.method(globalThis, 'fetch', async input => {
        const url = new URL(input);
        const key = decodeURIComponent(url.pathname.slice(docs.pathname.length));
        requests.push(key);
        if (files && !files.has(key)) return {ok: false, status: 404};
        const payload = files ? files.get(key) : JSON.parse(await readFile(url, 'utf8'));
        return {ok: true, status: 200, json: async () => payload};
    });
    const module = new URL('../docs/assets/market-data.js', import.meta.url);
    module.searchParams.set('case', String(++instance));
    return {api: await import(module.href), requests};
}

function snapshot(code, date, previous, observed, comparison = 'daily', holdings) {
    return {etf_code: code, etf_name: code, data_date: date, previous_data_date: previous,
        previous_report_data_date: observed, comparison_kind: comparison,
        holdings: holdings ?? [{stock_code: '2330', stock_name: '台積電', lots: 105, weight: 8}]};
}

function changes(code, date, delta = 0, stock = '2330') {
    return {etf_code: code, etf_name: code, data_date: date, added: [], removed: [],
        modified: delta ? [{stock_code: stock, old_lots: 100, new_lots: 100 + delta, diff: delta,
            direction: delta > 0 ? 'up' : 'down'}] : []};
}

function report(date, previous, holdings, details, stale = []) {
    return {date, report_schema_version: 2, previous_trading_date: previous, previous_report_date: previous,
        etf_holdings: holdings, detailed_changes: details, stale_etfs: stale};
}

function publications(rows) {
    const files = new Map([['reports_index.json', rows.map(row => ({date: row.date}))]]);
    for (const row of rows) files.set('data_' + row.date + '.json', row);
    return files;
}

test('a stalled fund retains its last holdings and its prior-day adjustment is counted once', async t => {
    const [jul, aug3, aug4, aug5, aug6] = ['2026-07-31', '2026-08-03', '2026-08-04', '2026-08-05', '2026-08-06'];
    const dates = [aug4, aug5, aug6];
    const previous = [aug3, aug4, aug5];
    const stored = changes('00995A', aug4, 5);
    stored.removed = [{stock_code: '2454', lots: 2}];
    const outside = changes('00994A', jul);
    outside.added = [{stock_code: '2383', lots: 4}];
    const rows = dates.map((date, i) => report(date, previous[i], [
        snapshot('00995A', aug4, aug3, i ? aug4 : aug3),
        snapshot('00981A', date, previous[i], previous[i]),
        snapshot('00994A', jul, '2026-07-30', jul),
    ], [stored, changes('00981A', date, i + 1), outside],
    i ? [{etf_code: '00995A', data_date: aug4, trading_days_behind: i}] : []));
    const {api} = await model(t, publications(rows));
    const today = await api.getDay(aug6);
    const carried = today.funds.find(fund => fund.code === '00995A');
    assert.equal(carried.status, 'stale');
    assert.equal(carried.date, aug4);
    assert.equal(carried.tradingDaysBehind, 2);
    assert.equal(carried.hasHoldings, true);
    assert.deepEqual(carried.changes, []);
    const original = (await api.getDay(aug4)).funds.find(fund => fund.code === carried.code);
    assert.equal(original.status, 'daily');
    assert.deepEqual(original.changes.map(row => row.delta).sort((a, b) => a - b), [-2, 5]);
    const period = await api.getPeriod(aug6, 5);
    const stock = period.stocks.find(row => row.code === '2330');
    assert.equal(stock.count, 2);
    assert.deepEqual(Object.fromEntries(stock.flows.map(flow => [flow.fundCode, flow.delta])),
        {'00995A': 5, '00981A': 6});
    assert.equal(period.stocks.find(row => row.code === '2454').net, -2);
    assert.ok(!period.stocks.some(row => row.code === '2383'));
});

test('late disclosures remain on their actual source dates, and a round trip nets to zero', async t => {
    const [jul, d3, d4, d5, d6] = ['2026-07-31', '2026-08-03', '2026-08-04', '2026-08-05', '2026-08-06'];
    const rows = [[d4, d3, jul, 40], [d5, d4, d3, 20], [d6, d5, d4, 10]].map(([date, source, prior, value]) => {
        const holdings = [snapshot('00408A', source, prior, prior)];
        const details = [changes('00408A', source, value)];
        if (date === d6) {
            holdings.push(snapshot('00981A', date, source, source));
            details.push(changes('00981A', date, 1));
        }
        if (date !== d4) {
            holdings.push(snapshot('00982A', date, source, source));
            const roundTrip = changes('00982A', date, date === d5 ? 4 : -4, '3008');
            roundTrip[date === d5 ? 'added' : 'removed'] = [{stock_code: '2317', lots: 3}];
            details.push(roundTrip);
        }
        return report(date, source, holdings, details);
    });
    const {api} = await model(t, publications(rows));
    const latest = await api.getDay(d6);
    assert.equal(latest.late[0].date, d5);
    assert.equal(latest.stocks.find(row => row.code === '2330').net, 1);
    const period = await api.getPeriod(d6, 5);
    assert.deepEqual(period.days.map(day => [day.date, day.late[0].date]), [[d6, d5], [d5, d4], [d4, d3]]);
    const stock = period.stocks.find(row => row.code === '2330');
    assert.equal(stock.net, 31); // 8/3 (+40) is outside this report window.
    const lateFlow = stock.flows.find(flow => flow.fundCode === '00408A');
    assert.deepEqual([lateFlow.previousDate, lateFlow.date, lateFlow.delta], [d3, d5, 30]);
    const roundTrip = period.stocks.find(row => row.code === '3008');
    assert.deepEqual([roundTrip.count, roundTrip.net, roundTrip.up, roundTrip.down], [1, 0, 0, 0]);
    const enteredAndLeft = period.stocks.find(stock => stock.code === '2317').flows[0];
    assert.deepEqual([enteredAndLeft.delta, enteredAndLeft.hasAdded, enteredAndLeft.hasRemoved], [0, true, true]);
});

test('source coverage distinguishes an unchanged daily snapshot, a first snapshot, a gap, and an unknown date', async t => {
    const date = '2026-10-27';
    const previous = '2026-10-22'; // Typhoon closure, weekend, then a public holiday.
    const row = report(date, previous, [
        snapshot('00981A', date, previous, previous),
        snapshot('00982A', date, null, null, 'first'),
        snapshot('00983A', date, '2026-10-20', previous, 'interval'),
        snapshot('00984A', null, null, null, 'unknown'),
    ], [changes('00983A', date, 19), changes('00984A', date, 2)]);
    const {api, requests} = await model(t, publications([row]));
    const [day, sameDay] = await Promise.all([api.getDay(date), api.getDay(date)]);
    assert.equal(day.previousTradingDate, previous);
    assert.deepEqual(day.funds.map(fund => fund.status), ['daily', 'first', 'interval', 'unknown']);
    assert.equal(day.funds.filter(fund => fund.date === date).length, 3);
    assert.equal(day.funds[0].changes.length, 0);
    assert.equal(day.funds[3].date, null);
    assert.deepEqual(day.stocks, []);
    assert.deepEqual(day.late.map(fund => [fund.code, fund.previousDate, fund.changes.length]),
        [['00983A', '2026-10-20', 1]]);
    assert.deepEqual(sameDay, day);
    assert.deepEqual(requests.sort(), ['data_2026-10-27.json', 'reports_index.json']);
});

test('saved reports reproduce the mobile prototype cases, including offshore stock identities', async t => {
    const {api} = await model(t);
    const index = await api.getIndex();
    assert.ok(index.includes('2026-02-04')); // The previous 90-report cap excluded this date.
    const day = await api.getDay('2026-11-26');
    assert.equal(day.funds.length, 23);
    assert.equal(day.funds.filter(fund => fund.date === day.date).length, 20);
    assert.equal(day.stocks.length, 66);
    assert.equal(day.stocks.filter(stock => stock.count === 1).length, 45);
    const wistron = day.stocks.find(stock => stock.code === '3231');
    assert.deepEqual(wistron.flows.map(flow => [flow.fundCode, flow.old, flow.new, flow.delta]),
        [['00981A', 11967, 14258, 2291]]);
    const nanya = day.stocks.find(stock => stock.code === '2408');
    assert.deepEqual([nanya.up, nanya.down, nanya.net], [1, 1, 935]);
    const foreign = day.funds.find(fund => fund.code === '00988A').holdings.filter(row => row.market !== 'TW');
    assert.ok(foreign.length > 0);
    assert.ok(foreign.every(row => row.code.endsWith(' ' + row.market)));
    const earlier = await api.getDay('2026-11-18');
    const ab = earlier.funds.find(fund => fund.code === '00404A');
    assert.deepEqual([ab.previousDate, ab.date, ab.comparison, ab.changes.length],
        ['2026-11-17', '2026-11-18', 'daily', 0]);
    assert.ok(earlier.stocks.every(stock => stock.flows.every(flow => flow.fundCode !== '00404A')));
    const restored = await api.getDay('2026-11-12');
    const changed = restored.funds.find(fund => fund.code === '00404A');
    assert.deepEqual([changed.previousDate, changed.comparison, changed.changes.length],
        ['2026-11-11', 'daily', 2]);
    const flow = restored.stocks.find(stock => stock.code === '8016').flows.find(item => item.fundCode === '00404A');
    assert.equal(flow.delta, 23);
    // The old report rounded both 1,002 and 1,003 shares to 1.00 lots and labelled the difference down.
    const february = await api.getDay('2026-02-06');
    const small = february.funds.find(fund => fund.code === '00994A').changes.find(row => row.code === '4904');
    assert.deepEqual([small.old, small.new, small.delta, small.kind], [1.002, 1.003, 0.001, 'increased']);
});

test('a regenerated legacy edition uses the two saved snapshots instead of stale baseline metadata', async t => {
    const date = '2026-11-26', previous = '2026-11-25';
    const older = {date: previous, etf_holdings: [snapshot('00981A', previous, null, null, 'unknown',
        [{stock_code: '2330', lots: 90}])]};
    const current = {date, update_time: date + ' 20:00:00',
        etf_holdings: [{etf_code: '00981A', data_date: date, holdings: [{stock_code: '2330', lots: 102}]},
            {etf_code: '00982A', holdings: [{stock_code: '2330', lots: 5}]}],
        detailed_changes: [changes('00981A', date, 1), changes('00982A', date, 3)]};
    const files = publications([current, older]);
    files.set('assets/report-baselines.json', {
        [date]: {updateTime: date + ' 18:20:00', funds: {'00981A': [date, '2026-11-19']}},
    });
    const {api} = await model(t, files);
    const result = await api.getDay(date);
    const fund = result.funds.find(row => row.code === '00981A');
    assert.deepEqual([fund.previousDate, fund.date, fund.status, fund.changes[0].delta],
        [previous, date, 'daily', 12]);
    const undated = result.funds.find(row => row.code === '00982A');
    assert.deepEqual([undated.date, undated.status], [null, 'unknown']);
    assert.equal(result.stocks[0].count, 1);
});

test('published snapshots with the same numeric prefix keep distinct markets and individual shares', async t => {
    const a = '2026-08-05', b = '2026-08-06';
    const holding = (stock_code, lots) => ({stock_code, lots, stock_name: stock_code, weight: 0.1});
    const older = report(a, '2026-08-04', [snapshot('00988A', a, null, null, 'first',
        [holding('3308', 10), holding('3308 HK', 20)])], []);
    const newer = report(b, a, [snapshot('00988A', b, a, a, 'daily',
        [holding('3308', 11), holding('3308 HK', 19.999)])], []);
    const {api} = await model(t, publications([older, newer]));
    const changes = api.snapshotChanges((await api.getDay(a)).funds[0].holdings,
        (await api.getDay(b)).funds[0].holdings);
    assert.deepEqual(changes.map(stock => [stock.code, stock.market, stock.delta, stock.kind]),
        [['3308', 'TW', 1, 'increased'], ['3308 HK', 'HK', -0.001, 'decreased']]);
});

test('an unreadable edition is disclosed and can be retried without reloading the good edition', async t => {
    const date = '2026-08-06', previous = '2026-08-05';
    const early = report(previous, '2026-08-04', [], []);
    const current = report(date, previous, [], []);
    const files = publications([current, early]);
    const filename = 'data_' + previous + '.json';
    files.delete(filename);
    const {api, requests} = await model(t, files);
    const incomplete = await api.getPeriod(date, 5);
    assert.deepEqual(incomplete.missing, [previous]);
    assert.deepEqual(incomplete.days.map(day => day.date), [date]);
    files.set(filename, early);
    const retried = await api.getPeriod(date, 5);
    assert.deepEqual(retried.missing, []);
    assert.deepEqual(retried.dates, [date, previous]);
    assert.equal(requests.filter(file => file === filename).length, 2);
    assert.equal(requests.filter(file => file === 'data_' + date + '.json').length, 1);
});

test('ex-rights adjustments stay out of stock statistics, and a trade after one keeps its adjusted basis', async t => {
    const date = '2026-09-02', previous = '2026-09-01';
    const wiwynn = {stock_code: '6669', stock_name: '緯穎'};
    const modern = report(date, previous, [
        snapshot('00981A', date, previous, previous, 'daily', [{...wiwynn, lots: 4314.56, weight: 6}]),
        snapshot('00982A', date, previous, previous, 'daily', [{...wiwynn, lots: 1391.225, weight: 3}]),
        snapshot('00994A', previous, '2026-08-31', previous, 'daily', [{...wiwynn, lots: 55.52, weight: 1}]),
    ], [
        {...changes('00981A', date, 20), adjusted: [{...wiwynn, old_lots: 1446.5, new_lots: 4314.56, ratio: 2.982795}]},
        {...changes('00982A', date), modified: [{...wiwynn, old_lots: 1521.225, new_lots: 1391.225, diff: -130,
            direction: 'down', adjustment_ratio: 2.982795, unadjusted_old_lots: 510}]},
        {...changes('00994A', previous), adjusted: [{...wiwynn, old_lots: 18.613, new_lots: 55.52, ratio: 2.982795}]},
    ], [{etf_code: '00994A', data_date: previous, trading_days_behind: 1}]);
    // A legacy edition without a saved baseline is read through its two snapshots.
    const legacyDate = '2026-08-18', legacyPrevious = '2026-08-17';
    const yuanta = lots => [{stock_code: '2885', stock_name: '元大金', lots, weight: 3}];
    const older = {date: legacyPrevious, etf_holdings: [
        {etf_code: '00400A', data_date: legacyPrevious, holdings: yuanta(6026)},
        {etf_code: '00993A', data_date: legacyPrevious, holdings: yuanta(2634)}]};
    const legacy = {date: legacyDate, previous_trading_date: legacyPrevious, update_time: legacyDate + ' 20:00:00',
        etf_holdings: [{etf_code: '00400A', data_date: legacyDate, holdings: yuanta(6267.04)},
            {etf_code: '00993A', data_date: legacyDate, holdings: yuanta(1965.36)}],
        detailed_changes: [
            {...changes('00400A', legacyDate), adjusted: [{stock_code: '2885', old_lots: 6026, new_lots: 6267.04, ratio: 1.04}]},
            {...changes('00993A', legacyDate), modified: [{stock_code: '2885', old_lots: 2739.36, new_lots: 1965.36,
                diff: -774, direction: 'down', adjustment_ratio: 1.04, unadjusted_old_lots: 2634}]}]};
    const {api} = await model(t, publications([modern, legacy, older]));

    const day = await api.getDay(date);
    const funds = Object.fromEntries(day.funds.map(fund => [fund.code, fund]));
    assert.deepEqual(funds['00981A'].changes.map(row => [row.code, row.kind, row.delta]), [['2330', 'increased', 20]]);
    assert.deepEqual(funds['00981A'].adjustments,
        [{code: '6669', name: '緯穎', market: 'TW', old: 1446.5, new: 4314.56, ratio: 2.982795, kind: 'exRights'}]);
    assert.deepEqual(funds['00982A'].changes.map(row => [row.kind, row.old, row.new, row.delta, row.ratio, row.unadjustedOld]),
        [['decreased', 1521.225, 1391.225, -130, 2.982795, 510]]);
    assert.deepEqual([funds['00982A'].adjustments, funds['00994A'].status, funds['00994A'].adjustments], [[], 'stale', []]);
    assert.deepEqual(day.stocks.map(stock => [stock.code, stock.net, stock.flows.map(flow => flow.fundCode)]),
        [['2330', 20, ['00981A']], ['6669', -130, ['00982A']]]);

    const old = await api.getDay(legacyDate);
    const legacyFunds = Object.fromEntries(old.funds.map(fund => [fund.code, fund]));
    assert.deepEqual([legacyFunds['00400A'].changes, legacyFunds['00400A'].adjustments.map(row => [row.code, row.ratio])],
        [[], [['2885', 1.04]]]);
    assert.deepEqual(legacyFunds['00993A'].changes.map(row => [row.old, row.delta, row.unadjustedOld]), [[2739.36, -774, 2634]]);
    assert.deepEqual(old.stocks.map(stock => [stock.code, stock.net]), [['2885', -774]]);
});

test('two holdings dates are compared on the basis left by the ex-rights adjustments in between', async t => {
    const {api} = await model(t, new Map([['reports_index.json', [
        {date: '2026-09-03', adjustments: [{etf: '00408A', date: '2026-09-02', stock: '6669', ratio: 2.982794759825}]},
        {date: '2026-09-02', adjustments: [
            {etf: '00981A', date: '2026-09-02', stock: '6669', ratio: 2.982794759825},
            {etf: '00981A', date: '2026-09-02', stock: '6669', ratio: 2.982794759825},
            {etf: '00981A', date: '09-02', stock: '2330', ratio: 3}, {etf: '00981A', date: '2026-09-02', stock: '2317', ratio: 0},
            {etf: '00988A', date: '2026-09-02', stock: '6857 jp', ratio: 5}]},
        {date: '2026-09-01'},
    ]]]));
    // A repeated row is one event; a row without a date or a positive ratio is not an event.
    assert.deepEqual(await api.getAdjustments(), [
        {etf: '00408A', date: '2026-09-02', code: '6669', ratio: 2.982794759825},
        {etf: '00981A', date: '2026-09-02', code: '6669', ratio: 2.982794759825},
        {etf: '00988A', date: '2026-09-02', code: '6857 JP', ratio: 5},
    ]);

    const held = (code, lots) => ({code, name: code, market: 'TW', lots, weight: 1});
    const before = [held('1101', 1000), held('1102', 2000), held('1103', 300.5), held('1104', 50), held('1105', 10),
        held('1107', 7), held('1108', 100)];
    const after = [held('1101', 1050), held('1102', 1970), held('1103', 631.051), held('1104', 60), held('1106', 5),
        held('1107', 7), held('1108', 100)];
    const dividend = code => ({code, ratio: 1.05});
    const {changes, adjustments} = api.adjustedSnapshotChanges(before, after, [
        dividend('1101'), dividend('1102'), dividend('1103'), {code: '1103', ratio: 2}, dividend('1105'), dividend('1106'),
        dividend('1108')]);
    const byCode = rows => Object.fromEntries(rows.map(row => [row.code, row]));
    // Only moved by its ratio, also across two adjustments and their one-share rounding: not a change.
    assert.deepEqual(adjustments.map(row => [row.code, row.old, row.new, row.ratio, row.kind]),
        [['1101', 1000, 1050, 1.05, 'exRights'], ['1103', 300.5, 631.051, 2.1, 'exRights']]);
    const moved = byCode(changes);
    assert.deepEqual(Object.keys(moved).sort(), ['1102', '1104', '1105', '1106', '1108']);
    // Sold 130 lots after the dividend; unchanged shares after a dividend are a sale too.
    assert.deepEqual([moved['1102'], moved['1108']].map(row => [row.kind, row.old, row.new, row.delta, row.unadjustedOld, row.ratio]),
        [['decreased', 2100, 1970, -130, 2000, 1.05], ['decreased', 105, 100, -5, 100, 1.05]]);
    // No adjustment, or the stock is on one side only: the plain difference.
    assert.deepEqual([moved['1104'], moved['1105'], moved['1106']].map(row => [row.kind, row.old, row.new, row.delta, row.unadjustedOld]),
        [['increased', 50, 60, 10, undefined], ['removed', 10, 0, -10, undefined], ['added', 0, 5, 5, undefined]]);
    // Without events the result is the plain comparison.
    assert.deepEqual(api.adjustedSnapshotChanges(before, after, []),
        {changes: api.snapshotChanges(before, after), adjustments: []});
});
