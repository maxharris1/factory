  function rvNudgeText(text) { return text.trim().replace(/\s+/g, ' '); }

  function rvSettle(pending, record) {
    if (record.op !== 'nudge' || typeof record.text !== 'string') return null;
    var text = rvNudgeText(record.text);
    var index = pending.findIndex(function (item) {
      return item.actor === record.actor && item.text === text;
    });
    return index < 0 ? null : pending.splice(index, 1)[0].node;
  }

  function rvComposer(view, row) {
    var box = view.nodes.composer, pending = view.pending;
    var input = add(box, el('textarea', 'rv-input'));
    input.setAttribute('aria-label', 'Message to the running job');
    input.setAttribute('placeholder', 'Nudge ' + row.recipient + '. It reads this mid-turn.');
    input.setAttribute('rows', '1');
    var send = sdButton(box, 'rv-send', 'Send', nudge);
    var label = add(box, el('label', 'rv-pin'));
    var pin = add(label, el('input'));
    pin.setAttribute('type', 'checkbox');
    add(label, el('span', null, 'Pin to PR'));
    var out = add(box, el('span', 'rv-response'));
    out.setAttribute('role', 'status');

    function nudge() {
      var text = input.value;
      if (!text.trim()) {
        out.textContent = 'Write a message first';
        return;
      }
      var payload = {op: 'nudge', text: text};
      if (pin.checked) payload.pin_to_pr = true;
      var item = {actor: GH.login, text: rvNudgeText(text), node: null};
      pending.push(item);
      send.disabled = true;
      out.textContent = '';
      ghPost('/api/jobs/' + encodeURIComponent(view.job) + '/steer', payload, true).then(function (res) {
        var data = res.data;
        if (data.github_status === 401) ghSession(function (d) { ghSet(d.signed_in, d); });
        if (view.pending !== pending) return;
        send.disabled = false;
        var index = pending.indexOf(item);
        if (!res.ok) {
          if (index >= 0) pending.splice(index, 1);
          out.textContent = res.error;
          return;
        }
        if (input.value === text) input.value = '';
        if (data.pin_error) out.textContent = 'Pin failed: ' + data.pin_error;
        if (index < 0) return;
        var record = {op: 'nudge', actor: item.actor, text: text, status: 'queued',
                      pinned_to_pr: data.pinned, pin_url: data.pin_url};
        item.node = add(view.nodes.list, el('li', 'rv-steer'));
        RV_RENDER.steer(item.node, {record: record});
        view.arrived();
      });
    }
    return pin;
  }

  function rvSyncComposer(view, job) {
    if (!job.started || !job.row.stoppable || !job.row.steerable || !GH.steer) {
      if (view.pin) view.nodes.composer.replaceChildren();
      view.pin = null;
      return;
    }
    if (!view.pin) view.pin = rvComposer(view, job.row);
    var pin = view.pin;
    pin.disabled = !ghRefs(job.row);
    if (pin.disabled) pin.checked = false;
    pin.title = pin.parentNode.title = pin.disabled ? 'This ticket has no GitHub issue or PR' : '';
  }
