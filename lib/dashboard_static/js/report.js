  var EV = __EVALS__;
  var EVALS = {bundle: null, shown: generated, done: null, poll: null, busy: false};
  var EV_STATES = ['ok', 'no snapshots', 'no dir'];
  var EV_DAY = /^\d{4}-\d{2}-\d{2}$/, EV_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
  function evNumber(v) { return typeof v === 'number' && isFinite(v) ? v : null; }
  function evObject(v) { return !!v && typeof v === 'object' && !Array.isArray(v); }
  function evDay(v) {
    if (typeof v !== 'string' || !EV_DAY.test(v)) return false;
    var p = v.split('-').map(Number), d = new Date(0);
    // setUTCFullYear, unlike Date.UTC, keeps years 1-99 as written.
    d.setUTCFullYear(p[0], p[1] - 1, p[2]);
    return p[0] >= 1 && d.toISOString().slice(0, 10) === v;
  }
  function evHas(v, key) { return Object.prototype.hasOwnProperty.call(v, key); }
  function evKeys(v, keys) {
    return Object.keys(v).length === keys.length && keys.every(function (key) { return evHas(v, key); });
  }
  function evCount(v) { return Number.isSafeInteger(v) && v >= 0; }
  function evOptional(shape) {
    return shape === 'optional_number' || evObject(shape) && evKeys(shape, ['$optional']);
  }
  function evRollup(shape, v) {
    if (Array.isArray(shape)) return Array.isArray(v) && v.every(function (row) { return evRollup(shape[0], row); });
    if (evObject(shape) && evKeys(shape, ['$optional'])) return evRollup(shape.$optional, v);
    if (evObject(shape)) {
      if (!evObject(v)) return false;
      var keys = Object.keys(shape);
      return Object.keys(v).every(function (key) { return evHas(shape, key); }) &&
        keys.every(function (key) {
          if (!evHas(v, key)) return evOptional(shape[key]);
          return evRollup(shape[key], v[key]);
        });
    }
    if (shape === 'text') return typeof v === 'string';
    if (shape === 'count') return evCount(v);
    if (shape === 'nullable_number' || shape === 'optional_number') return v === null || evNumber(v) !== null;
    return shape === 'number' && evNumber(v) !== null;
  }
  var EV_REQUIRED = ['generated_at_epoch', 'schema', 'skipped', 'state', 'weeks'];
  function evBundleFields(b) {
    return EV_REQUIRED.every(function (key) { return evHas(b, key); }) && Object.keys(b).every(function (key) {
      return EV_REQUIRED.indexOf(key) >= 0 || evHas(EV.rollups, key) && evRollup(EV.rollups[key], b[key]);
    });
  }
  function evTime(v) { return v === null || typeof v === 'string' && EV_TIME.test(v); }
  function evMetric(v) { return v === null || v === EV.unrecorded || evNumber(v) !== null; }
  function evWeek(w) {
    return evObject(w) && evKeys(w, ['metrics', 'since', 'until', 'week']) && evDay(w.week) && evTime(w.since) &&
      evTime(w.until) && evObject(w.metrics) &&
      Object.keys(w.metrics).every(function (k) { return EV.metric_keys.indexOf(k) >= 0 && evMetric(w.metrics[k]); });
  }
  var EV_CHECKS = [
    evBundleFields,
    function (b) { return b.schema === 1 && EV_STATES.indexOf(b.state) >= 0; },
    function (b) { return evCount(b.skipped); },
    function (b) { return evNumber(b.generated_at_epoch) !== null; },
    function (b) { return Array.isArray(b.weeks) && b.weeks.length <= EV.keep; },
    function (b) { return (b.state === 'ok') === (b.weeks.length > 0); },
    function (b) { return b.state !== 'no dir' || b.skipped === 0; },
    function (b) { return b.weeks.every(function (w, i) { return evWeek(w) && (!i || b.weeks[i - 1].week > w.week); }); },
  ];
  function evValue(row, weeks, i) {
    function read(j) { return j < weeks.length ? evNumber(weeks[j].metrics[row.metric]) : null; }
    var now = read(i);
    if (!row.shipped || now === null) return now;
    var before = read(i + 1);
    return before === null ? null : now - before;
  }
  function evHalfUp(x, digits) {
    var p = Math.pow(10, digits), scaled = x * p;
    return isFinite(scaled) ? Math.round(scaled) / p : null;
  }
  // Python's exact round-half-even on the double's binary value; toFixed rounds ties up.
  function evFixed(n, digits) {
    var view = new DataView(new ArrayBuffer(8));
    view.setFloat64(0, n);
    var hi = view.getUint32(0), exp = (hi >>> 20) & 0x7ff;
    var mant = (BigInt(hi & 0xfffff) << 32n) | BigInt(view.getUint32(4));
    if (exp) mant |= 1n << 52n; else exp = 1;
    var v = mant * 10n ** BigInt(digits), shift = BigInt(1075 - exp);
    if (shift <= 0n) v <<= -shift;
    else {
      var q = v >> shift, r = v - (q << shift), half = 1n << (shift - 1n);
      v = r > half || (r === half && (q & 1n)) ? q + 1n : q;
    }
    var s = v.toString().padStart(digits + 1, '0');
    return digits ? s.slice(0, -digits) + '.' + s.slice(-digits) : s;
  }
  function evFormat(kind, n, suffix, signed) {
    var sign = n < 0 ? '-' : signed && n > 0 ? '+' : '';
    var parts = evFixed(Math.abs(n), kind.digits).split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return sign + kind.prefix + parts.join('.') + suffix;
  }
  function evalsBundle(data) {
    return evObject(data) && EV_CHECKS.every(function (ok) { return ok(data); }) ? data : null;
  }
  function loadEvals() {
    var epoch = latest.generated_at_epoch;
    if (EVALS.busy || EVALS.poll === accepted || EVALS.done === epoch) return;
    if (EVALS.bundle && EVALS.shown >= epoch) return;
    EVALS.busy = true;
    function settle() { EVALS.busy = false; EVALS.poll = accepted; }
    function fail() { settle(); EVALS.done = epoch; }
    fetch('evals.json', {cache: 'no-store', credentials: 'same-origin'}).then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    }).then(function (data) {
      var bundle = evalsBundle(data);
      if (!bundle) { fail(); return; }
      settle();
      var at = bundle.generated_at_epoch;
      if (at >= epoch) EVALS.done = epoch;
      if (at < EVALS.shown || (at === EVALS.shown && EVALS.bundle)) return;
      EVALS.bundle = bundle;
      EVALS.shown = at;
      render(latest);
    }, fail);
  }
  var RP = __REPORT__;
  function rpWindowFromHash() {
    var hash = String(location.hash || '');
    var key = hash.slice(0, 8) === '#window=' ? hash.slice(8) : '';
    var win = RP.windows.filter(function (w) { return w.key === key; })[0];
    return win ? win.key : 'week';
  }
  var rpWindow = rpWindowFromHash();
  function rpWeeks(win) {
    var b = EVALS.bundle, weeks = b ? b.weeks : [];
    return win.weeks === null ? weeks.slice() : weeks.slice(0, win.weeks);
  }
  function rpMetric(metric) {
    var weeks = rpWeeks(RP.windows[0]);
    var row = EV.rows.filter(function (r) { return r.metric === metric; })[0];
    return weeks.length ? evValue(row, weeks, 0) : null;
  }
  function rpTotal(weeks, metric, kindName) {
    var kind = EV.kinds[kindName], total = 0;
    var row = EV.rows.filter(function (r) { return r.metric === metric; })[0];
    for (var i = 0; i < weeks.length; i++) {
      var value = evValue(row, weeks, i);
      var shown = value === null ? null : evHalfUp(value * kind.scale, kind.digits);
      if (shown === null) return null;
      total += shown;
    }
    return weeks.length ? total : null;
  }
  function rpSpan(weeks) {
    if (!weeks.length) return null;
    if (weeks.length === 1) return RP.text.week_of + weeks[0].week;
    return weeks.length + RP.text.weeks + weeks[weeks.length - 1].week + RP.text.to + weeks[0].week;
  }
  function rpQaRunner(r) {
    var text = num(r.passed) + ' / ' + num(r.failed) + ' / ' + num(r.blocked) + ' / ' + num(r.cancelled);
    var time = [];
    if (r.lanes) time.push(num(r.lanes) + RP.text.lanes + rpShown('hours', r.lane_hours || 0));
    if (r.queue_wait_hours) time.push(rpShown('hours', r.queue_wait_hours) + RP.text.wait);
    return time.length ? text + ' · ' + time.join(', ') : text;
  }
  function rpShown(kindName, v) {
    var kind = EV.kinds[kindName];
    var shown = v === null ? null : evHalfUp(v * kind.scale, kind.digits);
    return shown === null ? null : evFormat(kind, shown, kind.suffix, false);
  }
  function rpInterventions(d, win) {
    var weeks = rpWeeks(win), span = rpSpan(weeks);
    var caption = span ? RP.text.stepped_in + ' · ' + span : RP.text.stepped_in;
    return [rpShown('count', rpTotal(weeks, 'max-interventions', 'count')), caption];
  }
  function rpFirstPass() {
    return [rpShown('rate', rpMetric('first-pass-approve-rate')), RP.text.first_review];
  }
  function rpCycle(d, win) {
    if (win.key !== 'week') return [null, RP.text.no_add];
    var p90 = rpShown('hours', rpMetric('cycle-time-p90-hours')) || RP.text.unknown;
    return [rpShown('hours', rpMetric('cycle-time-p50-hours')), RP.text.median + p90 + RP.text.at_90th];
  }
  function rpCost(d) {
    var r = d.telemetry;
    if (!r || (r.state !== 'ok' && r.state !== 'empty')) return [null, RP.text.no_telemetry];
    var totals = r.totals, jobs = totals.jobs;
    var names = r.by_harness.filter(function (h) { return h.priced_jobs; }).map(function (h) { return h.name; });
    var reporters = names.length
      ? names.join(', ') + ' report' + (names.length === 1 ? 's' : '') + ' cost' : RP.text.no_reporter;
    return [totals.priced_jobs ? usd(totals.cost_usd) : null,
      'last ' + r.window_days + ' days · ' + num(jobs) + ' job' + (jobs === 1 ? '' : 's') + ' · ' + reporters];
  }
  function rpWasted(d, win) {
    var weeks = rpWeeks(win);
    var productive = rpTotal(weeks, 'productive-cost-usd', 'usd'), wasted = rpTotal(weeks, 'wasted-cost-usd', 'usd');
    if (productive === null || wasted === null) return [null, RP.text.no_spend];
    var spent = productive + wasted;
    return [spent ? rpShown('rate', wasted / spent) : null,
      rpShown('usd', wasted) + ' wasted of ' + rpShown('usd', spent) + ' spent'];
  }
  var RP_TILES = [rpInterventions, rpFirstPass, rpCycle, rpCost, rpWasted];
  var RP_SHIPPED = {merged: true, done: true, 'handed-off': true};
  var RP_BUCKETS = ['0 rounds', '1 round', '2 rounds', '3 rounds', '4 or more'];
  function rpCount(win, metric) { return rpShown('count', rpTotal(rpWeeks(win), metric, 'count')); }
  function rpH2(title, sub) {
    var h2 = el('h2', 'mc-rp-h2'), name = add(h2, el('span'));
    add(name, el('span', 'mc-rp-sq')).setAttribute('aria-hidden', 'true');
    add(name, document.createTextNode(title));
    add(h2, el('span', 'mc-rp-sub', sub));
    return h2;
  }
  function rpFact(label, value, id) {
    var row = el('div', 'mc-rp-kv');
    if (id) row.setAttribute('id', id);
    add(row, el('span', null, label));
    add(row, el('b', null, value === null ? RP.text.unknown : value));
    return row;
  }
  function rpRounds(d, win, keptWeekly) {
    var shipped = d.tickets.filter(function (r) { return RP_SHIPPED[r.state]; }), total = shipped.length;
    var counts = RP_BUCKETS.map(function () { return 0; });
    shipped.forEach(function (r) { counts[Math.min(r.round, RP_BUCKETS.length - 1)] += 1; });
    var top = Math.max.apply(null, counts);
    var root = el('section', 'mc-rp-pan mc-rp-rounds');
    add(root, rpH2(RP.text.rounds, num(total) + RP.text.shipped));
    if (total) {
      var bars = add(root, el('div', 'mc-rp-bars'));
      counts.forEach(function (n, i) {
        var bar = add(bars, el('div', 'mc-rp-bar'));
        add(bar, el('span', 'mc-rp-bk', RP_BUCKETS[i]));
        var track = add(bar, el('span', 'mc-rp-track'));
        track.setAttribute('aria-hidden', 'true');
        add(track, el('span', i ? 'mc-rp-fill' : 'mc-rp-fill mc-rp-zero'))
          .setAttribute('style', 'width:' + tenths(Math.floor((2000 * n + top) / (2 * top))) + '%');
        var count = add(bar, el('span', 'mc-rp-bn'));
        add(count, el('b', i ? null : 'mc-rp-ok', num(n)));
        add(count, document.createTextNode(' · ' + Math.floor((200 * n + total) / (2 * total)) + '%'));
      });
    } else {
      add(root, el('p', 'mc-rp-empty', RP.text.no_shipped));
    }
    var kvs = add(root, el('div', 'mc-rp-kvs')), weekly = keptWeekly;
    if (!weekly) {
      weekly = el('div');
      weekly.setAttribute('id', 'mc-rp-weekly');
      add(weekly, rpFact(RP.text.cap, rpShown('rate', rpMetric('cap-rate'))));
      [['failed', 'failed-jobs'], ['stuck', 'stuck-jobs'], ['poll_errors', 'poll-errors']].forEach(function (x) {
        add(weekly, rpFact(RP.text[x[0]] + win.per, rpCount(win, x[1])));
      });
    }
    add(kvs, weekly);
    var t = d.queue.totals, ended = t.done + t.failed, line = add(kvs, el('div', 'mc-rp-kv'));
    add(line, el('span', null, RP.text.lifetime));
    var life = add(line, el('span', 'mc-rp-life'));
    add(life, el('b', 'mc-rp-ok', num(t.done)));
    add(life, document.createTextNode(RP.text.done));
    add(life, el('b', 'mc-rp-bad', num(t.failed)));
    add(life, document.createTextNode(RP.text.failed_jobs));
    add(life, document.createTextNode(ended
      ? Math.floor(100 * t.done / ended + 0.5) + RP.text.of + num(ended) + RP.text.finished : RP.text.no_finished));
    return root;
  }
  function rpHands(d, win, keptWakes) {
    var s = d.handoff_savings;
    var lit = s.scripted_share === null ? null : Math.floor(s.scripted_share * 100 + 0.5);
    var root = el('section', 'mc-rp-pan mc-rp-hands');
    add(root, rpH2(RP.text.hands, RP.text.share_def));
    var share = add(root, el('div', 'mc-rp-share'));
    var waffle = add(share, el('div', lit === null ? 'mc-rp-waffle mc-rp-none' : 'mc-rp-waffle'));
    waffle.setAttribute('aria-hidden', 'true');
    for (var i = 0; i < 100; i++) add(waffle, el('span', lit !== null && i < lit ? 'mc-rp-s' : null));
    var said = add(share, el('div', 'mc-rp-said'));
    add(said, el('span', 'mc-rp-big', lit === null ? RP.text.no_share : lit + '%'));
    add(said, el('span', 'mc-rp-cap', lit === null ? RP.text.no_handoffs : RP.text.by_script));
    var kvs = add(root, el('div', 'mc-rp-kvs'));
    ['scripted', 'bot_to_bot', 'engine_handled', 'engine_escalated'].forEach(function (key) {
      add(kvs, rpFact(RP.text[key], num(s[key])));
    });
    add(kvs, keptWakes || rpFact(RP.text.wakes + win.per, rpCount(win, 'wasted-wakes'), 'mc-rp-wakes'));
    return root;
  }
  function rpChoice(group, key, label, pressed, select) {
    var btn = el('button', 'mc-rp-win', label);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-' + group, key);
    btn.setAttribute('aria-pressed', pressed ? 'true' : 'false');
    btn.addEventListener('click', function () {
      select();
      if (latest) render(latest);
    });
    return btn;
  }
  function rpWindowBtn(win, pressed) {
    return rpChoice('window', win.key, win.label, pressed, function () {
      rpWindow = win.key;
      var base = location.pathname + location.search;
      history.replaceState(null, '', win.key === 'week' ? base : base + '#window=' + win.key);
    });
  }
  function rpReadinessChecks(project, win) {
    var data = project.readiness;
    if (!evObject(data) || data.version !== 1 || data.repo !== project.repo ||
        (evHas(data, 'window') && data.window !== win.key) || !Array.isArray(data.items)) return [];
    var checks = [];
    for (var i = 0; i < data.items.length; i++) {
      var item = data.items[i];
      if (!evObject(item) || RP.checks.indexOf(item.check) < 0 ||
          typeof item.status !== 'string' || !evHas(RP.readiness_states, item.status)) return [];
      checks.push([item.check, RP.readiness_states[item.status]]);
    }
    return checks;
  }
  var rpProject = null;
  function rpReadiness(d, win) {
    var nodes = [rpH2(RP.text.readiness, RP.text.latest_assessment)];
    var empty = el('p', 'mc-rp-note', RP.text.no_assessment);
    var projects = d.projects;
    if (!Array.isArray(projects) || !projects.every(function (p) {
      return evObject(p) && typeof p.repo === 'string' && p.repo.trim();
    })) projects = [];
    var project = projects.find(function (p) { return p.repo === rpProject; }) || projects[0];
    rpProject = project ? project.repo : null;
    if (!project) return nodes.concat(empty);
    var bar = el('div', 'mc-rp-windows');
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', 'Project');
    projects.forEach(function (p) {
      add(bar, rpChoice('project', p.repo, p.repo, p === project, function () { rpProject = p.repo; }));
    });
    nodes.push(bar);
    var checks = rpReadinessChecks(project, win);
    if (!checks.length) return nodes.concat(empty);
    var gaps = project.readiness.knowledge_gaps;
    if (!Array.isArray(gaps) || !gaps.every(function (g) { return typeof g === 'string' && g.trim(); })) {
      gaps = [RP.text.not_assessed];
    }
    var grid = el('div', 'mc-rp-mgrid mc-rp-kvs');
    add(grid, rpDigestCard(RP.text.checks, checks));
    var card = add(grid, el('div', 'mc-rp-mcard'));
    add(card, el('span', 'mc-rp-lab', RP.text.gaps));
    (gaps.length ? gaps : [RP.text.none_recorded]).forEach(function (gap) {
      add(add(card, el('div', 'mc-rp-mf')), el('span', null, gap));
    });
    return nodes.concat(grid);
  }
  var RP_TINTS = Object.create(null);
  RP.harnesses.forEach(function (name) { RP_TINTS[name] = true; });
  function rpHarnessTint(name) { return RP_TINTS[name] ? 'mc-rp-h-' + name : ''; }
  function rpCostText(cost, estimated) {
    if (cost === null) return null;
    return estimated ? cost + RP.text.estimated : cost;
  }
  function rpCell(label, value, left, cls, bold) {
    var td = el('span', left ? 'mc-rp-td mc-rp-l' : 'mc-rp-td');
    add(td, el('span', 'mc-rp-cl', label));
    if (value === null) {
      add(td, el('span', 'mc-rp-v mc-rp-muted', RP.text.unknown));
    } else {
      add(td, el(bold ? 'b' : 'span', cls ? 'mc-rp-v ' + cls : 'mc-rp-v', value));
    }
    return td;
  }
  function rpUtc(ts) {
    return new Date(Math.floor(ts) * 1000).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  }
  function rpMeasureValue(row, key) {
    var m = row[key];
    return (m === null || m === undefined || m.value === null || m.value === undefined) ? null : m.value;
  }
  function rpTokenRowEl(row) {
    var cols = RP.token_cols;
    var tr = el('div', 'mc-rp-g6 mc-rp-tr');
    add(tr, rpCell(cols[0], row.name, true, rpHarnessTint(row.name), false));
    add(tr, rpCell(cols[1], row.jobs, false, '', false));
    add(tr, rpCell(cols[2], row.tokens_in, false, '', false));
    add(tr, row.is_total ? el('span', 'mc-rp-td mc-rp-empty-cell') : rpCell(cols[3], row.tokens_cached, false, '', false));
    add(tr, rpCell(cols[4], row.tokens_out, false, '', false));
    add(tr, rpCell(cols[5], rpCostText(row.cost, row.estimated), false, '', true));
    return tr;
  }
  function rpTokens(d) {
    var r = d.telemetry;
    var hasRollup = Boolean(r && (r.state === 'ok' || r.state === 'empty'));
    var windowDays = hasRollup ? r.window_days : 7;
    var unknownCounts = Object.create(null);
    var byHarness = (hasRollup && r.by_harness) ? r.by_harness : [];
    var rows = [], totalCost = 0, hasTotalCost = false, anyEst = false;
    for (var j = 0; j < byHarness.length; j++) {
      var h = byHarness[j], name = h.name, costVal = null, est = false;
      if (Object.prototype.hasOwnProperty.call(h, 'effective_cost_usd')) {
        costVal = h.effective_cost_usd;
        est = Boolean(h.estimated_jobs);
      } else if (h.priced_jobs > 0) {
        costVal = h.cost_usd;
        est = false;
      }
      var unknownJobs = Object.prototype.hasOwnProperty.call(h, 'cost_unknown_jobs')
        ? h.cost_unknown_jobs
        : Math.max(0, h.jobs - h.priced_jobs);
      if (unknownJobs > 0) unknownCounts[name] = (unknownCounts[name] || 0) + unknownJobs;
      if (costVal !== null && costVal !== undefined) {
        totalCost += costVal;
        hasTotalCost = true;
      }
      if (est) anyEst = true;
      rows.push({
        name: name,
        jobs: num(h.jobs),
        tokens_in: num(h.tokens_in),
        tokens_cached: num(h.tokens_cached),
        tokens_out: num(h.tokens_out),
        cost: (costVal === null || costVal === undefined) ? null : usd(costVal),
        estimated: est,
        is_total: false
      });
    }
    var totals = hasRollup ? r.totals : null;
    var totalRow = (rows.length && totals) ? {
      name: RP.text.all,
      jobs: num(totals.jobs),
      tokens_in: compactCount(totals.tokens_in),
      tokens_cached: '',
      tokens_out: compactCount(totals.tokens_out),
      cost: hasTotalCost ? usd(totalCost) : null,
      estimated: anyEst,
      is_total: true
    } : null;
    var unknownByHarness = Object.keys(unknownCounts).map(function (k) { return [k, unknownCounts[k]]; });
    unknownByHarness.sort(function (a, b) {
      return (b[1] - a[1]) || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
    });
    var unmetered = totals ? totals.unmetered_jobs : 0;
    var foot = null;
    if (hasRollup) {
      var unknownTotal = unknownByHarness.reduce(function (sum, pair) { return sum + pair[1]; }, 0);
      foot = num(unknownTotal) + ' job' + (unknownTotal === 1 ? '' : 's') + ' with unknown cost';
      if (unknownByHarness.length) {
        foot += ' (' + unknownByHarness.map(function (p) { return p[0] + ' ' + num(p[1]); }).join(', ') + ')';
      }
      if (unmetered > 0) foot += ' · ' + num(unmetered) + RP.text.no_token_usage;
    }
    var root = el('section', 'mc-rp-pan mc-rp-tokens');
    add(root, rpH2(RP.text.tokens, RP.text.tokens_sub_prefix + windowDays + RP.text.tokens_sub_suffix));
    if (rows.length) {
      var head = add(root, el('div', 'mc-rp-g6 mc-rp-th'));
      RP.token_cols.forEach(function (col, idx) {
        add(head, el('span', idx === 0 ? 'mc-rp-td mc-rp-l' : 'mc-rp-td', col));
      });
      rows.forEach(function (row) { add(root, rpTokenRowEl(row)); });
      if (totalRow) add(root, rpTokenRowEl(totalRow));
    } else {
      add(root, el('p', 'mc-rp-empty', RP.text.no_telemetry));
    }
    if (foot !== null) add(root, el('p', 'mc-rp-foot', foot));
    return root;
  }
  function rpModelRowEl(row) {
    var cols = RP.model_cols;
    var shareV = rpMeasureValue(row, 'share');
    var roundsV = rpMeasureValue(row, 'rounds_to_approve');
    var fixV = rpMeasureValue(row, 'fix_rounds');
    var costV = rpMeasureValue(row, 'cost_usd');
    var costStr = costV === null ? null : usd(costV);
    var tr = el('div', 'mc-rp-g9 mc-rp-tr');
    add(tr, rpCell(cols[0], String(row.role), true, '', true));
    add(tr, rpCell(cols[1], String(row.harness), true, rpHarnessTint(String(row.harness)), false));
    add(tr, rpCell(cols[2], row.model === null || row.model === undefined ? null : row.model, true, '', false));
    add(tr, rpCell(cols[3], row.risk === null || row.risk === undefined ? null : row.risk, true, '', false));
    add(tr, rpCell(cols[4], shareV === null ? null : Math.floor(shareV * 100 + 0.5) + '%', false, '', false));
    add(tr, rpCell(cols[5], num(row.jobs), false, '', false));
    add(tr, rpCell(cols[6], roundsV === null ? null : tenths(Math.floor(roundsV * 10 + 0.5)), false, '', false));
    add(tr, rpCell(cols[7], fixV === null ? null : tenths(Math.floor(fixV * 10 + 0.5)), false, '', false));
    add(tr, rpCell(cols[8], rpCostText(costStr, Boolean(row.cost_estimated)), false, '', true));
    return tr;
  }
  function rpModelsInner(d) {
    var mix = (d.harness_report && d.harness_report.since_mix) || {};
    var version = mix.version === undefined ? null : mix.version;
    var since = mix.since === undefined ? null : mix.since;
    var saved = since === null ? null : rpUtc(since);
    var sub, empty;
    if (version !== null && saved !== null) {
      sub = 'mix version ' + version + ' · saved ' + saved;
      empty = RP.text.no_mix_jobs + ' Mix version ' + version + ', saved ' + saved + '.';
    } else if (version !== null) {
      sub = 'mix version ' + version;
      empty = RP.text.no_mix_jobs + ' Mix version ' + version + '.';
    } else if (saved !== null) {
      sub = RP.text.tracked_defaults + ' · saved ' + saved;
      empty = RP.text.no_mix_jobs + ' Tracked defaults, saved ' + saved + '.';
    } else {
      sub = RP.text.tracked_defaults;
      empty = RP.text.no_mix_jobs + ' Tracked defaults (not saved yet).';
    }
    var nodes = [rpH2(RP.text.models, sub)];
    var rows = mix.rows || [];
    if (rows.length) {
      var head = el('div', 'mc-rp-g9 mc-rp-th');
      RP.model_cols.forEach(function (col, idx) {
        add(head, el('span', idx < 4 ? 'mc-rp-td mc-rp-l' : 'mc-rp-td', col));
      });
      nodes.push(head);
      rows.forEach(function (row) { nodes.push(rpModelRowEl(row)); });
    } else {
      nodes.push(el('p', 'mc-rp-empty', empty));
    }
    nodes.push(el('p', 'mc-rp-note', RP.text.models_note));
    return nodes;
  }
  function rpKnown(v) { return typeof v === 'number' && isFinite(v) ? v : null; }
  function rpPct100(v) { return tenths(Math.floor(v * 10 + 0.5)) + '%'; }
  function rpRollupSub() {
    var weeks = rpWeeks(RP.windows[0]);
    return weeks.length ? RP.text.week_of + weeks[0].week : RP.text.latest_report;
  }
  function rpDigestRows(parent, rows) {
    if (!rows.length) {
      add(parent, el('span', 'mc-rp-cap', RP.text.none_recorded));
      return;
    }
    rows.forEach(function (pair) {
      var row = add(parent, el('div', 'mc-rp-mf'));
      add(row, el('span', null, pair[0]));
      add(row, el('b', null, pair[1] === null ? RP.text.unknown : pair[1]));
    });
  }
  function rpDigestCard(title, rows, note, extra) {
    var card = el('div', 'mc-rp-mcard');
    add(card, el('span', 'mc-rp-lab', title));
    if (note !== null && note !== undefined) add(card, el('span', 'mc-rp-cap', note));
    rpDigestRows(card, rows);
    if (extra) extra(card);
    return card;
  }
  function rpAccountRowEl(row) {
    var cols = RP.account_cols;
    var tr = el('div', 'mc-rp-g6 mc-rp-tr');
    add(tr, rpCell(cols[0], String(row.account), true, '', false));
    add(tr, rpCell(cols[1], num(row.jobs), false, '', false));
    add(tr, rpCell(cols[2], num(row.tokens_in), false, '', false));
    add(tr, rpCell(cols[3], num(row.tokens_cached), false, '', false));
    add(tr, rpCell(cols[4], num(row.tokens_out), false, '', false));
    add(tr, rpCell(cols[5], usd(row.shadow_usd), false, '', true));
    return tr;
  }
  function rpDigestInner() {
    var sub = rpRollupSub();
    var raw = EVALS.bundle ? EVALS.bundle.weekly_digest : null;
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return [rpH2(RP.text.digest, sub), el('p', 'mc-rp-empty', RP.text.no_digest)];
    }
    var causes = (raw.failure_causes || []).map(function (r) { return [String(r.cause), num(r.count)]; });
    var conflicts = (raw.conflict_files || []).map(function (r) { return [String(r.path), num(r.count)]; });
    var dec = raw.decisions || {};
    var decisions = [
      [RP.text.another_round, num(dec.another_round || 0)],
      [RP.text.overrule, num(dec.overrule || 0)],
      [RP.text.split, num(dec.split || 0)]
    ];
    var overruled = (raw.overruled_reasons || []).map(function (r) { return [String(r.cause), num(r.count)]; });
    var qa = (raw.qa_by_runner || []).map(function (r) { return [String(r.runner), rpQaRunner(r)]; });
    var grid = el('div', 'mc-rp-mgrid');
    add(grid, rpDigestCard(RP.text.failure_causes, causes, null, null));
    add(grid, rpDigestCard(RP.text.conflict_files, conflicts, null, null));
    add(grid, rpDigestCard(RP.text.decisions_overrules, decisions, null, function (card) {
      add(card, el('span', 'mc-rp-lab', RP.text.overruled_reasons));
      rpDigestRows(card, overruled);
    }));
    add(grid, rpDigestCard(RP.text.qa_by_runner, qa, RP.text.qa_legend, null));
    var nodes = [rpH2(RP.text.digest, sub), grid, el('h3', 'mc-rp-dsub', RP.text.account_totals)];
    var accounts = raw.account_totals || [];
    if (accounts.length) {
      var head = el('div', 'mc-rp-g6 mc-rp-th');
      RP.account_cols.forEach(function (col, idx) {
        add(head, el('span', idx === 0 ? 'mc-rp-td mc-rp-l' : 'mc-rp-td', col));
      });
      nodes.push(head);
      accounts.forEach(function (row) { nodes.push(rpAccountRowEl(row)); });
    } else {
      nodes.push(el('p', 'mc-rp-empty', RP.text.none_recorded));
    }
    return nodes;
  }
  function rpScorecardRowEl(row) {
    var cols = RP.scorecard_cols;
    var r1 = rpKnown(row.r1_approve_pct);
    var rounds = rpKnown(row.avg_review_rounds);
    var fail = rpKnown(row.fail_pct);
    var exit0 = rpKnown(row.exit0_fail_pct);
    var avgTokens = rpKnown(row.avg_total_tokens);
    var elapsed = rpKnown(row.median_elapsed_seconds);
    var shadow = rpKnown(row.shadow_usd_per_ticket);
    var tr = el('div', 'mc-rp-g11 mc-rp-tr');
    add(tr, rpCell(cols[0], String(row.role), true, '', true));
    add(tr, rpCell(cols[1], String(row.harness), true, rpHarnessTint(String(row.harness)), false));
    add(tr, rpCell(cols[2], row.model ? String(row.model) : null, true, '', false));
    add(tr, rpCell(cols[3], row.effort ? String(row.effort) : null, true, '', false));
    add(tr, rpCell(cols[4], num(row.jobs), false, '', false));
    add(tr, rpCell(cols[5], num(row.tickets), false, '', false));
    add(tr, rpCell(cols[6], r1 === null ? null : rpPct100(r1), false, '', false));
    add(tr, rpCell(cols[7], rounds === null ? null : tenths(Math.floor(rounds * 10 + 0.5)), false, '', false));
    add(tr, rpCell(cols[8], fail === null ? null : rpPct100(fail), false, '', false));
    add(tr, rpCell(cols[9], exit0 === null ? null : rpPct100(exit0), false, '', false));
    add(tr, rpCell(cols[10], avgTokens === null ? null : num(Math.floor(avgTokens + 0.5)), false, '', false));
    add(tr, rpCell(cols[11], elapsed === null ? null : dur(elapsed), false, '', false));
    add(tr, rpCell(cols[12], shadow === null ? null : usd(shadow), false, '', true));
    return tr;
  }
  function rpScorecardInner() {
    var sub = rpRollupSub();
    var raw = EVALS.bundle ? EVALS.bundle.model_scorecard : null;
    if (!Array.isArray(raw)) {
      return [rpH2(RP.text.scorecard, sub), el('p', 'mc-rp-empty', RP.text.no_scorecard)];
    }
    var nodes = [rpH2(RP.text.scorecard, sub)];
    if (raw.length) {
      var head = el('div', 'mc-rp-g11 mc-rp-th');
      RP.scorecard_cols.forEach(function (col, idx) {
        add(head, el('span', idx < 4 ? 'mc-rp-td mc-rp-l' : 'mc-rp-td', col));
      });
      nodes.push(head);
      raw.forEach(function (row) { nodes.push(rpScorecardRowEl(row)); });
    } else {
      nodes.push(el('p', 'mc-rp-empty', RP.text.empty_scorecard));
    }
    return nodes;
  }
  function rpDaySpan(w) {
    var since = w && w.since ? w.since.slice(0, 10) : null, until = w && w.until ? w.until.slice(0, 10) : null;
    if (since && until) return since + RP.text.to + until;
    if (since || until) return since ? RP.text.from + since : RP.text.until + until;
    return RP.text.no_window;
  }
  function rpOutcomeValue(kindName, v, signed) {
    var kind = RP.outcome_kinds[kindName], n = rpKnown(v);
    var shown = n === null ? null : evHalfUp(n * kind.scale, kind.digits);
    return shown === null ? null : evFormat(kind, shown, signed ? kind.delta_suffix : kind.suffix, signed);
  }
  function rpSample(s) { return num(s.outcomes) + RP.text.outcomes_n + num(s.settled) + RP.text.settled_n; }
  function rpState(key) { return evHas(RP.text, key) ? RP.text[key] : RP.text.invalid; }
  function rpOutcomeCell(label, value) {
    return value === null ? rpCell(label, RP.text.unavailable, false, 'mc-rp-muted', false) : rpCell(label, value, false, '', false);
  }
  function rpOutcomeRowEl(row) {
    var cols = RP.outcome_cols, tr = el('div', 'mc-rp-g6 mc-rp-tr');
    add(tr, rpCell(cols[0], row.label, true, '', true));
    add(tr, rpOutcomeCell(cols[1], row.current));
    add(tr, rpOutcomeCell(cols[2], row.baseline));
    add(tr, rpOutcomeCell(cols[3], row.change));
    add(tr, rpCell(cols[4], row.basis, false, row.basis === 'unavailable' ? 'mc-rp-muted' : '', false));
    add(tr, rpCell(cols[5], row.covered, false, '', false));
    return tr;
  }
  function rpOutcomesInner(win) {
    var card = EVALS.bundle ? EVALS.bundle.release_scorecard : null;
    if (!card) return [rpH2(RP.text.outcomes, RP.text.latest_report), el('p', 'mc-rp-empty', RP.text.no_release)];
    var span = rpDaySpan(card.window);
    var sub = (card.project === 'all' ? RP.text.all_projects : card.project) + ' · ' + span;
    var current = card.current, baseline = card.baseline || {}, comparison = card.comparison;
    if (!current || RP.readable.indexOf(card.state) < 0) {
      return [rpH2(RP.text.outcomes, sub), el('p', 'mc-rp-empty', rpState(card.state))];
    }
    var compared = card.baseline_window ? span + RP.text.against + rpDaySpan(card.baseline_window) : span;
    var sample, assessment;
    if (!comparison) {
      sample = num(current.outcomes) + RP.text.no_baseline_n;
      assessment = rpState(card.state);
    } else {
      sample = rpSample(comparison.sample.current) + RP.text.baseline_n + rpSample(comparison.sample.baseline);
      assessment = evHas(RP.text, comparison.assessment) ? RP.text[comparison.assessment] : comparison.assessment;
    }
    var kvs = el('div', 'mc-rp-kvs');
    add(kvs, rpFact(RP.text.compared, compared));
    add(kvs, rpFact(RP.text.sample, sample));
    add(kvs, rpFact(RP.text.assessment, assessment));
    var head = el('div', 'mc-rp-g6 mc-rp-th');
    RP.outcome_cols.forEach(function (col, idx) {
      add(head, el('span', idx === 0 ? 'mc-rp-td mc-rp-l' : 'mc-rp-td', col));
    });
    var nodes = [rpH2(RP.text.outcomes, sub), kvs, head];
    RP.outcome_rows.forEach(function (spec) {
      var now = current[spec[1]], before = baseline[spec[1]];
      nodes.push(rpOutcomeRowEl({
        label: spec[0],
        current: rpOutcomeValue(spec[4], now[spec[2]], false),
        baseline: before ? rpOutcomeValue(spec[4], before[spec[2]], false) : null,
        change: comparison ? rpOutcomeValue(spec[4], comparison.delta[spec[3]], true) : null,
        basis: now.label,
        covered: num(now.covered) + ' of ' + num(now.total)
      }));
    });
    var throughput = rpSpan(rpWeeks(win));
    if (throughput) nodes.push(el('p', 'mc-rp-note', RP.text.throughput_note + throughput + RP.text.comparison_note));
    return nodes;
  }
  function rpShipped(d) {
    var counts = [], now = d.generated_at_epoch, i;
    for (i = 0; i < RP.days; i++) counts.push(0);
    d.tickets.forEach(function (r) {
      var at = rpKnown(r.shipped_at), age = at === null ? null : now - at;
      if (age !== null && age >= 0 && age < RP.days * 86400) counts[RP.days - 1 - Math.floor(age / 86400)] += 1;
    });
    var top = Math.max.apply(null, counts), total = 0;
    counts.forEach(function (n) { total += n; });
    var root = el('section', 'mc-rp-pan mc-rp-shipped');
    add(root, rpH2(RP.text.shipped_per_day, num(total) + RP.text.shipped_sub));
    var days = add(root, el('ol', 'mc-rp-days'));
    counts.forEach(function (n, i) {
      var ago = RP.days - 1 - i, day = add(days, el('li', 'mc-rp-day'));
      day.setAttribute('aria-label', ago ? num(n) + RP.text.between + (ago + 1) + RP.text.and + ago + RP.text.days_ago
        : num(n) + RP.text.last_day);
      add(day, el('span', 'mc-rp-dn', num(n)));
      var col = add(day, el('span', 'mc-rp-col'));
      col.setAttribute('aria-hidden', 'true');
      add(col, el('span', 'mc-rp-dfill'))
        .setAttribute('style', 'height:' + (top ? tenths(Math.floor((2000 * n + top) / (2 * top))) : '0.0') + '%');
    });
    var axis = add(root, el('div', 'mc-rp-axis'));
    add(axis, el('span', null, RP.text.two_weeks_ago));
    add(axis, el('span', null, RP.text.now));
    return root;
  }
  var RP_FORMATS = {
    count: num,
    duration: dur,
    share: function (v) { return Math.floor(v * 100 + 0.5) + '%'; }
  };
  function rpLeaf(d, win, block, span, field) {
    var node = d.measures, keys = [block, span || win.measures, field];
    for (var i = 0; i < keys.length; i++) {
      if (keys[i] === null || node === null || typeof node !== 'object') return null;
      node = node[keys[i]];
    }
    return rpKnown(node);
  }
  function rpMeasures(d, win) {
    var grid = el('div', 'mc-rp-mgrid');
    RP.measures.forEach(function (m) {
      var card = add(grid, el('div', 'mc-rp-mcard'));
      add(card, el('span', 'mc-rp-lab', m[0]));
      add(card, el('b', 'mc-rp-metric', m[1]));
      m[2].forEach(function (spec) {
        var v = rpLeaf(d, win, spec[1], spec[2], spec[3]), row = add(card, el('div', 'mc-rp-mf'));
        add(row, el('span', null, spec[0]));
        add(row, el('b', null, v === null ? RP.text.unknown : RP_FORMATS[spec[4]](v)));
      });
    });
    return [rpH2(RP.text.measures, win.measures_sub), grid];
  }
  function renderReport(d) {
    var box = byId('mc-rp-tiles');
    if (!box) return;
    loadEvals();
    tickers.push({run: loadEvals});
    var kept = Array.prototype.slice.call(box.children), keep = !EVALS.bundle && kept.length;
    var key = keep ? 'week' : rpWindow;
    var win = RP.windows.filter(function (w) { return w.key === key; })[0];
    var bar = byId('mc-rp-windows');
    if (bar) bar.replaceChildren.apply(bar, RP.windows.map(function (w) { return rpWindowBtn(w, w.key === key); }));
    var week = byId('mc-rp-week');
    if (!keep && week) week.textContent = rpSpan(rpWeeks(win)) || RP.text.no_week;
    var readiness = byId('mc-rp-readiness');
    if (readiness) readiness.replaceChildren.apply(readiness, rpReadiness(d, win));
    box.replaceChildren.apply(box, RP_TILES.map(function (build, i) {
      if (keep && build !== rpCost) return kept[i];
      var reading = build(d, win), tile = el('div', 'mc-rp-tile');
      add(tile, el('span', 'mc-rp-lab', RP.questions[i]));
      add(tile, el('span', 'mc-rp-big', reading[0] === null ? RP.text.unknown : reading[0]));
      add(tile, el('span', 'mc-rp-cap', reading[1]));
      return tile;
    }));
    var ship = byId('mc-rp-ship');
    if (ship) ship.replaceChildren(rpRounds(d, win, keep && byId('mc-rp-weekly')),
      rpHands(d, win, keep && byId('mc-rp-wakes')));
    var usage = byId('mc-rp-usage');
    if (usage) usage.replaceChildren(rpTokens(d), rpShipped(d));
    var models = byId('mc-rp-models');
    if (models) models.replaceChildren.apply(models, rpModelsInner(d));
    if (!keep) {
      var outcomes = byId('mc-rp-outcomes');
      if (outcomes) outcomes.replaceChildren.apply(outcomes, rpOutcomesInner(win));
      var digest = byId('mc-rp-digest');
      if (digest) digest.replaceChildren.apply(digest, rpDigestInner());
      var scorecard = byId('mc-rp-scorecard');
      if (scorecard) scorecard.replaceChildren.apply(scorecard, rpScorecardInner());
    }
    var measures = byId('mc-rp-measures');
    if (measures) measures.replaceChildren.apply(measures, rpMeasures(d, win));
  }

  MC_SCREENS.report = [renderReport];
