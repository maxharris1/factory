  function reLater(found, job) {
    if (found.kind !== 'running' && found.kind !== 'queued') return null;
    var id = fullJobId(found.row.job_parts);
    return id && id !== fullJobId(job.row.job_parts) ? {row: found.row, id: id, live: found.kind === 'running'} : null;
  }
  function reHandoff(ctx, job) {
    var visits = storyOrder(ctx.m.visits);
    var i = visits.findIndex(function (v) { return (v.jobs || []).indexOf(job.row) >= 0; }), next = visits[i + 1];
    if (i < 0) return '';
    if (!next) return 'The ticket is still in ' + visits[i].state + '.';
    var why = reasonOf(next);
    return 'Handed off to ' + next.state + (why ? ': ' + why : '') + '.';
  }
  function reFooter(ctx, job) {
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
  function reCard(text) {
    var card = el('div', 're-card'), head = add(card, el('div', 're-head'));
    add(head, el('b', null, 'How this run ended'));
    if (text) add(card, el('p', 're-line', text));
    return card;
  }
  function reBar(box, foot, talk) {
    var bar = el('div'), line = add(bar, el('span', 're-next'));
    add(line, el('b', null, 'Next:'));
    line.appendChild(document.createTextNode(' ' + foot.next));
    if (foot.open) sdButton(bar, 're-open re-primary', foot.open.label, function () { location.hash = foot.open.hash; });
    var first = talk ? talk.nodes[0] : null;
    Array.prototype.slice.call(bar.children).forEach(function (c) { box.insertBefore(c, first); });
    return talk || (foot.pr ? reComment(box, foot.pr) : null);
  }
  function reComment(box, pr) {
    var form = el('div', 're-form'), text = add(form, el('textarea')), out;
    form.hidden = true;
    text.setAttribute('aria-label', 'Comment on PR #' + pr.number);
    var post = sdButton(form, 're-open', 'Post', function () {
      var body = text.value;
      if (!body.trim()) return;
      post.disabled = true;
      ghPost('/api/comment', {repo: pr.repo, kind: 'pull', number: pr.number, body: body}, true).then(function (res) {
        post.disabled = false;
        if (res.ok && text.value === body) text.value = '';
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
    var n = view.nodes, end = view.end, ended = !!job && view.ended();
    var foot = ended && reFooter(ctx, job), text = ended && reHandoff(ctx, job), key = JSON.stringify([text, foot]);
    var talkKey = foot && foot.pr ? JSON.stringify([fullJobId(job.row.job_parts), foot.pr]) : null;
    var talk = end && talkKey && end.talkKey === talkKey ? end.talk : null;
    if (end && (!ended || end.key !== key)) {
      if (end.card.parentNode) end.card.parentNode.removeChild(end.card);
      if (!view.controls) reClear(n.composer, talk ? talk.nodes : []);
      end = view.end = null;
    }
    if (!ended) return;
    if (!end) {
      end = view.end = {key: key, card: reCard(text), talkKey: talkKey};
      if (!talk) n.composer.replaceChildren();
      end.talk = reBar(n.composer, foot, talk);
    }
    if (end.card.parentNode !== n.thread) add(n.thread, end.card);
  }
  function reClear(box, keep) {
    Array.prototype.slice.call(box.children).forEach(function (c) { if (keep.indexOf(c) < 0) box.removeChild(c); });
  }
