
  // The lanes the page draws: devices with their running jobs and the slots
  // in use, plus grok wakes, without disabled idle devices. Mirrors lane_devices in lib/dashboard_pages/slots.py.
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
      if (r.recipient === 'qa' || r.venue === 'cloud') return;
      if (r.device === null || r.device === undefined) wakes.push(r);
      else lane(r.device).jobs.push(r);
    });
    Object.keys(held).forEach(lane);
    if (!devices.length) lane(host);
    // #63 FU-1: a slot held in device_slots is in use even when its job is
    // not (or no longer) running, so a lane counts max(held, running).
    devices.forEach(function (dev) { dev.used = Math.max(dev.held, dev.jobs.length); });
    var active = activeLocalDevices(d);
    return {devices: devices.filter(function (dev) { return dev.enabled || active.has(dev.name); }), wakes: wakes};
  }

  // Devices holding a slot or running a local job: a disabled device
  // outside this set is hidden, or folded under Turned off on Machine. Mirrors
  // active_local_devices.
  function activeLocalDevices(d) {
    var active = new Set();
    ((d.slots || {}).devices || []).forEach(function (dev) { if (dev && dev.held) active.add(dev.name); });
    (d.running || []).forEach(function (r) {
      if (r.recipient !== 'qa' && r.venue !== 'cloud' && present(r.device)) active.add(r.device);
    });
    return active;
  }

  function isSafeInt(v) { return typeof v === 'number' && Number.isSafeInteger(v); }
  function posInt(v) { return isSafeInt(v) && v > 0; }

  function cloudDevConfigured(d) {
    var editor = d && d.venue_editor;
    if (!editor || typeof editor !== 'object') return false;
    if (Array.isArray(editor.ticket_overrides)) {
      for (var m = 0; m < editor.ticket_overrides.length; m++) {
        if (editor.ticket_overrides[m] && editor.ticket_overrides[m].override === 'cloud') return true;
      }
    }
    var fleetPolicy = typeof editor.policy === 'string' ? editor.policy : null;
    var fleetRoles = (editor.roles && typeof editor.roles === 'object') ? editor.roles : {};
    if (fleetPolicy !== 'local-only') {
      if (posInt(fleetRoles.plan) || posInt(fleetRoles.build) || posInt(fleetRoles.fix)) return true;
    }
    if (editor.repos && typeof editor.repos === 'object') {
      var repoKeys = Object.keys(editor.repos);
      for (var j = 0; j < repoKeys.length; j++) {
        var cfg = editor.repos[repoKeys[j]];
        if (!cfg || typeof cfg !== 'object') continue;
        var repoPolicy = typeof cfg.policy === 'string' && cfg.policy ? cfg.policy : null;
        var effPolicy = repoPolicy || fleetPolicy;
        if (effPolicy === 'local-only') continue;
        var rroles = (cfg.roles && typeof cfg.roles === 'object') ? cfg.roles : {};
        var plan = isSafeInt(rroles.plan) ? rroles.plan : fleetRoles.plan;
        var build = isSafeInt(rroles.build) ? rroles.build : fleetRoles.build;
        var fix = isSafeInt(rroles.fix) ? rroles.fix : (isSafeInt(fleetRoles.fix) ? fleetRoles.fix : build);
        if (posInt(plan) || posInt(build) || posInt(fix)) return true;
      }
    }
    return false;
  }

  function cloudDevLane(d) {
    var jobs = (d.running || []).filter(function (r) { return r && r.venue === 'cloud' && r.recipient !== 'qa'; });
    var queued = (d.queued || []).filter(function (r) { return r && r.venue === 'cloud' && r.recipient !== 'qa'; }).length;
    var meta = (d && d.cloud_dev && typeof d.cloud_dev === 'object') ? d.cloud_dev : {};
    var enabled = Boolean(jobs.length || queued || cloudDevConfigured(d));
    var editor = d && d.venue_editor;
    var pausedLocal = Boolean(editor && typeof editor === 'object' && editor.policy === 'local-only' && !enabled);
    var cap = posInt(meta.cap) ? meta.cap : 4;
    var runners = [];
    if (Array.isArray(meta.runners)) {
      meta.runners.forEach(function (x) {
        if (typeof x === 'string' && x && runners.indexOf(x) < 0) runners.push(x);
      });
    }
    jobs.forEach(function (r) {
      if (typeof r.cloud_runner === 'string' && r.cloud_runner && runners.indexOf(r.cloud_runner) < 0) {
        runners.push(r.cloud_runner);
      }
    });
    return {
      name: 'cloud',
      slot_max: cap,
      used: jobs.length,
      queued: queued,
      runners: runners,
      enabled: enabled,
      paused_local: pausedLocal,
      jobs: jobs,
    };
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
                    link: 'machine.html#' + (h.known ? c.anchor : 'broken-' + c.anchor),
                    detail: 'down (' + reason + ')'});
      }
      return Object.assign({}, c, {state: state, reason: reason});
    });
    if (unknown && !writer) {
      extra.push({kind: 'health', repo: '', ticket_id: '', component: 'health snapshot',
                  link: 'machine.html#mc-devices', detail: 'unknown: no snapshot for ' + dur(age)});
    }
    return {rows: rows, extra: extra, key: rows.map(function (c) { return c.state; }).join(',')};
  }

  var POLL_STATE = {ok: ['OK', 'ok'], late: ['LATE', 'warn'], stale: ['STALE', 'bad'], unknown: ['UNKNOWN', 'muted']};
  var BUDGET_STATE = {ok: ['OK', 'ok'], deferring: ['DEFERRING', 'warn'], exhausted: ['EXHAUSTED', 'bad'],
                      rate_limited: ['RATE LIMITED', 'bad']};

  function segment(key, text, state, label, age, prefix, href) {
    return {key: key, label: label === undefined ? null : label, text: text,
            state: state === undefined ? null : state,
            href: href || (Object.prototype.hasOwnProperty.call(SHELL.links, key) ? SHELL.links[key] : null),
            age: age === undefined ? null : age, prefix: prefix === undefined ? null : prefix};
  }
  function present(v) { return v !== null && v !== undefined; }

  function statusSegments(d) {
    var out = [];
    var devices = laneDevices(d).devices;
    devices.forEach(function (dev) {
      var value = !dev.enabled || dev.placeholder ? 'off'
        : dev.used + '/' + (present(dev.slot_max) ? dev.slot_max : '—');
      out.push(segment('device:' + dev.name, value, null, dev.name));
    });
    var live = devices.filter(function (dev) { return dev.enabled && !dev.placeholder; });
    var total = live.length && live.every(function (dev) { return present(dev.slot_max); })
      ? live.reduce(function (n, dev) { return n + dev.slot_max; }, 0) : '—';
    out.push(segment('slots', live.reduce(function (n, dev) { return n + dev.used; }, 0) + '/' + total, null, 'slots'));
    out.push(segment('queue', num(((d.queue || {}).totals || {}).queued || 0), null, 'queue'));
    var p = d.poller || {};
    var h = p.health || {state: 'unknown'};
    var ps = POLL_STATE[h.state] || POLL_STATE.unknown;
    var poll = 'poll ' + ps[0].toLowerCase();
    var cycle = h.last_cycle_age_seconds;
    if (present(cycle)) out.push(segment('poll', poll + ' · ' + dur(cycle), ps[1], null, cycle, poll + ' · '));
    else out.push(segment('poll', poll, ps[1]));
    var errors = (p.errors || {}).last_hour || 0;
    out.push(segment('poll-errors', num(errors) + ' poll error' + (errors === 1 ? '' : 's') + ' / 1 h', errors ? 'bad' : 'ok'));
    var b = p.linear_budget || {state: 'ok'};
    var bs = BUDGET_STATE[b.state] || ['OTHER', 'muted'];
    out.push(segment('linear', 'linear ' + bs[0].toLowerCase(), bs[1]));
    var w = p.linear_webhook;
    if (!w) {
      out.push(segment('webhook', 'no webhook', 'muted', undefined, undefined, undefined, SHELL.absent));
    } else if (!present(w.last_received_age_seconds)) {
      out.push(segment('webhook', 'webhook never', present(w.warning) ? 'bad' : 'warn'));
    } else {
      out.push(segment('webhook', 'webhook ' + dur(w.last_received_age_seconds), present(w.warning) ? 'bad' : 'ok',
                       null, w.last_received_age_seconds, 'webhook '));
    }
    var f = d.feeder;
    if (!f) out.push(segment('feeder', 'no feeder', 'muted', undefined, undefined, undefined, SHELL.absent));
    else {
      var failing = (f.items || []).some(function (x) { return x.state === 'error'; });
      out.push(segment('feeder', 'feeder ' + num(f.fed) + ' fed', failing ? 'bad' : 'ok'));
    }
    var hs = d.health || {};
    var rows = agedHealth(d).rows.filter(function (c) { return c.configured !== false; });
    var down = rows.some(function (c) { return c.state === 'down'; });
    if (!hs.known) {
      out.push(segment('components', 'components unknown', hs.error || down ? 'bad' : 'muted'));
    } else {
      var up = rows.filter(function (c) { return c.state === 'up'; }).length;
      out.push(segment('components', up + ' / ' + rows.length + ' up', down ? 'bad' : up < rows.length ? 'warn' : 'ok'));
    }
    var drift = versionDrift(hs);
    if (drift.newest === 'unknown') out.push(segment('version', 'version unknown', 'warn'));
    else {
      out.push(segment('version', drift.newest.slice(0, 7) + ' · ' + drift.behind.length + ' behind',
                       drift.behind.length ? 'warn' : 'ok'));
    }
    var ok = out.filter(function (s) { return s.state === 'ok'; }).length;
    if (ok) out.push(segment('ok-count', ok + ' ok', 'ok'));
    return out;
  }

  function renderStatusLine(d) {
    var root = byId('statusline');
    if (!root) return;
    root.replaceChildren();
    add(root, el('span', 'sl-brand', 'factory'));
    var filled = false;
    statusSegments(d).forEach(function (s) {
      if (s.state === null) {
        var plain = add(root, el('span', 'sl-seg' + (s.key === 'queue' ? ' sl-queue' : '')));
        plain.setAttribute('data-seg', s.key);
        var k = add(plain, el('span', 'sl-k', s.label));
        if (s.key === 'queue') k.setAttribute('data-short', 'q');
        add(plain, el('span', 'sl-v', s.text));
        return;
      }
      if (!filled) {
        add(root, el('span', 'sl-fill'));
        var age = add(root, el('span', 'sl-age'));
        age.setAttribute('data-seg', 'age');
        age.hidden = true;
        add(age, el('span', 'blk')).setAttribute('aria-hidden', 'true');
        add(age, el('span', 'sl-t')).setAttribute('data-short', '');
        filled = true;
      }
      var a = add(root, link('sl-vital ' + s.state, s.href));
      a.setAttribute('data-seg', s.key);
      add(a, el('span', 'blk')).setAttribute('aria-hidden', 'true');
      var text = add(a, el('span', null, s.text));
      if (s.age !== null) ticking(text, s.age, s.prefix);
      add(a, el('span', 'vh', ', ' + s.state));
    });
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
        if (entry.device_enabled === false) return;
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
      mcItem('working', 'index.html', null, [mcB(p.working), ' working']),
      mcItem('waiting', 'index.html', null, [mcB(p.waiting), ' waiting']),
      mcItem('shipped', 'tickets.html', null, [mcB(p.shipped), ' shipped in 24h'])
    ];
    if (p.slowest) {
      var s = p.slowest;
      kids.push(mcItem('slowest', 'index.html', null, [mcBlk(), 'slowest point: ' + s.stage + ' · ' + s.waiting +
        ' waiting ' + dur(s.seconds) + (s.runner ? ' for a runner' : '')]));
    }
    kids.push(mcWaits(p, accountCount));
    nav.replaceChildren.apply(nav, kids);
  }
  var MC_SCREENS = {};
