
  // --- evals page ------------------------------------------------------------

  var EV_TEXTS = __EVALS_TEXTS__;
  function evCell(row, weeks, i) {
    var kind = EV.kinds[row.kind];
    var now = evValue(row, weeks, i), before = evValue(row, weeks, i + 1);
    var td = el('td');
    var shown = now === null ? null : evHalfUp(now * kind.scale, kind.digits);
    add(td, el('span', 'ev-v', shown === null ? 'n/a' : evFormat(kind, shown, kind.suffix, false)));
    add(td, document.createTextNode(' '));
    var delta = now === null || before === null ? null : evHalfUp((now - before) * kind.scale, kind.digits);
    if (delta === null) { add(td, chip('n/a')); return td; }
    var tone = !delta ? 'muted' : (delta > 0) === (row.better === 'up') ? 'ok' : 'bad';
    add(td, chip(evFormat(kind, delta, kind.delta_suffix, true), tone));
    return td;
  }
  function drawEvals(b) {
    var weeks = b.weeks;
    var count = weeks.length ? weeks.length + ' week' + (weeks.length === 1 ? '' : 's') : null;
    var root = panel('evals', EV_TEXTS.title, count);
    if (!root) return;
    if (b.state === 'no dir') add(root, el('p', 'empty', EV_TEXTS.no_dir));
    else if (b.state !== 'ok' || !weeks.length) add(root, el('p', 'empty', EV_TEXTS.no_snapshots));
    else {
      var table = add(add(root, el('div', 'ev-scroll')), el('table', 'ev-table'));
      var head = add(add(table, el('thead')), el('tr'));
      add(head, el('th', null, 'metric'));
      weeks.forEach(function (week) { add(head, el('th', null, week.week)).setAttribute('scope', 'col'); });
      var tbody = add(table, el('tbody'));
      EV.rows.forEach(function (row) {
        var tr = add(tbody, el('tr'));
        add(tr, el('th', null, row.label)).setAttribute('scope', 'row');
        for (var i = 0; i < weeks.length; i++) add(tr, evCell(row, weeks, i));
      });
    }
    if (b.skipped) add(root, el('p', 'ev-skipped', b.skipped + ' report' + (b.skipped === 1 ? '' : 's') + ' skipped.'));
  }
  function renderEvals() {
    loadEvals();
    tickers.push({run: loadEvals});
    if (EVALS.bundle) drawEvals(EVALS.bundle);
  }
