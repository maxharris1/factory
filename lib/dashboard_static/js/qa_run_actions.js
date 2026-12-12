  var QA_ACTS = [['ok', 'Merge OK', 'ok'], ['request-changes', 'Request changes…', 'warn'], ['rerun-qa', 'Re-run QA', '']];
  var QA_MOVED = 'The head moved. Reload to see the new run.';
  function qaActsMount(view) {
    view.notes = [];
    view.asking = false;
    view.act = {phase: null, sentence: null, url: null};
    view.refusal = null;
    view.noteInput = el('input', 'qa-note-in');
    view.noteInput.setAttribute('type', 'text');
    view.noteInput.setAttribute('placeholder', 'Note for request changes');
    view.noteInput.value = '';
    view.askBox = el('textarea', 'qa-ask-box');
    view.askBox.setAttribute('aria-label', 'What to change');
    view.askBox.value = '';
    view.askBox.addEventListener('input', function () { qaAskReady(view); });
    view.askSend = el('button', 'qa-act warn', 'Send');
    view.askSend.addEventListener('click', function () { qaAct(view, 'request-changes', view.askBox.value); });
  }
  function qaHead(d) {
    var head = Array.isArray(d.head_parts) ? d.head_parts.join('') : '';
    return SHA.test(head) ? head : null;
  }
  function qaOffered(view) {
    var t = view.ctx.found.ticket;
    if (!t || !qaHead(view.detail)) return [];
    return QA_ACTS.filter(function (a) { return (t.actions || []).indexOf(a[0]) >= 0; });
  }
  function qaAsks(view) {
    return qaOffered(view).some(function (a) { return a[0] === 'request-changes'; });
  }
  function qaLine(n) { return n.id + ': ' + n.text; }
  function qaAskReady(view) {
    view.askBox.disabled = !!view.act.phase;
    view.askSend.disabled = !!view.act.phase || !view.askBox.value.trim();
  }
  function qaAsk(view) {
    view.asking = !view.asking;
    view.update(view.ctx);
    if (view.asking) view.askBox.focus();
  }
  function qaOutcome(res) {
    if (res.ok) return {phase: 'posted', sentence: IN_POSTED, url: res.data.url};
    if (res.error === 'head-changed') return {phase: 'moved', sentence: QA_MOVED};
    var why = IN_RELOAD[res.error] || (IN_REFUSED[res.error] || res.error === 'github' ? inRefusal(res)
      : 'The server refused the action (' + res.error + ').');
    return {phase: null, sentence: why + ' Nothing was posted.'};
  }
  function qaAct(view, action, words) {
    var t = view.ctx.found.ticket, token = view.token;
    var body = {repo: t.repo, ticket_id: t.ticket_id, action: action, expect_state: t.state, expect_why: t.wait.why,
                head: qaHead(view.detail)};
    if (words) body.words = words;
    view.act = {phase: 'sending', sentence: null, url: null};
    view.update(view.ctx);
    ghPost('/api/act', body, true).then(function (res) {
      if (view.token !== token) return;
      if (inSignedOut(res)) {
        ghSet(false, {});
        view.signedOut();
        return qaRefused(view, IN_ENDED);
      }
      if (res.error === 'not-approver') {
        view.token = {};
        view.status = 'error';
        view.detail = null;
        return qaRefused(view, inRefusal(res) + ' Nothing was posted.');
      }
      view.act = qaOutcome(res);
      view.update(view.ctx);
    });
  }
  function qaRefused(view, sentence) {
    view.act = {phase: null, sentence: null, url: null};
    view.refusal = sentence;
    view.update(view.ctx);
  }
  function qaDropped(view) {
    if (view.act.phase === 'sending') view.act = {phase: null, sentence: null, url: null};
    view.refusal = null;
  }
  function qaRefusal(view) {
    return view.refusal ? el('p', 'qa-out bad', view.refusal) : null;
  }
  function qaSignOff(view, d) {
    var acts = qaOffered(view);
    if (!acts.length) return null;
    var box = el('div', 'qa-sign'), tied = add(box, el('p', 'qa-tied')), row = add(box, el('div', 'qa-acts'));
    add(tied, el('span', 'qa-wait', 'Waiting on you.'));
    add(tied, document.createTextNode(' Your answer is tied to head ' + d.head_sha_short + '.'));
    acts.forEach(function (a) {
      var button = add(row, el('button', 'qa-act' + (a[2] ? ' ' + a[2] : ''), a[1]));
      button.disabled = !!view.act.phase;
      button.addEventListener('click', a[0] === 'request-changes' ? function () { qaAsk(view); }
        : function () { qaAct(view, a[0]); });
    });
    if (view.asking && qaAsks(view)) {
      var ask = add(box, el('div', 'qa-ask'));
      add(ask, view.askBox);
      add(ask, view.askSend);
      qaAskReady(view);
    }
    if (view.act.sentence) {
      var out = add(box, el('p', 'qa-out' + (view.act.phase === 'posted' ? ' ok' : ' bad'), view.act.sentence));
      if (view.act.url) {
        add(out, document.createTextNode(' '));
        ghOut(out, view.act.url, view.act.url);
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
