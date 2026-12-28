  function reLater(found, job) {
    if (found.kind !== 'running' && found.kind !== 'queued') return null;
    var id = fullJobId(found.row.job_parts);
    return id && id !== fullJobId(job.row.job_parts) ? {row: found.row, id: id, live: found.kind === 'running'} : null;
  }
  function reHandoff(visit, next) {
    if (!visit) return '';
    if (!next) return 'The ticket is still in ' + visit.state + '.';
    var why = reasonOf(next);
    return 'Handed off to ' + next.state + (why ? ': ' + why : '') + '.';
  }
  var RE_ASKS = Object.create(null);
  function reFooter(ctx, job, visits, i) {
    var t = ctx.found.ticket, wait = t && t.wait, row = job.row;
    var key = ctx.found.address + ':' + (fullJobId(row.job_parts) || row.job), ask = RE_ASKS[key];
    var last = i >= 0 && visits[i].jobs.slice(-1)[0] === row, next = visits[i + 1];
    var stuck = wait && wait.why === 'stuck' && last &&
      !visits.slice(i + 1).some(function (v) { return tkHas(v, null); });
    if (wait && (stuck || (row.handoff && wait.comment_id === row.handoff))) {
      if (!ask || ask.id !== wait.comment_id) ask = RE_ASKS[key] = {id: wait.comment_id};
      if (!ask.answer) {
        return {next: bandSentence(ctx.found, ctx.m), ask: ask, key: key, login: GH.login,
                state: t.state, askPr: t.pr, actions: GH.login ? t.actions : []};
      }
    }
    if (ask) return {answered: ask.answer || 'Answered'};
    if (row.handoff && last && next && !next.current && BAND.lane[next.state] === 'ask') return {answered: 'Answered'};
    var later = reLater(ctx.found, job), r = later && later.row, refs = GH.login && ghRefs(ctx.found.row);
    var pr = refs && refs.pr ? {repo: refs.repo, number: Number(refs.pr)} : null;
    if (!r) return {next: storyNext(ctx.m), open: null, pr: pr};
    var round = /^(\d+)/.exec(r.round || ''), n = round ? ' ' + round[1] : '';
    var who = String(r.recipient || 'an agent');
    who = who.charAt(0).toUpperCase() + who.slice(1);
    return {
      next: r.action + (round ? ' round' + n : '') + (later.live ? ', which ' + who + ' is working on now.' : ', queued for ' + who + '.'),
      open: GH.login ? {label: 'Open ' + r.action + n + ' · ' + (later.live ? 'live' : 'queued'),
                        hash: '#t=' + encodeURIComponent(ctx.found.address) + '&job=' + later.id} : null,
      pr: pr
    };
  }
  var RE_REASONS = {
    'timed-out': 'Timed out',
    'wall-clock': 'Hit its wall-clock budget',
    'usage-limit': 'Reached the usage limit',
    'provider-outage': 'The model provider was unavailable',
    'signed-out': 'The worker was signed out',
    'device-lost': 'Lost contact with the device',
    'device-unreachable': 'Could not reach the device',
    'link-drop': 'The connection dropped',
    'run-died': 'The worker process crashed',
    'dead': 'The worker stopped responding'
  };
  function reFailure(row) {
    var why = row.end_reason;
    if (row.ended === 'cancelled') return why === 'stopped-by-approver' ? 'Stopped by the approver' : 'Cancelled';
    if (row.ended !== 'failed') return '';
    if (!why) return 'Crashed without a recorded reason';
    return RE_REASONS[why] || 'Crashed: ' + why.replace(/-/g, ' ');
  }
  function reCard(text, failure) {
    var card = el('div', 're-card'), head = add(card, el('div', 're-head'));
    add(head, el('b', null, 'How this run ended'));
    if (failure) add(card, el('div', 'rv-fail', failure));
    else if (text) add(card, el('p', 're-line', text));
    return card;
  }
  function reActions(view, end, foot, t) {
    var box = view.nodes.composer, address = view.ctx.found.address, buttons = [], input, out, localBusy = false;
    var headLine = foot.actions.some(inHeadBound) ? el('span', 're-out') : null, shownHead = null, headKey = '', signIn = false, waiveOff = false;
    if (headLine) {
      headLine.setAttribute('role', 'status');
      var failedKey = bandHeadKey(view.ctx.found, storyHoldSession());
      if (BAND_HEAD[failedKey] && BAND_HEAD[failedKey].phase === 'failed') delete BAND_HEAD[failedKey];
    }
    function headDraw() {
      if (!headLine) return;
      var session = storyHoldSession(), denied = BAND_REFUSED[session];
      var info = denied ? null : bandHeadSlot(view.ctx.found, session, true, null);
      var moved = !!info && inHeadMoved(info);
      shownHead = info && !moved ? info.head : null;
      signIn = !!info && info.phase === 'signin';
      waiveOff = !!info && inWaiveOff(t, info);
      var key = [denied, info && info.phase, info && info.head, info && info.sentence, moved,
                 GH.flow && GH.flow.code, GH.note].join('|');
      if (key === headKey) return;
      headKey = key;
      headLine.replaceChildren();
      if (info && info.head) inHeadSay(headLine, t, info, function () { render(latest); });
      else if (info && info.sentence) bandHeadStuck(headLine, info);
      else headLine.textContent = denied || (info.phase === 'reading' ? 'Reading which commit this is for…' : 'No commit to answer for.');
    }
    function headBlocks(name) { return signIn || (inHeadBound(name) && (!shownHead || (name === 'waive-qa' && waiveOff))); }
    function current() { return view.nodes && view.end === end; }
    function busy(on) {
      buttons.forEach(function (b) { b.disabled = on || (!!b.reAct && headBlocks(b.reAct)); });
      if (input) input.disabled = on;
    }
    end.sync = function () {
      headDraw();
      var locked = localBusy || tkActLocked(tkActState(address, t, storyHoldSession()));
      busy(locked);
    };
    function refused(message) {
      localBusy = false;
      out.textContent = message;
      end.sync();
    }
    async function send(name) {
      var words = input && input.value.trim();
      if ((input && !words) || headBlocks(name)) return;
      var session = storyHoldSession(), act = tkActState(address, t, session), head = shownHead;
      if (tkActLocked(act)) return;
      var reqId = ++act.reqId;
      act.phase = 'sending';
      act.sentence = '';
      act.url = '';
      localBusy = true;
      busy(true);
      out.textContent = 'Sending…';
      if (latest) render(latest);
      var body = inActBody(t, name, words);
      var info = inHeadBound(name) ? bandHeadSlot(view.ctx.found, session, false, null) : null;
      if (info) body.head = head;
      var res = await ghPost('/api/act', body, true);
      if (res.ok) foot.ask.answer = 'Answered by ' + foot.login;
      if (res.error === 'already-answered') foot.ask.answer = 'Answered';
      if (TK_ACT[address] === act && act.reqId === reqId && storyHoldSession() === session) {
        if (foot.ask.answer) {
          act.phase = 'posted';
          act.sentence = res.ok ? IN_POSTED : IN_RELOAD['already-answered'];
          act.url = (res.data && res.data.url) || '';
        } else {
          act.phase = null;
        }
      }
      if (!current()) {
        if (latest) render(latest);
        return;
      }
      if (foot.ask.answer) {
        if (latest) render(latest);
        else reEnd(view, view.ctx, view.run);
        return;
      }
      var outcome = inOutcome(res, t);
      if (outcome.kind === 'ended') ghEnded(outcome.sentence);
      else {
        if (info && outcome.kind === 'moved') {
          outcome.sentence = bandHeadMove(info, res, outcome);
        }
        refused(outcome.sentence);
        if (latest) render(latest);
      }
    }
    function choose(name) {
      if (tkActLocked(tkActState(address, t, storyHoldSession()))) return;
      if (!inNeedsWords(name)) return send(name);
      box.replaceChildren();
      out.textContent = '';
      input = add(box, el('textarea', 'rv-input'));
      input.setAttribute('aria-label', STORY.actionLabels[name]);
      var submit = sdButton(box, 'rv-send', 'Send', function () { send(name); });
      submit.disabled = true;
      submit.reAct = name;
      input.addEventListener('input', function () { submit.disabled = !input.value.trim() || headBlocks(name); });
      buttons = [submit, sdButton(box, 're-open', 'Cancel', function () {
        box.replaceChildren();
        reBar(view, end, foot, t);
      })];
      if (headLine && inHeadBound(name)) add(box, headLine);
      add(box, out);
      input.focus();
    }
    foot.actions.forEach(function (name) {
      var b = sdButton(box, 're-open', STORY.actionLabels[name], function () { choose(name); });
      b.reAct = name;
      buttons.push(b);
    });
    if (headLine) add(box, headLine);
    out = add(box, el('span', 'rv-response re-out'));
    out.setAttribute('role', 'status');
    end.sync();
  }
  function reBar(view, end, foot, t, talk) {
    var box = view.nodes.composer;
    if (foot.answered) {
      add(box, el('span', 're-next', foot.answered));
      return;
    }
    var bar = el('div'), line = add(bar, el('span', 're-next'));
    add(line, el('b', null, 'Next:'));
    line.appendChild(document.createTextNode(' ' + foot.next));
    if (foot.open) sdButton(bar, 're-open re-primary', foot.open.label, function () { location.hash = foot.open.hash; });
    var first = talk ? talk.nodes[0] : null;
    Array.prototype.slice.call(bar.children).forEach(function (c) { box.insertBefore(c, first); });
    if (foot.actions && foot.actions.length) reActions(view, end, foot, t);
    return talk || (foot.pr ? reComment(box, foot.pr) : null);
  }
  var RE_DRAFTS = Object.create(null);  // comments GitHub refused, kept until the new sign-in
  function reComment(box, pr) {
    var form = el('div', 're-form'), text = add(form, el('textarea')), out, draft = pr.repo + '#' + pr.number;
    form.hidden = !RE_DRAFTS[draft];
    if (RE_DRAFTS[draft]) text.value = RE_DRAFTS[draft];
    delete RE_DRAFTS[draft];
    text.setAttribute('aria-label', 'Comment on PR #' + pr.number);
    var post = sdButton(form, 're-open', 'Post', function () {
      var body = text.value;
      if (!body.trim()) return;
      post.disabled = true;
      ghPost('/api/comment', {repo: pr.repo, kind: 'pull', number: pr.number, body: body}, true).then(function (res) {
        post.disabled = false;
        if (res.ok && text.value === body) text.value = '';
        if (inSignedOut(res)) { RE_DRAFTS[draft] = text.value; ghEnded(IN_ENDED); return; }
        ghResult(out, res, 'posted');
      });
    });
    out = add(form, el('span', 're-out'));
    out.setAttribute('role', 'status');
    var open = sdButton(box, 're-open', 'Comment on the PR\u2026', function () {
      form.hidden = !form.hidden;
      if (!form.hidden) text.focus();
    });
    add(box, form);
    return {nodes: [open, form]};
  }
  function reEnd(view, ctx, job) {
    var n = view.nodes, end = view.end, ended = !!job && !job.lane && view.ended();
    var visits = ended && storyOrder(ctx.m.visits);
    var i = ended && visits.findIndex(function (v) { return (v.jobs || []).indexOf(job.row) >= 0; });
    var foot = ended && reFooter(ctx, job, visits, i), failure = ended && reFailure(job.row);
    var text = ended && !failure && reHandoff(visits[i], visits[i + 1]);
    var key = JSON.stringify([text, failure, foot]);
    var talkKey = foot && foot.pr ? JSON.stringify([fullJobId(job.row.job_parts), foot.pr]) : null;
    var talk = end && talkKey && end.talkKey === talkKey ? end.talk : null;
    if (end && (!ended || end.key !== key)) {
      if (end.card.parentNode) end.card.parentNode.removeChild(end.card);
      if (!view.controls) reClear(n.composer, talk ? talk.nodes : []);
      end = view.end = null;
    }
    if (!ended) return;
    if (!end) {
      end = view.end = {key: key, card: reCard(text, failure), talkKey: talkKey};
      if (!talk) n.composer.replaceChildren();
      end.talk = reBar(view, end, foot, ctx.found.ticket, talk);
    } else if (end.sync) {
      end.sync();
    }
    if (end.card.parentNode !== n.thread) add(n.thread, end.card);
  }
  function reClear(box, keep) {
    Array.prototype.slice.call(box.children).forEach(function (c) { if (keep.indexOf(c) < 0) box.removeChild(c); });
  }
