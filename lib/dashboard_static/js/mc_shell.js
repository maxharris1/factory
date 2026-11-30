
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

  function mcIdle(card) { return card.kind !== 'live' && card.kind !== 'stale'; }

  function mcStage(name, ages, runner) {
    var timed = ages.filter(known).sort(function (a, b) { return a - b; });
    return timed.length ? {stage: name, waiting: ages.length, seconds: timed[Math.floor((timed.length - 1) / 2)],
                           runner: !!runner} : null;
  }

  function mcSlowest(d, columns) {
    var stages = columns.map(function (col) {
      return mcStage(col.name, col.cards.filter(mcIdle).map(function (c) { return c.ticket.state_age_seconds; }));
    });
    var ci = Object.values(d.ci_lane.cards).filter(function (c) { return c.wait; });
    stages.push(mcStage('CI', ci.map(function (c) { return c.wait.waiting_seconds; }),
                        ci.every(function (c) { return c.status === 'queued'; })));
    return stages.reduce(function (best, s) { return s && (!best || s.seconds > best.seconds) ? s : best; }, null);
  }

  function mcPulse(d) {
    var tickets = boardOf(d);
    var columns = tickets.columns.filter(function (col) { return col.phase !== 'Stop'; });
    var health = d.health || {};
    var rows = (health.components || []).filter(function (r) { return r.configured !== false; });
    return {
      working: d.running.length,
      waiting: columns.reduce(function (n, col) { return n + col.cards.filter(mcIdle).length; }, 0),
      shipped: tickets.shelf.tiles.filter(function (c) { return known(c.ago) && c.ago >= 0 && c.ago <= MC_SHIPPED_WINDOW; }).length,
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
    function item(metric, href, parts) {
      var a = link(null, href);
      a.setAttribute('data-metric', metric);
      parts.forEach(function (part) {
        add(a, typeof part === 'string' ? document.createTextNode(part) : el('b', null, part.n));
      });
      links.push(a);
    }
    item('working', 'floor.html', [{n: p.working}, ' working']);
    item('waiting', 'floor.html', [{n: p.waiting}, ' waiting']);
    item('shipped', 'tickets.html', [{n: p.shipped}, ' shipped in 24h']);
    if (p.slowest) {
      var s = p.slowest;
      item('slowest', 'floor.html', ['slowest point: ' + s.stage + ' · ', {n: s.waiting}, ' waiting ', {n: dur(s.seconds)}]
        .concat(s.runner ? [' for a runner'] : []));
    }
    item('you', 'inbox.html', ['you ', {n: p.you}]);
    if (p.driver !== null) item('driver', 'inbox.html', ['driver ', {n: p.driver}]);
    item('machine', 'machine.html', p.down === null ? ['machine unknown'] : p.down ? ['machine ', {n: p.down}, ' down'] : ['machine ok']);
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
