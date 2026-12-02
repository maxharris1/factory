  var RP = __REPORT__;
  var rpWindow = 'week';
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
  function rpWindowBtn(win, pressed) {
    var btn = el('button', 'mc-rp-win', win.label);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-window', win.key);
    btn.setAttribute('aria-pressed', pressed ? 'true' : 'false');
    btn.addEventListener('click', function () {
      rpWindow = win.key;
      if (latest) render(latest);
    });
    return btn;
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
      if (m[2] === null) {
        add(card, el('span', 'mc-rp-cap', RP.text.not_measured));
        return;
      }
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
    bar.replaceChildren.apply(bar, RP.windows.map(function (w) { return rpWindowBtn(w, w.key === key); }));
    if (!keep) byId('mc-rp-week').textContent = rpSpan(rpWeeks(win)) || RP.text.no_week;
    box.replaceChildren.apply(box, RP_TILES.map(function (build, i) {
      if (keep && build !== rpCost) return kept[i];
      var reading = build(d, win), tile = el('div', 'mc-rp-tile');
      add(tile, el('span', 'mc-rp-lab', RP.questions[i]));
      add(tile, el('span', 'mc-rp-big', reading[0] === null ? RP.text.unknown : reading[0]));
      add(tile, el('span', 'mc-rp-cap', reading[1]));
      return tile;
    }));
    byId('mc-rp-ship').replaceChildren(rpRounds(d, win, keep && byId('mc-rp-weekly')),
      rpHands(d, win, keep && byId('mc-rp-wakes')));
    byId('mc-rp-usage').replaceChildren(rpTokens(d), rpShipped(d));
    var models = byId('mc-rp-models');
    models.replaceChildren.apply(models, rpModelsInner(d));
    var measures = byId('mc-rp-measures');
    measures.replaceChildren.apply(measures, rpMeasures(d, win));
  }

  MC_SCREENS.report = [renderReport];
