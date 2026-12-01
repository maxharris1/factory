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

  function floorFree(dev) {
    return Math.max(0, (dev.slot_max || 0) - dev.used) || (dev.used ? 0 : 1);
  }

  function floorOutOfReach(d, name) {
    return probeDown(d, name) || mcOutOfReach(d).some(function (x) { return x.name === name; });
  }

  function floorDevice(d, dev, index) {
    var down = floorOutOfReach(d, dev.name);
    var row = el('div', 'fl-dev' + (dev.enabled ? '' : ' disabled'));
    row.setAttribute('data-device', dev.name);
    var head = add(row, el('div', 'fl-dhead'));
    var name = add(head, el('span', 'fl-dname'));
    add(name, el('b', null, dev.name));
    var devChip = deviceChip(dev, down);
    if (devChip) add(name, devChip);
    var capped = dev.slot_max !== null && dev.slot_max !== undefined;
    var slots = Math.max(1, capped ? dev.slot_max : dev.used);
    var meter = add(name, el('span', 'fl-meter'));
    meter.setAttribute('aria-hidden', 'true');
    meter.setAttribute('style', 'width:' + (6 * slots) + 'px');
    add(meter, PX.strip('meter-' + dev.name, {effect: 'meter', tint: down ? '#f7768e' : '#9ece6a', used: dev.used,
                                                slots: slots, seed: 21 + index, cell: 2, height: 8, still: down || !dev.enabled}));
    add(head, el('span', null, dev.used + ' / ' + (capped ? dev.slot_max : '?') + ' slots'));
    if (dev.harnesses.length) add(head, el('span', null, dev.harnesses.join(' · ')));
    var grid = add(row, el('div', 'fl-tgrid'));
    var seed = 0;
    dev.jobs.forEach(function (r) { seed += 1; add(grid, slotTile(r, seed)); });
    if (down) {
      var rest = dev.used - seed + floorFree(dev);
      var reach = add(grid, el('span', 'fl-reach'));
      var sqs = add(reach, el('span', 'fl-sqs'));
      sqs.setAttribute('aria-hidden', 'true');
      for (var s = 0; s < rest; s++) add(sqs, el('i'));
      var note = add(reach, el('span', null, rest + ' slot' + (rest === 1 ? '' : 's') + ' out of reach · '));
      add(note, link(null, 'machine.html')).textContent = 'probe down →';
      return row;
    }
    for (var h = dev.used - seed; h > 0; h--) { seed += 1; add(grid, heldTile('slot-' + dev.name + '-' + seed, seed)); }
    for (var i = floorFree(dev); i > 0; i--) { seed += 1; add(grid, idleTile('slot-' + dev.name + '-' + seed, !dev.enabled, seed)); }
    return row;
  }

  function renderFloorWork(d) {
    var root = panel('fl-work', 'Working now');
    if (!root) return;
    tileAnims = [];
    var lanes = laneDevices(d);
    var held = 0, idle = 0;
    lanes.devices.forEach(function (dev, index) {
      held += dev.used - dev.jobs.length;
      if (dev.enabled && !floorOutOfReach(d, dev.name)) idle += floorFree(dev);
      add(root, floorDevice(d, dev, index));
    });
    if (lanes.wakes.length) {
      var row = add(root, el('div', 'fl-dev'));
      row.setAttribute('data-device', 'grok-wakes');
      var name = add(add(row, el('div', 'fl-dhead')), el('span', 'fl-dname'));
      add(name, el('b', null, 'grok wakes'));
      add(name, chip('BOT-TO-BOT', 'accent'));
      var grid = add(row, el('div', 'fl-tgrid'));
      lanes.wakes.forEach(function (r, i) { add(grid, slotTile(r, i + 1)); });
    }
    var count = add(root.children[0], el('span', 'count'));
    [[(d.running || []).length, 'ok', ' running · '], [held, held ? 'warn' : null, ' held · '],
     [idle, null, ' idle · '], [(d.queued || []).length, null, ' queued']].forEach(function (c) {
      add(count, el('b', c[1], c[0]));
      add(count, document.createTextNode(c[2]));
    });
  }
