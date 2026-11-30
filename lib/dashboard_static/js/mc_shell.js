
  function renderMcInbox(d) {
    var badge = byId('mc-inbox-n');
    if (!badge) return;
    var count = ckInboxTickets(d).length;
    badge.textContent = String(count);
    badge.hidden = !count;
    byId('mc-inbox-say').textContent = count ? ', ' + count + ' waiting on you' : '';
  }

  var MC_SHIPPED_WINDOW = __MC_SHIPPED_WINDOW__;

  function mcDriverWaiting(d) {
    if (!Array.isArray(d.driver_inbox)) return null;
    return d.driver_inbox.length + (((d.attention || {}).driver || {}).more || 0);
  }

  function mcMedian(ages) {
    return ages.slice().sort(function (a, b) { return a - b; })[Math.floor((ages.length - 1) / 2)];
  }

  function mcIdle(card) { return card.kind !== 'live' && card.kind !== 'stale'; }

  function mcSlowest(d, columns) {
    var stages = [];
    columns.forEach(function (col) {
      var ages = col.cards.filter(function (c) { return mcIdle(c) && known(c.ticket.state_age_seconds); })
        .map(function (c) { return c.ticket.state_age_seconds; });
      if (ages.length) stages.push({stage: col.name, waiting: ages.length, seconds: mcMedian(ages), runner: false});
    });
    var ci = Object.values(d.ci_lane.cards).filter(function (c) { return c.wait && known(c.wait.waiting_seconds); });
    if (ci.length) {
      stages.push({stage: 'CI', waiting: ci.length,
                   seconds: mcMedian(ci.map(function (c) { return c.wait.waiting_seconds; })),
                   runner: ci.every(function (c) { return c.status === 'queued'; })});
    }
    return stages.reduce(function (best, s) { return !best || s.seconds > best.seconds ? s : best; }, null);
  }

  function mcPulse(d) {
    var tickets = boardOf(d);
    var columns = tickets.columns.filter(function (col) { return col.phase !== 'Stop'; });
    var health = d.health || {};
    var rows = (health.components || []).filter(function (r) { return r.configured !== false; });
    return {
      working: d.running.length,
      waiting: columns.reduce(function (n, col) { return n + col.cards.filter(mcIdle).length; }, 0),
      shipped: tickets.shelf.tiles.filter(function (c) { return known(c.ago) && c.ago <= MC_SHIPPED_WINDOW; }).length,
      slowest: mcSlowest(d, columns),
      you: ckInboxTickets(d).length,
      driver: mcDriverWaiting(d),
      down: health.known ? rows.filter(function (r) { return r.state === 'down'; }).length : null
    };
  }

  function renderMcPulse(d) {
    var nav = byId('mc-pulse');
    if (!nav) return;
    var p = mcPulse(d);
    var links = [];
    function item(href, parts) {
      var a = link(null, href);
      parts.forEach(function (part) {
        add(a, typeof part === 'string' ? document.createTextNode(part) : el('b', null, part.n));
      });
      links.push(a);
    }
    item('floor.html', [{n: p.working}, ' working']);
    item('floor.html', [{n: p.waiting}, ' waiting']);
    item('tickets.html', [{n: p.shipped}, ' shipped in 24h']);
    if (p.slowest) {
      var s = p.slowest;
      item('floor.html', ['slowest point: ' + s.stage + ' · ', {n: s.waiting}, ' waiting ', {n: dur(s.seconds)}]
        .concat(s.runner ? [' for a runner'] : []));
    }
    item('inbox.html', ['you ', {n: p.you}]);
    if (p.driver !== null) item('inbox.html', ['driver ', {n: p.driver}]);
    item('machine.html', p.down === null ? ['machine unknown'] : p.down ? ['machine ', {n: p.down}, ' down'] : ['machine ok']);
    var kids = [];
    links.forEach(function (a, i) {
      if (i) {
        var sep = el('span', 'mc-sep', ' · ');
        sep.setAttribute('aria-hidden', 'true');
        kids.push(sep);
      }
      kids.push(a);
    });
    nav.replaceChildren.apply(nav, kids);
  }
