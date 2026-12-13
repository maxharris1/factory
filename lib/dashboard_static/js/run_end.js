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
                state: t.state, pr: t.pr, actions: GH.login ? t.actions : []};
      }
    }
    if (ask) return {answered: ask.answer || 'Answered'};
    if (row.handoff && last && next && !next.current && BAND.lane[next.state] === 'ask') return {answered: 'Answered'};
    var later = reLater(ctx.found, job), r = later && later.row;
    if (!r) return {next: storyNext(ctx.m), open: null};
    var round = /^(\d+)/.exec(r.round || ''), n = round ? ' ' + round[1] : '';
    var who = String(r.recipient || 'an agent');
    who = who.charAt(0).toUpperCase() + who.slice(1);
    return {
      next: r.action + (round ? ' round' + n : '') + (later.live ? ', which ' + who + ' is working on now.' : ', queued for ' + who + '.'),
      open: GH.login ? {label: 'Open ' + r.action + n + ' · ' + (later.live ? 'live' : 'queued'),
                        hash: '#t=' + encodeURIComponent(ctx.found.address) + '&job=' + later.id} : null
    };
  }
  function reCard(text) {
    var card = el('div', 're-card'), head = add(card, el('div', 're-head'));
    add(head, el('b', null, 'How this run ended'));
    if (text) add(card, el('p', 're-line', text));
    return card;
  }
  function reActions(view, end, foot, t) {
    var box = view.nodes.composer, buttons = [], input, out;
    function current() { return view.nodes && view.end === end; }
    function busy(on) {
      buttons.forEach(function (b) { b.disabled = on; });
      if (input) input.disabled = on;
    }
    function refused(message) {
      out.textContent = message;
      busy(false);
    }
    async function send(name) {
      var words = input && input.value.trim();
      if (input && !words) return;
      busy(true);
      out.textContent = 'Sending…';
      var body = inActBody(t, name, words);
      if (inHeadBound(name)) {
        if (!inPr(t)) return refused('This ticket has no PR.');
        var head = await ghPost('/api/head', {repo: t.repo, pr: Number(inPr(t))}, true);
        if (!current()) return;
        if (!head.ok || !SHA.test(head.data.head)) return refused('The dashboard could not read the PR head.');
        body.head = head.data.head;
      }
      var res = await ghPost('/api/act', body, true);
      if (res.ok) foot.ask.answer = 'Answered by ' + foot.login;
      if (res.error === 'already-answered') foot.ask.answer = 'Answered';
      if (!current()) return;
      if (foot.ask.answer) return reEnd(view, view.ctx, view.run);
      var outcome = inOutcome(res, t);
      if (outcome.kind === 'ended') ghSet(false, {});
      else refused(outcome.sentence);
    }
    function choose(name) {
      if (!inNeedsWords(name)) return send(name);
      box.replaceChildren();
      out.textContent = '';
      input = add(box, el('textarea', 'rv-input'));
      input.setAttribute('aria-label', STORY.actionLabels[name]);
      var submit = sdButton(box, 'rv-send', 'Send', function () { send(name); });
      submit.disabled = true;
      input.addEventListener('input', function () { submit.disabled = !input.value.trim(); });
      buttons = [submit, sdButton(box, 're-open', 'Cancel', function () {
        box.replaceChildren();
        reBar(view, end, foot, t);
      })];
      add(box, out);
      input.focus();
    }
    foot.actions.forEach(function (name) {
      buttons.push(sdButton(box, 're-open', STORY.actionLabels[name], function () { choose(name); }));
    });
    out = add(box, el('span', 'rv-response re-out'));
    out.setAttribute('role', 'status');
  }
  function reBar(view, end, foot, t) {
    var box = view.nodes.composer;
    var line = add(box, el('span', 're-next'));
    if (foot.answered) {
      line.textContent = foot.answered;
      return;
    }
    add(line, el('b', null, 'Next:'));
    line.appendChild(document.createTextNode(' ' + foot.next));
    if (foot.actions && foot.actions.length) reActions(view, end, foot, t);
    if (foot.open) sdButton(box, 're-open re-primary', foot.open.label, function () { location.hash = foot.open.hash; });
  }
  function reEnd(view, ctx, job) {
    var n = view.nodes, end = view.end, ended = !!job && view.ended();
    var visits = ended && storyOrder(ctx.m.visits);
    var i = ended && visits.findIndex(function (v) { return (v.jobs || []).indexOf(job.row) >= 0; });
    var foot = ended && reFooter(ctx, job, visits, i), text = ended && reHandoff(visits[i], visits[i + 1]);
    var key = JSON.stringify([text, foot]);
    if (end && (!ended || end.key !== key)) {
      if (end.card.parentNode) end.card.parentNode.removeChild(end.card);
      if (!view.controls) n.composer.replaceChildren();
      end = view.end = null;
    }
    if (!ended) return;
    if (!end) {
      end = view.end = {key: key, card: reCard(text)};
      n.composer.replaceChildren();
      reBar(view, end, foot, ctx.found.ticket);
    }
    if (end.card.parentNode !== n.thread) add(n.thread, end.card);
  }
