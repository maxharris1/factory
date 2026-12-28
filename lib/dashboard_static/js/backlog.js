  var BL = __BACKLOG__;
  var BL_LINEAR = new RegExp('^(?:' + BL.linear + ')$');
  var BL_UNKNOWN = {kind: 'unknown', text: 'unknown', detail: null, href: null, bot: null};
  function blHashProject() {
    var raw = String(location.hash || '');
    if (raw.charAt(0) === '#') raw = raw.slice(1);
    var parts = raw.split('&');
    for (var i = 0; i < parts.length; i++) {
      var eq = parts[i].indexOf('=');
      if (eq > 0 && parts[i].slice(0, eq) === 'project') {
        try { return decodeURIComponent(parts[i].slice(eq + 1)); } catch (err) { return ''; }
      }
    }
    return '';
  }
  function blReplaceProjectHash(repo) {
    var url = (location.pathname || '') + (location.search || '');
    if (repo) url += '#project=' + repo;
    history.replaceState(null, '', url);
  }
  var blProject = blHashProject();
  var blProjectMatched = false;
  var blShowAll = false;
  var blLabelStates = new Map();

  function blGithubIssue(projects, ref) {
    var match = /^([A-Za-z0-9-]{1,39}\/[A-Za-z0-9._-]{1,100})#[1-9][0-9]{0,9}$/.exec(ref);
    return match && projects.has(match[1].toLowerCase());
  }

  function blIn(list, value) { return list.indexOf(value) >= 0; }
  function blRows(value) { return value || []; }
  function blCmp(a, b) { return a < b ? -1 : a > b ? 1 : 0; }
  function blItemId(item) { return String(item.repo).toLowerCase() + '\0' + item.issue; }

  function blTicketKey(repo, ticketId) {
    var id = String(ticketId);
    return BL_LINEAR.test(id) ? id : String(repo).toLowerCase() + '#' + id;
  }

  function blRowKeys(row) {
    var ids = [row.ticket_id, row.pr, row.source ? String(row.source).replace(/^#/, '') : null];
    return ids.filter(Boolean).map(function (id) { return blTicketKey(row.repo, id); });
  }

  function blItemKeys(item) {
    return [item.issue, item.pr].filter(Boolean).map(function (id) { return blTicketKey(item.repo, id); });
  }

  function blBlockerKey(entry) {
    var ref = entry.ref;
    if (BL_LINEAR.test(ref)) return ref;
    var cut = ref.lastIndexOf('#');
    return blTicketKey(cut < 0 ? '' : ref.slice(0, cut), ref.slice(cut + 1));
  }

  function blKeySet(rows, keysOf) {
    var set = Object.create(null);
    rows.forEach(function (row) { keysOf(row).forEach(function (key) { set[key] = true; }); });
    return set;
  }

  function blKeyMap(rows, valueOf) {
    var map = Object.create(null);
    rows.forEach(function (row) { blRowKeys(row).forEach(function (key) { map[key] = valueOf(row); }); });
    return map;
  }

  function blWaitsOnYou(row) {
    if (!row || typeof row !== 'object') return false;
    var wait = row.wait && typeof row.wait === 'object' ? row.wait : {};
    return blIn(['waiting-max', 'awaiting-ok'], row.state) || blIn(['awaiting-ok', 'visual-qa-review'], wait.why);
  }

  function blContext(d, items) {
    var tickets = blRows(d.tickets);
    var queued = blRows(d.queued);
    var running = blRows(d.running);
    var flags = blRows((d.attention || {}).items).filter(function (row) { return row.kind === 'needs-attention'; });
    var repos = Object.create(null);
    blRows(d.projects).concat(items, tickets).forEach(function (row) { repos[String(row.repo || '').toLowerCase()] = true; });
    return {
      you: blKeySet(tickets.filter(blWaitsOnYou), blRowKeys),
      driver: blKeySet(flags, blRowKeys),
      running: blKeyMap(running, function (row) { return row.recipient; }),
      tickets: blKeyMap(tickets, function (row) { return row.state; }),
      waiting: blKeySet(items.filter(function (item) { return blIn(BL.waiting, item.state); }), blItemKeys),
      repos: repos,
      github: new Set(blRows(d.projects).filter(function (p) { return p.tracker === 'github'; })
        .map(function (p) { return p.repo.toLowerCase(); })),
      feeder: blKeySet(items, blItemKeys),
      tracked: blKeyMap(tickets.concat(queued, running), function (row) { return row; })
    };
  }

  function blWho(kind, text, detail, href, bot) {
    return {kind: kind, text: text, detail: detail, href: href, bot: bot};
  }

  var BL_WHO = [
    function (ctx, key, blocker) {
      return blocker === null || blIn(BL.unreadable, blocker.note) ? BL_UNKNOWN : null;
    },
    function (ctx, key, blocker) {
      return blocker.kind === 'file' ? blWho('holder', blocker.ref, blocker.path, null, null) : null;
    },
    function (ctx, key) { return key in ctx.you ? blWho('you', 'you', null, 'inbox.html', null) : null; },
    function (ctx, key) { return key in ctx.driver ? blWho('driver', 'the driver', null, null, null) : null; },
    function (ctx, key) {
      if (!(key in ctx.running)) return null;
      var recipient = ctx.running[key];
      return blWho('bot', recipient + ' working on it', null, null, recipient);
    },
    function (ctx, key) {
      if (key in ctx.tickets) return blWho('factory', 'the factory', ctx.tickets[key], null, null);
      return key in ctx.waiting ? blWho('factory', 'the factory', 'its own gate', null, null) : null;
    },
    function (ctx, key, blocker) {
      if (blocker.note) return null;
      var cut = key.lastIndexOf('#');
      if (BL_LINEAR.test(key) || (cut < 0 ? '' : key.slice(0, cut)) in ctx.repos) {
        return blWho('nobody', 'nobody yet', null, null, null);
      }
      return null;
    }
  ];

  function blResolve(ctx, key, blocker) {
    for (var i = 0; i < BL_WHO.length; i++) {
      var who = BL_WHO[i](ctx, key, blocker);
      if (who) return who;
    }
    return BL_UNKNOWN;
  }

  function blFeederItem(item) {
    var out = {};
    Object.keys(item).forEach(function (k) { out[k] = item[k]; });
    out.issue = String(item.issue);
    out.blocked_by = blRows(item.blocked_by).map(function (entry) {
      var copy = {path: null, note: null};
      Object.keys(entry).forEach(function (k) { copy[k] = entry[k]; });
      return copy;
    });
    return out;
  }

  function blRank(entry) { return (blIn(BL.unreadable, entry.note) ? 0 : 2) + (entry.note ? 0 : 1); }

  function blBlocker(entries) {
    return entries.reduce(function (best, entry) {
      return entry && blRank(entry) < blRank(best) ? entry : best;
    });
  }

  function blThen(blocked, starts) {
    var released = blKeySet(starts, blItemKeys);
    return blocked.filter(function (item) {
      return starts.indexOf(item) < 0 && item.blocked_by.some(function (entry) { return blBlockerKey(entry) in released; });
    });
  }

  function blBuildGates(blocked, ctx) {
    var rows = new Map();
    blocked.forEach(function (item) {
      var named = Object.create(null);
      (item.blocked_by.length ? item.blocked_by : [null]).forEach(function (entry) {
        var key = entry ? blBlockerKey(entry) : '';
        var identity = entry ? JSON.stringify([entry.kind, key, entry.path]) : '';
        if (!rows.has(identity)) rows.set(identity, {key: key, entries: [], starts: []});
        var row = rows.get(identity);
        row.entries.push(entry);
        if (!(identity in named)) {
          named[identity] = true;
          row.starts.push(item);
        }
      });
    });
    var out = [];
    rows.forEach(function (row) {
      var blocker = blBlocker(row.entries);
      var who = blResolve(ctx, row.key, blocker);
      out.push({
        key: row.key, blocker: blocker, who: who,
        canLabel: who.kind === 'nobody' && blocker.kind === 'ticket' && blocker.note === null
          && blGithubIssue(ctx.github, blocker.ref) && !(row.key in ctx.tracked) && !(row.key in ctx.feeder),
        starts: row.starts, then: blThen(blocked, row.starts), ticket: ctx.tracked[row.key]
      });
    });
    return out.sort(function (a, b) {
      if (a.starts.length !== b.starts.length) return b.starts.length - a.starts.length;
      return blCmp(a.key, b.key);
    });
  }

  function blProjects(items) {
    var counts = Object.create(null);
    var first = Object.create(null);
    var keys = [];
    items.forEach(function (item) {
      var repo = String(item.repo || '');
      if (!repo) return;
      var key = repo.toLowerCase();
      if (!(key in counts)) {
        counts[key] = 0;
        first[key] = repo;
        keys.push(key);
      }
      counts[key] += 1;
    });
    keys.sort(function (a, b) {
      return (counts[b] - counts[a])
        || blCmp(short(first[a]).toLowerCase(), short(first[b]).toLowerCase())
        || blCmp(a, b);
    });
    var shortCounts = Object.create(null);
    keys.forEach(function (key) {
      var sk = short(first[key]).toLowerCase();
      shortCounts[sk] = (shortCounts[sk] || 0) + 1;
    });
    return keys.map(function (key) {
      var repo = first[key];
      var s = short(repo);
      return {repo: repo, label: shortCounts[s.toLowerCase()] > 1 ? repo : s};
    });
  }

  function blIdleSlots(d) {
    if (!d.slots) return 0;
    var draining = Object.create(null);
    blRows(d.slots.devices).forEach(function (row) {
      if (row.drain) draining[row.name] = true;
    });
    var idle = 0;
    laneDevices(d).devices.forEach(function (dev) {
      if (dev.enabled && !dev.placeholder && dev.slot_max && !(dev.name in draining)) {
        idle += Math.max(0, dev.slot_max - dev.used);
      }
    });
    return idle;
  }

  function blSinceMidnight(d) {
    var now = d.generated_at_epoch;
    if (typeof now === 'number' && isFinite(now)) {
      var dt = new Date(now * 1000);
      var midnight = new Date(dt.getFullYear(), dt.getMonth(), dt.getDate()).getTime() / 1000;
      return now - midnight;
    }
    return 86400;
  }

  function blPlural(count, word) {
    return num(count) + ' ' + (count === 1 ? word : word + 's');
  }

  function blSummaryLine(hasFeeder, counters, allGates) {
    if (!hasFeeder) return 'No feeder snapshot yet.';
    var canStart = counters.can_start || 0;
    var gated = counters.gated || 0;
    var idle = counters.idle;
    var first;
    if (canStart === 0 && gated === 0) {
      first = 'Nothing is waiting in the backlog.';
    } else if (canStart === 0) {
      first = idle > 0
        ? 'Nothing can start, and capacity is not why.'
        : 'Nothing can start, and no slots are idle.';
    } else if (idle > 0) {
      first = blPlural(canStart, 'ticket') + ' can start now, with ' + blPlural(idle, 'slot') + ' idle.';
    } else {
      first = blPlural(canStart, 'ticket') + ' can start as soon as a slot opens.';
    }
    var youGates = allGates.filter(function (gate) { return gate.who.kind === 'you'; });
    if (!youGates.length) return first;
    var otherTickets = Object.create(null);
    allGates.forEach(function (gate) {
      if (gate.who.kind !== 'you') {
        gate.starts.forEach(function (item) { otherTickets[blItemId(item)] = true; });
      }
    });
    var released = Object.create(null);
    var releasedCount = 0;
    youGates.forEach(function (gate) {
      gate.starts.forEach(function (item) {
        var key = blItemId(item);
        if (!(key in otherTickets) && !(key in released)) {
          released[key] = true;
          releasedCount += 1;
        }
      });
    });
    if (!releasedCount) return first;
    var releasingGates = youGates.filter(function (gate) {
      return gate.starts.some(function (item) { return blItemId(item) in released; });
    });
    var decisions = releasingGates.length === 1 ? 'the decision' : 'the ' + num(releasingGates.length) + ' decisions';
    return first + ' Clearing ' + decisions + ' in your inbox releases ' + blPlural(releasedCount, 'ticket') + '.';
  }

  function blModel(d, project, showAll) {
    var feeder = d.feeder;
    var hasFeeder = feeder !== null && feeder !== undefined;
    var allItems = blRows((feeder || {}).items).map(blFeederItem);
    var projects = blProjects(allItems);
    var matched = '';
    if (project) {
      var want = String(project).toLowerCase();
      for (var i = 0; i < projects.length; i++) {
        if (projects[i].repo.toLowerCase() === want) {
          matched = projects[i].repo;
          break;
        }
      }
    }
    var scoped = matched
      ? allItems.filter(function (item) { return String(item.repo).toLowerCase() === matched.toLowerCase(); })
      : allItems;
    var idle = blIdleSlots(d);
    var counters = hasFeeder ? {
      ready: scoped.length,
      fed: scoped.filter(function (item) { return blIn(BL.fed_states, item.state); }).length,
      gated: scoped.filter(function (item) { return item.state === 'waiting-blocked'; }).length,
      can_start: scoped.filter(function (item) { return item.state === 'waiting-capacity'; }).length,
      idle: idle
    } : {ready: null, fed: null, gated: null, can_start: null, idle: idle};

    var ctx = blContext(d, allItems);
    var blocked = scoped.filter(function (item) { return item.state === 'waiting-blocked'; });
    var allGates = blBuildGates(blocked, ctx);
    var shown = showAll ? allGates : allGates.slice(0, BL.gate_limit);
    var rest = allGates.slice(shown.length);
    var shownItems = Object.create(null);
    shown.forEach(function (gate) { gate.starts.forEach(function (item) { shownItems[blItemId(item)] = true; }); });
    var hiddenItems = Object.create(null);
    var hiddenTicketCount = 0;
    rest.forEach(function (gate) {
      gate.starts.forEach(function (item) {
        var key = blItemId(item);
        if (!(key in shownItems) && !(key in hiddenItems)) {
          hiddenItems[key] = true;
          hiddenTicketCount += 1;
        }
      });
    });
    var hidden = {
      tickets: hiddenTicketCount,
      blockers: rest.length,
      files: rest.filter(function (gate) { return gate.blocker && gate.blocker.kind === 'file'; }).length
    };
    var startNow = scoped.filter(function (item) { return item.state === 'waiting-capacity'; });
    var sinceMidnight = blSinceMidnight(d);
    var fed = scoped.filter(function (item) {
      var age = item.fed_age_seconds;
      return !blIn(BL.waiting, item.state) && typeof age === 'number' && isFinite(age)
        && age >= 0 && age <= sinceMidnight;
    }).sort(function (a, b) {
      return (a.fed_age_seconds - b.fed_age_seconds)
        || blCmp(String(a.repo).toLowerCase(), String(b.repo).toLowerCase())
        || blCmp(a.issue, b.issue);
    });
    var fedShown = fed.slice(0, BL.fed_limit);
    var fedMore = Math.max(0, fed.length - BL.fed_limit);
    return {
      has_feeder: hasFeeder, project: matched, projects: projects, counters: counters,
      line: blSummaryLine(hasFeeder, counters, allGates), gates: allGates, shown: shown,
      hidden: hidden, start_now: startNow, fed: fed, fed_shown: fedShown, fed_more: fedMore,
      tracked: ctx.tracked, github: ctx.github
    };
  }

  function blSplit(ref) {
    var cut = ref.lastIndexOf('#');
    return [ref.slice(0, cut), ref.slice(cut + 1)];
  }

  function blShort(repo, number) { return short(repo) + '#' + number; }

  function blRefLabel(ref) {
    if (BL_LINEAR.test(ref)) return ref;
    var parts = blSplit(ref);
    return blShort(parts[0], parts[1]);
  }

  function blItemLabel(item) {
    return BL_LINEAR.test(item.issue) ? item.issue : blShort(item.repo, item.issue);
  }

  function blLabels(items) {
    var seen = Object.create(null);
    return items.map(function (item) {
      var repo = String(item.repo).toLowerCase();
      if (BL_LINEAR.test(item.issue)) return item.issue;
      if (repo in seen) return '#' + item.issue;
      seen[repo] = true;
      return blShort(item.repo, item.issue);
    });
  }

  function blStrip(key, tone, bot) {
    if (tone === 'bot') return PX.strip(key, {effect: 'field', tint: 'bot', bot: bot, height: 8});
    return PX.strip(key, {effect: 'static', tint: BL.tint[tone], height: 8});
  }

  function blGateId(gate) {
    if (gate.blocker === null) return 'none';
    return gate.blocker.kind === 'file' ? gate.key + ' ' + gate.blocker.path : gate.key;
  }

  function blWay(gate) {
    var cell = el('div', 'gate-way');
    var blocker = gate.blocker;
    if (blocker === null) {
      cell.textContent = 'no blocker named';
      return cell;
    }
    var ref = blocker.ref;
    if (blocker.kind === 'file') {
      add(cell, el('b', 'm', blocker.path));
      add(cell, el('span', null, 'a file another ticket is changing'));
    } else if (BL_LINEAR.test(ref)) {
      add(cell, el('b', 'm', ref));
    } else {
      var parts = blSplit(ref);
      var a = add(cell, link('m', ticketPageHref(gate.ticket || {repo: parts[0], ticket_id: parts[1]})));
      a.textContent = blRefLabel(ref);
    }
    if (blocker.note) add(cell, el('span', 'gate-note', blocker.note));
    return cell;
  }

  function blLabelAction(op, ref) {
    var key = op + ':' + ref.toLowerCase();
    var state = blLabelStates.get(key);
    var box = el('div', 'bl-label-action');
    var button = ghButton(box, op === 'ready' ? 'Label it ready' : 'Run this next…', function () {
      var current = blLabelStates.get(key);
      if (!GH.login || (current && current.pending)) return;
      blLabelStates.set(key, {pending: true, message: 'Applying label…'});
      render(latest);
      ghPost('/api/label', {op: op, ref: ref}, true).then(function (res) {
        var ended = inSignedOut(res);
        blLabelStates.set(key, {pending: false, ended: ended, message: ghLabelMessage(res)});
        if (ended) ghSet(false, {});
        else render(latest);
      });
    }, 'bl-btn');
    button.disabled = !GH.login || !!(state && state.pending);
    if (!GH.login) add(box, el('span', null, 'Sign in as the approver to use this.'));
    if (state && !(state.ended && GH.login)) {
      add(box, el('span', null, state.message)).setAttribute('role', 'status');
      if (state.ended) rvAuth(add(box, el('span')));
    }
    return box;
  }

  function blWhoCell(gate) {
    var who = gate.who;
    var tone = Object.prototype.hasOwnProperty.call(BL.tone, who.kind) ? BL.tone[who.kind] : 'muted';
    var text = who.kind === 'holder' ? blRefLabel(who.text) : String(who.text);
    var cell = el('div', 'gate-who');
    add(cell, blStrip('gate-' + blGateId(gate), tone, who.bot));
    add(cell, el('span', 'who-' + tone, text + (who.detail ? ' · ' + who.detail : '')));
    if (who.href) add(cell, link(null, who.href)).textContent = 'Decide it →';
    if (gate.canLabel) add(cell, blLabelAction('ready', gate.blocker.ref));
    return cell;
  }

  function blRow(gate) {
    var li = el('li', 'gate');
    li.setAttribute('data-gate', blGateId(gate));
    add(li, blWay(gate));
    add(li, blWhoCell(gate));
    var starts = add(li, el('div', 'gate-starts'));
    add(starts, el('b', 'gate-n', gate.starts.length));
    blLabels(gate.starts).forEach(function (label) { add(starts, el('span', 'tk', label)); });
    add(li, el('div', 'gate-then', blLabels(gate.then).join(' ')));
    return li;
  }

  function blHiddenText(hidden) {
    var blockers = hidden.blockers === 1 ? '1 other blocker' : num(hidden.blockers) + ' other blockers';
    var text;
    if (hidden.tickets > 0) {
      var tickets = hidden.tickets === 1 ? '1 more ticket waits' : num(hidden.tickets) + ' more tickets wait';
      text = tickets + ', spread over ' + blockers + '.';
    } else {
      text = blockers + ' not shown.';
    }
    if (hidden.files > 0) {
      text += ' Some wait on a file another ticket is changing, not on a dependency.';
    }
    return text;
  }

  function blGatesNodes(rows, hidden) {
    if (!rows.length) return [el('p', 'empty', 'Nothing is waiting behind a gate.')];
    var head = el('div', 'gate-head');
    BL.headings.forEach(function (heading) { add(head, el('span', 'lab', heading)); });
    var list = el('ul', 'gates');
    rows.forEach(function (gate) { add(list, blRow(gate)); });
    var nodes = [head, list];
    if (hidden.blockers > 0) {
      var more = el('div', 'gate-more');
      add(more, el('span', null, blHiddenText(hidden)));
      var btn = add(more, el('button', 'bl-btn', 'Show all gates'));
      btn.setAttribute('type', 'button');
      btn.setAttribute('data-action', 'show-all');
      btn.addEventListener('click', function () {
        blShowAll = true;
        if (latest) render(latest);
      });
      nodes.push(more);
    }
    return nodes;
  }

  function blCounterCell(key, value, label, warn) {
    var cell = el('div', warn && value ? 'bl-cell bl-cell-warn' : 'bl-cell');
    cell.setAttribute('data-counter', key);
    add(cell, el('span', value ? 'bl-n' : 'bl-n bl-n-zero', num(value)));
    add(cell, el('span', 'bl-lbl', label));
    return cell;
  }

  function blCountersNodes(model) {
    var projectLabel = '';
    for (var i = 0; i < model.projects.length; i++) {
      if (model.projects[i].repo === model.project) {
        projectLabel = model.projects[i].label;
        break;
      }
    }
    var readyLabel = projectLabel ? 'labelled ready in ' + projectLabel : 'labelled ready, all projects';
    var c = model.counters;
    var summary = el('div', 'bl-cell bl-cell-summary');
    add(summary, el('span', 'bl-line', model.line));
    return [
      blCounterCell('ready', c.ready, readyLabel, false),
      blCounterCell('fed', c.fed, 'already fed into the factory', false),
      blCounterCell('gated', c.gated, 'waiting behind a gate', true),
      blCounterCell('can_start', c.can_start, 'can start right now', false),
      blCounterCell('idle', c.idle, 'slots idle to take them', false),
      summary
    ];
  }

  function blFilterBtn(repo, label, active) {
    var btn = el('button', 'bl-btn', label);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-project', repo);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.addEventListener('click', function () {
      blProject = repo;
      blShowAll = false;
      blReplaceProjectHash(repo);
      if (latest) render(latest);
    });
    return btn;
  }

  function blFilterNodes(model) {
    var nodes = [blFilterBtn('', 'all', !model.project)];
    model.projects.forEach(function (opt) {
      nodes.push(blFilterBtn(opt.repo, opt.label, opt.repo === model.project));
    });
    return nodes;
  }

  function blTierText(item) {
    var tier = item.tier;
    if (tier === null || tier === undefined) return null;
    var own = item.own_tier === undefined ? null : item.own_tier;
    return 'tier ' + tier + (own === tier ? '' : ' (own ' + (own === null ? 'none' : own) + ')');
  }

  function blStartNodes(items, github) {
    if (!items.length) {
      return [el('p', 'empty', 'No ticket is free of a gate. When one is, it shows here with its tier and the slot it is waiting for.')];
    }
    var ul = el('ul', 'bl-list');
    items.forEach(function (item) {
      var li = add(ul, el('li', 'bl-row'));
      add(li, el('b', 'm', blItemLabel(item)));
      if (item.title) add(li, el('span', 'bl-title', item.title));
      var tierText = blTierText(item);
      if (tierText) add(li, el('span', 'bl-tier', tierText));
      if (item.reason) add(li, el('span', 'bl-reason', item.reason));
      var ref = item.repo + '#' + item.issue;
      if (blGithubIssue(github, ref)) add(li, blLabelAction('urgent', ref));
    });
    return [ul];
  }

  function blFedHref(item, tracked) {
    var ids = [item.issue, item.pr].filter(Boolean);
    for (var i = 0; i < ids.length; i++) {
      var key = blTicketKey(item.repo, ids[i]);
      if (key in tracked) return ticketPageHref(tracked[key]);
    }
    return null;
  }

  function blFedNodes(items, more, tracked) {
    if (!items.length) return [el('p', 'empty', 'Nothing fed today.')];
    var ul = el('ul', 'bl-list');
    items.forEach(function (item) {
      var li = add(ul, el('li'));
      var href = blFedHref(item, tracked);
      var row = add(li, href ? link('bl-row', href) : el('div', 'bl-row'));
      add(row, el('b', 'm', blItemLabel(item)));
      if (item.title) add(row, el('span', 'bl-title', item.title));
      if (item.pr) add(row, el('span', 'bl-pr', '→ PR #' + item.pr));
      add(row, el('span', 'bl-age', dur(item.fed_age_seconds) + ' ago'));
    });
    var nodes = [ul];
    if (more > 0) nodes.push(el('p', 'bl-more', num(more) + ' more today'));
    return nodes;
  }

  function blEmptyClass(node, empty) {
    if (!node) return;
    if (empty) {
      if (!node.classList.contains('bl-empty')) node.classList.add('bl-empty');
    } else {
      node.classList.remove('bl-empty');
    }
  }

  function renderBacklog(d) {
    var gatesBox = byId('bl-gates-body');
    if (!gatesBox) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    var requested = blProject;
    var matchedBefore = blProjectMatched;
    var model = blModel(d || {}, blProject, blShowAll);
    blProject = model.project;
    blProjectMatched = model.project !== '';
    if (matchedBefore && requested && model.project === '') blReplaceProjectHash('');
    var countersBox = byId('bl-counters');
    if (countersBox) countersBox.replaceChildren.apply(countersBox, blCountersNodes(model));
    var filtersBox = byId('bl-filters');
    if (filtersBox) filtersBox.replaceChildren.apply(filtersBox, blFilterNodes(model));
    gatesBox.replaceChildren.apply(gatesBox, blGatesNodes(model.shown, model.hidden));
    blEmptyClass(byId('bl-start'), !model.start_now.length);
    var startCount = byId('bl-start-count');
    if (startCount) startCount.textContent = num(model.start_now.length) + ' · in the order the feeder will take them';
    var startBox = byId('bl-start-body');
    if (startBox) startBox.replaceChildren.apply(startBox, blStartNodes(model.start_now, model.github));
    blEmptyClass(byId('bl-fed'), !model.fed.length);
    var fedCount = byId('bl-fed-count');
    if (fedCount) fedCount.textContent = num(model.fed.length) + ' · most recent first';
    var fedBox = byId('bl-fed-body');
    if (fedBox) fedBox.replaceChildren.apply(fedBox, blFedNodes(model.fed_shown, model.fed_more, model.tracked));
  }

  MC_SCREENS.backlog = [renderBacklog];
