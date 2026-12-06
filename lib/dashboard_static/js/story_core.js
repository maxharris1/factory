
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
