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
  }

  MC_SCREENS.report = [renderReport];
