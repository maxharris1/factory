  var STORY = __STORY__;
  function storyAddress() {
    return new URLSearchParams(String(location.search || '')).get('ticket') || null;
  }
  function anyOf(names) {
    var seen = names.filter(function (n, i) { return names.indexOf(n) === i; });
    return seen.length > 1 ? seen.slice(0, -1).join(', ') + ' or ' + seen[seen.length - 1] : seen[0];
  }
  function storyWhere(kind, r, m) {
    var where = m.state ? ' in ' + m.state : '';
    if (kind === 'running') {
      var rnd = roundOf(r);
      return r.recipient + ' runs the ' + r.action + ' job' + where + (rnd ? ', round ' + rnd[0] + ' of ' + rnd[1] : '') +
        (r.device ? ', on ' + r.device : '') + '.';
    }
    if (kind === 'queued') return 'The ' + r.action + ' job waits for ' + r.recipient + where + '.';
    if (kind === 'shipped') return 'It shipped, ' + howOf(m)[0] + (known(m.end.at) ? ' ' + etDay(m.end.at) : '') + '.';
    if (kind === 'stopped') return 'It stopped as ' + m.end.state + (m.end.stopped_in ? ' in ' + m.end.stopped_in : '') + '.';
    return 'No job runs. ' + (m.state ? 'It waits in ' + m.state + '.' : 'Its state is not recorded.');
  }
  function storyHow(m) {
    var v = m.visits, n = v.length;
    if (!n) return 'No transitions are recorded.';
    if (n === 1) return 'It arrived in ' + v[0].state + '.';
    var last = v[n - 1], why = last.reason && !last.off_chart ? ' (' + last.reason + ')' : '';
    return 'It went from ' + v[n - 2].state + ' to ' + last.state + why + ', ' + hopsText(m.hops) + ' in all.';
  }
  function storyNext(m) {
    if (m.ended === 'shipped') return 'Nothing. It shipped.';
    if (m.ended === 'stopped') {
      var ways = m.ways_out.map(function (w) { return w.to; });
      return ways.length ? 'A person can move it to ' + anyOf(ways) + '.' : 'Nothing. No way out is on the chart.';
    }
    if (m.next.length) return 'It can go to ' + anyOf(m.next.map(function (n) { return n.to; })) + '.';
    return m.state ? 'Nothing. ' + m.state + ' is the end.' : 'Nothing. Its state is not recorded.';
  }
  function storySay(who, kind, r, m) {
    var say = add(who, el('div', 'st-say'));
    [['Where it is.', storyWhere(kind, r, m)], ['How it got here.', storyHow(m)],
     ['What comes next.', storyNext(m)]].forEach(function (line) {
      var p = add(say, el('p'));
      add(p, el('b', null, line[0]));
      p.appendChild(document.createTextNode(' ' + line[1]));
    });
  }
  function storyArticle(found, d) {
    var spec = DETAIL.kinds[found.kind], r = found.row, line = spec.line || 'state';
    var c = detailContext(found.address, r, d, spec.started);
    c.still = spec.still;
    c.m.now = c.generated;
    var art = el('article', 'jobpage ticketpage st-page');
    art.setAttribute('data-ticket', found.address);
    var nav = add(art, el('nav', 'jd-crumb'));
    nav.setAttribute('aria-label', 'Breadcrumb');
    add(nav, link(null, 'tickets.html')).textContent = 'Tickets';
    span(nav, null, '/').setAttribute('aria-hidden', 'true');
    span(nav, 'here', tileLabel(r));
    var clock = LINES[line].crumb(c.m);
    if (clock !== null) span(nav, 'job', clock);
    addGh(nav, r);
    var who = null, tags = heroTags(found, spec);
    add(art, hero(c, heroStrip('story-hero', c, spec), tileLabel(r), function (title) { who = title.parentNode; tags(title); },
                  found.ticket, STORY.tiles[found.kind], line));
    storySay(who, found.kind, r, c.m);
    c.jp = journeyPanel(r, c.m, c.hitButtons, c.scales, c.s.scale);
    add(art, c.jp.sec);
    wireJourney(art, c);
    return art;
  }
  function renderStory(d) {
    var view = byId('storyview');
    if (!view) return;
    var address = storyAddress();
    loadRecords(d, address);
    tickers.push({run: function () { loadRecords(latest, storyAddress()); }});
    var found = address === null ? null : resolveTicket(d, address, RECORDS.tickets);
    view.replaceChildren(found ? storyArticle(found, d) : noTicket(d, address, RECORDS.tickets, 'tickets.html', 'Tickets page'));
  }
