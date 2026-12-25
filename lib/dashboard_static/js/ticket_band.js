  var BAND = __BAND__;
  var BAND_QA = {PASS: 'passed', FAIL: 'failed'};
  var BAND_RUNS = {};
  var BAND_VERDICT = {APPROVE: 'approved', REVISE: 'changes asked'};
  var BAND_FLAG = {failed: 1, 'changes asked': 1};
  var BAND_LINEAR = 'https://linear.app/issue/';
  var BAND_OPEN = bandRead('mc-band-open');
  var BAND_SCALE = bandRead('mc-journey-scale');
  var BAND_ACT = {};
  var BAND_HEAD = {};
  var BAND_REFUSED = {};
  var BAND_ENDED = {};
  var TK_ACT = {};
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
  function bandSpan(s) { return s < 60 ? Math.floor(s) + 's' : s < 3600 ? Math.floor(s / 60) + 'm' : dur(s); }
  function bandOutcome(found, j) {
    if (j.qa && known(j.qa.result)) return bandQa(j.qa.result);
    var read = j.action === 'review' ? rrVerdict({found: found}, j.verdict) : null;
    return read ? BAND_VERDICT[read.verdict] || null : null;
  }
  function bandCellEnd(found, j, live) {
    if (live) return 'live';
    if (!j.finished) return null;
    return bandOutcome(found, j) || (known(j.elapsed_seconds) ? bandSpan(j.elapsed_seconds) : null);
  }
  function bandCellFill(cell, found, j, live) {
    var x = j.exposure || {}, round = bandFact(x.round), harness = bandFact(x.harness) || j.recipient;
    var end = bandCellEnd(found, j, live);
    if (live) span(cell, 'tb-dot').setAttribute('aria-hidden', 'true');
    add(cell, document.createTextNode(j.action + (round ? ' ' + round : '')));
    if (harness !== j.action) span(cell, 'tb-who ' + (BOTS[harness] ? harness : 'other'), ' ' + harness);
    if (end) span(cell, 'tb-end' + (live ? ' tb-live' : BAND_FLAG[end] ? ' tb-flag' : ''), ' · ' + end);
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
    if (found.row && found.row.venue === 'cloud' && found.row.recipient !== 'qa') {
      add(line, chip('☁ cloud', 'tb-cloud'));
    }
    var queue = found.ticket && found.ticket.merge_queue;
    if (queue) {
      add(line, link('tb-merge', 'tickets.html#merge-queue')).textContent =
        'Merge queue · ' + queue.position + ' of ' + queue.size + ' · ' + queue.label;
    }
    var ci = bandCi(storyCiCard(d, found.row));
    bandFactOf(line, 'journey', bandJourney(m), null, 'journey');
    bandFactOf(line, 'CI', ci[0], ci[1], 'checks');
    bandFactOf(line, 'what can happen next', bandNext(m, found), null, 'next');
    bandFactOf(line, 'project context', ctxCount(ctxOf(found)), null, 'context');
    var qa = found.qa && found.qa[0], spend = found.ticket && found.ticket.spend;
    var verdict = !qa ? 'not run yet' : known(qa.result) ? bandQa(qa.result) : String(qa.state);
    bandFactOf(line, 'QA', verdict, qa && qa.result === 'FAIL' ? 'tb-bad' : null)
      .classList.add('tb-right');
    bandFactOf(line, 'cost so far', spend && known(spend.cost_usd) ? dollars(spend.cost_usd) : 'no reading');
    return line;
  }
  function bandRead(key) {
    if (PAGE !== 'story') return null;
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function bandSave(key, value) {
    try {
      if (value === null) window.localStorage.removeItem(key);
      else window.localStorage.setItem(key, value);
    } catch (e) {}
  }
  function bandSections(band, line, panels, onOpen) {
    function show() {
      [].forEach.call(line.children, function (t) {
        var slot = t.getAttribute('data-band');
        if (slot) t.setAttribute('aria-expanded', String(slot === BAND_OPEN));
      });
      panels.forEach(function (p) { p.hidden = p.getAttribute('data-sec') !== BAND_OPEN; });
    }
    line.addEventListener('click', function (ev) {
      var t = ev.target.closest('button'), slot = t && t.getAttribute('data-band');
      if (slot) {
        BAND_OPEN = BAND_OPEN === slot ? null : slot;
        bandSave('mc-band-open', BAND_OPEN);
        show();
        if (BAND_OPEN === 'next') onOpen();
      }
    });
    panels.forEach(function (p) { add(band, p); });
    show();
  }
  function tkActKey(t) { return t && t.wait ? inWaitKey(t) : ''; }
  function tkActState(address, t, session) {
    var wk = tkActKey(t), st = TK_ACT[address];
    if (!st || st.waitKey !== wk || st.session !== session) {
      st = TK_ACT[address] = {waitKey: wk, session: session, phase: null, sentence: '', url: '', reqId: 0};
    }
    return st;
  }
  function tkActLocked(act) {
    return act.phase === 'sending' || act.phase === 'posted';
  }
  function bandIsQaWait(t) {
    var why = t && t.wait ? t.wait.why : '';
    return why === 'visual-qa-review' || why === 'qa-parked';
  }
  function bandQaRunId(found) {
    var t = found && found.ticket;
    if (t && t.visual_qa && t.visual_qa.run) return fullJobId(t.visual_qa.run);
    var qa = found && found.qa && found.qa[0];
    return qa && qa.run ? fullJobId(qa.run) : null;
  }
  function bandViewQa(found, session, sel) {
    if (!sel || sel.watch || (sel.kind !== 'qa' && sel.kind !== 'lane')) return null;
    if (!(GH.qaDetail && GH.login)) return null;
    if (sel.kind === 'qa') {
      if (TK.view === QA_RUN && TK.key === sel.key) {
        if (TK.view.status === 'ok') {
          return bandRunHead(found, session, sel.id, qaHead(TK.view.detail));
        }
        if (TK.view.status === 'error' || TK.view.status === 'gone') {
          return {phase: 'failed', head: null, sentence: ''};
        }
      }
      return {phase: 'reading', head: null, sentence: ''};
    }
    if (TK.view === QA_LANE && TK.key === sel.key && TK.view.detail) {
      return bandRunHead(found, session, sel.id, qaHead(TK.view.detail));
    }
    return GH.replay ? {phase: 'reading', head: null, sentence: ''} : null;
  }
  /* `ran` is the commit the QA run checked. The PR can be at another one, which an answer then finds out. */
  function bandRanHead(slot, head) {
    slot.phase = head ? 'read' : 'none';
    slot.head = slot.ran = head;
    if (!slot.base || slot.base === head) slot.base = slot.asked || head;
    return slot;
  }
  /* The commit of the QA run on the page, kept so that the reader's step outlives a poll. */
  function bandRunHead(found, session, id, head) {
    var key = bandHeadKey(found, session) + '|' + id, slot = BAND_HEAD[key];
    if (slot && slot.ran === head && slot.asked === inAskedHead(found.ticket)) return slot;
    return (BAND_HEAD[key] = bandRanHead(inHeadSlot(found.ticket, slot), head));
  }
  /* The PR was at another commit when the answer arrived. Once that needs the reader's step, the commit line says it. */
  function bandHeadMove(slot, res, out) {
    slot.head = String(res.data.head);
    return inHeadMoved(slot) ? '' : out.sentence;
  }
  function bandHeadKey(found, session) {
    var t = found.ticket;
    return [found.address, tkActKey(t), session, inPr(t)].join('|');
  }
  function bandHeadSlot(found, session, start, sel) {
    var fromView = bandViewQa(found, session, sel);
    if (fromView) return fromView;
    var t = found.ticket, address = found.address, qaWait = bandIsQaWait(t);
    var runId = qaWait && GH.qaDetail ? bandQaRunId(found) : null;
    var key = bandHeadKey(found, session), slot = BAND_HEAD[key];
    if (!start) return slot || {phase: 'idle', head: null, sentence: ''};
    if (slot && !slot.again && slot.run === runId && slot.asked === inAskedHead(t)) return slot;
    slot = BAND_HEAD[key] = Object.assign(inHeadSlot(t, slot), {run: runId});
    if (runId) {
      ghGet('/api/qa/runs/' + runId).then(function (res) {
        if (BAND_HEAD[key] !== slot || storyHoldSession() !== session) return;
        if (res.status === 200) {
          bandRanHead(slot, qaHead(res.data));
        } else if (inSignedOut(res)) {
          delete BAND_HEAD[key];
          bandActEnd(address, tkActState(address, t, session), bandActState(address, t, session), IN_READ_ENDED);
          return;
        } else if (res.error === 'not-approver') {
          delete BAND_HEAD[key];
          bandActRefuse(tkActState(address, t, session), bandActState(address, t, session), session, res);
          return;
        } else {
          slot.phase = 'failed';
          slot.sentence = "Could not load this QA run's head.";
        }
        if (latest) render(latest);
      });
      return slot;
    }
    var refs = ghRefs(t);
    if (!refs || !refs.pr) {
      slot.phase = 'none';
      slot.sentence = 'This ticket has no PR, so there is no head to act on.';
      return slot;
    }
    ghPost('/api/head', {repo: refs.repo, pr: Number(refs.pr)}, true).then(function (res) {
      if (BAND_HEAD[key] !== slot || storyHoldSession() !== session) return;
      var head = String((res.data && res.data.head) || '');
      if (res.ok && SHA.test(head)) {
        slot.phase = 'read';
        slot.head = head;
      } else if (inGithubRefused(res)) {
        slot.phase = 'signin';
        slot.sentence = IN_SIGN_IN_AGAIN;
      } else if (inSignedOut(res)) {
        delete BAND_HEAD[key];
        bandActEnd(address, tkActState(address, t, session), bandActState(address, t, session), IN_READ_ENDED);
        return;
      } else if (res.error === 'not-approver') {
        delete BAND_HEAD[key];
        bandActRefuse(tkActState(address, t, session), bandActState(address, t, session), session, res);
        return;
      } else {
        slot.phase = 'failed';
        slot.sentence = 'The dashboard could not read the PR head.';
      }
      if (latest) render(latest);
    });
    return slot;
  }
  /* Why there is no commit to answer for, with the way to go on. */
  function bandHeadStuck(box, slot) {
    add(box, el('span', null, slot.sentence));
    if (slot.phase === 'signin') rvAuth(add(box, el('span', 'rv-auth')), true);
    if (slot.phase === 'failed') {
      ghButton(box, 'Try again', function () {
        slot.again = true;
        render(latest);
      }, 'in-head-take');
    }
    return box;
  }
  function bandActState(address, t, session) {
    var wk = tkActKey(t), st = BAND_ACT[address];
    if (!st || st.waitKey !== wk || st.session !== session) {
      st = BAND_ACT[address] = {
        waitKey: wk, session: session, asking: null, askHead: null, box: null, ready: null, sentence: ''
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
    st.asking = null;
    st.askHead = null;
    st.sentence = '';
  }
  function bandActRefuse(act, st, session, res) {
    BAND_REFUSED[session] = inRefusal(res) + ' Nothing was posted.';
    act.phase = null;
    act.sentence = '';
    act.url = '';
    bandActReset(st);
    if (latest) render(latest);
  }
  function bandActEnd(address, act, st, sentence) {
    BAND_ENDED[address] = sentence;
    act.phase = null;
    act.sentence = '';
    act.url = '';
    bandActReset(st);
    ghSet(false, {});
  }
  function bandActSend(found, st, act, name, words, session, sel, shownHead) {
    var address = found.address, t = found.ticket;
    if (tkActLocked(act)) return;
    var needHead = inHeadBound(name), headInfo = needHead ? bandHeadSlot(found, session, false, sel) : null;
    if (needHead) {
      if (!shownHead) return;
      if (!headInfo || headInfo.head !== shownHead) {
        st.sentence = headInfo && headInfo.head
          ? 'The head changed to ' + headInfo.head.slice(0, 12) + '. Review it before acting.'
          : 'The head changed. Review the current run before acting.';
        if (latest) render(latest);
        return;
      }
    }
    var reqId = ++act.reqId;
    act.phase = 'sending';
    act.sentence = '';
    act.url = '';
    st.sentence = '';
    if (latest) render(latest);
    var body = inActBody(t, name, words);
    if (needHead) body.head = shownHead;
    ghPost('/api/act', body, true).then(function (res) {
      if (TK_ACT[address] !== act || act.reqId !== reqId || storyHoldSession() !== session) return;
      if (res.error === 'not-approver') { bandActRefuse(act, st, session, res); return; }
      var out = inOutcome(res, t);
      if (out.kind === 'ended') { bandActEnd(address, act, st, out.sentence); return; }
      if (out.kind === 'posted') {
        act.phase = 'posted';
        act.sentence = out.sentence;
        act.url = out.url || '';
        st.asking = null;
        st.askHead = null;
        st.sentence = '';
        if (st.box) st.box.value = '';
      } else {
        act.phase = null;
        if (out.kind === 'moved' && headInfo && res.data && SHA.test(String(res.data.head || ''))) {
          out.sentence = bandHeadMove(headInfo, res, out);
        }
        st.sentence = out.sentence;
      }
      if (latest) render(latest);
    });
  }
  function bandAskPanel(found, st, act, name, opt, session, sel, shownHead) {
    var ask = el('div', 'tb-ask'), needHead = inHeadBound(name);
    var locked = tkActLocked(act), off = needHead && !shownHead;
    if (!st.box) {
      st.box = el('textarea', 'tb-ask-box');
      st.box.value = '';
      st.box.addEventListener('input', function () {
        if (st.ready) st.ready();
      });
    }
    var prompt = (opt && opt.ask) || 'Your note';
    st.box.setAttribute('aria-label', prompt);
    st.box.setAttribute('placeholder', prompt);
    st.box.disabled = locked;
    add(ask, st.box);
    var bar = add(ask, el('div', 'tb-ask-bar'));
    var send = add(bar, el('button', 'tb-act' + (BAND_TONE[name] ? ' ' + BAND_TONE[name] : ''), 'Send'));
    send.setAttribute('type', 'button');
    st.ready = function () { send.disabled = locked || off || !st.box.value.trim(); };
    st.ready();
    send.addEventListener('click', function () {
      if (!st.box.value.trim()) return;
      bandActSend(found, st, act, name, st.box.value, session, sel, shownHead);
    });
    var cancel = add(bar, el('button', 'tb-act', 'Cancel'));
    cancel.setAttribute('type', 'button');
    cancel.disabled = act.phase === 'sending';
    cancel.addEventListener('click', function () {
      st.asking = null;
      st.askHead = null;
      if (latest) render(latest);
    });
    return ask;
  }
  function bandNextPanel(found, m, sel, d) {
    var t = found.ticket, address = found.address, session = storyHoldSession();
    if (GH.login) delete BAND_ENDED[address];
    var actions = t && t.wait && Array.isArray(t.actions) ? t.actions : [];
    if (sel && TK.key === sel.key && TK.view === QA_RUN) actions = qaRunActions(actions, TK.view.detail);
    var refused = GH.login ? (BAND_REFUSED[session] || '') : '';
    var ended = !GH.login ? (BAND_ENDED[address] || storyHoldEndedMessage(found, d)) : '';
    var canAct = !!GH.login && !refused;
    var st = bandActState(address, t, session);
    var act = tkActState(address, t, session);
    var needHead = canAct && actions.some(inHeadBound);
    var headInfo = needHead ? bandHeadSlot(found, session, BAND_OPEN === 'next', sel) : null;
    var headMoved = !!headInfo && inHeadMoved(headInfo);
    var shownHead = headInfo && headInfo.head && !headMoved ? headInfo.head : null;
    var signIn = !!headInfo && headInfo.phase === 'signin', waiveOff = !!headInfo && inWaiveOff(t, headInfo);
    /* The words stay through a move until the reader takes the new commit, but never go to another run's commit. */
    var other = shownHead && shownHead !== st.askHead && shownHead !== headInfo.seen;
    if (act.phase === 'posted' || (st.asking && st.askHead && other)) {
      st.asking = null;
      st.askHead = null;
    }
    var hasRows = actions.length > 0 || m.next.length > 0;
    var sub = !hasRows || (!m.state && !actions.length) ? 'no way out'
      : actions.length ? actions.length + (actions.length === 1 ? ' action' : ' actions') + (m.state ? ' in ' + m.state : '')
      : m.next.length + (m.next.length === 1 ? ' way' : ' ways') + ' out of ' + m.state;
    var sec = jdPanel(null, 'next', 'What can happen next', sub);
    if (!hasRows) {
      add(sec, el('p', 'empty', !m.state ? 'state not recorded' : 'no way out: this ticket is finished'));
      if (refused || ended) {
        var endedOut = add(sec, el('p', 'tb-act-out bad', refused || ended));
        endedOut.setAttribute('role', 'status');
        if (ended && GH.on) rvAuth(add(sec, el('div', 'rv-auth')));
      }
      if (canAct) bandControls(sec, found, d, sel);
      return sec;
    }
    var list = add(sec, el('div', 'tb-next'));
    actions.forEach(function (name) {
      var opt = inOption(t, name), label = bandActLabel(name, opt);
      var row = add(list, el('div', 'tb-next-row'));
      span(row, 'tb-next-when', bandWhenText(t, name, label));
      if (opt && opt.consequence) span(row, 'tb-next-then', '→ ' + opt.consequence);
      if (canAct) {
        var locked = signIn || tkActLocked(act) || (inHeadBound(name) && !shownHead) || (name === 'waive-qa' && waiveOff);
        var btn = add(row, el('button', 'tb-act' + (BAND_TONE[name] ? ' ' + BAND_TONE[name] : ''), label));
        btn.setAttribute('type', 'button');
        btn.setAttribute('data-band-act', name);
        btn.disabled = locked;
        if (inNeedsWords(name)) {
          btn.setAttribute('aria-expanded', String(st.asking === name));
          btn.addEventListener('click', function () {
            if (tkActLocked(act) || (inHeadBound(name) && !shownHead)) return;
            st.asking = st.asking === name ? null : name;
            st.askHead = st.asking && inHeadBound(name) ? shownHead : null;
            if (latest) render(latest);
            if (st.asking && st.box && st.box.focus) st.box.focus();
          });
        } else {
          btn.addEventListener('click', function () {
            bandActSend(found, st, act, name, '', session, sel, shownHead);
          });
        }
      }
      if (canAct && st.asking === name) add(list, bandAskPanel(found, st, act, name, opt, session, sel, shownHead));
    });
    m.next.forEach(function (n) {
      var row = add(list, el('div', 'tb-next-row'));
      span(row, 'tb-next-when', 'If ' + n.label);
      var then = span(row, 'tb-next-then', '→ ');
      span(then, 'tb-next-to ' + n.kind, n.to);
    });
    if (needHead && shownHead && !waiveOff) {
      add(sec, el('p', 'tb-act-head', 'Your answer is tied to head ' + shownHead.slice(0, 12) + '.'));
    }
    if (headMoved || waiveOff) inHeadSay(add(sec, el('p', 'tb-act-head')), t, headInfo, function () { render(latest); });
    var actNote = tkActLocked(act) ? act.sentence : '';
    var note = refused || ended || actNote || st.sentence;
    if (note) {
      var posted = !refused && !ended && act.phase === 'posted';
      var out = add(sec, el('p', 'tb-act-out ' + (posted ? 'ok' : 'bad'), note));
      out.setAttribute('role', 'status');
      if (posted && act.url) {
        add(out, document.createTextNode(' '));
        ghOut(out, act.url, act.url);
      }
      if (ended && GH.on) rvAuth(add(sec, el('div', 'rv-auth')));
    }
    if (headInfo && headInfo.sentence && !actNote) {
      bandHeadStuck(add(sec, el('p', 'tb-act-out bad')), headInfo).setAttribute('role', 'status');
    }
    if (canAct) bandControls(sec, found, d, sel);
    return sec;
  }
  function bandHeadStops(found, sel) {
    if (!GH.steer || !sel || sel.kind !== 'job' || found.kind !== 'running' || found.row.stoppable !== true) return false;
    var id = fullJobId(found.row.job_parts);
    return sel.id === null || sel.id === id;
  }
  function bandControls(sec, found, d, sel) {
    var box = el('div', 'tb-controls');
    if (!bandHeadStops(found, sel)) storyStop(box, found, d);
    var hold = storyHold(found, d), venue = storyVenue(found, d), comment = storyComment(found.row, 'band', found.address);
    if (hold) add(box, hold);
    if (venue) add(box, venue);
    if (comment) add(box, comment);
    if (box.children.length) add(sec, box);
  }
  function bandOut(box, url, text) {
    var a = add(box, link(null, url));
    a.setAttribute('rel', 'noopener noreferrer');
    a.setAttribute('target', '_blank');
    a.textContent = text;
  }
  function bandLinks(head, r) {
    var linear = r.tracker === 'linear';
    var refs = ghRefs({repo: r.repo, source: linear ? null : r.source || '#' + r.ticket_id, pr: r.pr});
    var issue = linear && HOLD_LINEAR.test(String(r.ticket_id)) ? BAND_LINEAR + r.ticket_id
      : refs && refs.issue ? GH_WEB + refs.repo + '/issues/' + refs.issue : null;
    if (!issue && !(refs && refs.pr)) return;
    var box = span(head, 'tb-links');
    if (issue) bandOut(box, issue, 'issue ↗');
    if (refs && refs.pr) ghOut(box, GH_WEB + refs.repo + '/pull/' + refs.pr, 'PR #' + refs.pr + ' ↗');
  }
  function bandJobHref(address, id) { return '#t=' + encodeURIComponent(address) + '&job=' + id; }
  function bandPicked(sel) { return sel.kind === 'job' ? sel.id : sel.job; }
  function ticketBand(found, m, d, sel, panels) {
    panels = panels.map(function (p) { return p.getAttribute('data-sec') === 'next' ? bandNextPanel(found, m, sel, d) : p; });
    var r = found.row, label = tileLabel(r), band = el('section', 'tb-band');
    band.setAttribute('aria-label', 'Ticket ' + label);
    var head = add(band, el('div', 'tb-head'));
    span(head, 'tb-id', label);
    var title = found.ticket && found.ticket.title, titled = title ? span(head, 'tb-title', title) : null;
    if (titled) titled.setAttribute('title', title);
    var retries = r.retries || (found.ticket && found.ticket.retries);
    if (retries) add(head, chip('retried ' + retries + 'x'));
    bandLinks(head, r);
    var opener = add(band, el('button', 'tb-open', label));
    opener.type = 'button';
    opener.setAttribute('aria-haspopup', 'dialog');
    var strip = add(band, el('ol', 'tb-strip'));
    strip.setAttribute('aria-label', 'Runs, oldest first');
    var running = found.kind === 'running' ? fullJobId(r.job_parts) : null, current = null, last = null;
    var picked = bandPicked(sel), runs = [], active = tkActiveQa(found);
    if (active && tkRun(found, active).state === 'reported') active = null;
    var ticket = '#t=' + encodeURIComponent(found.address);
    storyOrder(m.visits).forEach(function (v) {
      (v.jobs || []).forEach(function (j) {
        var id = fullJobId(j.job_parts), live = running !== null && !j.finished && id === running;
        last = add(strip, el('li', live ? 'tb-cell live' : 'tb-cell'));
        bandCellFill(id ? add(last, link('tb-pick', bandJobHref(found.address, id))) : last, found, j, live);
        var run = j.qa && fullJobId(j.qa.run);
        if (id && run && tkRun(found, run)) {
          runs.push({id: run, label: last.textContent, tone: qaTone(j.qa),
                     href: run === active ? ticket : bandJobHref(found.address, id)});
        }
        if (picked ? id === picked : live) current = last;
      });
    });
    if (active && !runs.some(function (r) { return r.id === active; })) {
      runs.push({id: active, href: ticket, tone: 'accent'});
    }
    BAND_RUNS[found.address] = runs;
    if (!last) add(strip, el('li', 'tb-empty', 'no runs yet'));
    if (current || last) (current || last).setAttribute('aria-current', 'true');
    var then = BAND.then[BAND.lane[m.state]] || [];
    if (then.length) add(strip, el('li', 'tb-sep', 'then')).setAttribute('aria-hidden', 'true');
    then.forEach(function (step) { add(strip, el('li', 'tb-cell tb-then', step)); });
    var state = add(band, bandState(found, m, d)), lend = [titled, state].concat(panels);
    bandSections(band, state, panels, function () {
      var t = found.ticket, session = storyHoldSession();
      var actions = t && t.wait && Array.isArray(t.actions) ? t.actions : [];
      if (GH.login && !BAND_REFUSED[session] && actions.some(inHeadBound)) {
        var key = bandHeadKey(found, session);
        if (BAND_HEAD[key] && BAND_HEAD[key].phase === 'failed') delete BAND_HEAD[key];
        bandHeadSlot(found, session, true, sel);
      }
    });
    opener.addEventListener('click', function () {
      rrSheet('band', 'Ticket ' + label, lend, function (ev) { STORY_CLICK(ev); });
    });
    rrSheetSwap('band', lend);
    return band;
  }
