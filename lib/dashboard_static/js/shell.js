
  // --- every page ---------------------------------------------------------

  function attentionItems(d) {
    var a = d.attention || {items: []};
    return (a.items || []).concat(agedHealth(d).extra);
  }
  function attentionKey(x) { return x.kind + ':' + (x.component || x.repo + '#' + x.ticket_id); }

  var TONE_RANK = {bad: 0, warn: 1};
  function toneRank(kind) {
    var rank = TONE_RANK[ATTENTION[kind]];
    return rank === undefined ? 2 : rank;
  }
  function stripModel(items) {
    var count = items.length;
    var need = count === 1 ? ' needs attention' : ' need attention';
    var tally = [];
    var at = {};
    items.forEach(function (x) {
      if (!Object.prototype.hasOwnProperty.call(at, x.kind)) {
        at[x.kind] = tally.length;
        tally.push({kind: x.kind, n: 0, tone: ATTENTION[x.kind] || 'muted', first: tally.length});
      }
      tally[at[x.kind]].n += 1;
    });
    tally.sort(function (a, b) { return toneRank(a.kind) - toneRank(b.kind) || b.n - a.n || a.first - b.first; });
    var worst = items.map(function (x, i) {
      var age = x.age_seconds;
      return {x: x, i: i, age: typeof age === 'number' && isFinite(age) ? age : null};
    }).sort(function (a, b) {
      return toneRank(a.x.kind) - toneRank(b.x.kind) || (a.age === null) - (b.age === null) ||
        (b.age || 0) - (a.age || 0) || a.i - b.i;
    }).slice(0, 2).map(function (p) { return p.x; });
    function named(t) { return t.n + ' ' + t.kind; }
    var largest = tally.slice().sort(function (a, b) { return b.n - a.n; }).slice(0, 2);
    var rest = count - largest.reduce(function (sum, t) { return sum + t.n; }, 0);
    return {count: count, need: need, tally: tally, worst: worst, more: count - worst.length,
            short: largest.map(named).concat(rest ? ['+' + rest] : []).join(' · '),
            label: count + need + ': ' + tally.map(named).join(', ') + '. Open Activity.'};
  }

  function renderAttentionStrip(d) {
    var root = byId('attention-strip');
    if (!root) return;
    var items = attentionItems(d);
    root.replaceChildren();
    root.hidden = !items.length;
    if (!items.length) return;
    var model = stripModel(items);
    function blk(parent, key) {
      var span = add(parent, el('span', 'attn-blk'));
      span.setAttribute('aria-hidden', 'true');
      add(span, PX.strip(key, {state: 'attention', height: 16}));
    }
    function count(parent, href) {
      var a = add(parent, link('attn-count', href));
      add(a, el('b', null, model.count)).setAttribute('id', 'attention-count');
      add(a, el('span', null, model.need));
    }
    if (PAGE === 'activity') {
      var here = add(root, el('div', 'attn-here'));
      blk(here, 'attention');
      count(here, '#attention');
      add(here, el('span', 'attn-below', 'listed below'));
      return;
    }
    var row = add(root, el('div', 'attn-row'));
    var head = add(row, el('div', 'attn-head'));
    blk(head, 'attention');
    count(head, 'activity.html#attention');
    var tally = add(row, el('div', 'attn-tally'));
    model.tally.forEach(function (t, i) {
      if (i) add(tally, el('span', null, '·')).setAttribute('aria-hidden', 'true');
      add(tally, el('span', 'attn-n ' + t.tone, t.n + ' ' + t.kind));
    });
    add(row, el('span', 'attn-rule')).setAttribute('aria-hidden', 'true');
    model.worst.forEach(function (x) {
      var item = add(row, el('div', 'attn-item'));
      item.setAttribute('data-attn', attentionKey(x));
      add(item, chip(x.kind, ATTENTION[x.kind] || 'muted'));
      add(item, link('attn-who', x.component ? healthLink(x.link) : ticketPageHref(x))).textContent =
        x.component ? x.component : ticketOf(x);
      add(item, el('span', 'attn-what', x.detail));
    });
    if (model.more) add(row, link('attn-more', 'activity.html#attention')).textContent = '+' + model.more + ' more →';
    var phone = add(root, link('attn-phone', 'activity.html#attention'));
    phone.setAttribute('aria-label', model.label);
    blk(phone, 'attention-phone');
    add(phone, el('b', null, model.count + model.need));
    add(phone, el('span', 'attn-short', model.short));
    add(phone, el('span', 'attn-go', '→')).setAttribute('aria-hidden', 'true');
  }

  function segment(key, text, state, label, age, prefix, href) {
    return {key: key, label: label === undefined ? null : label, text: text,
            state: state === undefined ? null : state,
            href: href || (Object.prototype.hasOwnProperty.call(SHELL.links, key) ? SHELL.links[key] : null),
            age: age === undefined ? null : age, prefix: prefix === undefined ? null : prefix};
  }
  function present(v) { return v !== null && v !== undefined; }

  // The status line's segments, each from the snapshot. Mirrors status_segments.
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
