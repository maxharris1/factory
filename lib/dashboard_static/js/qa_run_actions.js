  var QA_ACTS = [['ok', 'Merge OK', 'ok'], ['request-changes', 'Request changes…', 'warn'], ['rerun-qa', 'Re-run QA', ''],
                 ['waive-qa', 'Waive QA', 'warn']];
  var QA_RULE_WAIT_MS = 120000;
  var QA_RULE_ENDED = 'Your GitHub sign-in has ended. Sign in again to see whether the ruling was recorded.';
  var QA_RULINGS = [['right', 'Right'], ['wrong', 'Wrong…']];
  var QA_RULE_REFUSED = {
    'not-reported': 'This run has not reported yet.',
    'not-found': 'The factory no longer has this run.',
    'bad-reason': 'The server did not accept the reason.',
  };
  function qaActsMount(view) {
    view.notes = [];
    view.asking = false;
    view.act = {phase: null, sentence: null, url: null};
    view.refusal = null;
    view.noteInput = el('input', 'qa-note-in');
    view.noteInput.setAttribute('type', 'text');
    view.noteInput.setAttribute('placeholder', 'Your note on this scenario');
    view.noteInput.setAttribute('aria-label', 'Your note on this scenario');
    view.noteInput.value = '';
    view.askBox = el('textarea', 'qa-ask-box');
    view.askBox.setAttribute('aria-label', 'What to change');
    view.askBox.value = '';
    view.askBox.addEventListener('input', function () { qaAskReady(view); });
    view.askSend = el('button', 'qa-act warn', 'Send');
    view.askSend.addEventListener('click', function () { qaAct(view, 'request-changes', view.askBox.value); });
    view.rule = {phase: null, sent: null, refusal: null};
    view.ruleBox = el('textarea', 'qa-rule-box');
    view.ruleBox.setAttribute('aria-label', 'Why QA called this run wrong');
    view.ruleBox.value = '';
    view.ruleBox.addEventListener('input', function () { view.ruleSend.disabled = !view.ruleBox.value.trim(); });
    view.ruleSend = el('button', 'qa-act qa-rule-send', 'Send');
    view.ruleSend.addEventListener('click', function () { qaRule(view, 'wrong', view.ruleBox.value.trim()); });
  }
  function qaHead(d) {
    var head = Array.isArray(d.head_parts) ? d.head_parts.join('') : '';
    return SHA.test(head) ? head : null;
  }
  function qaRunActions(actions, detail) {
    return detail && detail.verdict === 'BLOCKED' ? actions.filter(function (name) { return name !== 'ok'; }) : actions;
  }
  function qaOffered(view) {
    var t = view.ctx.found.ticket;
    if (!t || !qaHead(view.detail)) return [];
    var actions = qaRunActions(t.actions || [], view.detail);
    return QA_ACTS.filter(function (a) { return actions.indexOf(a[0]) >= 0; });
  }
  function qaAsks(view) {
    return qaOffered(view).some(function (a) { return a[0] === 'request-changes'; });
  }
  function qaLine(n) { return n.id + ': ' + n.text; }
  function qaWaitAct(view) {
    return view.ctx && tkActState(view.ctx.found.address, view.ctx.found.ticket, storyHoldSession());
  }
  function qaHeadSlot(view) {
    return bandRunHead(view.ctx.found, storyHoldSession(), view.id, qaHead(view.detail));
  }
  function qaAskReady(view) {
    var act = qaWaitAct(view), locked = !!view.act.phase || !!(act && tkActLocked(act));
    view.askBox.disabled = locked;
    view.askSend.disabled = locked || inHeadMoved(qaHeadSlot(view)) || !view.askBox.value.trim();
  }
  function qaAsk(view) {
    view.asking = !view.asking;
    view.update(view.ctx);
    if (view.asking) view.askBox.focus();
  }
  function qaOutcome(res, t, slot) {
    if (res.ok) return {phase: 'posted', sentence: IN_POSTED, url: res.data.url};
    if (res.error === 'head-changed' && SHA.test(String(res.data.head))) {
      return {phase: null, sentence: bandHeadMove(slot, res, inOutcome(res, t))};
    }
    if (inUnsure(res)) return {phase: null, sentence: IN_UNSURE};
    var why = IN_RELOAD[res.error] || (IN_REFUSED[res.error] || res.error === 'github' ? inRefusal(res)
      : 'The server refused the action (' + res.error + ').');
    return {phase: null, sentence: why + ' Nothing was posted.'};
  }
  function qaAct(view, action, words) {
    var address = view.ctx.found.address, t = view.ctx.found.ticket, token = view.token, session = storyHoldSession();
    var act = tkActState(address, t, session), slot = qaHeadSlot(view);
    if (view.act.phase || tkActLocked(act) || inHeadMoved(slot)) return;
    var reqId = ++act.reqId;
    act.phase = 'sending';
    act.sentence = '';
    act.url = '';
    var body = {repo: t.repo, ticket_id: t.ticket_id, action: action, expect_state: t.state, expect_why: t.wait.why,
                head: slot.head};
    if (words) body.words = words;
    view.act = {phase: 'sending', sentence: null, url: null};
    if (latest) render(latest);
    else view.update(view.ctx);
    ghPost('/api/act', body, true).then(function (res) {
      var ended = res.error === 'wrong-author' ? IN_NOT_YOU : inSignedOut(res) ? IN_ENDED : '';
      var sameAct = TK_ACT[address] === act && act.reqId === reqId && storyHoldSession() === session;
      if (view.token !== token) {
        if (!sameAct) return;
        if (ended) { bandActEnd(address, act, bandActState(address, t, session), ended); return; }
        if (res.error === 'not-approver') { bandActRefuse(act, bandActState(address, t, session), session, res); return; }
        var out = qaOutcome(res, t, slot);
        act.phase = out.phase;
        act.sentence = out.phase ? (out.sentence || '') : '';
        act.url = out.phase === 'posted' ? (out.url || '') : '';
        if (!out.phase) bandActState(address, t, session).sentence = out.sentence;
        if (latest) render(latest);
        return;
      }
      if (qaEnded(view, res, ended, ' Nothing was posted.')) {
        if (sameAct) {
          if (res.error === 'not-approver') BAND_REFUSED[session] = inRefusal(res) + ' Nothing was posted.';
          else BAND_ENDED[address] = ended;
          act.phase = null;
          if (latest) render(latest);
        }
        return;
      }
      view.act = qaOutcome(res, t, slot);
      if (sameAct) {
        act.phase = view.act.phase;
        act.sentence = view.act.phase ? (view.act.sentence || '') : '';
        act.url = view.act.phase === 'posted' ? (view.act.url || '') : '';
      }
      if (latest) render(latest);
      else view.update(view.ctx);
    });
  }
  function qaEnded(view, res, ended, tail) {
    if (inSignedOut(res) || res.error === 'wrong-author') {
      ghSet(false, {});
      view.signedOut();
      qaRefused(view, ended);
      return true;
    }
    if (res.error !== 'not-approver') return false;
    view.token = {};
    view.status = 'error';
    view.detail = null;
    qaDropped(view);
    qaRefused(view, inRefusal(res) + tail);
    return true;
  }
  function qaRefused(view, sentence) {
    view.act = {phase: null, sentence: null, url: null};
    view.refusal = sentence;
    view.update(view.ctx);
  }
  function qaDropped(view) {
    if (view.act.phase === 'sending') view.act = {phase: null, sentence: null, url: null};
    view.rule = {phase: null, sent: null, refusal: null};
    view.refusal = null;
  }
  function qaRefusal(view) {
    return view.refusal ? el('p', 'qa-out bad', view.refusal) : null;
  }
  function qaSignOff(view) {
    var acts = qaOffered(view);
    if (!acts.length) return null;
    var slot = qaHeadSlot(view), moved = inHeadMoved(slot), waiveOff = inWaiveOff(view.ctx.found.ticket, slot);
    var box = el('div', 'qa-sign'), tied = add(box, el('p', 'qa-tied')), row = add(box, el('div', 'qa-acts'));
    add(tied, el('span', 'qa-wait', 'Waiting on you.'));
    add(tied, document.createTextNode(moved || waiveOff ? ' ' : ' Your answer is tied to head ' + slot.head.slice(0, 12) + '.'));
    if (moved || waiveOff) inHeadSay(tied, view.ctx.found.ticket, slot, function () { if (latest) render(latest); else view.update(view.ctx); });
    var act = qaWaitAct(view), locked = !!view.act.phase || !!(act && tkActLocked(act));
    acts.forEach(function (a) {
      var button = add(row, el('button', 'qa-act' + (a[2] ? ' ' + a[2] : ''), a[1]));
      button.disabled = locked || (moved && !(view.asking && a[0] === 'request-changes')) || (a[0] === 'waive-qa' && waiveOff);
      button.addEventListener('click', a[0] === 'request-changes' ? function () { qaAsk(view); }
        : function () { qaAct(view, a[0]); });
    });
    if (view.asking && qaAsks(view)) {
      var ask = add(box, el('div', 'qa-ask'));
      add(ask, view.askBox);
      add(ask, view.askSend);
      qaAskReady(view);
    }
    var shownPhase = view.act.phase || (act && tkActLocked(act) ? act.phase : null);
    var shownSentence = view.act.sentence || (act && tkActLocked(act) ? act.sentence : null);
    var shownUrl = view.act.sentence ? view.act.url : (act && tkActLocked(act) ? act.url : null);
    if (shownSentence) {
      var out = add(box, el('p', 'qa-out' + (shownPhase === 'posted' ? ' ok' : ' bad'), shownSentence));
      if (shownUrl) {
        add(out, document.createTextNode(' '));
        ghOut(out, shownUrl, shownUrl);
      }
    }
    return box;
  }
  function qaNote(view, s) {
    if ((s.result !== 'failed' && s.result !== 'needs-human') || !qaAsks(view)) return null;
    var box = el('div', 'qa-note'), row = add(box, el('div', 'qa-note-add'));
    add(row, view.noteInput);
    add(row, el('button', 'qa-act', 'Add to request changes')).addEventListener('click', function () {
      var note = {id: s.id, text: view.noteInput.value.trim()};
      if (!note.text) return;
      view.notes.push(note);
      view.noteInput.value = '';
      view.askBox.value = [view.askBox.value.trim(), qaLine(note)].filter(Boolean).join('\n');
      view.update(view.ctx);
    });
    if (!view.notes.length) return box;
    var list = add(box, el('ul', 'qa-notes'));
    view.notes.forEach(function (note) {
      var item = add(list, el('li', null, qaLine(note)));
      add(item, el('button', 'qa-drop', 'Remove')).addEventListener('click', function () {
        view.notes = view.notes.filter(function (n) { return n !== note; });
        var lines = view.askBox.value.split('\n'), at = lines.indexOf(qaLine(note));
        if (at >= 0) lines.splice(at, 1);
        view.askBox.value = lines.join('\n');
        view.update(view.ctx);
      });
    });
    return box;
  }
  function qaRule(view, ruling, reason) {
    var token = view.token;
    view.rule = {phase: 'sending', sent: null, refusal: null};
    view.update(view.ctx);
    ghPost('/api/qa/runs/' + view.id + '/ruling', {ruling: ruling, reason: reason}, true).then(function (res) {
      if (view.token !== token || qaEnded(view, res, IN_ENDED, ' Nothing was posted.')) return;
      if (res.ok) {
        view.ruleBox.value = '';
        var sent = {ruling: ruling, id: res.data.id, at: Date.now() / 1000};
        view.rule = {phase: 'sent', sent: sent, refusal: null};
        setTimeout(function () { qaWaitOver(view, token, sent); }, QA_RULE_WAIT_MS);
        qaReread(view, token, sent);
      } else {
        view.rule = {phase: null, sent: null, refusal: QA_RULE_REFUSED[res.error] || IN_REFUSED[res.error]
          || 'The server refused the ruling (' + res.error + ').'};
      }
      view.update(view.ctx);
    });
  }
  function qaRuleWaiting(view, token, sent) {
    return view.token === token && view.rule.phase === 'sent' && view.rule.sent === sent;
  }
  function qaWaitOver(view, token, sent) {
    if (!qaRuleWaiting(view, token, sent)) return;
    view.rule.phase = null;
    view.update(view.ctx);
  }
  function qaReread(view, token, sent) {
    setTimeout(function () {
      if (!qaRuleWaiting(view, token, sent)) return;
      ghGet('/api/qa/runs/' + view.id).then(function (res) {
        if (view.token !== token || qaEnded(view, res, QA_RULE_ENDED, '') || !qaRuleWaiting(view, token, sent)) return;
        if (res.status === 200) view.detail = res.data;
        if (view.detail.ruling_request === sent.id) view.rule = {phase: null, sent: null, refusal: null};
        else qaReread(view, token, sent);
        view.update(view.ctx);
      });
    }, QA_REREAD_MS);
  }
  function qaRuleWrong(view) {
    view.rule.phase = view.rule.phase === 'open' ? null : 'open';
    view.update(view.ctx);
    if (view.rule.phase === 'open') view.ruleBox.focus();
  }
  function qaRuling(view, d) {
    var r = view.rule, box = el('div', 'qa-rule');
    if (d.ruling) {
      var said = add(box, el('p', 'qa-rule-said'));
      add(said, el('b', 'qa-rule-is ' + d.ruling, 'Ruled ' + d.ruling));
      add(said, document.createTextNode(' by ' + d.ruled_by + ' at ' + rvClock(d.ruled_at)));
      if (d.ruling_reason) add(box, el('p', 'qa-rule-why', d.ruling_reason));
    }
    var row = add(box, el('div', 'qa-rule-ask'));
    add(row, el('span', null, 'Did QA call this run correctly?'));
    QA_RULINGS.forEach(function (pair) {
      var button = add(row, el('button', 'qa-act qa-rule-' + pair[0], pair[1]));
      button.disabled = r.phase === 'sending' || r.phase === 'sent';
      button.addEventListener('click', pair[0] === 'right' ? function () { qaRule(view, 'right', ''); }
        : function () { qaRuleWrong(view); });
    });
    if (r.phase === 'open') {
      var ask = add(box, el('div', 'qa-ask'));
      add(ask, view.ruleBox);
      add(ask, view.ruleSend);
      view.ruleSend.disabled = !view.ruleBox.value.trim();
    }
    if (r.sent) {
      var sent = add(box, el('p', 'qa-out'));
      add(sent, el('b', null, (r.sent.ruling === 'right' ? 'Right' : 'Wrong') + ', sent ' + rvClock(r.sent.at) + '.'));
      add(sent, document.createTextNode(' Waiting for the factory to record it.'));
    }
    if (r.refusal) add(box, el('p', 'qa-out bad', r.refusal));
    return box;
  }
