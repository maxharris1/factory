
  // The lanes the page draws: devices with their running jobs and the slots
  // in use, plus grok wakes. Mirrors lane_devices in lib/dashboard_pages/slots.py:156.
  function laneDevices(d) {
    var slots = d.slots || {};
    var box = slots.box || {};
    var host = box.name || 'box';
    var devices = (slots.devices || []).map(function (x) {
      return {name: x.name, slot_max: x.slot_max, held: x.held || 0, enabled: x.enabled,
              placeholder: x.placeholder, harnesses: x.harnesses || [], listed: true, jobs: []};
    });
    var byName = {};
    devices.forEach(function (x) { byName[x.name] = x; });
    var held = slots.held || {};
    var listed = devices.length > 0;
    function lane(name) {
      if (!Object.prototype.hasOwnProperty.call(byName, name)) {
        byName[name] = {name: name, slot_max: name === host ? box.slot_max : null, held: held[name] || 0,
                        enabled: true, placeholder: false, harnesses: [], listed: name === host && !listed, jobs: []};
        devices.push(byName[name]);
      }
      return byName[name];
    }
    var wakes = [];
    (d.running || []).forEach(function (r) {
      if (r.recipient === 'qa') return;
      if (r.device === null || r.device === undefined) wakes.push(r);
      else lane(r.device).jobs.push(r);
    });
    Object.keys(held).forEach(lane);
    if (!devices.length) lane(host);
    // #63 FU-1: a slot held in device_slots is in use even when its job is
    // not (or no longer) running, so a lane counts max(held, running).
    devices.forEach(function (dev) { dev.used = Math.max(dev.held, dev.jobs.length); });
    return {devices: devices, wakes: wakes};
  }

  // Running / total slots over the devices that can take work (header_load).
  function headerLoad(d) {
    var used = 0;
    var total = 0;
    laneDevices(d).devices.forEach(function (dev) {
      if (dev.enabled && !dev.placeholder && dev.slot_max) { used += dev.used; total += dev.slot_max; }
    });
    return total ? Math.max(0, Math.min(1, used / total)) : 0;
  }

  function renderBand(d) {
    var root = byId('band');
    if (!root) return;
    var shown = root.children[0];
    var load = d ? headerLoad(d) : Number(shown && shown.getAttribute('data-load')) || 0;
    var opts = {state: 'band', load: load, height: 24};
    if (!(FRESH[freshState] || FRESH.boot).band) { opts.tint = '#8b93b8'; opts.still = true; }
    root.replaceChildren(PX.strip('band', opts));
  }

  // "behind": configured code components not on the checkout's version
  // (lib/health.py stale_code). Mirrors version_drift.
  function versionDrift(h) {
    h = h || {};
    var rows = (h.components || []).filter(function (c) {
      return c.configured !== false && SHELL.code.indexOf(c.component) >= 0;
    });
    return {
      newest: String(h.code_version || 'unknown'),
      behind: rows.filter(function (c) { return !!c.stale_code; }).map(function (c) { return c.label; }),
      unknown: rows.filter(function (c) { return c.version === 'unknown'; }).map(function (c) { return c.label; })
    };
  }

  // #92: a snapshot vouches for the states it observed until its next
  // publication is overdue (stale_beats publication intervals; a one-off
  // snapshot vouches for none). Past that, a component that is not still
  // inside its up window is unknown, not down: the page cannot see it. Only
  // the dashboard writer, whose beats are the publications, ages to stale
  // and down; with no writer row that can alert, an overdue snapshot of a
  // configured component is one attention item.
  function agedHealth(d) {
    var h = d.health || {};
    var t = h.thresholds || {};
    var staleBeats = t.stale_beats || 3;
    var downBeats = t.down_beats || 8;
    var age = since();
    var vouched = age <= staleBeats * (Number(h.publish_seconds) || 0);
    var extra = [];
    var writer = false;
    var unknown = false;
    var rows = (h.components || []).map(function (c) {
      var isWriter = c.component === 'dashboard';
      writer = writer || (isWriter && c.configured !== false);
      var base = c.last_seen_age_seconds;
      if (vouched || c.state === 'down' || base === null || base === undefined) return c;
      var seen = base + age;
      var interval = Math.max(Number(c.interval_seconds) || 15, 1);
      var state = seen > downBeats * interval ? 'down' : seen > staleBeats * interval ? 'stale' : c.state;
      if (!isWriter && (state !== 'up' || c.state !== 'up')) {
        unknown = unknown || c.configured !== false;
        return Object.assign({}, c, {state: 'unknown', reason: 'no snapshot for ' + dur(age)});
      }
      if (state === c.state) return c;
      var reason = 'no heartbeat for ' + dur(seen);
      if (state === 'down' && c.configured !== false) {
        extra.push({kind: 'down', repo: '', ticket_id: '', component: c.label,
                    link: 'health.html#' + (h.known ? c.anchor : 'broken-' + c.anchor),
                    detail: 'down (' + reason + ')'});
      }
      return Object.assign({}, c, {state: state, reason: reason});
    });
    if (unknown && !writer) {
      extra.push({kind: 'health', repo: '', ticket_id: '', component: 'health snapshot',
                  link: 'health.html#components', detail: 'unknown: no snapshot for ' + dur(age)});
    }
    return {rows: rows, extra: extra, key: rows.map(function (c) { return c.state; }).join(',')};
  }

  function mcDown(d) {
    var health = d.health || {};
    var down = (health.components || []).filter(function (r) { return r.configured !== false && r.state === 'down'; }).length;
    if (!health.known) return down || null;
    return down;
  }

  function mcAttentionPairs(accounts) {
    var pairs = [], seen = new Set();
    (accounts || []).forEach(function (account) {
      if (!account || typeof account.id !== 'string' || !account.id || !Array.isArray(account.signed_in_on)) return;
      account.signed_in_on.forEach(function (entry) {
        if (!entry || typeof entry.device !== 'string' || !entry.device) return;
        if (!entry.held && entry.status !== 'signed-out') return;
        var id = account.id, device = entry.device;
        var key = JSON.stringify([id, device]);
        if (seen.has(key)) return;
        seen.add(key);
        var href = 'accounts.html#signin=' + id + '@' + device;
        var valid = /__MC_ACCOUNT_ID__/.test(id) && /__MC_DEVICE_NAME__/.test(device) && device !== '__MC_EXTERNAL__';
        pairs.push({account: id, device: device, held: !!entry.held,
                    signin_href: valid && entry.signin_href === href ? href : null});
      });
    });
    return pairs;
  }

  function mcCount(ident, count, say) {
    var badge = byId(ident + '-n');
    if (!badge) return;
    badge.textContent = String(count);
    badge.hidden = !count;
    byId(ident + '-say').textContent = count ? say : '';
  }

  function renderMcInbox(d) {
    if (!byId('mc-inbox-n')) return;
    var count = mcYours(d);
    var down = mcDown(d) || 0;
    mcCount('mc-inbox', count, ', ' + count + ' waiting on you');
    mcCount('mc-tab-inbox', count, ', ' + count + ' waiting on you');
    mcCount('mc-tab-down', down, ', ' + down + ' down');
    byId('mc-tab-machine').classList.toggle('down', down > 0);
  }

  var mcFind = byId('mc-find');
  if (mcFind) {
    var mcSearch = byId('mc-tk-search');
    if (mcSearch && new URLSearchParams(location.search).get('focus') === 'search') {
      mcSearch.focus({preventScroll: true});
    }
    mcFind.addEventListener('click', function (e) {
      if (!mcSearch || e.button !== 0 || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      e.preventDefault();
      mcSearch.focus();
    });
    document.addEventListener('keydown', function (e) {
      var t = e.target;
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
      if (t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable)) return;
      e.preventDefault();
      mcFind.click();
    });
  }

  var MC_SHIPPED_WINDOW = __MC_SHIPPED_WINDOW__;

  function mcOwnerWho(row, fallback) {
    var owner = row && row.owner;
    var who = owner && owner.who;
    return who === 'approver' || who === 'driver' ? who : fallback;
  }

  function mcWaitOwner(row) { return mcOwnerWho(row, 'approver'); }

  function mcFlagOwner(row) { return mcOwnerWho(row, 'driver'); }

  function mcYours(d) {
    var rows = d.driver_inbox;
    var flags = Array.isArray(rows) ? rows.filter(function (flag) {
      return mcFlagOwner(flag) === 'approver';
    }).length : 0;
    return inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'approver'; }).length + flags;
  }

  function mcDriverWaiting(d) {
    if (!Array.isArray(d.driver_inbox)) return null;
    var waits = inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'driver'; }).length;
    var flags = d.driver_inbox.filter(function (flag) { return mcFlagOwner(flag) === 'driver'; }).length;
    return waits + flags + (((d.attention || {}).driver || {}).more || 0);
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
    return {
      working: d.running.length,
      waiting: columns.reduce(function (n, col) { return n + col.cards.filter(mcIdle).length; }, 0),
      shipped: tickets.shelf.tiles.filter(function (c) { return known(c.ago) && c.ago >= 0 && c.ago <= MC_SHIPPED_WINDOW; }).length,
      slowest: mcSlowest(d, columns),
      you: mcYours(d),
      driver: mcDriverWaiting(d),
      down: mcDown(d)
    };
  }

  function mcItem(metric, href, cls, parts) {
    var a = link(cls, href);
    a.setAttribute('data-metric', metric);
    parts.forEach(function (part) { add(a, typeof part === 'string' ? document.createTextNode(part) : part); });
    return a;
  }
  function mcB(text) { return el('b', null, text); }
  function mcBlk() { var s = el('span', 'mc-blk'); s.setAttribute('aria-hidden', 'true'); return s; }

  function mcWaits(p, accountCount) {
    var waits = el('span', 'mc-waits');
    add(waits, el('span', 'mc-waits-on', 'waits on'));
    add(waits, mcItem('you', 'inbox.html', p.you ? 'hot' : null, ['you ', mcB(p.you)]));
    if (p.driver !== null) add(waits, mcItem('driver', 'inbox.html', null, ['driver ', mcB(p.driver)]));
    add(waits, p.down ? mcItem('machine', 'machine.html', 'down', [mcBlk(), 'machine ', mcB(p.down + ' down')])
      : mcItem('machine', 'machine.html', null, ['machine ' + (p.down === null ? 'unknown' : 'ok')]));
    if (accountCount) add(waits, mcItem('accounts', 'accounts.html', 'hot', ['accounts ', mcB(accountCount)]));
    return waits;
  }

  function renderMcPulse(d) {
    var nav = byId('mc-pulse');
    if (!nav && !byId('mc-machine-n') && !byId('mc-accounts-n')) return;
    var accountCount = mcAttentionPairs(d.accounts).length;
    var say = accountCount === 1 ? ', 1 account/device pair needs attention'
      : ', ' + accountCount + ' account/device pairs need attention';
    mcCount('mc-machine', accountCount, say);
    mcCount('mc-accounts', accountCount, say);
    if (!nav) return;
    var p = mcPulse(d);
    var kids = [
      mcItem('working', 'floor.html', null, [mcB(p.working), ' working']),
      mcItem('waiting', 'floor.html', null, [mcB(p.waiting), ' waiting']),
      mcItem('shipped', 'tickets.html', null, [mcB(p.shipped), ' shipped in 24h'])
    ];
    if (p.slowest) {
      var s = p.slowest;
      kids.push(mcItem('slowest', 'floor.html', null, [mcBlk(), 'slowest point: ' + s.stage + ' · ' + s.waiting +
        ' waiting ' + dur(s.seconds) + (s.runner ? ' for a runner' : '')]));
    }
    kids.push(mcWaits(p, accountCount));
    nav.replaceChildren.apply(nav, kids);
  }
  var MC_SCREENS = {};
