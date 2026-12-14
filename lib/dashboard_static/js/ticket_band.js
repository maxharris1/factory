  var BAND = __BAND__;
  var BAND_QA = {PASS: 'passed', FAIL: 'failed'};
  var BAND_OPEN = {};
  var BAND_ACT = {};
  var BAND_REFUSED = {};
  var BAND_ENDED = {};
  var BAND_TONE = {ok: 'ok', 'approve-plan': 'ok', retry: 'ok', resume: 'ok', 'request-changes': 'warn', 'waive-qa': 'warn'};
  var BAND_WHEN = {
    ok: 'If you press Merge OK',
    'request-changes': 'If you request changes',
    'rerun-qa': 'If you re-run QA',
    'approve-plan': 'If you approve the plan as-is',
    split: 'If you split this ticket',
    'change-criterion': 'If you change the criterion',
    'another-round': 'If you grant another round',
    'another-round unsat': 'If you start a fix round',
    overrule: 'If you overrule the finding',
    'split-stop': 'If you split this ticket',
    answer: 'If you answer',
    'answer qa-parked': 'If you resume QA',
    retry: 'If you requeue',
    resume: 'If you resume',
    'waive-qa': 'If you waive QA',
    close: 'If you close this ticket',
    'hand-off': 'If you hand off this ticket',
  };
  function bandFact(v) { return known(v) && v !== 'unknown' ? String(v) : null; }
  function bandCellText(j, live) {
    var x = j.exposure || {}, round = bandFact(x.round), harness = bandFact(x.harness) || j.recipient;
    var qa = j.qa && known(j.qa.result) ? bandQa(j.qa.result) : null;
    return [j.action, round && 'r' + round, harness !== j.action && harness, qa, live && 'live'].filter(Boolean).join(' ');
  }
  function bandQa(result) { return BAND_QA[result] || String(result).toLowerCase(); }
  function bandSentence(found, m) {
    var wait = found.ticket && found.ticket.wait;
    if (wait) return 'Waiting on you: ' + String(wait.why).replace(/-/g, ' ');
    var state = m.state ? m.state.charAt(0).toUpperCase() + m.state.slice(1) : 'Its state is not recorded';
    var rnd = found.kind === 'running' && roundOf(found.row);
    return state + (rnd ? ', round ' + rnd[0] + ' of ' + rnd[1] : '');
  }
  function bandJourney(m) {
    if (m.ended === 'shipped') return dur(m.end.intake_to_ship_seconds);
    var start = firstStart(m);
    return start === null ? dur(null) : dur(m.now - start);
  }
  function bandCi(card) {
    if (!card) return ['no CI'];
    return card.progress.failed ? [card.progress.failed + ' failed', 'tb-bad'] : [card.progress.passed + ' passed'];
  }
  function bandNext(m, found) {
    if (m.ended === 'shipped') return 'shipped';
    if (found && found.ticket && found.ticket.wait) return 'your call';
    if (m.ended === 'stopped') return m.ways_out.length ? 'your call' : 'no way out';
    var n = m.hops_to_shipped;
    return known(n) ? n + (n === 1 ? ' step' : ' steps') + ' to ship' : 'no way to ship';
  }
  function bandFactOf(parent, label, fact, cls, slot) {
    var f = add(parent, el(slot ? 'button' : 'span', slot ? 'tb-fact tb-toggle' : 'tb-fact'));
    if (slot) {
      f.setAttribute('data-band', slot);
      f.setAttribute('type', 'button');
      f.setAttribute('aria-expanded', 'false');
    }
    span(f, 'tb-label', label);
    span(f, cls ? 'tb-val ' + cls : 'tb-val', fact);
    return f;
  }
  function bandState(found, m, d) {
    var line = el('div', 'tb-state'), wait = !!(found.ticket && found.ticket.wait);
    var say = add(line, el(wait ? 'button' : 'span', wait ? 'tb-say tb-wait' : 'tb-say', bandSentence(found, m)));
    if (wait) {
      say.setAttribute('type', 'button');
      say.setAttribute('data-band', 'next');
      say.setAttribute('aria-expanded', 'false');
    }
    var ci = bandCi(storyCiCard(d, found.row));
    bandFactOf(line, 'journey', bandJourney(m), null, 'journey');
    bandFactOf(line, 'CI', ci[0], ci[1], 'checks');
    bandFactOf(line, 'what can happen next', bandNext(m, found), null, 'next');
    var qa = found.qa && found.qa[0], spend = found.ticket && found.ticket.spend;
    var verdict = !qa ? 'not run yet' : known(qa.result) ? bandQa(qa.result) : String(qa.state);
    bandFactOf(line, 'QA', verdict, qa && qa.result === 'FAIL' ? 'tb-bad' : null)
      .classList.add('tb-right');
    bandFactOf(line, 'cost so far', spend && known(spend.cost_usd) ? dollars(spend.cost_usd) : 'no reading');
    return line;
  }
  function bandSections(band, line, key, panels) {
    function show(open) {
      BAND_OPEN[key] = open;
      [].forEach.call(line.children, function (t) {
        var slot = t.getAttribute('data-band');
        if (slot) t.setAttribute('aria-expanded', String(slot === open));
      });
      panels.forEach(function (p) { p.hidden = p.getAttribute('data-sec') !== open; });
    }
    line.addEventListener('click', function (ev) {
      var t = ev.target.closest('button'), slot = t && t.getAttribute('data-band');
      if (slot) show(BAND_OPEN[key] === slot ? null : slot);
    });
    panels.forEach(function (p) { add(band, p); });
    show(BAND_OPEN[key] || null);
  }
  function bandActState(address, t, session) {
    var wk = t && t.wait ? inWaitKey(t) : '', st = BAND_ACT[address];
    if (!st || st.waitKey !== wk || st.session !== session) {
      st = BAND_ACT[address] = {
        waitKey: wk, session: session, asking: null, box: null, sendBtn: null,
        phase: null, action: null, sentence: '', url: '', reqId: 0
      };
    }
    return st;
  }
  function bandActLabel(name, opt) {
    var base = (STORY.actionLabels && STORY.actionLabels[name]) || (opt && opt.label) || name;
    return inNeedsWords(name) ? base + '…' : base;
  }
  function bandWhenText(t, name, label) {
    var why = t && t.wait ? t.wait.why : '';
    return BAND_WHEN[name + ' ' + why] || BAND_WHEN[name] || ('If you choose ' + label);
  }
  function bandActReset(st) {
    st.phase = null;
    st.asking = null;
    st.sentence = '';
    st.url = '';
  }
  function bandActRefuse(st, session, res) {
    BAND_REFUSED[session] = inRefusal(res) + ' Nothing was posted.';
    bandActReset(st);
    if (latest) render(latest);
  }
  function bandActEnd(address, st, sentence) {
    BAND_ENDED[address] = sentence;
    bandActReset(st);
    ghSet(false, {});
  }
  function bandActPost(address, t, st, name, words, reqId, session) {
    ghPost('/api/act', inActBody(t, name, words), true).then(function (res) {
      if (BAND_ACT[address] !== st || st.reqId !== reqId) return;
      if (res.error === 'not-approver') { bandActRefuse(st, session, res); return; }
      var out = inOutcome(res, t);
      if (out.kind === 'ended') { bandActEnd(address, st, out.sentence); return; }
      if (out.kind === 'posted') {
        st.phase = 'posted';
        st.sentence = out.sentence;
        st.url = out.url || '';
        st.asking = null;
        if (st.box) st.box.value = '';
      } else {
        st.phase = 'error';
        st.sentence = out.sentence;
        st.url = '';
      }
      if (latest) render(latest);
    });
  }
  function bandActSend(address, t, st, name, words, session) {
    if (st.phase === 'sending' || st.phase === 'posted') return;
    var needHead = inHeadBound(name) && !inHeadSha(t), refs = needHead ? ghRefs(t) : null;
    if (needHead && (!refs || !refs.pr)) {
      st.phase = 'error';
      st.sentence = 'This ticket has no PR, so there is no head to act on.';
      st.url = '';
      if (latest) render(latest);
      return;
    }
    var reqId = ++st.reqId;
    st.phase = 'sending';
    st.action = name;
    st.sentence = '';
    st.url = '';
    if (latest) render(latest);
    if (!needHead) { bandActPost(address, t, st, name, words, reqId, session); return; }
    ghPost('/api/head', {repo: refs.repo, pr: Number(refs.pr)}, true).then(function (res) {
      if (BAND_ACT[address] !== st || st.reqId !== reqId) return;
      var head = String((res.data && res.data.head) || '');
      if (res.ok && SHA.test(head)) {
        inHeadAdopt(t, head);
        bandActPost(address, t, st, name, words, reqId, session);
      } else if (inSignedOut(res)) bandActEnd(address, st, IN_ENDED);
      else if (res.error === 'not-approver') bandActRefuse(st, session, res);
      else {
        st.phase = 'error';
        st.sentence = 'The dashboard could not read the PR head. Try again.';
        st.url = '';
        if (latest) render(latest);
      }
    });
  }
  function bandAskPanel(address, t, st, name, opt, session) {
    var ask = el('div', 'tb-ask'), busy = st.phase === 'sending' || st.phase === 'posted';
    if (!st.box) {
      st.box = el('textarea', 'tb-ask-box');
      st.box.value = '';
      st.box.addEventListener('input', function () {
        if (st.sendBtn) st.sendBtn.disabled = st.phase === 'sending' || st.phase === 'posted' || !st.box.value.trim();
      });
    }
    var prompt = (opt && opt.ask) || 'Your note';
    st.box.setAttribute('aria-label', prompt);
    st.box.setAttribute('placeholder', prompt);
    st.box.disabled = busy;
    add(ask, st.box);
    var bar = add(ask, el('div', 'tb-ask-bar'));
    var send = add(bar, el('button', 'tb-act' + (BAND_TONE[name] ? ' ' + BAND_TONE[name] : ''), 'Send'));
    send.setAttribute('type', 'button');
    send.disabled = busy || !st.box.value.trim();
    send.addEventListener('click', function () {
      if (!st.box.value.trim()) return;
      bandActSend(address, t, st, name, st.box.value, session);
    });
    st.sendBtn = send;
    var cancel = add(bar, el('button', 'tb-act', 'Cancel'));
    cancel.setAttribute('type', 'button');
    cancel.disabled = st.phase === 'sending';
    cancel.addEventListener('click', function () {
      st.asking = null;
      if (latest) render(latest);
    });
    return ask;
  }
  function bandNextPanel(found, m) {
    var t = found.ticket, address = found.address, session = storyHoldSession();
    if (GH.login) delete BAND_ENDED[address];
    var actions = t && t.wait && Array.isArray(t.actions) ? t.actions : [];
    var refused = GH.login ? (BAND_REFUSED[session] || '') : '';
    var ended = !GH.login ? (BAND_ENDED[address] || '') : '';
    var canAct = !!GH.login && !refused;
    var st = bandActState(address, t, session);
    var hasRows = actions.length > 0 || m.next.length > 0;
    var sub = !hasRows || (!m.state && !actions.length) ? 'no way out'
      : actions.length ? actions.length + (actions.length === 1 ? ' action' : ' actions') + (m.state ? ' in ' + m.state : '')
      : m.next.length + (m.next.length === 1 ? ' way' : ' ways') + ' out of ' + m.state;
    var sec = jdPanel(null, 'next', 'What can happen next', sub);
    if (!hasRows) {
      add(sec, el('p', 'empty', !m.state ? 'state not recorded' : 'no way out: this ticket is finished'));
      return sec;
    }
    var list = add(sec, el('div', 'tb-next'));
    var busy = st.phase === 'sending' || st.phase === 'posted';
    actions.forEach(function (name) {
      var opt = inOption(t, name), label = bandActLabel(name, opt);
      var row = add(list, el('div', 'tb-next-row'));
      span(row, 'tb-next-when', bandWhenText(t, name, label));
      if (opt && opt.consequence) span(row, 'tb-next-then', '→ ' + opt.consequence);
      if (canAct) {
        var btn = add(row, el('button', 'tb-act' + (BAND_TONE[name] ? ' ' + BAND_TONE[name] : ''), label));
        btn.setAttribute('type', 'button');
        btn.setAttribute('data-band-act', name);
        btn.disabled = busy;
        if (inNeedsWords(name)) {
          btn.setAttribute('aria-expanded', String(st.asking === name));
          btn.addEventListener('click', function () {
            st.asking = st.asking === name ? null : name;
            if (latest) render(latest);
            if (st.asking && st.box && st.box.focus) st.box.focus();
          });
        } else {
          btn.addEventListener('click', function () { bandActSend(address, t, st, name, '', session); });
        }
      }
      if (canAct && st.asking === name) add(list, bandAskPanel(address, t, st, name, opt, session));
    });
    m.next.forEach(function (n) {
      var row = add(list, el('div', 'tb-next-row'));
      span(row, 'tb-next-when', 'If ' + n.label);
      var then = span(row, 'tb-next-then', '→ ');
      span(then, 'tb-next-to ' + n.kind, n.to);
    });
    var note = refused || ended || st.sentence;
    if (note) {
      var tone = refused || ended || st.phase !== 'posted' ? 'bad' : 'ok';
      var out = add(sec, el('p', 'tb-act-out ' + tone, note));
      out.setAttribute('role', 'status');
      if (!refused && !ended && st.url) {
        add(out, document.createTextNode(' '));
        ghOut(out, st.url, st.url);
      }
    }
    return sec;
  }
  function ticketBand(found, m, d, sel, panels) {
    panels = panels.map(function (p) { return p.getAttribute('data-sec') === 'next' ? bandNextPanel(found, m) : p; });
    var r = found.row, label = tileLabel(r), band = el('section', 'tb-band');
    band.setAttribute('aria-label', 'Ticket ' + label);
    var head = add(band, el('div', 'tb-head'));
    span(head, 'tb-id', label);
    var title = found.ticket && found.ticket.title, titled = title ? span(head, 'tb-title', title) : null;
    if (titled) titled.setAttribute('title', title);
    var opener = add(band, el('button', 'tb-open', label));
    opener.type = 'button';
    opener.setAttribute('aria-haspopup', 'dialog');
    var strip = add(band, el('ol', 'tb-strip'));
    strip.setAttribute('aria-label', 'Runs, oldest first');
    var running = found.kind === 'running' ? fullJobId(r.job_parts) : null, current = null, last = null;
    var picked = sel.kind === 'job' ? sel.id : sel.job || null, href = '#t=' + encodeURIComponent(found.address) + '&job=';
    storyOrder(m.visits).forEach(function (v) {
      (v.jobs || []).forEach(function (j) {
        var id = fullJobId(j.job_parts), live = running !== null && !j.finished && id === running;
        var text = bandCellText(j, live);
        last = add(strip, el('li', live ? 'tb-cell live' : 'tb-cell', id ? null : text));
        if (id) add(last, link('tb-pick', href + id)).textContent = text;
        if (picked ? id === picked : live) current = last;
      });
    });
    if (!last) add(strip, el('li', 'tb-empty', 'no runs yet'));
    if (current || last) (current || last).setAttribute('aria-current', 'true');
    var then = BAND.then[BAND.lane[m.state]] || [];
    if (then.length) add(strip, el('li', 'tb-sep', 'then')).setAttribute('aria-hidden', 'true');
    then.forEach(function (step) { add(strip, el('li', 'tb-cell tb-then', step)); });
    var state = add(band, bandState(found, m, d)), lend = [titled, state].concat(panels);
    bandSections(band, state, found.address, panels);
    opener.addEventListener('click', function () {
      rrSheet('band', 'Ticket ' + label, lend, function (ev) { STORY_CLICK(ev); });
    });
    rrSheetSwap('band', lend);
    return band;
  }
