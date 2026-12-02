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
  }

  MC_SCREENS.report = [renderReport];
