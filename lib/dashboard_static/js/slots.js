
  // --- slot tiles and intake groups shared by Mission Control pages ---------

  var LANES = __SLOTS__;
  var LANES_MQ = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  function lanesStill() { return !!(LANES_MQ && LANES_MQ.matches); }

  function probeDown(d, name) {
    return agedHealth(d).rows.some(function (c) {
      return c.component === 'device-probe' && c.device === name && c.state === 'down';
    });
  }

  function deviceChip(dev, down) {
    if (!dev.enabled) return chip('DISABLED', 'muted');
    if (dev.placeholder) return chip('PLACEHOLDER', 'warn');
    if (!dev.listed) return chip('UNLISTED', 'warn');
    if (down) return chip('PROBE DOWN', 'bad');
    return null;
  }

  function verbAt(name, secs, seed) {
    var verbs = LANES.tiles[name].verbs;
    return verbs[Math.floor((secs + seed * 1.7) / 4) % verbs.length] + '…';
  }

  function letters(node, text) {
    node.replaceChildren();
    node.setAttribute('aria-label', text);
    for (var i = 0; i < text.length; i++) add(node, el('span', null, text.charAt(i)));
  }

  var tileAnims = [];
  var tileTick = 0;
  function tileFrame(a) {
    var secs = Math.floor(tileTick / 8);
    var lit = LANES.glyph[Math.floor(tileTick / 2) % 4];
    a.cells.forEach(function (c, q) { c.className = q === lit ? 'on' : ''; });
    if (!a.verb) return;
    var text = verbAt(a.state, secs, a.seed);
    if (text !== a.verb.getAttribute('aria-label')) letters(a.verb, text);
    var pos = (tileTick % (text.length + 10)) - 2;
    Array.prototype.forEach.call(a.verb.children, function (s, i) {
      var dist = Math.abs(i - pos);
      s.className = dist === 0 ? 'h' : dist === 1 ? 'n' : '';
    });
  }
  setInterval(function () {
    if (lanesStill() || !tileAnims.length) return;
    tileTick += 1;
    tileAnims.forEach(function (a) { if (a.cells[0].isConnected !== false) tileFrame(a); });
  }, 125);

  function slotTile(r, seed) {
    var name = PX.state(r);
    var spec = LANES.tiles[name] || LANES.tiles.unknown;
    var who = BOTS[r.recipient] ? r.recipient : 'other';
    var badge = JOB_STATE[r.stale_cause] || (name === 'overdue' ? (LANES.tiles[r.job_state] || {}).chip : spec.chip);
    var telemetry = r.job_state === 'running' && !badge && spec.hb === 'live' ? r.telemetry || {} : {};
    var attention = telemetry.attention || {};
    var chips = LANES.attention.filter(function (entry) { return attention[entry[0]] === true; });
    var highlight = chips.some(function (entry) { return entry[2] === 'bad'; }) ? ' attention-bad' :
      chips.length ? ' attention-warn' : '';
    var isCloud = r.venue === 'cloud' && r.recipient !== 'qa';
    var cloudRunner = isCloud && typeof r.cloud_runner === 'string' ? r.cloud_runner : '';
    var href = r.device == null ? ticketPageHref(r) : runPageHref(r);
    var tile = link('tile ' + who + (isCloud ? ' cloud' : '') + (spec.bad ? ' bad' : '') + highlight, href);
    var model = modelEffort(r.exposure);
    var cloudNote = cloudRunner ? ' · cloud (' + cloudRunner + ')' : (isCloud ? ' · cloud' : '');
    tile.title = ticketIn(r.repo, r) + ' · ' + r.action + (r.round ? ' · round ' + r.round : '') +
      (model ? ' · ' + model : '') + cloudNote + ' (job ' + r.job + ')';
    add(tile, PX.jobStrip(r, 16));
    var bodyEl = add(tile, el('div', 'tile-body'));
    var l1 = add(bodyEl, el('div', 'tile-l1'));
    add(l1, bot(r.recipient));
    add(l1, el('span', 'ticket', tileLabel(r)));
    if (isCloud) add(l1, chip('☁ cloud', 'cloud-chip'));
    if (badge) add(l1, chip(badge[0], badge[1]));
    chips.forEach(function (entry) { add(l1, chip(entry[1], entry[2])); });
    var l2 = add(bodyEl, el('div', 'tile-l2'));
    var cells = [];
    var verb = null;
    if (spec.verbs) {
      var glyph = add(l2, el('span', 'glyph'));
      glyph.setAttribute('aria-hidden', 'true');
      for (var q = 0; q < 4; q++) cells.push(add(glyph, el('i', q === LANES.glyph[0] ? 'on' : null)));
    }
    var activity = telemetry.live_activity;
    if (typeof activity === 'string' && activity) {
      add(l2, el('span', 'verb live activity', activity)).title = activity;
    } else {
      verb = add(l2, el('span', 'verb' + (spec.tone ? ' ' + spec.tone : '')));
      verb.setAttribute('role', 'img');
      letters(verb, spec.verbs ? verbAt(name, 0, seed) : spec.text === null ? r.action : spec.text);
    }
    if (spec.verbs) tileAnims.push({state: name, seed: seed, cells: cells, verb: verb});
    var l3 = add(bodyEl, el('div', 'tile-l3'));
    if (spec !== LANES.tiles.unknown) add(l3, el('span', 'action', r.action));
    var m = /^(\d+)\s*\/\s*(\d+)$/.exec(String(r.round === null || r.round === undefined ? '' : r.round));
    if (m) {
      var rnd = add(l3, el('span', 'round'));
      rnd.title = 'round ' + r.round;
      var pips = add(rnd, el('span', 'pips'));
      pips.setAttribute('aria-hidden', 'true');
      var cur = Number(m[1]), cap = Math.min(6, Number(m[2]));
      for (var k = 1; k <= cap; k++) add(pips, el('i', k < cur ? 'done' : k === cur ? 'cur' : null));
      add(rnd, el('span', null, String(r.round)));
    }
    if (model) add(l3, el('span', 'model', model));
    var t = add(l3, el('span', 't', 'T+ '));
    ticking(add(t, el('b')), r.elapsed_seconds);
    var l4 = add(bodyEl, el('div', 'tile-l4'));
    var bar = add(l4, el('div', 'hbar' + (spec.hb === 'warn' || spec.hb === 'bad' ? ' ' + spec.hb : '')));
    bar.setAttribute('aria-hidden', 'true');
    var fill = add(bar, el('i'));
    var hbt = add(l4, el('span', 'hbt' + (spec.hb === 'warn' || spec.hb === 'bad' ? ' ' + spec.hb : '')));
    if (spec.hb === 'none') {
      fill.setAttribute('style', 'width:0%');
      hbt.textContent = 'hb —';
    } else if (spec.hb === 'live') {
      var base = r.heartbeat_age_seconds;
      var item = {run: function (dt) {
        var age = Math.max(0, Math.floor((Number(base) || 0) + dt));
        fill.setAttribute('style', 'width:' + Math.max(8, 100 - age * 6) + '%');
        hbt.textContent = 'hb ' + dur(age);
      }};
      tickers.push(item);
      item.run(since());
    } else {
      fill.setAttribute('style', 'width:100%');
      ticking(hbt, r.heartbeat_age_seconds, 'hb ');
    }
    return mark('lanes', r.job, tile);
  }

  function heldTile(key, seed) {
    var tile = el('div', 'tile empty px-held');
    add(tile, PX.strip(key, {state: 'held', seed: seed, height: 16}));
    add(tile, el('div', 'lbl', 'held'));
    return tile;
  }

  function idleTile(key, off, seed, height) {
    var tile = el('div', 'tile empty free');
    add(tile, PX.strip(key, {state: off ? 'held' : 'idle', seed: seed, height: height || 16}));
    add(tile, el('div', 'lbl', off ? 'off' : 'idle'));
    return tile;
  }

  function intakeGroups(items) {
    var groups = {trouble: [], next: [], blocked: [], fed: []};
    items.forEach(function (x) {
      var age = x.fed_age_seconds;
      var group = LANES.intake_group[x.state] || (age !== null && age !== undefined && age < LANES.fed_today ? 'fed' : null);
      if (group) groups[group].push(x);
    });
    groups.fed.sort(function (a, b) { return a.fed_age_seconds - b.fed_age_seconds; });
    return groups;
  }
