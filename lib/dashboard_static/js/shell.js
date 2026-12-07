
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
