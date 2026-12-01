
  var RP = __REPORT__;
  function rpWeek() {
    var b = EVALS.bundle;
    return b && b.weeks.length ? b.weeks[0] : null;
  }
  function rpMetric(metric) {
    var week = rpWeek();
    var row = EV.rows.filter(function (r) { return r.metric === metric; })[0];
    return week ? evValue(row, [week], 0) : null;
  }
  function rpShown(kindName, v) {
    var kind = EV.kinds[kindName];
    var shown = v === null ? null : evHalfUp(v * kind.scale, kind.digits);
    return shown === null ? null : evFormat(kind, shown, kind.suffix, false);
  }
  function rpInterventions() {
    var week = rpWeek();
    var caption = week ? RP.text.stepped_in + ' · ' + RP.text.week_of + week.week : RP.text.stepped_in;
    return [rpShown('count', rpMetric('max-interventions')), caption];
  }
  function rpFirstPass() {
    return [rpShown('rate', rpMetric('first-pass-approve-rate')), RP.text.first_review];
  }
  function rpCycle() {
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
  function rpWasted() {
    var productive = rpMetric('productive-cost-usd'), wasted = rpMetric('wasted-cost-usd');
    if (productive === null || wasted === null) return [null, RP.text.no_spend];
    var spent = productive + wasted;
    return [spent ? rpShown('rate', wasted / spent) : null,
      rpShown('usd', wasted) + ' wasted of ' + rpShown('usd', spent) + ' spent'];
  }
  var RP_TILES = [rpInterventions, rpFirstPass, rpCycle, rpCost, rpWasted];
  function renderReport(d) {
    var box = byId('mc-rp-tiles');
    if (!box) return;
    loadEvals();
    tickers.push({run: loadEvals});
    var kept = Array.prototype.slice.call(box.children), keep = !EVALS.bundle && kept.length;
    var week = rpWeek();
    if (!keep) byId('mc-rp-week').textContent = week ? RP.text.week_of + week.week : RP.text.no_week;
    box.replaceChildren.apply(box, RP_TILES.map(function (build, i) {
      if (keep && build !== rpCost) return kept[i];
      var reading = build(d), tile = el('div', 'mc-rp-tile');
      add(tile, el('span', 'mc-rp-lab', RP.questions[i]));
      add(tile, el('span', 'mc-rp-big', reading[0] === null ? RP.text.unknown : reading[0]));
      add(tile, el('span', 'mc-rp-cap', reading[1]));
      return tile;
    }));
  }

  MC_SCREENS.report = [renderReport];
