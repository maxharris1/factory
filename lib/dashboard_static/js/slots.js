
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
