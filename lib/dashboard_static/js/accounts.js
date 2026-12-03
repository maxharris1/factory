  var MCA = __MC_ACCOUNTS__;

  function renderMcAccounts(d) {
    panel('mc-accounts', 'Accounts', mcPlural((d.accounts || []).length, 'account') + ' · ' + MCA.note);
    var root = panel('rules', 'Rules and limits', MCA.rules);
    if (!root) return;
    var rules = d.rules || [];
    if (!rules.length) add(root, el('p', 'empty', 'rules unavailable'));
    var ul = add(root, el('ul', 'mc-a-rules'));
    rules.concat([{key: 'self-heal', text: MCA.selfHeal}]).forEach(function (r) {
      var li = add(ul, el('li', 'mc-a-rule'));
      add(li, el('span', 'mc-a-k', r.key));
      add(li, el('span', 'mc-a-v', r.text));
    });
    add(root, el('div', 'sys-sub', 'projects'));
    var projects = d.projects || [];
    if (!projects.length) { add(root, el('p', 'empty', 'no projects loaded')); return; }
    var feed = add(root, el('ul', 'feed'));
    projects.forEach(function (p) {
      var li = add(feed, el('li'));
      add(li, el('span', 'ticket', p.repo));
      add(li, el('span', 'what', p.tracker));
      add(li, el('span', 'sys-proj', projectLine(p)));
    });
  }

  function mcScorecardRow(row) {
    function metric(value, format) { return value === null ? RP.text.unknown : format(value); }
    var values = [
      row.role, row.harness, row.model || RP.text.unknown, row.effort || RP.text.unknown,
      num(row.jobs), num(row.tickets), metric(row.r1_approve_pct, rpPct100),
      metric(row.avg_review_rounds, function (v) { return tenths(Math.floor(v * 10 + 0.5)); }),
      metric(row.fail_pct, rpPct100), metric(row.median_elapsed_seconds, dur), metric(row.shadow_usd_per_ticket, usd)
    ];
    var list = el('dl', 'mc-a-score-row');
    RP.scorecard_cols.forEach(function (label, i) {
      var cell = add(list, el('div'));
      add(cell, el('dt', null, label));
      add(cell, el('dd', null, values[i]));
    });
    return list;
  }

  var mcScorecardBundle = null;
  function renderMcScorecard() {
    if (!byId('mc-a-scorecard')) return;
    loadEvals();
    tickers.push({run: loadEvals});
    if (EVALS.bundle === mcScorecardBundle) return;
    var root = panel('mc-a-scorecard', MCA.scorecardTitle, rpRollupSub());
    var rows = EVALS.bundle.model_scorecard;
    if (rows && rows.length) {
      rows.forEach(function (row) { add(root, mcScorecardRow(row)); });
    } else {
      add(root, el('p', 'empty', rows ? RP.text.empty_scorecard : RP.text.no_scorecard));
    }
    mcScorecardBundle = EVALS.bundle;
  }

  MC_SCREENS.accounts = [renderMcAccounts, renderMcScorecard];
