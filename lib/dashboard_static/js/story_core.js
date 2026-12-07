
  var DETAIL = {verbs: __VERBS__, hb: __HB__, order: {normal: 0, human: 1, stop: 2},
                first: 'ticket arrives', stop: '#f7768e', hop: '#c0caf5', who: ['script', 'claude', 'codex', 'cursor', 'grok'],
                trackers: __TRACKERS__,
                kinds: __KINDS__, liveKinds: __LIVEKINDS__, recordFlags: __RECORDFLAGS__, rowFromTicket: __ROWFROMTICKET__,
                panels: __PANELS__, endTint: __ENDTINT__, how: __HOW__,
                endPhases: __ENDPHASES__,
                phone: __PHONE__, journeySub: __JOURNEYSUB__, journeyTap: __JOURNEYTAP__,
                exposure: __EXPOSURE__};
  var SEL = {};
  var journeys = [];
  var reducedMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  var phoneQuery = window.matchMedia ? window.matchMedia(DETAIL.phone) : null;
  var journeyResize = typeof ResizeObserver === 'function' ? new ResizeObserver(fitJourneys) : null;
  if (phoneQuery && phoneQuery.addEventListener) phoneQuery.addEventListener('change', fitJourneys);
  function whoTint(w) { return JOURNEY.tint[w] || JOURNEY.tint.script; }
  function detailModel(r, chart) {
    var flow = r.flow || {};
    var ended = DETAIL.recordFlags.filter(function (f) { return flow[f]; })[0] || null;
    var phases = chart ? phaseTable(chart).states : {};
    var visits = (flow.visits || []).map(function (v, i) {
      var o = {};
      Object.keys(v).forEach(function (k) { o[k] = v[k]; });
      o.index = i;
      o.stop = phases[v.state] === 'Stop';
      return o;
    });
    var current = visits.filter(function (v) { return v.current; });
    var state = flow.state === undefined ? null : flow.state;
    var seen = {};
    visits.forEach(function (v) { seen[v.state] = (seen[v.state] || 0) + 1; });
    function kind(to) { return phases[to] === 'Stop' ? 'stop' : WAITING[to] ? 'human' : 'normal'; }
    var nexts = ((chart && chart.edges) || []).filter(function (e) { return state !== null && e.from === state; })
      .map(function (e, i) { return {to: e.to, label: e.label, kind: kind(e.to), count: seen[e.to] || 0, i: i}; });
    nexts.sort(function (a, b) { return (DETAIL.order[a.kind] - DETAIL.order[b.kind]) || (a.i - b.i); });
    var waysOut = ((ended && flow[ended].ways_out) || []).map(function (w) {
      return {to: w.to, label: w.label, end: DETAIL.endPhases.indexOf(phases[w.to]) >= 0};
    });
    return {
      visits: visits, selected: current.length ? current[0].index : visits.length - 1, state: state,
      terminal: !!flow.terminal, next: nexts, ways_out: waysOut, hops: Math.max(0, visits.length - 1),
      off_chart_count: visits.filter(function (v) { return v.off_chart; }).length,
      hops_to_shipped: flow.hops_to_shipped === undefined ? null : flow.hops_to_shipped,
      all_durations_known: !!flow.all_durations_known,
      state_age_seconds: flow.state_age_seconds === undefined ? null : flow.state_age_seconds,
      ended: ended, end: ended ? flow[ended] : null, github: {repo: r.repo, source: r.source, pr: r.pr}
    };
  }
  function endText(m) {
    var end = m.end, visits = m.visits, n = visits.length;
    if (m.ended === 'shipped') {
      var known = end.intake_to_ship_seconds !== null && end.intake_to_ship_seconds !== undefined;
      return 'shipped · ' + m.hops + (m.hops === 1 ? ' hop' : ' hops') + (known ? ' · ' + dur(end.intake_to_ship_seconds) : '');
    }
    var where = end.stopped_in;
    if (!where) where = n > 1 && visits[n - 1].stop ? visits[n - 2].state : n ? visits[n - 1].state : end.state;
    return 'stopped in ' + where + (m.state_age_seconds === null ? '' : ' · ' + dur(m.state_age_seconds) + ' ago');
  }
  function roundOf(r) {
    var m = /^\s*(\d+)\s*\/\s*(\d+)\s*$/.exec(String(r.round === null || r.round === undefined ? '' : r.round));
    return m ? [Number(m[1]), Number(m[2])] : null;
  }
  function span(parent, cls, text) { return add(parent, el('span', cls, text)); }
  function crumb(label, right) {
    var nav = el('nav', 'jd-crumb');
    nav.setAttribute('aria-label', 'Breadcrumb');
    var a = add(nav, link(null, 'job.html'));
    a.textContent = 'Tickets';
    span(nav, null, '/').setAttribute('aria-hidden', 'true');
    span(nav, 'here', label);
    if (right !== null) span(nav, 'job', right);
    return nav;
  }
  function firstStart(m) {
    var starts = m.visits.map(function (v) { return v.started_at; }).filter(function (t) { return t !== null && t !== undefined; });
    return starts.length ? Math.min.apply(null, starts) : null;
  }
  function intakeAt(m) {
    var end = m.end;
    return known(end.at) && known(end.intake_to_ship_seconds) ? end.at - end.intake_to_ship_seconds : null;
  }
  var ET = null;
  function etClock(epoch) {
    ET = ET || new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', hour12: true});
    var p = {};
    ET.formatToParts(new Date(epoch * 1000)).forEach(function (part) { p[part.type] = part.value; });
    return p.hour + ':' + p.minute + ' ' + p.dayPeriod + ' ET';
  }
  var ETDAY = null;
  function etDay(epoch) {
    ETDAY = ETDAY || new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', weekday: 'short', month: 'short', day: 'numeric'});
    var p = {};
    ETDAY.formatToParts(new Date(epoch * 1000)).forEach(function (part) { p[part.type] = part.value; });
    return p.weekday + ' ' + p.month + ' ' + p.day + ', ' + etClock(epoch);
  }
  function stopAge(m) { return known(m.end.at) ? m.now - m.end.at : null; }
  function stopFacts(m) {
    var states = m.visits.map(function (v) { return v.state; });
    var path = states.length && states[states.length - 1] === m.end.state ? states.slice(0, -1) : states;
    return {hops_before: Math.max(0, path.length - 1), path: path};
  }
  function hopsText(n) { return n + (n === 1 ? ' hop' : ' hops'); }
  function known(x) { return x !== null && x !== undefined; }
  function reading(x, fmt) { return known(x) ? fmt(x) : 'no reading'; }
  function howOf(m) { return DETAIL.how[m.end.how]; }
  function tile(parent, value, label, cls) {
    var t = add(parent, el('div', 'jd-tile'));
    var b = add(t, el('b', cls || null));
    if (typeof value === 'string') b.textContent = value; else add(b, value);
    span(t, null, label);
    return b;
  }
  function motionOf(r, m) { return WAITING[m.state] ? 'waiting' : PX.state(r); }
  function holdsStill(motion) {
    return !PX.table.effects[(PX.table.states[motion] || PX.table.states.unknown).effect];
  }
  var TILES = {
    elapsed: function (box, r) { ticking(tile(box, '', r.device ? 'T+ on ' + r.device : 'T+ on this device'), r.elapsed_seconds); },
    heartbeat: function (box, r) {
      var hb = r.heartbeat_age_seconds;
      var tone = DETAIL.hb[PX.state(r)];
      if (hb === null || hb === undefined) tile(box, 'not started', 'last heartbeat', tone);
      else ticking(tile(box, '', 'last heartbeat', tone), hb, '', ' ago');
    },
    waiting: function (box, r) { ticking(tile(box, '', 'waiting'), r.age_seconds); },
    not_started: function (box) { tile(box, 'not started', 'last heartbeat'); },
    round: function (box, r) {
      var rnd = roundOf(r);
      if (!rnd) { tile(box, 'no round', 'revise round'); return; }
      var b = tile(box, rnd[0] + ' / ' + rnd[1], 'revise round');
      var pips = add(b, el('span', 'jd-pips'));
      pips.setAttribute('aria-hidden', 'true');
      for (var i = 0; i < rnd[1]; i++) span(pips, i < rnd[0] - 1 ? 'done' : i === rnd[0] - 1 ? 'now' : null);
    },
    record_round: function (box, r) { tile(box, r.flow.round === null ? 'no round' : String(r.flow.round), 'revise round'); },
    in_state: function (box, r, m) { ageTile(box, m.state_age_seconds, 'in ' + m.state); },
    stopped_for: function (box, r, m) {
      var age = stopAge(m);
      if (age === null) tile(box, 'no reading', 'time stopped');
      else ticking(tile(box, '', 'time stopped', 'bad'), age);
    },
    hops_before: function (box, r, m) { tile(box, hopsText(stopFacts(m).hops_before), 'before it stopped'); },
    stop_round: function (box, r) {
      var n = r.flow.round;
      if (!known(n)) tile(box, 'no round', 'revise round');
      else if (n) tile(box, String(n), 'revise round');
      else tile(box, 'none', 'revise round', 'soft');
    },
    hops: function (box, r, m) { tile(box, m.hops + ' hops', m.off_chart_count + ' off-chart'); },
    total: function (box, r, m) { tile(box, reading(m.end.intake_to_ship_seconds, dur), 'total, intake to ' + howOf(m)[1]); },
    rounds_done: function (box, r, m) {
      var n = m.end.revise_rounds;
      if (!known(n)) { tile(box, 'no round', 'revise rounds'); return; }
      var pips = add(tile(box, String(n), 'revise rounds'), el('span', 'jd-pips'));
      pips.setAttribute('aria-hidden', 'true');
      for (var i = 0; i < n; i++) span(pips, 'done');
    },
    cost: function (box, r, m) {
      var end = m.end;
      if (known(end.cost_usd)) tile(box, dollars(end.cost_usd), 'cost, ' + end.jobs + (end.jobs === 1 ? ' job' : ' jobs'));
    },
    spend: function (box, r, m) {
      if (known(m.end.cost_usd)) TILES.cost(box, r, m);
      else tile(box, 'no reading', 'cost');
    },
    jobs: function (box, r, m) {
      var n = m.visits.reduce(function (a, v) { return a + (v.jobs || []).length; }, 0);
      tile(box, String(n), n === 1 ? 'job run' : 'jobs run');
    }
  };
  function ageTile(box, age, label) {
    if (age === null || age === undefined) tile(box, 'no reading', label);
    else ticking(tile(box, '', label), age);
  }
  function troubleChips(title, r) {
    var jobState = stateChip(r);
    if (jobState) add(title, jobState);
    if (r.overdue) add(title, chip('OVERDUE', 'bad'));
    if (r.retries) add(title, chip('retried ' + r.retries + 'x'));
  }
  function trackerText(r) {
    var source = String(r.source), pr = String(r.pr);
    var first = r.tracker === 'linear' ? String(r.ticket_id) : /^#[0-9]+$/.test(source) ? 'issue ' + source : '';
    var refs = [first, /^[0-9]+$/.test(pr) ? 'PR #' + pr : ''].filter(Boolean).join(' · ');
    return [DETAIL.trackers[r.tracker], refs].filter(Boolean).join(' ');
  }
  function trackerSpan(title, r, tail) {
    var text = trackerText(r);
    if (tail === 'queued') {
      ticking(span(title, 'tracker'), r.age_seconds, [text, 'queued for ' + r.recipient].filter(Boolean).join(' · ') + ' · ');
      return;
    }
    text = [text, tail === 'device' && r.device ? 'on ' + r.device : ''].filter(Boolean).join(' · ');
    if (text) span(title, 'tracker', text);
  }
  function stateLine(who, r, m, motion) {
    var action = String(r.action || '');
    var line = add(who, el('p', 'line'));
    var parts = 0;
    function sep() { if (parts++) line.appendChild(document.createTextNode(' · ')); }
    if (m.state) { sep(); line.appendChild(document.createTextNode('now ')); add(line, el('b', null, m.state)); }
    var rnd = roundOf(r);
    if (rnd) { sep(); line.appendChild(document.createTextNode('round ' + rnd[0] + ' of ' + rnd[1])); }
    if (m.state && m.state_age_seconds !== null) { sep(); ticking(add(line, el('span')), m.state_age_seconds, '', ' in ' + m.state); }
    if (!parts) line.textContent = 'state not recorded';
    var verb = add(who, el('div', 'jd-verb'));
    var glyph = span(verb, 'glyph');
    glyph.setAttribute('aria-hidden', 'true');
    [0, 1, 2, 3].forEach(function (i) { span(glyph, i === 2 ? 'lit' : null); });
    var verbs = PX.table.actions.hasOwnProperty(motion) ? DETAIL.verbs[motion] : null;
    if (verbs) span(verb, 'verb', verbs[Math.floor(Date.now() / 4000) % verbs.length] + '…');
    if (action) span(verb, 'phase', action.toUpperCase());
  }
  function startedClock(m) {
    var start = firstStart(m);
    return start === null ? null : 'started ' + etClock(start);
  }
  function endedClock(m) { return known(m.end.at) ? howOf(m)[0] + ' ' + etClock(m.end.at) : null; }
  function shippedLine(who, r, m) {
    var end = m.end, how = howOf(m), n = end.revise_rounds, took = end.intake_to_ship_seconds;
    var line = add(who, el('p', 'line'));
    add(line, el('b', 'ok', how[0]));
    if (known(end.at)) {
      line.appendChild(document.createTextNode(' '));
      ticking(add(line, el('span')), m.now - end.at, '', ' ago');
    }
    [known(n) ? n + ' revise round' + (n === 1 ? '' : 's') : '',
     known(took) ? dur(took) + ' from intake to ' + how[1] : ''].forEach(function (p) {
      if (p) line.appendChild(document.createTextNode(' · ' + p));
    });
    var when = add(who, el('div', 'jd-when'));
    span(when, 'mark').setAttribute('aria-hidden', 'true');
    var start = intakeAt(m);
    span(when, null, [start === null ? '' : 'intake ' + etClock(start), endedClock(m)].filter(Boolean).join(' · '));
  }
  function stoppedClock(m) { return known(m.end.at) ? 'stopped ' + etDay(m.end.at) : null; }
  function stoppedLine(who, r, m) {
    var end = m.end, age = stopAge(m);
    var line = add(who, el('p', 'line'));
    add(line, el('b', 'bad', end.state));
    if (end.stopped_in) line.appendChild(document.createTextNode(' in ' + end.stopped_in));
    if (age !== null) {
      line.appendChild(document.createTextNode(' for '));
      ticking(add(line, el('span')), age);
    }
    var when = add(who, el('div', 'jd-when stop'));
    span(when, 'mark').setAttribute('aria-hidden', 'true');
    span(when, null, ['no job running', stoppedClock(m)].filter(Boolean).join(' · '));
  }
  var LINES = {
    state: {crumb: startedClock, chip: function () {}, body: stateLine},
    shipped: {crumb: endedClock, chip: function (title, m) { add(title, chip(howOf(m)[0], 'ok')); }, body: shippedLine},
    stopped: {crumb: stoppedClock, chip: function (title, m) { add(title, chip(m.end.state, 'bad')); }, body: stoppedLine}
  };
  function hero(c, strip, label, tags, tiles, line) {
    var r = c.r, m = c.m;
    var sec = el('section', 'jd-hero');
    add(sec, strip);
    var body = add(sec, el('div', 'body'));
    var who = add(body, el('div', 'who'));
    var title = add(who, el('div', 'title'));
    add(title, el('h1', null, label));
    if ('recipient' in r) add(title, bot(r.recipient));
    LINES[line].chip(title, m);
    tags(title);
    LINES[line].body(who, r, m, c.motion);
    var box = add(body, el('div', 'jd-tiles'));
    tiles.forEach(function (name) { TILES[name](box, r, m); });
    return sec;
  }
  function jdPanel(cls, slot, title, count, id) {
    var sec = el('section', 'jd-panel' + (cls ? ' ' + cls : ''));
    if (id) sec.setAttribute('id', id);
    sec.setAttribute('data-sec', slot);
    var h = add(sec, el('h2'));
    span(h, 't', title);
    span(h, 'count', count);
    return sec;
  }
  function keepOpen(box, key) {
    box.setAttribute('data-key', key);
    box.open = !!openDetails[key];
    box.addEventListener('toggle', function () { openDetails[key] = box.open; });
  }
