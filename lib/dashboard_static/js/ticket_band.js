  var BAND = __BAND__;
  var BAND_QA = {PASS: 'passed', FAIL: 'failed'};
  function bandFact(v) { return known(v) && v !== 'unknown' ? String(v) : null; }
  function bandCellText(j, live) {
    var x = j.exposure || {}, round = bandFact(x.round), harness = bandFact(x.harness) || j.recipient;
    var qa = j.qa && known(j.qa.result) ? BAND_QA[j.qa.result] || String(j.qa.result).toLowerCase() : null;
    return [j.action, round && 'r' + round, harness !== j.action && harness, qa, live && 'live'].filter(Boolean).join(' ');
  }
  function ticketBand(found, m) {
    var r = found.row, label = tileLabel(r), band = el('section', 'tb-band');
    band.setAttribute('aria-label', 'Ticket ' + label);
    var head = add(band, el('div', 'tb-head'));
    span(head, 'tb-id', label);
    var title = found.ticket && found.ticket.title;
    if (title) span(head, 'tb-title', title).setAttribute('title', title);
    var strip = add(band, el('ol', 'tb-strip'));
    strip.setAttribute('aria-label', 'Runs, oldest first');
    var running = found.kind === 'running' ? fullJobId(r.job_parts) : null, current = null, last = null;
    storyOrder(m.visits).forEach(function (v) {
      (v.jobs || []).forEach(function (j) {
        var live = running !== null && !j.finished && fullJobId(j.job_parts) === running;
        last = add(strip, el('li', live ? 'tb-cell live' : 'tb-cell', bandCellText(j, live)));
        if (live) current = last;
      });
    });
    if (!last) add(strip, el('li', 'tb-empty', 'no runs yet'));
    if (current || last) (current || last).setAttribute('aria-current', 'true');
    var then = BAND.then[BAND.lane[m.state]] || [];
    if (then.length) add(strip, el('li', 'tb-sep', 'then')).setAttribute('aria-hidden', 'true');
    then.forEach(function (step) { add(strip, el('li', 'tb-cell tb-then', step)); });
    return band;
  }
