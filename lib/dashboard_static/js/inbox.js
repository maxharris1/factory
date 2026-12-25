
  var IN_KINDS = __INBOX_KINDS__;
  var IN_CHIPS = __INBOX_CHIPS__;
  var IN_OPTIONS = __INBOX_OPTIONS__;
  var IN_HEAD = __INBOX_HEAD__;
  var IN_STOP = __INBOX_STOP__;
  var IN_WORDS = __INBOX_WORDS__;
  var IN_CAUSES = __INBOX_CAUSES__;
  var IN_QUEUED = __INBOX_QUEUED__;
  var IN_NOTE_LIMIT = __INBOX_NOTE_LIMIT__;
  var IN_BROKER_OPS = __INBOX_BROKER_OPS__;
  var IN_HAND_WINDOW = 10;
  var IN_UNDO_MS = 5000;
  var IN_LINEAR_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  var IN_CAUSE_AT = Object.create(null);
  IN_CAUSES.forEach(function (cause, at) { cause.reasons.forEach(function (reason) { IN_CAUSE_AT[reason] = at; }); });
  var IN_KIND_OF = Object.create(null);
  IN_KINDS.forEach(function (kind) { kind.whys.forEach(function (why) { IN_KIND_OF[why] = kind; }); });
  var IN_QA_BLOCKS = 3;
  var IN = {sel: {yours: null, driver: null}, d: null, asks: Object.create(null), heads: Object.create(null), reader: null,
            rows: Object.create(null), bound: false, acts: [], dim: Object.create(null),
            notes: Object.create(null), picks: Object.create(null), passes: Object.create(null), feedback: Object.create(null),
            bulk: null, tab: 'yours', repo: '', unblocks: false, hands: Object.create(null), split: null, groups: [],
            sections: {driver: Object.create(null), yours: Object.create(null)},
            packets: Object.create(null), packetsAsked: null, card: null, qa: null};
  var IN_FAILED = {
    0: 'The dashboard did not answer.',
    404: 'The snapshot no longer names this comment; the next poll will catch up.',
  };
  var IN_READ_ENDED = 'Your GitHub sign-in has ended. Sign in again to answer from here.';
  var IN_SIGN_IN_AGAIN = 'GitHub needs a new sign-in before you can answer from here.';
  var IN_POSTED = 'Posted. The factory acts on its next poll, usually within 4 minutes.';
  var IN_ENDED = 'Your GitHub sign-in has ended. Sign in again, then send. Nothing was posted.';
  var IN_UNSURE = 'No confirmation came back, so this may have been posted. Check GitHub before you send it again.';
  var IN_NOT_YOU = 'GitHub posted this, but not as you, and your sign-in has ended. ' +
    'Check GitHub, then sign in again before you send it again.';
  var IN_RELOAD = {
    'changed': 'This ticket moved since you opened it. The row is reloaded; read it again before you act.',
    'already-answered': 'Someone already answered this ask. The row is reloaded with what it waits on now.',
  };
  var IN_REFUSED = {
    'not-applicable': 'This action no longer applies to the ticket.',
    'no-target': 'This ticket has no PR or issue to post on.',
    'not-approver': "Only the factory's approver can act from the dashboard.",
    'bad-words': 'The server needs your words before it posts.',
    'not-in-snapshot': 'The snapshot no longer lists this ticket; the next poll will catch up.',
    'snapshot-unavailable': "The dashboard cannot read the factory's snapshot right now.",
    'network': 'The dashboard did not answer.',
    'bad-head': 'The server did not accept the PR head the dashboard read.',
    'bad-comment-id': 'The server did not accept the ask this answer replies to.',
    'bad-action': 'The server does not know this action.',
    'rate-limited': 'GitHub is rate-limiting the dashboard; wait a minute, then send again.',
    'read-only': 'This dashboard is read-only.',
  };
  var IN_BULK_NOTE = 'Another round from Mission Control.';
  var IN_BULK_SAID = {
    'posted': 'posted',
    'changed': 'changed',
    'already-answered': 'already answered',
    'not-applicable': 'not applicable',
    'wrong-author': 'refused: Your GitHub sign-in has ended.',
  };
  var IN_PASS_SAID = {
    'applied': 'applied',
    'changed': 'changed',
    'not-waiting': 'refused: The ticket no longer waits on you.',
    'already-passed': 'already passed to the driver',
    'wrong-author': 'refused: Your GitHub sign-in has ended.',
  };
  var IN_BUSY = 'The factory is busy; the rest send after the next poll.';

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

  function inApproverWaits(d) {
    return inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'approver'; });
  }

  function inChips(d) {
    var chips = blProjects(inApproverWaits(d));
    var wanted = IN.repo.toLowerCase();
    if (!wanted || chips.some(function (c) { return c.repo.toLowerCase() === wanted; })) return chips;
    var names = chips.map(function (c) { return c.repo; }).concat([IN.repo]);
    var shortCounts = Object.create(null);
    names.forEach(function (name) {
      var sk = short(name).toLowerCase();
      shortCounts[sk] = (shortCounts[sk] || 0) + 1;
    });
    return names.map(function (name) {
      var s = short(name);
      return {repo: name, label: shortCounts[s.toLowerCase()] > 1 ? name : s};
    });
  }

  function inGroups(d, repo, unblocks) {
    var feederKeys = blKeySet((d.feeder && d.feeder.items) || [], function (item) {
      return (item.blocked_by || []).map(blBlockerKey);
    });
    var flagKeys = Object.assign(Object.create(null), feederKeys);
    (Array.isArray(d.driver_inbox) ? d.driver_inbox : []).forEach(function (f) {
      if (f.reason === 'critical-path-blocker') blRowKeys(f).forEach(function (key) { flagKeys[key] = true; });
    });
    function holds(keys) { return function (t) { return blRowKeys(t).some(function (key) { return keys[key]; }); }; }
    var critical = holds(flagKeys);
    var rows = inApproverWaits(d);
    if (repo) {
      var wanted = String(repo).toLowerCase();
      rows = rows.filter(function (t) { return String(t.repo || '').toLowerCase() === wanted; });
    }
    if (unblocks) rows = rows.filter(holds(feederKeys));
    function rank(a, b) {
      return (critical(b) - critical(a)) || (!!b.urgent - !!a.urgent) || inLongestFirst(a, b);
    }
    return IN_KINDS.map(function (kind) {
      return {kind: kind, rows: rows.filter(function (t) { return inKind(t) === kind; }).sort(rank)};
    }).filter(function (g) { return g.rows.length; });
  }

  function inGated(d) {
    if (d.feeder === null || d.feeder === undefined) return null;
    return (d.feeder.items || []).filter(function (item) { return item.state === 'waiting-blocked'; }).length;
  }

  function inOwners(d) {
    var you = mcYours(d);
    var down = mcDown(d);
    var machine = down === null ? 'its state is unknown →' : down === 0 ? 'nothing is down →' : 'out of reach: fix it there →';
    return [
      {key: 'yours', label: 'Yours', count: you, note: 'a call only you can make', href: null, hot: you > 0},
      {key: 'driver', label: "The driver's", count: mcDriverWaiting(d), note: 'flagged for the driver', href: null, hot: false},
      {key: 'another', label: 'On another ticket', count: inGated(d), note: 'see what each one waits for →',
       href: 'backlog.html', hot: false},
      {key: 'machine', label: 'The machine', count: down, note: machine, href: 'machine.html', hot: !!down}
    ];
  }

  function inOwner(o) {
    var cell = o.href ? link('in-own', o.href) : el('button', 'in-own');
    if (!o.href) {
      cell.setAttribute('type', 'button');
      cell.setAttribute('aria-pressed', IN.tab === o.key ? 'true' : 'false');
    }
    cell.setAttribute('data-owner', o.key);
    add(cell, el('span', 'in-own-n' + (o.hot ? ' hot' : ''), o.count === null ? 'unknown' : o.count));
    add(cell, el('b', null, o.label));
    add(cell, el('span', 'in-own-note', o.note));
    return cell;
  }

  function inShow(d) {
    var owners = byId('in-owners');
    var cells = inOwners(d).map(inOwner);
    if (owners) owners.replaceChildren.apply(owners, cells);
    [['in-yours', 'yours'], ['in-driver', 'driver']].forEach(function (pane) {
      var node = byId(pane[0]);
      if (node) node.hidden = IN.tab !== pane[1];
    });
    return cells;
  }

  function inTab(ev) {
    var cell = ev.target && ev.target.closest ? ev.target.closest('button') : null;
    var key = cell && cell.getAttribute('data-owner');
    if (!key) return;
    inShowTab(key).forEach(function (c) { if (c.getAttribute('data-owner') === key) c.focus(); });
  }

  function inShowTab(key) {
    IN.tab = key;
    var cells = inShow(IN.d);
    inCardHome(byId('in-card'));
    inCard();
    return cells;
  }

  function inCauseGroups(flags) {
    var found = Object.create(null);
    var groups = [];
    flags.forEach(function (flag) {
      var reason = String(flag.reason);
      var at = reason in IN_CAUSE_AT ? IN_CAUSE_AT[reason] : IN_CAUSES.length;
      var id = at < IN_CAUSES.length ? 'cause ' + at : 'code ' + reason;
      if (!found[id]) {
        found[id] = {id: id, at: at, cause: IN_CAUSES[at] || {key: reason, title: reason, link: null}, flags: []};
        groups.push(found[id]);
      }
      found[id].flags.push(flag);
    });
    return groups.sort(function (a, b) {
      return b.flags.length - a.flags.length || a.at - b.at ||
        (a.cause.key < b.cause.key ? -1 : a.cause.key > b.cause.key ? 1 : 0);
    });
  }

  function inOwned(d, owner) {
    return Array.isArray(d.driver_inbox) ? d.driver_inbox.filter(function (flag) {
      return mcFlagOwner(flag) === owner;
    }) : [];
  }

  function inCauses(d) { return inCauseGroups(inOwned(d, 'driver')); }

  function inItemKey(item) { return String(item.repo).toLowerCase() + '#' + item.ticket_id + '#' + item.subject; }

  function inFlagItem(f) { return {repo: f.repo, ticket_id: f.ticket_id, subject: 'flag:' + f.reason, expect: null}; }

  function inHandOpen(h) {
    return h.ids.filter(function (id) { return !h.got[id] || h.got[id].result === 'pending'; });
  }

  function inHandBusy(h) {
    return h.sending || (!h.failed && h.queue.length > 0) || inHandOpen(h).length > 0;
  }

  function inHandReset(h) {
    h.seq += 1;
    h.queue = [];
    h.ids = [];
    h.got = Object.create(null);
    h.sent = Object.create(null);
    h.at = Object.create(null);
    h.failed = null;
    h.wait = false;
    h.sending = false;
  }

  function inHandDraw(h) {
    var locked = inHandBusy(h);
    h.button.disabled = locked;
    if (locked) h.button.setAttribute('disabled', '');
    else h.button.removeAttribute('disabled');
  }

  function inHandShow(h) {
    var rows = h.ids.map(function (id) { return h.got[id]; });
    if (h.failed) inPassShow(h, 'bad', h.failed);
    else if (inHandBusy(h)) {
      if (h.ids.length) inPassShow(h, 'ok', IN_QUEUED);
      else inPassShow(h, h.wait ? 'warn' : '', h.wait ? 'busy: sends again after the next poll' : '');
    } else if (rows.length) {
      var text = mcRowText(rows.filter(function (r) { return r.result !== 'applied'; })[0] || rows[rows.length - 1]);
      inPassShow(h, text[0], text[1]);
    } else inPassShow(h, '', '');
  }

  function inHandPlace() {
    Object.keys(IN.hands).forEach(function (key) {
      var h = IN.hands[key];
      var home = h.op === 'take' ? 'driver' : 'yours';
      var section = IN.sections[home][h.group] || IN.sections[home === 'driver' ? 'yours' : 'driver'][h.group] ||
        byId('in-' + home);
      if (section && h.out.textContent) section.appendChild(h.out);
    });
  }

  function inHandDrop() {
    Object.keys(IN.hands).forEach(function (key) {
      var h = IN.hands[key];
      if (!IN.sections.driver[h.group] && !IN.sections.yours[h.group] && !inHandBusy(h) && !h.out.textContent) {
        delete IN.hands[key];
      }
    });
  }

  function inHandBody(h, chunk) {
    if (h.op === 'take') return {target: 'owner', op: 'take', items: chunk};
    var item = chunk[0];
    return {target: 'owner', op: 'pass', repo: item.repo, ticket_id: item.ticket_id, subject: item.subject,
            expect: null, note: h.text};
  }

  function inRowOf(rows, id) {
    for (var i = rows.length - 1; i >= 0; i--) {
      if (rows[i] && rows[i].id === id) return rows[i];
    }
    return null;
  }

  function inLoggedSince(at, rows) {
    return typeof at === 'string' && rows.some(function (r) {
      return r && typeof r.requested_at === 'string' && r.requested_at > at &&
        !(r.target === 'account' && IN_BROKER_OPS.indexOf(r.field) >= 0);
    });
  }

  function inLogEnd() {
    var s = (latest || IN.d || {}).settings;
    return s && typeof s.end === 'number' ? s.end : null;
  }

  function inPassGuess(id, mark, d) {
    var s = d && d.settings;
    var left = typeof mark === 'number' && s && typeof s.start === 'number' && typeof s.end === 'number' &&
      (s.start > mark || s.end < mark);
    if (!left) return null;
    return {id: id, target: 'owner', field: 'pass', result: 'unknown', error: 'its result left the settings log',
            guessed: true};
  }

  function inHandGuess(h, id, owner, from, to, rows) {
    if (!inLoggedSince(h.at[id], rows)) return null;
    var keys = h.sent[id];
    var shown = keys.filter(function (k) { return k in owner; });
    var guess = function (result, error) {
      return {id: id, target: 'owner', field: h.op, result: result, error: error, guessed: true};
    };
    if (shown.length && shown.every(function (k) { return owner[k] === to; })) return guess('applied', null);
    if (shown.some(function (k) { return owner[k] !== from; })) return guess('refused', 'already-taken');
    if (shown.length < keys.length) return guess('refused', 'not-waiting');
    return guess('unknown', 'its result left the settings log');
  }

  function inHandSync(h, key, d) {
    var rows = (d && d.settings && d.settings.results) || [];
    var flags = d && Array.isArray(d.driver_inbox) ? d.driver_inbox : null;
    var owner = Object.create(null);
    (flags || []).forEach(function (f) { owner[inItemKey(inFlagItem(f))] = mcFlagOwner(f); });
    var from = h.op === 'take' ? 'driver' : 'approver';
    var to = h.op === 'take' ? 'approver' : 'driver';
    h.ids.forEach(function (id) {
      var got = h.got[id];
      if (got && !got.guessed && got.result !== 'pending') return;
      var row = inRowOf(rows, id);
      if (row) h.got[id] = row;
      else if (flags && !(got && got.guessed)) h.got[id] = inHandGuess(h, id, owner, from, to, rows) || got;
    });
    if (flags && !h.sending) {
      h.queue = h.queue.map(function (chunk) {
        return chunk.filter(function (item) { return owner[inItemKey(item)] === from; });
      }).filter(function (chunk) { return chunk.length; });
    }
    inHandPump(h, key);
    inHandShow(h);
    inHandDraw(h);
  }

  function inHandTook(d) {
    Object.keys(IN.hands).forEach(function (key) {
      IN.hands[key].wait = false;
      inHandSync(IN.hands[key], key, d);
    });
  }

  function inHandPump(h, key) {
    if (h.sending || h.failed || h.wait || !h.queue.length || inHandOpen(h).length >= IN_HAND_WINDOW) return;
    var seq = h.seq;
    var chunk = h.queue[0];
    h.sending = true;
    ghPost('/api/settings', inHandBody(h, chunk), true).then(function (res) {
      if (h.seq !== seq || IN.hands[key] !== h) return;
      h.sending = false;
      var id = res.data && res.data.id;
      if (res.status === 202 && typeof id === 'string' && id) {
        h.queue.shift();
        h.ids.push(id);
        h.sent[id] = chunk.map(inItemKey);
        h.at[id] = res.data.requested_at;
      } else if (res.status === 429) h.wait = true;
      else h.failed = 'error: ' + res.error;
      inHandSync(h, key, IN.d);
      inHandPlace();
    });
  }

  function inHandPress(h, key) {
    if (IN.hands[key] !== h || inHandBusy(h) || !GH.login) return;
    var take = h.op === 'take';
    var g = inCauseGroups(inOwned(IN.d, take ? 'driver' : 'approver')).filter(function (c) {
      return c.id === h.group;
    })[0];
    if (!g) return;
    var other = IN.hands[(take ? 'pass' : 'take') + '|' + h.group];
    if (other && !inHandBusy(other)) {
      inHandReset(other);
      inHandShow(other);
      if (other.out.parentNode) other.out.parentNode.removeChild(other.out);
    }
    var items = g.flags.map(inFlagItem);
    inHandReset(h);
    h.queue = take ? [items] : items.map(function (item) { return [item]; });
    h.text = take ? '' : h.note.value;
    inHandSync(h, key, IN.d);
  }

  function inHand(op, id) {
    var key = op + '|' + id;
    if (IN.hands[key]) return IN.hands[key];
    var h = IN.hands[key] = {op: op, group: id, seq: 0, text: ''};
    inHandReset(h);
    var press = function () { inHandPress(h, key); };
    if (op === 'take') {
      h.button = ghButton(el('div'), 'Take it', press, 'in-act-send');
      h.button.setAttribute('data-take', id);
    } else {
      h.root = el('div', 'in-pass');
      h.button = ghButton(h.root, 'Let the driver decide', press, 'in-act-send');
      var label = add(h.root, el('label', 'in-pass-note'));
      add(label, el('span', null, 'note with it'));
      h.note = add(label, el('input'));
      h.note.value = '';
      h.note.setAttribute('type', 'text');
      h.note.setAttribute('data-give', 'note');
      h.note.setAttribute('maxlength', String(IN_NOTE_LIMIT));
    }
    h.out = el('p', 'in-pass-out');
    h.out.setAttribute('role', 'status');
    return h;
  }

  var IN_ET = null;

  function inEt(seconds) {
    IN_ET = IN_ET || new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', month: 'short', day: 'numeric',
                                                        hour: 'numeric', minute: '2-digit'});
    return IN_ET.format(seconds * 1000).replace(/\u202f/g, ' ');
  }

  function inFact(section, label) {
    var fact = add(section, el('div', 'in-fact'));
    add(fact, el('span', 'in-fk', label));
    return add(fact, el('span', 'in-fv'));
  }

  function inWho(flags) {
    var seen = Object.create(null);
    var lines = [];
    var open = 0;
    flags.forEach(function (flag) {
      var wake = flag.wake || {};
      if (!wake.claimed_by) { open += 1; return; }
      var key = threadKey(flag);
      if (seen[key]) return;
      seen[key] = true;
      lines.push(ticketOf(flag) + ' · picked up by ' + wake.claimed_by +
                 (typeof wake.claimed_at === 'number' ? ', ' + inEt(wake.claimed_at) + ' ET' : '') +
                 (wake.result ? ' · ' + wake.result : ''));
    });
    if (!lines.length) return ['not picked up yet'];
    if (open) lines.push(open + ' not picked up yet');
    return lines;
  }

  function inCause(g, pane) {
    var section = el('section', 'in-cause');
    IN.sections[pane][g.id] = section;
    section.setAttribute('data-cause', g.cause.key);
    section.setAttribute('aria-label', g.cause.title);
    var head = add(section, el('div', 'in-cause-head'));
    add(head, el('b', 'in-cause-n', g.flags.length));
    add(head, el('h2', 'in-cause-title', g.cause.title));
    if (g.cause.need) add(head, el('span', 'in-chip ' + g.cause.need.tone, g.cause.need.label));
    if (g.cause.link) add(head, link('in-cause-link', g.cause.link.href)).textContent = g.cause.link.label;
    var h = GH.login ? inHand(pane === 'driver' ? 'take' : 'pass', g.id) : null;
    if (h && pane === 'driver') add(head, h.button);
    var what = inFact(section, 'what happened');
    g.flags.forEach(function (flag) {
      add(what, el('span', 'in-what', ticketOf(flag) + (flag.detail ? ' · ' + flag.detail : '')));
    });
    if (g.cause.why) inFact(section, 'why it matters').textContent = g.cause.why;
    var who = inFact(section, 'who has it');
    inWho(g.flags).forEach(function (line) { add(who, el('span', 'in-who', line)); });
    if (h && pane === 'yours') add(section, h.root);
    if (h) inHandDraw(h);
    return section;
  }

  function inPassNote(t) {
    var note = t.owner && t.owner.note;
    return typeof note === 'string' && note !== '' ? note : 'no note';
  }

  function inPassedRow(t) {
    var li = inRow(t, inKind(t));
    add(li, el('span', 'in-note', inPassNote(t)));
    var pass = inTicketPass(t);
    if (pass) {
      (IN.feedback[pass.ticket] || []).forEach(function (item) {
        if (item.id !== pass.id) add(li, inPassStatus(item.tone, item.text));
      });
      add(li, pass.out);
    }
    return li;
  }

  function inPassedRows(d) {
    return inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'driver'; }).sort(inLongestFirst);
  }

  function inPassed(d) {
    var rows = inPassedRows(d);
    if (!rows.length) return null;
    var section = el('section', 'in-passed');
    var head = add(section, el('div', 'in-head'));
    add(head, el('h2', 'in-pass', 'Passed to the driver by you'));
    var list = add(section, el('ul', 'in-rows'));
    rows.forEach(function (t) { add(list, inPassedRow(t)); });
    return section;
  }

  function inDriverParts(d) {
    var section = inPassed(d);
    var passed = IN.split = section ? el('div', 'in-dr-split') : null;
    if (section) add(passed, section);
    if (!Array.isArray(d.driver_inbox)) {
      var missing = [];
      if (passed) missing.push(passed);
      missing.push(el('p', 'empty', "The snapshot does not publish the driver's flags."));
      return missing;
    }
    var more = ((d.attention || {}).driver || {}).more || 0;
    var causes = inCauses(d);
    if (!passed && !causes.length && !(more > 0)) {
      return d.driver_inbox.length ? [] : [el('p', 'empty', 'Nothing is flagged for the driver.')];
    }
    var parts = [el('p', 'in-dr-lede', 'The driver owns these ' + mcDriverWaiting(d) +
                    '. They are grouped by cause, because one cause usually sits behind several flags.')];
    if (passed) parts.push(passed);
    causes.forEach(function (g) { parts.push(inCause(g, 'driver')); });
    if (more > 0) {
      parts.push(el('p', 'in-dr-more', more + (more === 1 ? ' more flag is' : ' more flags are') +
                    ' not listed in the snapshot.'));
    }
    return parts;
  }

  function inDriver(d) {
    IN.sections.driver = Object.create(null);
    var panel = byId('in-driver');
    if (!panel) return;
    var card = byId('in-card');
    var typing = card && card.contains(document.activeElement) ? document.activeElement : null;
    panel.replaceChildren.apply(panel, inDriverParts(d));
    inCardHome(card);
    if (typing && typing.isConnected) typing.focus();
    inHandPlace();
  }

  function inCardHome(card) {
    var list = byId('in-list');
    if (!card || !list) return;
    var split = IN.tab === 'driver' ? IN.split : null;
    if (split && card.parentNode !== split) split.appendChild(card);
    else if (!split && list.nextSibling !== card) list.parentNode.insertBefore(card, list.nextSibling);
  }

  function inHolds(d, t) {
    if (d.feeder === null || d.feeder === undefined) return null;
    var mine = blRowKeys(t);
    return (d.feeder.items || []).filter(function (item) {
      return (item.blocked_by || []).some(function (entry) { return mine.indexOf(blBlockerKey(entry)) >= 0; });
    });
  }

  function inFacts(t) {
    var facts = [['where it stands', t.state + (t.round > 0 ? ' · round ' + t.round : '')]];
    var holds = inHolds(IN.d, t);
    if (holds) {
      facts.push(['holds up', holds.length ? holds.length + (holds.length === 1 ? ' ticket waits' : ' tickets wait') +
        ' on this one: ' + holds.map(blItemLabel).join(', ') : 'Nothing.']);
    }
    var box = el('div', 'in-facts');
    add(box, el('span', 'lab', 'What you need to know to decide'));
    facts.forEach(function (f) {
      var row = add(box, el('div', 'in-fact'));
      add(row, el('span', 'in-fk', f[0]));
      add(row, el('span', 'in-fv', f[1]));
    });
    return box;
  }

  function inRow(t, kind) {
    var key = threadKey(t);
    var li = el('li', IN.dim[key] ? 'in-row in-dim' : 'in-row');
    li.setAttribute('data-key', key);
    li.setAttribute('tabindex', '0');
    if (key === IN.sel[inPane(t)]) li.setAttribute('aria-current', 'true');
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
    var group = {g: g, head: head, acts: null, runs: ''};
    IN.groups.push(group);
    inGroupRuns(group);
    var rows = add(section, el('ul', 'in-rows'));
    g.rows.forEach(function (t) { add(rows, inRow(t, g.kind)); });
    return section;
  }

  function inGroupRuns(group) {
    var g = group.g;
    var runs = GH.login ? Object.keys(IN_RUNS).filter(function (op) {
      return g.rows.filter(IN_RUNS[op].takes).length >= IN_RUNS[op].least;
    }) : [];
    if (runs.join() === group.runs) return;
    if (group.acts) group.head.removeChild(group.acts);
    group.acts = null;
    group.runs = runs.join();
    if (!runs.length) return;
    group.acts = add(group.head, el('div', 'in-head-acts'));
    runs.forEach(function (op) {
      ghButton(group.acts, IN_RUNS[op].button, function () { inBulkOpen(op, g.kind.heading); }, 'in-bulk-btn')
        .setAttribute('data-run', op);
    });
  }

  function inPane(t) {
    return mcWaitOwner(t) === 'driver' ? 'driver' : 'yours';
  }

  function inPicked() {
    var key = IN.sel[IN.tab];
    return inWaiting(IN.d).filter(function (t) { return threadKey(t) === key && inPane(t) === IN.tab; })[0] || null;
  }

  function inPick(ev) {
    if (ev.type === 'keydown' && ev.key !== 'Enter' && ev.key !== ' ') return;
    var li = ev.target && ev.target.closest ? ev.target.closest('li') : null;
    var key = li && li.getAttribute('data-key');
    if (!key) return;
    if (ev.type === 'keydown') ev.preventDefault();
    inGo(byId('in-driver') && byId('in-driver').contains(li) ? 'driver' : 'yours', key);
  }

  function inGo(pane, key) {
    if (pane === 'yours') {
      if (inBulkBusy(IN.bulk)) return;
      IN.bulk = null;
    }
    inSelect(pane, key);
    inReveal();
  }

  function inStep(by) {
    var keys = inPaneRows(IN.tab).map(threadKey);
    if (!keys.length) return;
    var at = keys.indexOf(IN.sel[IN.tab]);
    var to = at < 0 ? (by > 0 ? 0 : keys.length - 1) : Math.min(Math.max(at + by, 0), keys.length - 1);
    inGo(IN.tab, keys[to]);
  }

  function inSkip() {
    var next = inNext(IN.tab, IN.sel[IN.tab]);
    if (next) inGo(IN.tab, next);
  }

  function inCardPress(selector, n) {
    var node = byId('in-card').querySelectorAll(selector)[n];
    if (node) node.click();
  }

  var IN_KEYS = {
    j: function () { inStep(1); },
    k: function () { inStep(-1); },
    s: inSkip,
    d: function () { inCardPress('.in-pass button', 0); }
  };

  function inKey(ev) {
    var t = ev.target;
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable)) return;
    var digit = /^[1-9]$/.test(ev.key);
    if (!digit && !IN_KEYS[ev.key]) return;
    ev.preventDefault();
    if (ev.repeat && (digit || ev.key === 'd')) return;  /* a held key acts once; only the moves repeat */
    if (digit) inCardPress('button.in-choice, button.in-q-choice, button.in-opt', Number(ev.key) - 1);
    else IN_KEYS[ev.key]();
  }

  function inSelect(pane, key) {
    if (IN.rows[IN.sel[pane]]) IN.rows[IN.sel[pane]].removeAttribute('aria-current');
    IN.sel[pane] = key;
    IN.qa = null;
    if (IN.rows[key]) IN.rows[key].setAttribute('aria-current', 'true');
    inWaiting(IN.d).forEach(function (t) { if (threadKey(t) === key) inHeadDropFailed(t); });
    inCard();
  }

  function inPaneRows(pane) {
    if (pane === 'driver') return inPassedRows(IN.d);
    return [].concat.apply([], inGroups(IN.d, IN.repo, IN.unblocks).map(function (g) { return g.rows; }));
  }

  function inNext(pane, key) {
    var keys = inPaneRows(pane).map(threadKey);
    var at = keys.indexOf(key);
    for (var i = 1; i <= keys.length; i++) {
      var next = keys[(at + i) % keys.length];
      if (!IN.dim[next]) return next;
    }
    return key;
  }

  function inDim(act, on) {
    var acts = IN.dim[act.key] || [];
    var at = acts.indexOf(act);
    if (on === at >= 0) return;
    if (on) acts.push(act);
    else acts.splice(at, 1);
    if (acts.length) IN.dim[act.key] = acts;
    else delete IN.dim[act.key];
    if (IN.rows[act.key]) IN.rows[act.key].classList.toggle('in-dim', acts.length > 0);
    IN.groups.forEach(inGroupRuns);
  }

  function inDimPolled() {
    Object.keys(IN.dim).forEach(function (key) {
      IN.dim[key].filter(function (act) { return act.phase === 'posted'; }).forEach(function (act) { inDim(act, false); });
    });
  }

  function inReveal() {
    if (window.matchMedia && window.matchMedia('(max-width:600px)').matches) byId('in-card').scrollIntoView();
  }

  function inPacketsLoad(d) {
    var epoch = d.generated_at_epoch;
    if (IN.packetsAsked === epoch) return;
    IN.packetsAsked = epoch;
    fetch('inbox.json', {cache: 'no-store', credentials: 'same-origin'}).then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    }).then(function (data) {
      if (IN.packetsAsked !== epoch) return;
      IN.packets = data && data.tickets && typeof data.tickets === 'object' ? data.tickets : Object.create(null);
      if (IN.d) inCardPackets();
    }, function () {
      if (IN.packetsAsked !== epoch) return;
      IN.packets = Object.create(null);
    });
  }

  function inPacket(t) {
    var packet = t.record != null && Object.prototype.hasOwnProperty.call(IN.packets, t.record) ? IN.packets[t.record] : null;
    return packet && packet.wait_key === inWaitKey(t) ? packet : null;
  }

  function inReadyBrief(packet) {
    return packet && packet.brief && packet.brief.status === 'ready' ? packet.brief : null;
  }

  function inRecommended(brief) {
    var rec = brief && brief.recommended;
    return rec && typeof rec === 'object' && rec.kind && rec.id ? rec : null;
  }

  function inActionContext(brief, name) {
    var ctx = brief && brief.action_context;
    if (!ctx || typeof ctx !== 'object') return '';
    var keys = [name, String(name).replace(/-/g, '_')];
    for (var i = 0; i < keys.length; i++) {
      if (Object.prototype.hasOwnProperty.call(ctx, keys[i])) {
        var val = ctx[keys[i]];
        if (typeof val === 'string' && val.trim()) return val;
      }
    }
    return '';
  }

  function inChoiceWords(replyText, note) {
    var extra = String(note || '').trim();
    return extra ? replyText + '\n\n' + extra : replyText;
  }

  var IN_SUBSTANCE = {
    'question': function (s) { return ((s.questions || [])[0] || {}).text; },
    'plan-size': function (s) {
      return s.estimate == null ? null : 'Estimate ' + s.estimate + (s.padded == null ? '' : ', padded ' + s.padded) +
        (s.cap_lines == null ? '' : ' over the cap of ' + s.cap_lines) + '.';
    },
    'stuck': function (s) { return s.stuck_reason; },
    'waiting-external': function (s) { return s.linear_state && 'Linear says ' + s.linear_state + '.'; },
    'awaiting-ok': function (s) { return (s.hold_reasons || []).join('; '); },
    'qa-parked': function (s) {
      return s.head ? 'QA failed on its environment at ' + String(s.head).slice(0, 7) + '.' : null;
    },
  };
  IN_SUBSTANCE['visual-qa-review'] = IN_SUBSTANCE['awaiting-ok'];
  ['repeat-stop', 'unsat', 'capped', 'blocked'].forEach(function (why) {
    IN_SUBSTANCE[why] = function (s) {
      var ids = s.finding_ids || [], qa = s.qa_failed || [];
      var parts = [s.stop, ids.length ? 'findings ' + ids.join(', ') : '', qa.length ? 'QA failed ' + qa.join(', ') : ''];
      return parts.filter(Boolean).join(' · ');
    };
  });

  function inSubstanceSummary(t, packet) {
    var said = IN_SUBSTANCE[packet.why];
    return (said && said(packet.substance || {})) || t.wait.detail || inKind(t).heading;
  }

  function inHistoryChips(h) {
    var ci = h.ci, qa = h.qa, spend = h.spend || {}, blocks = h.blocks || [];
    return [
      h.state,
      h.round == null ? null : 'round ' + h.round + (h.round_cap == null ? '' : '/' + h.round_cap),
      h.hops == null ? null : h.hops + (h.hops === 1 ? ' hop' : ' hops'),
      h.retries == null ? null : h.retries + (h.retries === 1 ? ' retry' : ' retries'),
      ci ? 'CI ' + ci.check + ' ' + (ci.conclusion || ci.status) : null,
      qa ? 'QA ' + (qa.total == null ? qa.result || 'pending' : qa.passed + '/' + qa.total) : null,
      spend.cost_usd == null ? null : '$' + Number(spend.cost_usd).toFixed(2),
      spend.jobs == null ? null : spend.jobs + (spend.jobs === 1 ? ' job' : ' jobs'),
      blocks.length ? 'blocks ' + blocks.length : null,
    ].filter(function (chip) { return chip != null; });
  }

  function inPacketHead(t, packet) {
    var head = el('div', 'in-packet');
    var brief = inReadyBrief(packet);
    if (brief) {
      add(head, el('p', 'in-tldr', brief.tldr));
      add(head, el('p', 'in-decide', brief.decision_prompt));
      add(head, el('p', 'in-why', brief.why_it_matters));
      var rec = inRecommended(brief);
      head.setAttribute('data-recommended', rec ? rec.kind : 'none');
      if (rec) {
        var recBox = add(head, el('p', 'in-rec'));
        recBox.setAttribute('data-rec-kind', rec.kind);
        recBox.setAttribute('data-rec-id', rec.id);
        add(recBox, el('span', 'in-rec-badge', 'Recommended'));
        if (rec.reason) add(recBox, el('span', 'in-rec-reason', rec.reason));
      }
    } else {
      var summary = add(head, el('p', 'in-tldr-plain', inSubstanceSummary(t, packet)));
      add(summary, el('span', 'in-summarizing', 'summarizing…')).setAttribute('role', 'status');
    }
    var strip = add(head, el('ul', 'in-history'));
    strip.setAttribute('aria-label', 'History');
    inHistoryChips(packet.history || {}).forEach(function (chip) { add(strip, el('li', null, chip)); });
    var inspect = inLastRun(t, packet);
    if (inspect) add(add(strip, el('li', 'in-inspect-item')), inspect);
    return head;
  }

  function inLastRun(t, packet) {
    var last = (packet.history || {}).latest_job;
    if (!last || !/^[0-9a-f]{8}$/.test(last.job_id)) return null;
    function ours(row) {
      var job = fullJobId(row.job_parts);
      return !!job && job.indexOf(last.job_id) === 0;
    }
    var row = ((IN.d && IN.d.running) || []).filter(ours)[0];
    if (!row) {
      var rec = RECORDS.tickets && Object.prototype.hasOwnProperty.call(RECORDS.tickets, t.record)
        ? RECORDS.tickets[t.record] : null;
      row = ((rec && rec.visits) || []).reduce(function (jobs, v) { return jobs.concat(v.jobs || []); }, []).filter(ours)[0];
    }
    if (!row) {
      loadRecords(IN.d, null);
      return null;
    }
    var a = link('in-inspect', runPageHref({repo: t.repo, ticket_id: t.ticket_id, job_parts: row.job_parts}));
    a.textContent = 'Open the run';
    return a;
  }

  var IN_DRILL_KEY = 'in-drill-open';

  function inDrillOpenWaits() {
    try {
      var open = JSON.parse(window.localStorage.getItem(IN_DRILL_KEY));
      return open && typeof open === 'object' && !Array.isArray(open) ? open : {};
    } catch (e) { return {}; }
  }

  function inDrillOpen(wait) {
    return Object.prototype.hasOwnProperty.call(inDrillOpenWaits(), wait);
  }

  function inDrillSave(wait, open) {
    var waits = inDrillOpenWaits();
    if (open) waits[wait] = 1; else delete waits[wait];
    try { window.localStorage.setItem(IN_DRILL_KEY, JSON.stringify(waits)); } catch (e) {}
  }

  function inDrillRaw(box, t) {
    if (!inAskId(t)) return add(box, el('p', 'in-ask-note', 'This wait has no GitHub comment to read.'));
    if (!GH.login) return add(box, el('p', 'in-ask-note', 'Sign in with GitHub to read the comment in full.'));
    var res = inAsk(t).res;
    if (!res) return add(box, el('p', 'in-ask-note', 'Reading the comment from GitHub…'));
    if (!res.ok) return add(box, el('p', 'in-ask-note', inFailure(res)));
    add(box, el('pre', 'in-raw', String(res.data.text || '')));
    var quotes = (res.data.parsed || {}).quotes;
    if (!Array.isArray(quotes) || !quotes.length) return;
    var list = add(box, el('ol', 'in-quotes'));
    quotes.forEach(function (q) {
      var item = add(list, el('li'));
      add(item, el('b', 'in-quote-who', String(q.speaker)));
      add(item, el('blockquote', 'in-quote', String(q.text)));
      ghOut(item, q.link, 'in context ↗');
    });
  }

  function inDrillQa(box, packet) {
    var qa = (packet.history || {}).qa;
    var media = (packet.substance || {}).media_count;
    var line = add(box, el('p', 'in-drill-qa'));
    var facts = [qa ? 'QA ' + (qa.result || 'pending') + (qa.total == null ? '' : ' · ' + qa.passed + '/' + qa.total + ' scenarios')
                    : 'No QA run yet'];
    if (typeof media === 'number') facts.push(media + ' evidence media');
    add(line, el('span', null, facts.join(' · ')));
    var evidence = qa && Array.isArray(qa.evidence) && qa.evidence[0] === '/qa/runs/' ? qaHref(qa.evidence.slice(1)) : null;
    if (evidence) add(line, link('in-drill-evidence', evidence)).textContent = 'evidence';
  }

  function inDrill(t, packet) {
    var drill = el('details', 'in-drill');
    add(drill, el('summary', 'in-drill-sum', 'Raw comment, quotes and QA evidence'));
    add(drill, el('span', 'lab', 'The comment'));
    var raw = add(drill, el('div', 'in-drill-raw'));
    add(drill, el('span', 'lab', 'Visual QA'));
    inDrillQa(drill, packet);
    var read = false;
    function readRaw() {
      if (read) return;
      read = true;
      inDrillRaw(raw, t);
    }
    var wait = inNoteKey(threadKey(t), inWaitKey(t));
    if (inDrillOpen(wait)) {
      drill.setAttribute('open', '');
      readRaw();
    }
    drill.addEventListener('toggle', function () {
      var open = drill.hasAttribute('open');
      inDrillSave(wait, open);
      if (open) readRaw();
    });
    return drill;
  }

  function inBriefChoices(t, packet) {
    var brief = inReadyBrief(packet);
    var choices = brief && Array.isArray(brief.choices) ? brief.choices.filter(function (c) {
      return c && typeof c.label === 'string' && c.label && typeof c.reply_text === 'string' && c.reply_text;
    }) : [];
    if (!choices.length) return null;
    var rec = inRecommended(brief);
    var canAnswer = GH.login && (t.actions || []).indexOf('answer') >= 0;
    var waitKey = inNoteKey(threadKey(t), inWaitKey(t));
    var locked = canAnswer && inActOn(threadKey(t), 'answer', ['held', 'sending']);
    var box = el('div', 'in-choices');
    add(box, el('span', 'lab', 'Suggested replies'));
    var list = add(box, el('div', 'in-choice-list'));
    choices.forEach(function (choice, i) {
      var tile = add(list, el(canAnswer ? 'button' : 'div', 'in-choice'));
      tile.setAttribute('data-choice', String(i));
      tile.setAttribute('data-choice-label', choice.label);
      if (canAnswer) {
        tile.setAttribute('type', 'button');
        tile.disabled = locked;
        tile.addEventListener('click', function () {
          if (locked) return;
          var note = IN.notes[waitKey];
          inQueue(t, 'answer', inChoiceWords(choice.reply_text, note ? note.text.value : ''));
        });
      }
      var isRec = !!(rec && rec.kind === 'choice' && rec.id === choice.label);
      if (isRec) tile.setAttribute('data-recommended', 'true');
      var head = add(tile, el('span', 'in-choice-head'));
      add(head, el('b', 'in-choice-label', choice.label));
      if (isRec) add(head, el('span', 'in-rec-badge', 'Recommended'));
      if (typeof choice.detail === 'string' && choice.detail.trim()) {
        add(tile, el('span', 'in-choice-detail', choice.detail));
      }
      var reply = add(tile, el('span', 'in-choice-reply'));
      add(reply, el('span', 'in-choice-reply-lab', 'Posts: '));
      add(reply, el('code', 'in-choice-preview', choice.reply_text));
    });
    return box;
  }

  function inAskId(t) {
    var id = (t.wait || {}).comment_id;
    return IN_LINEAR_ID.test(id) ? null : id;
  }

  function inAsk(t) {
    var id = inAskId(t);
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
      if (IN.sel[IN.tab] === threadKey(t)) inCard();
    });
    return entry;
  }

  function inSignedOut(res) {
    return res.status === 401 || (res.status === 403 && res.data.error === 'csrf') || inGithubRefused(res);
  }

  /* GitHub refused the token twice. The dashboard session goes on: only what needs GitHub waits for a new sign-in. */
  function inGithubRefused(res) { return res.data.github_status === 401 && res.data.retry !== true; }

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

  function inAnswerWords(questions, picks, note) {
    var blocks = [];
    questions.forEach(function (q, i) {
      if (typeof picks[i] === 'string') {
        blocks.push('**Question**\n' + q.text + '\n\n**Answer**\n' + picks[i]);
      }
    });
    var extra = String(note || '').trim();
    return blocks.join('\n\n') + (extra ? '\n\n' + extra : '');
  }

  function inQuestionOpts(q) {
    var opts = (q.options || []).slice();
    if (q.default && opts.indexOf(q.default) < 0) opts.push(q.default);
    return opts;
  }

  function inAskQuestions(box, questions, t) {
    var canAnswer = GH.login && t && (t.actions || []).indexOf('answer') >= 0;
    var single = questions.length === 1;
    var waitKey = canAnswer ? inNoteKey(threadKey(t), inWaitKey(t)) : '';
    var active = canAnswer ? inActFor(threadKey(t), 'answer', ['held', 'sending']) : null;
    var locked = !!active;
    var picks = active ? (active.picks || Object.create(null)) : (canAnswer && IN.picks[waitKey] || Object.create(null));
    function queuePicks(chosen) {
      var note = IN.notes[waitKey];
      inQueue(t, 'answer', inAnswerWords(questions, chosen, note ? note.text.value : ''), chosen);
    }
    var list = add(box, el('ol', 'in-qs'));
    var anyChoice = false;
    var anyDefault = false;
    questions.forEach(function (q, i) {
      var item = add(list, el('li'));
      add(item, el('p', 'in-ask-text', q.text));
      if (q.default) anyDefault = true;
      var opts = canAnswer ? inQuestionOpts(q) : q.options || [];
      if (opts.length && !canAnswer) {
        var plain = add(item, el('ul', 'in-q-opts'));
        opts.forEach(function (choice) { add(plain, el('li', null, choice)); });
      } else if (opts.length) {
        anyChoice = true;
        var choices = add(item, el('ul', 'in-q-opts in-q-choices'));
        opts.forEach(function (choice) {
          var li = add(choices, el('li'));
          var btn = add(li, el('button', 'in-q-choice', choice));
          btn.setAttribute('type', 'button');
          btn.setAttribute('data-q', String(i));
          if (q.default && choice === q.default) {
            btn.setAttribute('data-default', '');
            add(li, el('span', 'in-q-def', ' (default)'));
          }
          if (!single) btn.setAttribute('aria-pressed', picks[i] === choice ? 'true' : 'false');
          btn.disabled = locked;
          btn.addEventListener('click', function () {
            if (locked) return;
            if (single) {
              var picked = Object.create(null);
              picked[0] = choice;
              return queuePicks(picked);
            }
            var cur = IN.picks[waitKey] || (IN.picks[waitKey] = Object.create(null));
            cur[i] = choice;
            inCard();
          });
        });
      }
      if (q.default) add(item, el('p', 'in-q-default', 'Default: ' + q.default));
    });
    if (!canAnswer || single || !anyChoice) return list;
    var pickedCount = questions.filter(function (q, i) { return typeof picks[i] === 'string'; }).length;
    var acts = add(box, el('div', 'in-q-acts'));
    var post = ghButton(acts, 'Post answers', function () {
      if (!locked && pickedCount) queuePicks(picks);
    }, 'in-act-send');
    post.disabled = locked || !pickedCount;
    if (anyDefault) {
      var defaults = ghButton(acts, 'Accept all defaults', function () {
        if (locked) return;
        var cur = IN.picks[waitKey] || (IN.picks[waitKey] = Object.create(null));
        questions.forEach(function (q, i) {
          if (q.default && typeof cur[i] !== 'string') cur[i] = q.default;
        });
        if (questions.every(function (q, i) { return typeof cur[i] === 'string'; })) queuePicks(cur);
        else inCard();
      }, 'in-q-defaults');
      defaults.disabled = locked;
    }
    return list;
  }

  function inAskText(box, data, fallback, t) {
    var parsed = data.parsed || {};
    if (parsed.kind === 'stop') return add(box, el('p', 'in-ask-text', parsed.opening));
    if (parsed.kind === 'questions' && parsed.questions && parsed.questions.length) {
      return inAskQuestions(box, parsed.questions, t);
    }
    return add(box, el('p', 'in-ask-text', inFirstLine(data.text) || fallback));
  }

  function inAskBox(t, entry, packet) {
    var box = el('div', 'in-ask');
    var top = add(box, el('div', 'in-ask-top'));
    add(top, el('span', 'lab', 'The ask'));
    var res = entry && entry.res;
    var fallback = t.wait.detail || inKind(t).heading;
    if (packet) {
      var questions = (packet.substance || {}).questions || [];
      if (questions.length) inAskQuestions(box, questions, t);
      else add(box, el('p', 'in-ask-text', fallback));
      if (!GH.login && GH.on) {
        add(box, el('p', 'in-ask-note', 'Sign in with GitHub to act on this row.'));
        ghAuth(add(box, el('div', 'in-auth')));
      }
      return box;
    }
    if (res && res.ok) {
      add(top, el('span', 'in-asker', String(res.data.author || 'GitHub') + ' asks'));
      inAskText(box, res.data, fallback, t);
      return box;
    }
    add(box, el('p', 'in-ask-text', fallback));
    var id = inAskId(t);
    if (!GH.login && GH.on) {
      add(box, el('p', 'in-ask-note', id ? 'Sign in with GitHub to read the ask word for word.'
                                         : 'Sign in with GitHub to act on this row.'));
      ghAuth(add(box, el('div', 'in-auth')));
    } else if (!id) return box;
    else if (!GH.login) add(box, el('p', 'in-ask-note', 'The ask is a comment on GitHub that this dashboard cannot read.'));
    else {
      add(box, el('p', 'in-ask-note', res ? inFailure(res) : 'Reading the ask from GitHub…'));
      if (res && res.status === 403) ghAuth(add(box, el('div', 'in-auth')));
    }
    return box;
  }

  function inPassKey(t) {
    return inNoteKey(threadKey(t), inWaitKey(t));
  }

  function inPassOpen(p) {
    return p.phase === 'sending' || p.phase === 'queued' || (p.phase === 'done' && !!p.row);
  }

  function inPassAwaiting(p) {
    return p.phase === 'sending' || p.phase === 'queued' ||
      (p.phase === 'done' && p.row && p.row.result === 'pending');
  }

  function inPassRemember(p) {
    if (p.phase !== 'done' || !p.id || !p.row || p.row.result !== 'refused') return;
    var text = mcRowText(p.row);
    var list = IN.feedback[p.ticket] || (IN.feedback[p.ticket] = []);
    for (var i = 0; i < list.length; i++) if (list[i].id === p.id) return;
    list.push({id: p.id, tone: text[0], text: text[1]});
  }

  function inPassStatus(tone, text) {
    var node = el('p', tone ? 'in-pass-out ' + tone : 'in-pass-out', text);
    node.setAttribute('role', 'status');
    return node;
  }

  function inPassHistory(p) {
    (p.past || []).forEach(function (node) {
      if (node.parentNode) node.parentNode.removeChild(node);
    });
    var list = IN.feedback[p.ticket] || [];
    p.past = [];
    list.forEach(function (item) {
      if (item.id === p.id) return;
      var node = inPassStatus(item.tone, item.text);
      p.past.push(node);
      p.root.appendChild(node);
    });
  }

  function inPassRetain(d) {
    var live = Object.create(null);
    inApproverWaits(d).forEach(function (t) { live[inPassKey(t)] = true; });
    var driver = Object.create(null);
    inWaiting(d).forEach(function (t) {
      if (mcWaitOwner(t) === 'driver') driver[threadKey(t)] = true;
    });
    Object.keys(IN.passes).forEach(function (key) {
      var p = IN.passes[key];
      if (live[key]) {
        if (p.withDriver && !inPassAwaiting(p)) {
          inPassRemember(p);
          delete IN.passes[key];
        }
        return;
      }
      if (driver[p.ticket] && inPassOpen(p)) {
        p.withDriver = true;
        return;
      }
      if (inPassAwaiting(p)) return;
      inPassRemember(p);
      delete IN.passes[key];
    });
  }

  function inTicketPass(t) {
    var ticket = threadKey(t);
    var found = null;
    Object.keys(IN.passes).forEach(function (key) {
      var p = IN.passes[key];
      if (p.ticket === ticket && p.out.textContent) found = p;
    });
    return found;
  }

  function inPassLocked(p) {
    var result = p.row && p.row.result;
    return p.phase === 'sending' || p.phase === 'queued' ||
      (p.phase === 'done' && (result === 'applied' || result === 'pending'));
  }

  function inPassShow(p, tone, text) {
    p.out.className = tone ? 'in-pass-out ' + tone : 'in-pass-out';
    p.out.textContent = text;
  }

  function inPassDraw(p) {
    inPassHistory(p);
    var locked = inPassLocked(p);
    p.button.disabled = locked;
    if (locked) p.button.setAttribute('disabled', '');
    else p.button.removeAttribute('disabled');
  }

  function inPassBody(ticket, note) {
    var wait = ticket.wait || {};
    return {target: 'owner', op: 'pass', repo: ticket.repo, ticket_id: ticket.ticket_id, subject: 'wait',
            expect: {state: ticket.state, why: wait.why, comment_id: wait.comment_id == null ? null : wait.comment_id},
            note: note};
  }

  function inPassTook(d) {
    var rows = (d && d.settings && d.settings.results) || [];
    Object.keys(IN.passes).forEach(function (key) {
      var p = IN.passes[key];
      var open = p.phase === 'done' && p.row && (p.row.result === 'pending' || p.row.guessed);
      if ((p.phase !== 'queued' && !open) || !p.id) return;
      var row = inRowOf(rows, p.id) || inPassGuess(p.id, p.mark, d);
      if (!row || (row.guessed && p.row && p.row.guessed)) return;
      p.phase = 'done';
      p.row = row;
      var text = mcRowText(row);
      inPassShow(p, text[0], text[1]);
      inPassRemember(p);
    });
  }

  function inPassSend(p, key) {
    if (inPassLocked(p)) return;
    var ticket = inApproverWaits(IN.d).filter(function (t) { return inPassKey(t) === key; })[0];
    if (!ticket || !GH.login) return;
    var bar = IN.notes[key];
    var note = bar ? bar.text.value : '';
    var size = Array.from(note).length;
    if (size > IN_NOTE_LIMIT) {
      return inPassShow(p, 'bad', 'Your note is ' + size + ' characters; the limit is ' + IN_NOTE_LIMIT +
        '. Shorten it, then send again. Nothing was posted.');
    }
    var seq = p.seq + 1;
    p.seq = seq;
    p.phase = 'sending';
    p.id = null;
    p.row = null;
    p.mark = inLogEnd();
    inPassShow(p, '', '');
    inPassDraw(p);
    ghPost('/api/settings', inPassBody(ticket, note), true).then(function (res) {
      if (p.seq !== seq || IN.passes[key] !== p) return;
      var id = res.data && res.data.id;
      if (res.status === 202 && typeof id === 'string' && id) {
        p.phase = 'queued';
        p.id = id;
        if (bar && bar.text.value === note) bar.text.value = '';
        inPassShow(p, 'ok', IN_QUEUED);
        if (latest) inPassTook(latest);
      } else {
        p.phase = 'error';
        inPassShow(p, 'bad', 'error: ' + res.error);
      }
      inPassDraw(p);
      if (IN.sel[IN.tab] === p.ticket) inCard();
      if (!p.out.isConnected) inDriver(IN.d);
    });
  }

  function inPass(t) {
    var key = inPassKey(t);
    if (IN.passes[key]) return IN.passes[key];
    var p = IN.passes[key] = {phase: null, id: null, mark: null, row: null, seq: 0, ticket: threadKey(t)};
    p.root = el('div', 'in-pass');
    p.button = ghButton(p.root, 'Let the driver decide', function () { inPassSend(p, key); }, 'in-act-send');
    p.out = add(p.root, el('p', 'in-pass-out'));
    p.out.setAttribute('role', 'status');
    return p;
  }

  function inNoteKey(key, waitKey) {
    return key + '|' + waitKey;
  }

  function inNote(t) {
    var key = inNoteKey(threadKey(t), inWaitKey(t));
    if (IN.notes[key]) return IN.notes[key];
    var root = el('label', 'in-note-bar');
    var lab = add(root, el('span', 'in-note-lab', 'Optional note'));
    var text = add(root, el('input'));
    text.value = '';
    text.setAttribute('type', 'text');
    text.setAttribute('data-note', 'bar');
    text.setAttribute('placeholder', 'Add a note for the next click');
    return IN.notes[key] = {root: root, lab: lab, text: text};
  }

  function inNoteAsk(note, ask) {
    note.lab.textContent = ask || 'Optional note';
    note.text.setAttribute('placeholder', ask || 'Add a note for the next click');
  }

  function inOption(t, name) { return IN_OPTIONS[name + ' ' + t.wait.why] || IN_OPTIONS[name] || null; }

  function inApplyOptTile(info, brief, rec) {
    var isRec = !!(rec && rec.kind === 'action' && rec.id === info.name);
    info.does.textContent = inActionContext(brief, info.name) || info.baseDoes;
    if (isRec) {
      info.tile.setAttribute('data-recommended', 'true');
      if (!info.badge) info.badge = add(info.tile, el('span', 'in-rec-badge', 'Recommended'));
    } else {
      info.tile.removeAttribute('data-recommended');
      if (info.badge) {
        if (info.badge.parentNode) info.badge.parentNode.removeChild(info.badge);
        info.badge = null;
      }
    }
  }

  function inOptions(t, entry, packet, optTiles) {
    var brief = inReadyBrief(packet);
    var rec = inRecommended(brief);
    var parsed = entry && entry.res && entry.res.ok ? entry.res.data.parsed || {} : {};
    var said = Object.create(null);
    (parsed.kind === 'stop' ? parsed.options || [] : []).forEach(function (o) {
      said[String(o.name).toLowerCase()] = String(o.consequence);
    });
    var tiles = (t.actions || []).map(function (name) {
      var option = inOption(t, name);
      if (!option) return null;
      var tile = el(GH.login ? 'button' : 'div', 'in-opt');
      if (GH.login) {
        var locked = (inHeadBound(name) && !inHeadSha(t, name)) || inActOn(threadKey(t), name, ['sending']);
        tile.setAttribute('type', 'button');
        tile.setAttribute('data-act', name);
        tile.disabled = locked;
        tile.addEventListener('click', function () {
          if (!locked) inQueue(t, name);
        });
      }
      add(tile, el('b', 'in-opt-name', option.label));
      var baseDoes = said[option.label.toLowerCase()] || option.consequence;
      var does = add(tile, el('span', 'in-opt-does', baseDoes));
      var info = {name: name, tile: tile, does: does, baseDoes: baseDoes, badge: null};
      inApplyOptTile(info, brief, rec);
      if (optTiles) optTiles.push(info);
      return tile;
    }).filter(Boolean);
    if (!tiles.length) return null;
    var wrap = el('div', 'in-options');
    add(wrap, el('span', 'lab', 'Your options, and what each one does'));
    var row = add(wrap, el('div', 'in-opts'));
    row.replaceChildren.apply(row, tiles);
    if (GH.login) add(wrap, inNote(t).root);
    if (GH.login && mcWaitOwner(t) === 'approver') {
      var pass = inPass(t);
      inPassDraw(pass);
      add(wrap, pass.root);
    }
    return wrap;
  }

  function inWaitKey(t) {
    var wait = t.wait || {};
    return [t.state, wait.why, wait.comment_id || '', wait.detail || ''].join('|');
  }

  function inHeadBound(action) { return IN_HEAD.indexOf(action) >= 0; }

  function inNeedsWords(action) { return IN_WORDS.indexOf(action) >= 0; }

  function inPr(t) {
    var refs = ghRefs(t);
    return refs && refs.pr || '';
  }

  function inHeadKey(t) {
    return [threadKey(t), inWaitKey(t), inPr(t)].join('|');
  }

  /* The commit the factory wrote this ask for; '' when it recorded none. */
  function inAskedHead(t) {
    var head = t && Array.isArray(t.asked_head_parts) ? t.asked_head_parts.join('') : '';
    return SHA.test(head) ? head : '';
  }

  /* `base` is the commit the ask was recorded for, or the one last on show when the ask was renewed for another. */
  function inHeadSlot(t, old) {
    var asked = inAskedHead(t), base = old && old.head && !inHeadMoved(old) ? old.head : old && old.base;
    return {phase: 'reading', head: null, sentence: '', asked: asked, base: base || asked, seen: null};
  }

  function inHeadMoved(slot) {
    return !!(slot.base && slot.head && slot.head !== slot.base && slot.head !== slot.seen);
  }

  /* The factory takes a waiver only for the commit QA was parked on (lib/dispatch/qa.py waive), so no step brings it back. */
  function inWaiveOff(t, slot) {
    var parked = slot.asked || slot.base;
    return !!(parked && slot.head && slot.head !== parked) && (t.actions || []).indexOf('waive-qa') >= 0;
  }

  function inHeadSha(t, name) {
    var slot = IN.heads[inHeadKey(t)];
    if (!slot || slot.phase !== 'read' || !SHA.test(slot.head) || inHeadMoved(slot)) return null;
    return name === 'waive-qa' && inWaiveOff(t, slot) ? null : slot.head;
  }

  function inHeadAdopt(t, head) {
    var old = IN.heads[inHeadKey(t)], slot = IN.heads[inHeadKey(t)] = inHeadSlot(t);
    slot.phase = 'read';
    slot.head = head;
    if (old && old.base) slot.base = old.base;
  }

  /* Names the commit an answer is for. After a move the answers stay off until the reader takes the new commit. */
  function inHeadSay(box, t, slot, redraw) {
    var head = slot.head, refs = ghRefs(t), now = (head === slot.ran ? 'the QA run checked ' : 'the PR is now at ') + head.slice(0, 7);
    if (inWaiveOff(t, slot)) {
      add(box, document.createTextNode('Waive QA is off: a waiver counts only for commit ' +
        (slot.asked || slot.base).slice(0, 7) + ', which QA was parked on, and ' + now + '. '));
      if (!t.actions.some(function (name) { return name !== 'waive-qa' && inHeadBound(name); })) return box;
    }
    if (!inHeadMoved(slot)) {
      add(box, document.createTextNode('Your answer is for commit ' + head.slice(0, 7) + '.'));
      return box;
    }
    add(box, document.createTextNode((head === slot.ran ? 'This' : 'The PR moved on: this') + ' ask was about commit ' +
      slot.base.slice(0, 7) + ', and ' + now + '. Read what changed before you answer. '));
    if (refs) ghOut(box, GH_WEB + refs.repo + '/compare/' + slot.base + '...' + head, 'what changed ↗');
    add(box, document.createTextNode(' '));
    ghButton(box, 'Answer for ' + head.slice(0, 7), function () {
      slot.seen = head;
      redraw();
    }, 'in-head-take');
    return box;
  }

  function inHeadDropFailed(t) {
    var key = inHeadKey(t);
    if (IN.heads[key] && IN.heads[key].phase === 'failed') delete IN.heads[key];
  }

  function inHeadRead(t) {
    if (!(t.actions || []).some(inHeadBound)) return null;
    var key = inHeadKey(t);
    var slot = IN.heads[key];
    if (!GH.login) return slot && slot.phase === 'ended' ? slot : null;
    if (slot && slot.phase !== 'ended' && (slot.phase !== 'read' || slot.asked === inAskedHead(t))) return slot;
    slot = IN.heads[key] = inHeadSlot(t, slot);
    var refs = ghRefs(t);
    if (!refs || !refs.pr) {
      slot.phase = 'read';
      slot.sentence = 'This ticket has no PR, so there is no head to act on.';
      return slot;
    }
    ghPost('/api/head', {repo: refs.repo, pr: Number(refs.pr)}, true).then(function (res) {
      if (IN.heads[key] !== slot) return;
      var head = String(res.data.head || '');
      if (res.ok && SHA.test(head)) {
        slot.phase = 'read';
        slot.head = head;
      } else if (inSignedOut(res)) {
        slot.phase = 'ended';
        slot.sentence = IN_ENDED;
        ghSet(false, {});
      } else {
        slot.phase = 'failed';
        slot.sentence = 'The dashboard could not read the PR head. Pick this row again to retry.';
      }
      if (IN.sel[IN.tab] === threadKey(t)) inCard();
    });
    return slot;
  }

  function inActBody(t, action, words) {
    var body = {repo: t.repo, ticket_id: t.ticket_id, action: action, expect_state: t.state, expect_why: t.wait.why};
    if (words && words.trim()) body.words = words;
    if (action === 'answer' || IN_STOP.indexOf(action) >= 0) body.expect_comment_id = t.wait.comment_id;
    if (inHeadBound(action)) body.head = inHeadSha(t, action);
    return body;
  }

  function inOutcome(res, t) {
    var head = String(res.data.head || '');
    if (res.ok) return {kind: 'posted', sentence: IN_POSTED, url: res.data.url};
    if (res.error === 'head-changed' && SHA.test(head)) {
      inHeadAdopt(t, head);
      return {kind: 'moved', sentence: 'The PR head moved to ' + head.slice(0, 7) + '. ' +
        (inWaiveOff(t, IN.heads[inHeadKey(t)]) ? 'A waiver counts only for the commit QA was parked on. Nothing was posted.'
          : 'Check it, then send again to act on the new head.')};
    }
    if (IN_RELOAD[res.error]) {
      inDropAsks(threadKey(t));
      poll();
      return {kind: 'reload', sentence: IN_RELOAD[res.error]};
    }
    if (inSignedOut(res)) return {kind: 'ended', sentence: IN_ENDED};
    var refs = ghRefs(t), url = refs ? GH_WEB + refs.repo + '/issues/' + (refs.pr || refs.issue) : '';
    if (res.error === 'wrong-author') return {kind: 'ended', sentence: IN_NOT_YOU, url: url};
    if (inUnsure(res)) return {kind: 'refused', sentence: IN_UNSURE, url: url};
    return {kind: 'refused', sentence: inRefusal(res) + ' Nothing was posted.'};
  }

  /* `sent: false`, a 4xx from GitHub, or a refusal the dashboard makes before it posts proves that nothing was posted. */
  function inUnsure(res) {
    if (res.data.sent === false) return false;
    var code = res.data.github_status;
    if (res.error === 'github') return typeof code !== 'number' || code < 400 || code >= 500;
    return res.status === 0 || res.error === 'session-store' || (res.status >= 500 && !res.data.error);
  }

  function inQueue(t, name, words, picks) {
    var key = threadKey(t);
    var waitKey = inWaitKey(t);
    var note = IN.notes[inNoteKey(key, waitKey)];
    var rawNote = note ? note.text.value : '';
    var hasWords = typeof words === 'string' && !!words.trim();
    if (!hasWords && inNeedsWords(name) && !rawNote.trim()) {
      if (note) {
        inNoteAsk(note, inOption(t, name).ask);
        note.text.focus();
      }
      return;
    }
    if (inActOn(key, name, ['held', 'sending'])) return;
    var card = byId('in-card');
    var focused = !!card && card.contains(document.activeElement);
    IN.acts.filter(function (a) { return a.phase === 'held'; }).forEach(inActFire);
    var snap = null;
    if (picks) {
      snap = Object.create(null);
      Object.keys(picks).forEach(function (k) { snap[k] = picks[k]; });
    }
    var act = {phase: 'held', t: t, key: key, pane: inPane(t), waitKey: waitKey, pr: inPr(t), action: name,
               label: hasWords && name === 'answer' ? 'Answer' : inOption(t, name).label, picks: snap,
               note: rawNote, body: inActBody(t, name, hasWords ? words : rawNote), sentence: '', url: '', moving: false};
    if (note) {
      note.text.value = '';
      inNoteAsk(note, null);
    }
    IN.acts.push(act);
    act.timer = setTimeout(function () { inActFire(act); }, IN_UNDO_MS);
    inDim(act, true);
    var next = inNext(act.pane, key);
    inSelect(act.pane, next);
    if (focused && IN.rows[next]) IN.rows[next].focus();
    inToastDraw();
  }

  function inActFor(key, name, phases) {
    for (var i = 0; i < IN.acts.length; i++) {
      var a = IN.acts[i];
      if (a.key === key && a.action === name && phases.indexOf(a.phase) >= 0) return a;
    }
    return null;
  }

  function inActOn(key, name, phases) {
    return !!inActFor(key, name, phases);
  }

  function inActDrop(act) {
    clearTimeout(act.timer);
    var held = act.phase === 'held';
    if (held) {
      act.phase = 'dropped';
      inDim(act, false);
      inNoteRestore(act);
    }
    var at = IN.acts.indexOf(act);
    if (at < 0) return;
    IN.acts.splice(at, 1);
    inToastDraw();
    if (held && IN.sel[IN.tab] === act.key) inCard();
  }

  function inActPane(act) {
    var live = inWaiting(IN.d).filter(function (t) { return threadKey(t) === act.key; })[0];
    return live ? inPane(live) : act.pane;
  }

  function inNoteRestore(act) {
    if (!act.note || !act.note.trim()) return;
    var note = IN.notes[inNoteKey(act.key, act.waitKey)];
    if (note && !note.text.value.trim()) note.text.value = act.note;
  }

  function inUndo(act) {
    inActDrop(act);
    inSelect(inActPane(act), act.key);
  }

  function inCanOpen(act) {
    return !(inActPane(act) === 'yours' && inBulkBusy(IN.bulk));
  }

  function inOpenAct(act) {
    if (!inCanOpen(act)) return;
    var pane = inActPane(act);
    if (pane === 'yours') {
      IN.bulk = null;
      if (inPaneRows(pane).map(threadKey).indexOf(act.key) < 0) {
        IN.repo = '';
        IN.unblocks = false;
        inList(IN.d);
      }
    }
    inShowTab(pane);
    inSelect(pane, act.key);
    if (IN.rows[act.key]) IN.rows[act.key].focus();
  }

  function inActFire(act) {
    if (act.phase !== 'held') return;
    clearTimeout(act.timer);
    act.phase = 'sending';
    inToastDraw();
    inCard();
    ghPost('/api/act', act.body, true).then(function (res) { inActDone(act, res); });
  }

  function inActDone(act, res) {
    var outcome = inOutcome(res, act.t);
    act.phase = outcome.kind;
    act.sentence = outcome.sentence;
    act.url = outcome.url || '';
    act.moving = outcome.kind === 'reload';
    if (outcome.kind !== 'posted') {
      inDim(act, false);
      inNoteRestore(act);
    } else if (act.action === 'answer' && !act.picks) {
      delete IN.picks[inNoteKey(act.key, act.waitKey)];
    }
    if (outcome.kind === 'ended') {
      IN.acts.filter(function (a) { return a.phase === 'held'; }).forEach(inActDrop);
      ghSet(false, {});
    }
    inToastDraw();
    inCard();
  }

  function inToastDraw() {
    var host = byId('in-toast');
    if (!host) return;
    host.hidden = !IN.acts.length;
    Array.prototype.slice.call(host.children).forEach(function (node) {
      if (!IN.acts.some(function (act) { return act.node === node; })) host.removeChild(node);
    });
    IN.acts.forEach(function (act) {
      if (act.drawn !== act.phase || act.node.parentNode !== host) {
        var node = inToastItem(act);
        if (act.node && act.node.parentNode === host) {
          host.insertBefore(node, act.node);
          host.removeChild(act.node);
        } else host.appendChild(node);
        act.node = node;
        act.drawn = act.phase;
        act.signin = null;
      }
      if (act.auth) inToastAuth(act);
    });
  }

  function inToastAuth(act) {
    var signin = JSON.stringify([GH.login, GH.flow, GH.note]);
    if (act.signin === signin) return;
    act.signin = signin;
    ghAuth(act.auth);
  }

  function inToastItem(act) {
    var item = el('div', 'in-toast-item');
    var what = act.label + ' on ' + ticketOf(act.t);
    var text = add(item, el('p', 'in-toast-text'));
    var row = add(item, el('div', 'in-toast-acts'));
    if (act.phase === 'held') {
      text.textContent = what + ' sends in ' + IN_UNDO_MS / 1000 + ' seconds.';
      ghButton(row, 'Undo', function () { inUndo(act); }, 'in-toast-undo');
      ghButton(row, 'Send now', function () { inActFire(act); }, 'in-act-send');
      return item;
    }
    if (act.phase === 'sending') {
      text.textContent = 'Sending ' + what + '…';
      return item;
    }
    text.textContent = what + '. ' + act.sentence + ' ';
    ghOut(text, act.url, act.phase === 'posted' ? 'the comment ↗' : 'see it on GitHub ↗');
    act.auth = act.phase === 'ended' ? add(item, el('div', 'in-auth')) : null;
    act.open = act.phase === 'refused' || act.phase === 'moved'
      ? ghButton(row, 'Open', function () { inOpenAct(act); }, 'in-toast-undo') : null;
    if (act.open) act.open.disabled = !inCanOpen(act);
    ghButton(row, 'Dismiss', function () { inActDrop(act); }, 'in-toast-undo');
    return item;
  }

  function inToastSync(d) {
    IN.acts.slice().forEach(function (act) { inActSync(act, d); });
    inToastDraw();
  }

  function inActSync(act, d) {
    if (act.phase === 'sending') return;
    if (act.phase === 'ended') {
      if (GH.login) inActDrop(act);
      return;
    }
    var live = inWaiting(d).filter(function (t) { return threadKey(t) === act.key; })[0] || null;
    if (act.phase === 'held') {
      var stale = !GH.login || !live || inWaitKey(live) !== act.waitKey || (live.actions || []).indexOf(act.action) < 0 ||
        (inHeadBound(act.action) && inPr(live) !== act.pr);
      if (stale) inActDrop(act);
      return;
    }
    if (act.moving) {
      act.moving = false;
      if (live) act.waitKey = inWaitKey(live);
    } else if (!live || inWaitKey(live) !== act.waitKey) inActDrop(act);
  }

  function inDropAsks(rowKey) {
    Object.keys(IN.asks).forEach(function (key) { if (key.indexOf(rowKey + '|') === 0) delete IN.asks[key]; });
  }

  function inRefusal(res) {
    var code = res.data.github_status;
    if (res.error !== 'github' || typeof code !== 'number') return IN_REFUSED[res.error] || 'The server refused the action.';
    var unread = res.data.sent === false;
    return (unread ? 'The dashboard could not read this from GitHub' : 'GitHub refused the comment') +
      (unread && !code ? '.' : ' (HTTP ' + code + ').') + (typeof res.data.hint === 'string' ? ' ' + res.data.hint + '.' : '');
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
    add(head, el('span', 'in-chip ' + inKind(t).tone, IN_CHIPS[t.wait.why]));
    var refs = ghRefs(t);
    if (refs && refs.pr) ghOut(head, GH_WEB + refs.repo + '/pull/' + refs.pr, 'PR #' + refs.pr + ' ↗');
    add(head, link('in-story', ticketPageHref(t))).textContent = 'full story →';
    var waited = add(head, el('span', 'in-waited', 'waited '));
    add(waited, el('b', null, known(t.state_age_seconds) ? dur(t.state_age_seconds) : 'unknown'));
    ghButton(head, 'Skip', inSkip, 'in-skip');
    return head;
  }

  function inQaCard(t) {
    var qa = t.visual_qa;
    if (t.wait.why !== 'visual-qa-review' || !qa) return null;
    var href = qaHref(qa.run);
    if (!href) return null;
    var id = qa.run.join('');
    var record = liveRecord(IN.d, t, RECORDS.tickets, RECORDS.epoch);
    var run = record && tkRun(record, id);
    var box = el('div', 'in-qa'), top = add(box, el('div', 'qa-top'));
    add(top, el('span', 'chip qa-verdict ' + (QA_VERDICTS[qa.result] || 'muted'), qa.result || 'QA'));
    var counted = run && known(run.passed) && known(run.total);
    if (counted) add(top, el('span', 'qa-count', run.passed + ' of ' + run.total + ' verified'));
    else loadRecords(IN.d, t.record);
    if (GH.qaDetail && GH.login) {
      href = ticketPageHref(t) + '&qa=' + id;
      var read = inQaRead(t, id);
      if (read.detail) add(top, el('span', 'in-qa-head', 'head ' + read.detail.head_sha_short));
      inQaBody(box, read, counted ? run.total - run.passed : 1);
    }
    add(box, link(null, href)).textContent = 'Open the QA run';
    return box;
  }

  function inQaRead(t, id) {
    var key = threadKey(t);
    if (IN.qa && IN.qa.key === key && IN.qa.run === id) return IN.qa;
    var read = IN.qa = {key: key, run: id, status: 'loading', detail: null};
    ghGet('/api/qa/runs/' + id).then(function (res) {
      if (IN.qa !== read) return;
      read.status = res.status === 200 ? 'ok' : 'error';
      read.detail = res.status === 200 ? res.data : null;
      inCard();
    });
    return read;
  }

  function inQaShot(s) {
    var shot = (s.files || []).filter(function (f) {
      return f.exists && qpName(f) === QP_SCREENSHOT && f.lane_no === s.asked_lane_no;
    })[0];
    return shot ? qpUrl(shot.url) : null;
  }

  function inQaBody(box, read, open) {
    if (read.status === 'loading') {
      add(box, el('p', 'qa-says in-qa-bar'));
      var bars = add(box, el('div', 'in-qa-blocks'));
      for (var i = 0; i < Math.min(IN_QA_BLOCKS, open); i++) {
        var bar = add(bars, el('div', 'in-qa-block'));
        add(bar, el('div', 'in-qa-frame in-qa-bar'));
        add(bar, el('div', 'in-qa-text'));
      }
      return;
    }
    if (read.status === 'error') {
      add(box, el('p', 'in-qa-note', "Could not load this run's detail."));
      return;
    }
    add(box, qaSentence(read.detail));
    var rows = read.detail.scenarios || [];
    var shown = qaWith(rows, 'failed').concat(qaWith(rows, 'needs-human'));
    if (!shown.length) return;
    var blocks = add(box, el('div', 'in-qa-blocks'));
    shown.slice(0, IN_QA_BLOCKS).forEach(function (s) {
      var tone = SCENARIO_TONES[s.result] || 'muted', block = add(blocks, el('div', 'in-qa-block'));
      var shot = inQaShot(s);
      if (shot) {
        var img = add(add(block, el('div', 'in-qa-frame ' + tone)), el('img'));
        img.setAttribute('src', shot);
        img.setAttribute('alt', 'The screen when ' + s.id + ' reached its verdict');
      }
      var text = add(block, el('div', 'in-qa-text'));
      var test = add(text, el('p', 'in-qa-test'));
      add(test, el('span', 'qa-id ' + tone, s.id));
      add(test, document.createTextNode(' ' + (s.pass_test || '')));
      add(text, el('p', 'in-qa-obs', s.observed || ''));
    });
    if (shown.length > IN_QA_BLOCKS) add(box, el('p', 'in-qa-note', '+' + (shown.length - IN_QA_BLOCKS) + ' more'));
  }

  var IN_RUNS = {
    pass: {url: '/api/settings', queues: true, button: 'Pass group to driver', least: 1, words: false, note: '',
           limit: IN_NOTE_LIMIT, label: 'Your note to the driver, sent with each pass.', said: IN_PASS_SAID,
           body: inPassBody, takes: function () { return true; },
           title: function (n) { return 'Pass ' + inTickets(n) + ' to the driver'; }},
    round: {url: '/api/act', queues: false, button: 'Another round for repeats', least: 2, words: true,
            note: IN_BULK_NOTE, limit: null, label: 'Your note, posted on each ticket.', said: IN_BULK_SAID,
            body: inBulkBody,
            takes: function (t) {
              return t.wait.why === 'repeat-stop' && (t.actions || []).indexOf('another-round') >= 0 && !IN.dim[threadKey(t)];
            },
            title: function (n) { return 'Another round for ' + inTickets(n); }},
  };

  function inTickets(n) { return n + (n === 1 ? ' ticket' : ' tickets'); }

  function inBulkTargets(d, op, heading) {
    var g = inGroups(d, IN.repo, IN.unblocks).filter(function (g) { return g.kind.heading === heading; })[0];
    return g ? g.rows.filter(IN_RUNS[op].takes) : [];
  }

  function inBulkBody(t, words) {
    return {repo: t.repo, ticket_id: t.ticket_id, action: 'another-round', expect_state: t.state,
            expect_why: t.wait.why, expect_comment_id: t.wait.comment_id === undefined ? null : t.wait.comment_id,
            words: words};
  }

  function inBulkResult(b, item) {
    var said = IN_RUNS[b.op].said;
    if (item.row) return said[item.row.result === 'applied' ? 'applied' : item.row.error] || mcRowText(item.row)[1];
    if (item.id) return IN_QUEUED;
    var res = item.res;
    var code = res.ok ? 'posted' : inSignedOut(res) ? 'wrong-author' : res.error;
    if (res.error === 'wrong-author') return 'posted, but not as you: check GitHub';
    return said[code] || (!inUnsure(res) ? 'refused: ' + inRefusal(res) : 'not confirmed: ' +
      (IN_RUNS[b.op].queues ? 'the driver may already have it' : 'check GitHub before you send it again'));
  }

  function inBulkBusy(b) { return !!b && (b.phase === 'running' || b.phase === 'waiting'); }

  function inBulkOpen(op, heading) {
    if (inBulkBusy(IN.bulk)) return;
    if (IN.rows[IN.sel.yours]) IN.rows[IN.sel.yours].removeAttribute('aria-current');
    IN.sel.yours = null;
    var run = IN_RUNS[op];
    var items = inBulkTargets(IN.d, op, heading).map(function (t) { return {t: t, key: threadKey(t), res: null}; });
    var b = IN.bulk = {op: op, group: heading, phase: 'confirm', items: items, stop: 0, inflight: null};
    b.root = el('div', 'in-bulk-card');
    b.head = add(b.root, el('h2', 'in-bulk-h'));
    b.list = add(b.root, el('ol', 'in-bulk-items'));
    var label = add(b.root, el('label', 'in-act-words'));
    add(label, el('span', 'in-act-lab', run.label));
    b.text = add(label, el('textarea'));
    b.text.value = run.note;
    if (run.limit) b.text.setAttribute('maxlength', String(run.limit));
    b.text.addEventListener('input', function () { inBulkDraw(b); });
    b.note = add(b.root, el('p', 'in-bulk-note'));
    b.auth = add(b.root, el('div', 'in-auth'));
    var row = add(b.root, el('div', 'in-bulk-acts'));
    b.send = ghButton(row, '', function () { inBulkSend(b); }, 'in-act-send');
    b.cancel = ghButton(row, 'Cancel', inBulkClose, 'in-bulk-cancel');
    b.done = ghButton(row, 'Done', inBulkClose, 'in-act-send');
    inCard();
    inReveal();
    b.text.focus();
  }

  function inBulkClose() {
    IN.bulk = null;
    inCard();
  }

  function inBulkSync(run) {
    var live = Object.create(null);
    inBulkTargets(IN.d, run.op, run.group).forEach(function (t) { live[threadKey(t)] = t; });
    var rows = (IN.d && IN.d.settings && IN.d.settings.results) || [];
    var next = [];
    run.items.forEach(function (item) {
      var t = live[item.key];
      if (t && inWaitKey(t) === inWaitKey(item.t)) item.t = t;
      if (item.id && (!item.row || item.row.result === 'pending' || item.row.guessed)) {
        item.row = inRowOf(rows, item.id) || inPassGuess(item.id, item.mark, IN.d) || item.row;
      }
      if (item.res || item === run.inflight || t) next.push(item);
    });
    run.items = next;
    if (run.phase === 'confirm' && !next.length) IN.bulk = null;
  }

  function inBulkDraw(b) {
    var run = IN_RUNS[b.op];
    b.head.textContent = run.title(b.items.length);
    b.send.textContent = 'Send to all ' + b.items.length;
    b.text.disabled = b.phase !== 'confirm';
    b.send.disabled = b.phase !== 'confirm' || !GH.login || (run.words && !b.text.value.trim());
    b.cancel.disabled = b.phase !== 'confirm';
    var over = b.phase === 'done' || b.phase === 'ended';
    var ended = b.phase === 'ended' || (b.phase === 'confirm' && !GH.login);
    b.send.hidden = b.cancel.hidden = over;
    b.done.hidden = !over;
    b.note.textContent = ended ? inBulkUnsent(b) : b.phase === 'waiting' ? IN_BUSY : '';
    if (ended && !GH.login) ghAuth(b.auth);
    else b.auth.replaceChildren();
    b.list.replaceChildren.apply(b.list, b.items.map(function (item, i) {
      var li = el('li');
      add(li, el('span', 'in-id', ticketOf(item.t)));
      add(li, el('span', 'in-bulk-title', item.t.title || ''));
      var said = item.res ? inBulkResult(b, item) : ended ? 'not sent' :
        b.phase === 'running' && i === b.stop ? 'sending…' : '';
      var res = add(li, el('span', 'in-bulk-res', said));
      if (item.res && item.res.ok && item.res.data.url) {
        add(res, document.createTextNode(' '));
        ghOut(res, item.res.data.url, 'the comment ↗');
      }
      return li;
    }));
  }

  function inBulkUnsent(b) {
    var n = b.items.length - b.stop;
    return 'Your GitHub sign-in has ended. ' + n + ' of ' + b.items.length + ' tickets ' +
      (n === 1 ? 'was' : 'were') + ' not sent.';
  }

  function inBulkSend(b) {
    if (b !== IN.bulk || b.phase !== 'confirm' || !GH.login || (IN_RUNS[b.op].words && !b.text.value.trim())) return;
    inBulkSync(b);
    if (b !== IN.bulk) {
      inCard();
      return;
    }
    b.phase = 'running';
    b.words = b.text.value;
    inBulkStep(b);
  }

  function inBulkStep(run) {
    if (run !== IN.bulk) return;
    inBulkSync(run);
    if (run !== IN.bulk) return;
    var i = 0;
    while (i < run.items.length && run.items[i].res) i += 1;
    run.stop = i;
    if (!GH.login) return inBulkDone(run, 'ended');
    if (i === run.items.length) return inBulkDone(run, 'done');
    var item = run.items[i];
    var kind = IN_RUNS[run.op];
    run.inflight = item;
    var mark = inLogEnd();
    inCard();
    ghPost(kind.url, kind.body(item.t, run.words), true).then(function (res) {
      if (run.inflight === item) run.inflight = null;
      if (res.status === 429 && res.error === 'busy') {
        run.phase = 'waiting';
        if (run === IN.bulk) inCard();
        return;
      }
      item.res = res;
      if (kind.queues && res.status === 202 && typeof res.data.id === 'string' && res.data.id) {
        item.id = res.data.id;
        item.mark = mark;
      }
      if (run !== IN.bulk) return;
      if (res.error === 'wrong-author') run.stop += 1;
      if (inSignedOut(res) || res.error === 'wrong-author') inBulkDone(run, 'ended');
      else inBulkStep(run);
    });
  }

  function inBulkDone(run, phase) {
    run.phase = phase;
    var moved = run.items.filter(function (item) { return item.res && IN_RELOAD[item.res.error]; });
    moved.forEach(function (item) { inDropAsks(item.key); });
    if (phase === 'ended') ghSet(false, {});
    else inCard();
    if (moved.length) poll();
  }

  function inFind(node, pred) {
    if (!node) return null;
    if (pred(node)) return node;
    var kids = node.children || [];
    for (var i = 0; i < kids.length; i++) {
      var found = inFind(kids[i], pred);
      if (found) return found;
    }
    return null;
  }

  function inCardFocusGet(card) {
    var active = document.activeElement;
    if (!active || !card || !card.contains(active)) return null;
    var sel = typeof active.selectionStart === 'number' && typeof active.selectionEnd === 'number'
      ? [active.selectionStart, active.selectionEnd] : null;
    return {
      node: active,
      sel: sel,
      tag: String(active.tagName || '').toLowerCase(),
      act: active.getAttribute('data-act'),
      choiceLabel: active.getAttribute('data-choice-label'),
      q: active.getAttribute('data-q'),
      note: active.getAttribute('data-note'),
      href: active.getAttribute('href'),
      skip: active.classList && active.classList.contains('in-skip'),
      text: active.textContent,
    };
  }

  function inCardFocusSet(card, saved) {
    if (!saved) return;
    var target = saved.node && saved.node.isConnected && card.contains(saved.node) ? saved.node : inFind(card, function (n) {
      if (String(n.tagName || '').toLowerCase() !== saved.tag) return false;
      if (saved.note != null) return n.getAttribute('data-note') === saved.note;
      if (saved.act != null) return n.getAttribute('data-act') === saved.act;
      if (saved.choiceLabel != null) return n.getAttribute('data-choice-label') === saved.choiceLabel;
      if (saved.q != null) return n.getAttribute('data-q') === saved.q && n.textContent === saved.text;
      if (saved.skip) return n.classList && n.classList.contains('in-skip');
      if (saved.href != null) return n.getAttribute('href') === saved.href;
      return n.textContent === saved.text;
    });
    if (!target || target.disabled) return;
    target.focus();
    if (saved.sel && typeof target.setSelectionRange === 'function') {
      target.setSelectionRange(saved.sel[0], saved.sel[1]);
    }
  }

  function inCardPackets() {
    var card = byId('in-card');
    var slot = IN.card;
    var t = !IN.bulk ? inPicked() : null;
    var packet = t ? inPacket(t) : null;
    if (!card || !slot || !t || !packet || !slot.packet ||
        slot.key !== inNoteKey(threadKey(t), inWaitKey(t)) || slot.login !== !!GH.login ||
        !card.contains(slot.packet) || !card.contains(slot.ask)) {
      inCard();
      return;
    }
    var nextPacket = inPacketHead(t, packet);
    card.insertBefore(nextPacket, slot.packet);
    card.removeChild(slot.packet);
    slot.packet = nextPacket;
    var choiceFocus = slot.choices && slot.choices.contains(document.activeElement) ? inCardFocusGet(card) : null;
    var nextChoices = inBriefChoices(t, packet);
    if (nextChoices) card.insertBefore(nextChoices, slot.ask.nextSibling);
    if (slot.choices && slot.choices.parentNode === card) card.removeChild(slot.choices);
    slot.choices = nextChoices;
    var brief = inReadyBrief(packet);
    var rec = inRecommended(brief);
    slot.optTiles.forEach(function (info) { inApplyOptTile(info, brief, rec); });
    if (choiceFocus) inCardFocusSet(card, choiceFocus);
  }

  function inCard() {
    var card = byId('in-card');
    if (!card) return;
    if (IN.bulk) inBulkSync(IN.bulk);
    IN.acts.forEach(function (act) { if (act.open) act.open.disabled = !inCanOpen(act); });
    if (IN.bulk && IN.tab === 'yours') {
      var drafting = document.activeElement === IN.bulk.text;
      IN.card = null;
      inBulkDraw(IN.bulk);
      card.replaceChildren(IN.bulk.root);
      if (drafting) IN.bulk.text.focus();
      return;
    }
    var t = inPicked();
    if (!t) {
      IN.card = null;
      card.replaceChildren(el('p', 'empty', 'Pick a row to see exactly what is asked.'));
      return;
    }
    var cardKey = inNoteKey(threadKey(t), inWaitKey(t));
    var savedFocus = IN.card && IN.card.key === cardKey ? inCardFocusGet(card) : null;
    var packet = inPacket(t);
    var entry = packet ? null : inAsk(t);
    var head = inHeadRead(t);
    var headNote = head && head.sentence ? el('p', 'in-ask-note', head.sentence)
      : head && head.head ? inHeadSay(el('p', 'in-ask-note in-head-note'), t, head, inCard) : null;
    if (headNote) headNote.setAttribute('role', 'status');
    var packetNode = packet ? inPacketHead(t, packet) : null;
    var askNode = inAskBox(t, entry, packet);
    var choicesNode = packet ? inBriefChoices(t, packet) : null;
    var optTiles = [];
    var parts = [inCardHead(t), el('h2', 'in-card-title', t.title || ''), packetNode, inQaCard(t),
                 askNode, choicesNode, headNote, inOptions(t, entry, packet, optTiles),
                 packet ? inDrill(t, packet) : null, inFacts(t), inSources(entry)];
    card.replaceChildren.apply(card, parts.filter(Boolean));
    IN.card = {key: cardKey, login: !!GH.login, packet: packetNode, ask: askNode,
               choices: choicesNode, optTiles: optTiles};
    inCardFocusSet(card, savedFocus);
  }

  function inYoursFlags(d) {
    IN.sections.yours = Object.create(null);
    var host = byId('in-yours');
    if (!host) return;
    var active = document.activeElement;
    var typing = active && active.getAttribute('data-give') === 'note' ? active : null;
    var node = byId('in-yours-flags');
    if (node && node.parentNode) node.parentNode.removeChild(node);
    var rows = inOwned(d, 'approver');
    if (rows.length) {
      node = el('div', 'in-yours-flags');
      node.setAttribute('id', 'in-yours-flags');
      host.appendChild(node);
      node.replaceChildren.apply(node, inCauseGroups(rows).map(function (g) { return inCause(g, 'yours'); }));
    }
    inHandPlace();
    if (typing && typing.isConnected) typing.focus();
  }

  function inList(d) {
    var list = byId('in-list');
    if (!list) return [];
    Object.keys(IN.rows).forEach(function (k) { if (list.contains(IN.rows[k])) delete IN.rows[k]; });
    IN.groups = [];
    var grouped = inGroups(d, IN.repo, IN.unblocks);
    var visible = Object.create(null);
    grouped.forEach(function (g) { g.rows.forEach(function (t) { visible[threadKey(t)] = true; }); });
    if (IN.sel.yours && !visible[IN.sel.yours]) IN.sel.yours = null;
    var parts = [];
    var buttons = [];
    var chips = inChips(d);
    if (chips.length || IN.unblocks) {
      var bar = el('div', 'in-filters');
      bar.setAttribute('role', 'group');
      bar.setAttribute('aria-label', 'Filter the list');
      var wanted = IN.repo.toLowerCase();
      chips.forEach(function (c) {
        var btn = add(bar, el('button', 'in-filter', c.label));
        btn.setAttribute('type', 'button');
        btn.setAttribute('data-repo', c.repo);
        btn.setAttribute('aria-pressed', wanted && c.repo.toLowerCase() === wanted ? 'true' : 'false');
        buttons.push(btn);
      });
      var unblocks = add(bar, el('button', 'in-filter', 'Unblocks others'));
      unblocks.setAttribute('type', 'button');
      unblocks.setAttribute('data-filter', 'unblocks');
      unblocks.setAttribute('aria-pressed', IN.unblocks ? 'true' : 'false');
      buttons.push(unblocks);
      parts.push(bar);
    }
    if (grouped.length) grouped.forEach(function (g) { parts.push(inGroup(g)); });
    else if (IN.repo || IN.unblocks) parts.push(el('p', 'empty', 'Nothing matches these chips.'));
    else parts.push(el('p', 'empty', inOwned(d, 'approver').length ? 'No decision is waiting on you.'
                                                                   : 'Nothing is waiting on you.'));
    list.replaceChildren.apply(list, parts);
    return buttons;
  }

  function inFilterPress(ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
    var repo = btn && btn.getAttribute('data-repo');
    var filter = btn && btn.getAttribute('data-filter');
    var attr = repo ? 'data-repo' : 'data-filter';
    var value = repo || filter;
    if (repo) IN.repo = IN.repo.toLowerCase() === repo.toLowerCase() ? '' : repo;
    else if (filter === 'unblocks') IN.unblocks = !IN.unblocks;
    else return;
    var buttons = inList(IN.d);
    inCard();
    buttons.forEach(function (c) { if (c.getAttribute(attr) === value) c.focus(); });
  }

  function renderInbox(d) {
    var list = byId('in-list');
    if (!list) return;
    if (d !== IN.d) inDimPolled();
    IN.d = d;
    inPacketsLoad(d);
    var sel = {yours: null, driver: null};
    var moved = [];
    inWaiting(d).forEach(function (t) {
      var key = threadKey(t);
      if (key === IN.sel[inPane(t)]) sel[inPane(t)] = key;
      else if (key === IN.sel.yours || key === IN.sel.driver) moved.push(t);
    });
    moved.forEach(function (t) { if (!sel[inPane(t)]) sel[inPane(t)] = threadKey(t); });
    IN.sel = sel;
    inPassTook(d);
    inHandTook(d);
    inPassRetain(d);
    inShow(d);
    IN.rows = Object.create(null);
    inDriver(d);
    inYoursFlags(d);
    inHandDrop();
    if (!GH.started) { GH.started = true; ghStart(); }
    if (!IN.bound) {
      IN.bound = true;
      list.addEventListener('click', inFilterPress);
      if (byId('in-driver')) {
        byId('in-driver').addEventListener('click', inPick);
        byId('in-driver').addEventListener('keydown', inPick);
      }
      if (byId('in-owners')) byId('in-owners').addEventListener('click', inTab);
      document.addEventListener('keydown', inKey);
    }
    var liveNotes = Object.create(null);
    inWaiting(d).forEach(function (t) { liveNotes[inNoteKey(threadKey(t), inWaitKey(t))] = true; });
    Object.keys(IN.notes).forEach(function (key) { if (!liveNotes[key]) delete IN.notes[key]; });
    Object.keys(IN.picks).forEach(function (key) { if (!liveNotes[key]) delete IN.picks[key]; });
    inList(d);
    if (IN.bulk && IN.bulk.phase === 'waiting') {
      IN.bulk.phase = 'running';
      inBulkStep(IN.bulk);
    }
    inCard();
    inToastSync(d);
  }

  if (byId('in-list')) {
    byId('in-list').addEventListener('click', inPick);
    byId('in-list').addEventListener('keydown', inPick);
  }
