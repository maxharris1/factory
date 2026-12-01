
  var IN_KINDS = __INBOX_KINDS__;
  var IN_KIND_OF = Object.create(null);
  IN_KINDS.forEach(function (kind) { kind.whys.forEach(function (why) { IN_KIND_OF[why] = kind; }); });

  function inKind(t) { return IN_KIND_OF[(t.wait || {}).why] || null; }

  function inWaiting(d) {
    var seen = Object.create(null);
    return ((d && d.tickets) || []).filter(function (t) {
      var key = threadKey(t);
      if (!inKind(t) || seen[key]) return false;
      seen[key] = true;
      return true;
    });
  }

  function inLongestFirst(a, b) {
    var x = a.state_age_seconds;
    var y = b.state_age_seconds;
    if (known(x) !== known(y)) return known(x) ? -1 : 1;
    if (known(x) && x !== y) return y - x;
    var ka = threadKey(a);
    var kb = threadKey(b);
    return ka < kb ? -1 : ka > kb ? 1 : 0;
  }

  function inGroups(d) {
    var rows = inWaiting(d);
    return IN_KINDS.map(function (kind) {
      return {kind: kind, rows: rows.filter(function (t) { return inKind(t) === kind; }).sort(inLongestFirst)};
    }).filter(function (g) { return g.rows.length; });
  }

  function inRow(t, kind) {
    var li = el('li', 'in-row');
    li.setAttribute('data-key', threadKey(t));
    var line = add(li, el('span', 'in-line'));
    add(line, el('span', 'in-tone ' + kind.tone)).setAttribute('aria-hidden', 'true');
    add(line, el('span', 'in-id', t.ticket_id));
    if (known(t.pr) && t.pr !== '') add(line, el('span', 'in-pr', 'PR #' + t.pr));
    add(line, el('span', 'in-age', known(t.state_age_seconds) ? dur(t.state_age_seconds) : 'unknown'));
    add(li, el('span', 'in-title', t.title || ''));
    return li;
  }

  function inGroup(g) {
    var section = el('section', 'in-group');
    section.setAttribute('aria-label', g.kind.heading);
    var head = add(section, el('div', 'in-head'));
    add(head, el('h2', 'lab', g.kind.heading));
    add(head, el('span', 'in-n', g.rows.length));
    var rows = add(section, el('ul', 'in-rows'));
    g.rows.forEach(function (t) { add(rows, inRow(t, g.kind)); });
    return section;
  }

  function renderInbox(d) {
    var list = byId('in-list');
    if (!list) return;
    var groups = inGroups(d).map(inGroup);
    list.replaceChildren.apply(list, groups.length ? groups : [el('p', 'empty', 'Nothing is waiting on you.')]);
  }
