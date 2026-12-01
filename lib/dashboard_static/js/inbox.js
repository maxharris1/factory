
  var IN_KINDS = __INBOX_KINDS__;
  var IN_OPTIONS = __INBOX_OPTIONS__;
  var IN_KIND_OF = Object.create(null);
  IN_KINDS.forEach(function (kind) { kind.whys.forEach(function (why) { IN_KIND_OF[why] = kind; }); });
  var IN = {sel: null, d: null, asks: Object.create(null), reader: null, rows: Object.create(null), bound: false};
  var IN_FAILED = {
    0: 'The dashboard did not answer.',
    404: 'The snapshot no longer names this comment; the next poll will catch up.',
  };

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
    var key = threadKey(t);
    li.setAttribute('data-key', key);
    li.setAttribute('tabindex', '0');
    if (key === IN.sel) li.setAttribute('aria-current', 'true');
    IN.rows[key] = li;
    var line = add(li, el('span', 'in-line'));
    add(line, el('span', 'in-tone ' + kind.tone)).setAttribute('aria-hidden', 'true');
    add(line, el('span', 'in-id', ticketOf(t)));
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

  function inPicked() {
    return inWaiting(IN.d).filter(function (t) { return threadKey(t) === IN.sel; })[0] || null;
  }

  function inPick(ev) {
    if (ev.type === 'keydown' && ev.key !== 'Enter' && ev.key !== ' ') return;
    var li = ev.target && ev.target.closest ? ev.target.closest('li') : null;
    var key = li && li.getAttribute('data-key');
    if (!key) return;
    if (ev.type === 'keydown') ev.preventDefault();
    if (IN.rows[IN.sel]) IN.rows[IN.sel].removeAttribute('aria-current');
    IN.sel = key;
    li.setAttribute('aria-current', 'true');
    inCard();
  }

  function inAsk(t) {
    var id = (t.wait || {}).comment_id;
    if (!id || !GH.login) return null;
    var reader = GH.login + '|' + GH.csrf;
    if (IN.reader !== reader) {
      IN.reader = reader;
      IN.asks = Object.create(null);
    }
    var key = threadKey(t) + '|' + id;
    var entry = IN.asks[key];
    if (entry && (!entry.res || entry.res.ok || Date.now() < entry.retryAt)) return entry;
    entry = IN.asks[key] = {res: null, retryAt: 0};
    ghGet('/api/ask?repo=' + encodeURIComponent(t.repo) + '&id=' + encodeURIComponent(id)).then(function (res) {
      if (IN.asks[key] !== entry) return;
      if (inSignedOut(res)) {
        ghSet(false, {});
        return;
      }
      entry.res = res;
      entry.retryAt = Date.now() + 1000 * Math.max(Number(res.data.retry_after) || 0, 60);
      if (IN.sel === threadKey(t)) inCard();
    });
    return entry;
  }

  function inSignedOut(res) {
    return res.status === 401 || (res.status === 403 && res.data.error === 'csrf') || res.data.github_status === 401;
  }

  function inFailure(res) {
    if (res.status === 403) return GH.login + " is signed in, but only the factory's approver can read the ask here.";
    if (res.status === 429) return 'GitHub is rate-limiting reads; retry in ' + (Number(res.data.retry_after) || 60) + ' s.';
    return IN_FAILED[res.status] || 'GitHub did not return the comment.';
  }

  function inFirstLine(text) {
    var lines = String(text || '').split('\n');
    if (lines.length && /orch:v1/.test(lines[0])) lines.shift();
    return lines.map(function (line) { return line.trim(); }).filter(Boolean)[0] || '';
  }

  function inAskText(box, data, fallback) {
    var parsed = data.parsed || {};
    if (parsed.kind === 'stop') return add(box, el('p', 'in-ask-text', parsed.opening));
    if (parsed.kind === 'questions' && parsed.questions && parsed.questions.length) {
      var list = add(box, el('ol', 'in-qs'));
      parsed.questions.forEach(function (q) {
        var item = add(list, el('li'));
        add(item, el('p', 'in-ask-text', q.text));
        if (q.options && q.options.length) {
          var choices = add(item, el('ul', 'in-q-opts'));
          q.options.forEach(function (choice) { add(choices, el('li', null, choice)); });
        }
        if (q.default) add(item, el('p', 'in-q-default', 'Default: ' + q.default));
      });
      return list;
    }
    return add(box, el('p', 'in-ask-text', inFirstLine(data.text) || fallback));
  }

  function inAskBox(t, entry) {
    var box = el('div', 'in-ask');
    var top = add(box, el('div', 'in-ask-top'));
    add(top, el('span', 'lab', 'The ask'));
    var res = entry && entry.res;
    var fallback = t.wait.detail || inKind(t).heading;
    if (res && res.ok) {
      add(top, el('span', 'in-asker', String(res.data.author || 'GitHub') + ' asks'));
      inAskText(box, res.data, fallback);
      return box;
    }
    add(box, el('p', 'in-ask-text', fallback));
    if (!t.wait.comment_id) return box;
    if (!GH.login && GH.on) {
      add(box, el('p', 'in-ask-note', 'Sign in with GitHub to read the ask word for word.'));
      ghAuth(add(box, el('div', 'in-auth')));
    } else if (!GH.login) add(box, el('p', 'in-ask-note', 'The ask is a comment on GitHub that this dashboard cannot read.'));
    else {
      add(box, el('p', 'in-ask-note', res ? inFailure(res) : 'Reading the ask from GitHub…'));
      if (res && res.status === 403) ghAuth(add(box, el('div', 'in-auth')));
    }
    return box;
  }

  function inOptions(t, entry) {
    var parsed = entry && entry.res && entry.res.ok ? entry.res.data.parsed || {} : {};
    var said = Object.create(null);
    (parsed.kind === 'stop' ? parsed.options || [] : []).forEach(function (o) {
      said[String(o.name).toLowerCase()] = String(o.consequence);
    });
    var tiles = (t.actions || []).map(function (name) {
      var option = IN_OPTIONS[name + ' ' + t.wait.why] || IN_OPTIONS[name];
      if (!option) return null;
      var tile = el('div', 'in-opt');
      add(tile, el('b', 'in-opt-name', option.label));
      add(tile, el('span', 'in-opt-does', said[option.label.toLowerCase()] || option.consequence));
      return tile;
    }).filter(Boolean);
    if (!tiles.length) return null;
    var wrap = el('div', 'in-options');
    add(wrap, el('span', 'lab', 'Your options, and what each one does'));
    var row = add(wrap, el('div', 'in-opts'));
    row.replaceChildren.apply(row, tiles);
    return wrap;
  }

  function inSources(entry) {
    if (!entry || !entry.res || !entry.res.ok) return null;
    var data = entry.res.data;
    var parsed = data.parsed || {};
    var box = el('div', 'in-sources');
    add(box, el('span', 'in-sources-lab', 'read it in full'));
    var found = [ghOut(box, data.url, 'the comment ↗')];
    (parsed.kind === 'stop' ? parsed.quotes || [] : []).forEach(function (q) {
      found.push(ghOut(box, q.link, String(q.speaker) + ' ↗'));
    });
    return found.some(Boolean) ? box : null;
  }

  function inCardHead(t) {
    var head = el('div', 'in-card-head');
    add(head, el('span', 'in-card-id', ticketOf(t)));
    var refs = ghRefs(t);
    if (refs && refs.pr) ghOut(head, GH_WEB + refs.repo + '/pull/' + refs.pr, 'PR #' + refs.pr + ' ↗');
    add(head, link('in-story', ticketPageHref(t))).textContent = 'full story →';
    var waited = add(head, el('span', 'in-waited', 'waited '));
    add(waited, el('b', null, known(t.state_age_seconds) ? dur(t.state_age_seconds) : 'unknown'));
    return head;
  }

  function inCard() {
    var card = byId('in-card');
    if (!card) return;
    var t = IN.sel ? inPicked() : null;
    if (!t) {
      card.replaceChildren(el('p', 'empty', 'Pick a row to see exactly what is asked.'));
      return;
    }
    var entry = inAsk(t);
    var parts = [inCardHead(t), el('h2', 'in-card-title', t.title || ''), inAskBox(t, entry), inOptions(t, entry),
                 inSources(entry)];
    card.replaceChildren.apply(card, parts.filter(Boolean));
  }

  function renderInbox(d) {
    var list = byId('in-list');
    if (!list) return;
    IN.d = d;
    if (!GH.started) { GH.started = true; ghStart(); }
    if (!IN.bound) {
      IN.bound = true;
      list.addEventListener('click', inPick);
      list.addEventListener('keydown', inPick);
    }
    if (IN.sel && !inPicked()) IN.sel = null;
    IN.rows = Object.create(null);
    var groups = inGroups(d).map(inGroup);
    list.replaceChildren.apply(list, groups.length ? groups : [el('p', 'empty', 'Nothing is waiting on you.')]);
    inCard();
  }
