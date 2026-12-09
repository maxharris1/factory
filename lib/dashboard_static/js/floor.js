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
    if (dev.harnesses.length) add(head, el('span', 'fl-harnesses', dev.harnesses.join(' · ')));
    var idle = down ? 0 : floorFree(dev);
    if (idle) {
      var word = dev.enabled ? 'idle' : 'off';
      var rail = add(head, el('span', 'fl-rail' + (dev.enabled ? '' : ' off')));
      add(rail, el('span', 'fl-rail-n', '· ' + idle + ' ' + word));
      var squares = add(rail, el('span', 'fl-rail-sqs'));
      squares.setAttribute('aria-label', idle + ' ' + word + ' slots');
      for (var q = 0; q < idle; q++) add(squares, el('i'));
    }
    var grid = add(row, el('div', 'fl-tgrid'));
    var seed = 0;
    dev.jobs.forEach(function (r) {
      seed += 1;
      var tile = slotTile(r, seed), live = drawerTrigger(r, 'tile-live', 'Live');
      if (!live) { add(grid, tile); return; }
      var wrap = add(grid, el('span', 'tile-wrap'));
      add(wrap, tile);
      add(wrap, live);
    });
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

  function floorStalled(lane, d) {
    var queued = lane.groups.filter(function (g) { return g.name === 'queued'; })[0];
    function waited(c) { return c[1].wait && known(c[1].wait.waiting_seconds) ? c[1].wait.waiting_seconds : null; }
    var cards = (queued ? queued.cards : []).map(function (key) { return [key, lane.cards[key]]; })
      .filter(function (c) { return c[1].status === 'queued'; });
    cards.sort(function (a, b) {
      var x = waited(a), y = waited(b);
      return x === null || y === null ? (x === null) - (y === null) : y - x;
    });
    var waits = cards.map(waited).filter(function (w) { return w !== null; });
    var lo = dur(Math.min.apply(null, waits)), hi = dur(Math.max.apply(null, waits));
    var span = !waits.length ? '' : lo === hi ? lo : lo + ' to ' + hi;
    function ticket(r) { return String(r.repo).toLowerCase() + '#' + r.ticket_id; }
    var mine = {};
    cards.forEach(function (c) { mine[ticket(c[1])] = true; });
    var named = Object.create(null), notes = [];
    (d.driver_inbox || []).forEach(function (r) {
      if (!r.detail || !mine[ticket(r)]) return;
      if (!named[r.detail]) { named[r.detail] = {}; notes.push(r.detail); }
      named[r.detail][ticket(r)] = true;
    });
    return {cards: cards, span: span, notes: notes.map(function (n) { return [n, Object.keys(named[n]).length]; })};
  }

  function floorCi(d) {
    var lane = d.ci_lane;
    var row = el('div', 'fl-dev fl-ci');
    row.setAttribute('id', 'fl-ci');
    row.setAttribute('data-device', 'ci');
    var head = add(row, el('div', 'fl-dhead'));
    var name = add(head, el('span', 'fl-dname'));
    add(name, el('b', null, 'CI'));
    if (lane.failed_24h) add(name, chip(lane.failed_24h + ' failed in 24 h', 'bad'));
    if (lane.base_red) add(name, chip('base red ' + lane.base_red, 'warn'));
    if (lane.stale) add(name, chip('stale ' + lane.stale, 'bad'));
    var n = Math.max(1, lane.slots.length);
    var used = lane.slots.filter(function (s) { return s.state === 'lead' || s.state === 'cont' || s.state === 'busy'; }).length;
    var meter = add(name, el('span', 'fl-meter'));
    meter.setAttribute('aria-hidden', 'true');
    meter.setAttribute('style', 'width:' + (6 * n) + 'px');
    add(meter, PX.strip('meter-ci', {effect: 'meter', tint: '#9ece6a', used: used, slots: n, seed: 30, cell: 2, height: 8,
                                     still: !lane.slots.length}));
    add(head, el('span', null, lane.running + ' running · ' + lane.queued + ' queued'));
    add(head, el('span', null, ciPoolText(lane.pool)));
    var body = add(row, el('div', 'fl-cibody'));
    var grid = add(body, el('div', 'tiles'));
    lane.slots.forEach(function (s, i) { add(grid, ciSlotEl(s, lane, i + 1)); });
    var seed = lane.slots.length;
    lane.groups.forEach(function (g) {
      var queued = g.name === 'queued';
      var shown = g.cards.map(function (key, i) { return [key, seed + i + 1]; })
        .filter(function (c) { return !queued || lane.cards[c[0]].status === 'running'; });
      seed += g.cards.length;
      if (!shown.length) return;
      var box = add(body, el('div', 'ci-group'));
      box.setAttribute('data-group', queued ? 'pending' : g.name);
      add(box, el('span', 'igroup', queued ? FLOOR.runner_pending : CI.groups[g.name]));
      var tiles = add(box, el('div', 'tiles'));
      shown.forEach(function (c) { add(tiles, ciCardEl(c[0], lane.cards[c[0]], c[1])); });
    });
    var stuck = floorStalled(lane, d);
    if (!stuck.cards.length) return row;
    var stall = add(body, el('div', 'fl-stalled'));
    add(stall, el('span', 'igroup', stuck.cards.length + ' waiting · no runner yet' + (stuck.span ? ' · ' + stuck.span : '')));
    var chips = add(stall, el('span', 'fl-chips'));
    stuck.cards.forEach(function (c) {
      var a = add(chips, link('chip warn', ticketPageHref(c[1])));
      a.setAttribute('data-ci', c[0]);
      a.textContent = tileLabel(c[1]);
    });
    stuck.notes.forEach(function (note) {
      add(stall, el('p', 'fl-cinote', "The driver's note on " + note[1] + ' of them: ' + note[0]));
    });
    return row;
  }

  var FLOOR_INTAKE = {phase: null, value: false, id: null, text: null};

  function floorIntakeSet(phase, id, text) {
    FLOOR_INTAKE.phase = phase;
    FLOOR_INTAKE.id = id;
    FLOOR_INTAKE.text = text;
  }

  function floorIntakeRedraw() { if (latest) render(latest); }

  function floorIntakeOutstanding() { return FLOOR_INTAKE.phase === 'sending' || FLOOR_INTAKE.phase === 'queued'; }

  function floorIntakeReconcile(d) {
    var s = FLOOR_INTAKE;
    if (s.phase !== 'queued' || !s.id) return;
    var rows = (d.settings && d.settings.results) || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var r = rows[i];
      if (r && r.id === s.id && r.result !== 'pending') {
        floorIntakeSet('done', s.id, r.result === 'applied' ? 'applied' : r.result + ': ' + r.error);
        return;
      }
    }
  }

  function floorIntakeSend() {
    var s = FLOOR_INTAKE, value = s.value;
    floorIntakeSet('sending', null, null);
    floorIntakeRedraw();
    ghPost('/api/settings', {target: 'intake', expect: !value, value: value}, true).then(function (res) {
      if (s.phase !== 'sending') return;
      if (res.status === 202) floorIntakeSet('queued', res.data.id || null, null);
      else floorIntakeSet('done', null, 'refused: ' + res.error);
      floorIntakeRedraw();
    });
  }

  function floorIntakeButton(parent, text, kind, onClick) {
    var b = ghButton(parent, text, onClick, 'fl-intake-btn');
    b.setAttribute('data-intake', kind);
    return b;
  }

  function floorIntake(d, root) {
    if (d.intake && d.intake.paused) {
      add(root, el('p', 'fl-paused', 'Intake paused since ' +
        new Date(Math.floor(d.intake.since) * 1000).toISOString().slice(0, 16).replace('T', ' ') + ' UTC by ' +
        d.intake.by + '. Tickets in flight keep going.'));
    }
    var s = FLOOR_INTAKE;
    if (!GH.on || !GH.login) {
      if (!floorIntakeOutstanding()) floorIntakeSet(null, null, null);
      return;
    }
    floorIntakeReconcile(d);
    if (!s.phase) return;
    var row = add(root, el('div', 'fl-intake'));
    if (s.phase === 'confirm') {
      add(row, el('span', null, s.value ? 'Pause intake? Tickets in flight keep going.'
                                        : 'Resume intake? New tickets start entering again.'));
      floorIntakeButton(row, s.value ? 'Confirm pause' : 'Confirm resume', 'confirm', function () {
        if (s.phase === 'confirm') floorIntakeSend();
      });
      floorIntakeButton(row, 'Cancel', 'cancel', function () { floorIntakeSet(null, null, null); floorIntakeRedraw(); });
      return;
    }
    var tone = s.phase === 'done' ? (s.text === 'applied' ? ' ok' : ' bad') : '';
    var text = {sending: 'sending', queued: 'queued, applies within about 2 minutes'}[s.phase] || s.text;
    add(row, el('span', 'fl-intake-out' + tone, text)).setAttribute('role', 'status');
  }

  function floorIntakeToggle(d, count) {
    var paused = !!(d.intake && d.intake.paused);
    var b = floorIntakeButton(count, paused ? 'Resume intake' : 'Pause intake', 'toggle', function () {
      if (floorIntakeOutstanding()) return;
      FLOOR_INTAKE.value = !paused;
      floorIntakeSet('confirm', null, null);
      floorIntakeRedraw();
    });
    if (floorIntakeOutstanding()) b.setAttribute('disabled', '');
  }

  function floorQa(d) {
    var lanes = ((d.qa || {}).lanes || []).filter(function (l) { return !!fullJobId(l && l.lane); });
    if (!lanes.length) return null;
    var row = el('div', 'fl-dev fl-qa');
    row.setAttribute('id', 'fl-qa');
    row.setAttribute('data-device', 'qa');
    var head = add(row, el('div', 'fl-dhead'));
    add(add(head, el('span', 'fl-dname')), el('b', null, 'QA'));
    add(head, el('span', null, lanes.length + ' lane' + (lanes.length === 1 ? '' : 's')));
    var ul = add(row, el('ul', 'fl-feed'));
    lanes.forEach(function (l) {
      var li = add(ul, el('li'));
      if (l.repo && l.ticket_id) {
        add(add(li, link(null, ticketPageHref(l))), el('span', 'ticket', short(l.repo) + '#' + l.ticket_id));
      } else add(li, el('span', 'ticket', 'lane ' + l.lane_no));
      add(li, el('span', 'what', l.runner + ' · lane ' + l.lane_no));
      add(li, chip(l.state, qaLaneTone(l)));
      add(li, qaDrawerTrigger(l));
    });
    return row;
  }

  function renderFloorWork(d) {
    var root = panel('fl-work', 'Working now');
    if (!root) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    tileAnims = [];
    floorIntake(d, root);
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
    add(root, floorCi(d));
    var qa = floorQa(d);
    if (qa) add(root, qa);
    var count = add(root.children[0], el('span', 'count'));
    [[(d.running || []).length, 'ok', ' running · '], [held, held ? 'warn' : null, ' held · '],
     [idle, null, ' idle · '], [(d.queued || []).length, null, ' queued']].forEach(function (c) {
      add(count, el('b', c[1], c[0]));
      add(count, document.createTextNode(c[2]));
    });
    if (GH.on && GH.login) floorIntakeToggle(d, count);
    drawerSync(d);
  }

  function floorRoom(e, now) {
    var name = accountName(e), key = 'head-' + e.harness + '-' + e.account;
    var read = e.age_seconds === null ? 'never read' : 'read ' + dur(e.age_seconds) + ' ago';
    function room(left, tone, lit, note) { return {harness: e.harness, name: name, key: key, left: left, tone: tone, lit: lit, note: note}; }
    if (e.state === 'not tracked') return room('unknown', 'muted', 0, 'not tracked: ' + e.not_tracked + ' · ' + read);
    var v = accountView(e, now);
    if (!v.limit && v.pct === null) {
      return room('unknown', 'muted', 0, (e.state === 'no telemetry' ? 'no telemetry' : 'no reading') + ' · ' + read);
    }
    var placed = e.recent_placements;
    var facts = [v.tag && v.tag.slice(1, -1), !v.resets[1] && 'resets ' + v.resets[0], e.running + ' running',
                 placed + ' recent placement' + (placed === 1 ? '' : 's')];
    return room(v.limit || v.pct + '%', v.limit ? 'bad' : v.tone, v.lit, facts.filter(function (x) { return x; }).join(' · '));
  }

  function floorHeadroom(d) {
    return d.usage.accounts.map(function (e) { return floorRoom(e, d.generated_at_epoch); });
  }

  function renderFloorHeadroom(d) {
    var root = panel('fl-headroom', 'Headroom', "what is left in each account's fullest window");
    if (!root) return;
    var rooms = floorHeadroom(d);
    if (!rooms.length) { add(root, el('p', 'empty', 'no accounts')); return; }
    rooms.forEach(function (room, index) {
      var row = add(root, el('div', 'fl-room'));
      add(row, el('span', 'bot ' + room.harness, room.harness));
      add(row, el('span', 'fl-hname', room.name));
      var meter = add(row, el('span', 'fl-hmeter'));
      meter.setAttribute('aria-hidden', 'true');
      add(meter, PX.strip(room.key, {effect: 'meter', tint: FLOOR.tone_tint[room.tone], used: room.lit, slots: METER_CELLS,
                                     seed: index, still: true, cell: 2, height: 8}));
      add(row, el('span', 'fl-left ' + room.tone, room.left));
      add(row, el('span', 'fl-hnote', room.note));
    });
  }

  function renderFloorTape(d) {
    var root = panel('fl-tape', 'Tape');
    if (!root) return;
    add(add(root.children[0], el('span', 'count')), link(null, 'tickets.html')).textContent = 'full log →';
    var rows = ((d.handoff_savings || {}).recent || []).slice(0, FLOOR.tape_rows);
    if (!rows.length) { add(root, el('p', 'empty', 'no finished jobs yet')); return; }
    var ul = add(root, el('ul', 'fl-feed'));
    rows.forEach(function (r) {
      var li = add(ul, el('li'));
      var wake = r.kind === 'bot_to_bot';
      add(li, bot(r.recipient));
      add(li, link('ticket', ticketPageHref(r))).textContent = ticketOf(r);
      add(li, el('span', 'what', wake ? 'done' : r.action));
      if (wake) add(li, chip('grok wake', 'wake'));
      if (r.state === 'failed') add(li, chip('failed', 'bad'));
      ticking(add(li, el('span', 'when')), r.age_seconds, '', ' ago');
      mark('fl-tape', r.job + ':' + r.state, li);
    });
  }
