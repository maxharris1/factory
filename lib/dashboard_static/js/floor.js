  var FLOOR = __FLOOR__;

  function floorLine(d) {
    var lane = {};
    Object.keys(d.ci_lane.cards).forEach(function (key) { lane[key.toLowerCase()] = d.ci_lane.cards[key]; });
    var left = {}, ci = [];
    boardOf(d).columns.forEach(function (col) {
      if (col.phase === 'Stop') return;
      left[col.phase] = col.cards.filter(function (card) {
        var found = lane[joinKey(card.ticket)];
        if (found && FLOOR.ci_counted.indexOf(found.status) >= 0) { ci.push(found); return false; }
        return true;
      });
    });
    var queued = ci.filter(function (card) { return card.status === 'queued'; });
    var waits = queued.filter(function (card) { return card.wait && known(card.wait.waiting_seconds); })
      .map(function (card) { return card.wait.waiting_seconds; });
    var fixing = (left.Build || []).filter(function (card) { return card.ticket.state === 'fixing'; }).length;
    var shipped = mcPulse(d).shipped;
    var groups = d.feeder ? intakeGroups(d.feeder.items) : null;
    var counts = {backlog: groups ? groups.next.length + groups.blocked.length : null, ci: ci.length, shipped: shipped};
    FLOOR.stages.forEach(function (stage) { if (stage.phase) counts[stage.key] = (left[stage.phase] || []).length; });
    var notes = {
      backlog: groups && groups.next.length ? groups.next.length + ' can start' : '',
      build: fixing ? fixing + ' fixing' : '',
      ci: queued.length ? queued.length + ' no runner' + (waits.length ? ' · ' + dur(Math.max.apply(null, waits)) : '') : '',
      shipped: 'in 24h'
    };
    var tones = {ci: queued.length ? 'slow' : null, shipped: shipped ? 'done' : null};
    return FLOOR.stages.map(function (stage) {
      var count = counts[stage.key];
      return {stage: stage, count: count, note: notes[stage.key] || '', tone: tones[stage.key] || (count ? 'plain' : 'quiet')};
    });
  }

  function renderFloorLine(d) {
    var nav = byId('fl-line');
    if (!nav) return;
    var kids = floorLine(d).map(function (cell) {
      var stage = cell.stage;
      var a = link('fl-cell ' + cell.tone, stage.href);
      a.setAttribute('data-stage', stage.key);
      var head = add(a, el('span', 'fl-head'));
      add(head, el('span', 'fl-lab', stage.label));
      add(head, el('b', null, cell.count === null ? 'unknown' : cell.count));
      if (cell.note) add(head, el('span', 'fl-note', cell.note));
      var strip = add(a, el('span', 'fl-strip'));
      strip.setAttribute('aria-hidden', 'true');
      add(strip, PX.strip('line-' + stage.key, {effect: cell.count ? stage.effect : 'off', tint: stage.tint,
        seed: stage.label.length, cell: 2, height: 6, done: cell.tone === 'done'}));
      return a;
    });
    kids.push(mcWaits(mcPulse(d)));
    nav.replaceChildren.apply(nav, kids);
  }
