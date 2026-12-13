  var BAND = __BAND__;
  var BAND_QA = {PASS: 'passed', FAIL: 'failed'};
  var BAND_OPEN = {};
  function bandFact(v) { return known(v) && v !== 'unknown' ? String(v) : null; }
  function bandCellText(j, live) {
    var x = j.exposure || {}, round = bandFact(x.round), harness = bandFact(x.harness) || j.recipient;
    var qa = j.qa && known(j.qa.result) ? bandQa(j.qa.result) : null;
    return [j.action, round && 'r' + round, harness !== j.action && harness, qa, live && 'live'].filter(Boolean).join(' ');
  }
  function bandQa(result) { return BAND_QA[result] || String(result).toLowerCase(); }
  function bandSentence(found, m) {
    var wait = found.ticket && found.ticket.wait;
    if (wait) return 'Waiting on you: ' + String(wait.why).replace(/-/g, ' ');
    var state = m.state ? m.state.charAt(0).toUpperCase() + m.state.slice(1) : 'Its state is not recorded';
    var rnd = found.kind === 'running' && roundOf(found.row);
    return state + (rnd ? ', round ' + rnd[0] + ' of ' + rnd[1] : '');
  }
  function bandJourney(m) {
    if (m.ended === 'shipped') return dur(m.end.intake_to_ship_seconds);
    var start = firstStart(m);
    return start === null ? dur(null) : dur(m.now - start);
  }
  function bandCi(card) {
    if (!card) return ['no CI'];
    return card.progress.failed ? [card.progress.failed + ' failed', 'tb-bad'] : [card.progress.passed + ' passed'];
  }
  function bandNext(m) {
    if (m.ended === 'shipped') return 'shipped';
    if (m.ended === 'stopped') return m.ways_out.length ? 'your call' : 'no way out';
    var n = m.hops_to_shipped;
    return known(n) ? n + (n === 1 ? ' step' : ' steps') + ' to ship' : 'no way to ship';
  }
  function bandFactOf(parent, label, fact, cls, slot) {
    var f = add(parent, el(slot ? 'button' : 'span', slot ? 'tb-fact tb-toggle' : 'tb-fact'));
    if (slot) {
      f.setAttribute('data-band', slot);
      f.setAttribute('type', 'button');
      f.setAttribute('aria-expanded', 'false');
    }
    span(f, 'tb-label', label);
    span(f, cls ? 'tb-val ' + cls : 'tb-val', fact);
    return f;
  }
  function bandState(found, m, d) {
    var line = el('div', 'tb-state'), wait = !!(found.ticket && found.ticket.wait);
    span(line, wait ? 'tb-say tb-wait' : 'tb-say', bandSentence(found, m));
    var ci = bandCi(storyCiCard(d, found.row));
    bandFactOf(line, 'journey', bandJourney(m), null, 'journey');
    bandFactOf(line, 'CI', ci[0], ci[1], 'checks');
    bandFactOf(line, 'what can happen next', bandNext(m), null, 'next');
    var qa = found.qa && found.qa[0], spend = found.ticket && found.ticket.spend;
    var verdict = !qa ? 'not run yet' : known(qa.result) ? bandQa(qa.result) : String(qa.state);
    bandFactOf(line, 'QA', verdict, qa && qa.result === 'FAIL' ? 'tb-bad' : null)
      .classList.add('tb-right');
    bandFactOf(line, 'cost so far', spend && known(spend.cost_usd) ? dollars(spend.cost_usd) : 'no reading');
    return line;
  }
  function bandSections(band, line, key, panels) {
    function show(open) {
      BAND_OPEN[key] = open;
      [].forEach.call(line.children, function (t) {
        var slot = t.getAttribute('data-band');
        if (slot) t.setAttribute('aria-expanded', String(slot === open));
      });
      panels.forEach(function (p) { p.hidden = p.getAttribute('data-sec') !== open; });
    }
    line.addEventListener('click', function (ev) {
      var t = ev.target.closest('button'), slot = t && t.getAttribute('data-band');
      if (slot) show(BAND_OPEN[key] === slot ? null : slot);
    });
    panels.forEach(function (p) { add(band, p); });
    show(BAND_OPEN[key] || null);
  }
  function ticketBand(found, m, d, sel, panels) {
    var r = found.row, label = tileLabel(r), band = el('section', 'tb-band');
    band.setAttribute('aria-label', 'Ticket ' + label);
    var head = add(band, el('div', 'tb-head'));
    span(head, 'tb-id', label);
    var title = found.ticket && found.ticket.title, titled = title ? span(head, 'tb-title', title) : null;
    if (titled) titled.setAttribute('title', title);
    var opener = add(band, el('button', 'tb-open', label));
    opener.type = 'button';
    opener.setAttribute('aria-haspopup', 'dialog');
    var strip = add(band, el('ol', 'tb-strip'));
    strip.setAttribute('aria-label', 'Runs, oldest first');
    var running = found.kind === 'running' ? fullJobId(r.job_parts) : null, current = null, last = null;
    var picked = sel.kind === 'job' ? sel.id : sel.job || null, href = '#t=' + encodeURIComponent(found.address) + '&job=';
    storyOrder(m.visits).forEach(function (v) {
      (v.jobs || []).forEach(function (j) {
        var id = fullJobId(j.job_parts), live = running !== null && !j.finished && id === running;
        var text = bandCellText(j, live);
        last = add(strip, el('li', live ? 'tb-cell live' : 'tb-cell', id ? null : text));
        if (id) add(last, link('tb-pick', href + id)).textContent = text;
        if (picked ? id === picked : live) current = last;
      });
    });
    if (!last) add(strip, el('li', 'tb-empty', 'no runs yet'));
    if (current || last) (current || last).setAttribute('aria-current', 'true');
    var then = BAND.then[BAND.lane[m.state]] || [];
    if (then.length) add(strip, el('li', 'tb-sep', 'then')).setAttribute('aria-hidden', 'true');
    then.forEach(function (step) { add(strip, el('li', 'tb-cell tb-then', step)); });
    var state = add(band, bandState(found, m, d)), lend = [titled, state].concat(panels);
    bandSections(band, state, found.address, panels);
    opener.addEventListener('click', function () {
      rrSheet('band', 'Ticket ' + label, lend, function (ev) { STORY_CLICK(ev); });
    });
    rrSheetSwap('band', lend);
    return band;
  }
