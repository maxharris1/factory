  function rvNudgeText(text) { return text.trim().replace(/\s+/g, ' '); }

  function rvSettle(pending, record) {
    if (record.op !== 'nudge' || typeof record.text !== 'string') return null;
    var text = rvNudgeText(record.text);
    var index = pending.findIndex(function (item) {
      return item.actor === record.actor && item.text === text;
    });
    return index < 0 ? null : pending.splice(index, 1)[0].node;
  }

  function rvInput(box, placeholder) {
    var input = add(box, el('textarea', 'rv-input'));
    input.setAttribute('aria-label', 'Message to the running job');
    input.setAttribute('placeholder', placeholder);
    input.setAttribute('rows', '1');
    return input;
  }

  function rvComposer(view, row) {
    var box = view.nodes.composer, pending = view.pending;
    var input = rvInput(box, 'Nudge ' + row.recipient + '. It reads this mid-turn.');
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

  function rvControls(head, job) {
    var box = add(head, el('div', 'rv-controls')), paused, steerable;
    var out = add(box, el('span', 'rv-result'));
    out.setAttribute('role', 'status');
    var toggle = sdButton(box, 'rv-toggle', 'Pause', function () { post(paused ? 'resume' : 'pause'); });
    var stop = sdButton(box, 'rv-stop', 'Stop', function () { confirming(true); });
    var confirm = sdButton(box, 'rv-stop', 'Confirm stop', function () {
      confirming(false);
      post('stop');
    });
    var cancel = sdButton(box, 'rv-cancel', 'Cancel', function () { confirming(false); });
    confirm.hidden = cancel.hidden = true;
    box.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && stop.hidden) {
        e.preventDefault();
        confirming(false);
      }
    });

    function confirming(on) {
      stop.hidden = on;
      confirm.hidden = cancel.hidden = !on;
      (on ? cancel : stop).focus();
    }
    function post(op) {
      var fallback = op === 'stop' && !steerable;
      var path = fallback ? '/api/settings' : '/api/jobs/' + encodeURIComponent(job) + '/steer';
      var body = fallback ? {target: 'job', op: op, job_id: job} : {op: op};
      toggle.disabled = stop.disabled = confirm.disabled = true;
      out.textContent = '';
      ghPost(path, body, true).then(function (res) {
        stop.disabled = confirm.disabled = false;
        toggle.disabled = !steerable;
        out.textContent = res.ok ? op + ' queued' : res.error;
      });
    }
    function sync(row) {
      steerable = row.steerable === true;
      paused = ((row.telemetry || {}).attention || {}).paused === true;
      toggle.disabled = stop.disabled || !steerable;
      toggle.textContent = paused ? 'Resume' : 'Pause';
      toggle.setAttribute('aria-pressed', String(paused));
    }
    return {box: box, sync: sync};
  }

  function rvClearSteer(view) {
    if (!view.controls) return;
    view.nodes.head.removeChild(view.controls.box);
    view.controls = null;
    view.nodes.composer.replaceChildren();
  }

  function rvSyncSteer(view, job) {
    if (!job || !job.started || !job.row.stoppable || !GH.login || !GH.steer || view.ended() || view.state === 'gone') {
      rvClearSteer(view);
      return;
    }
    var row = job.row;
    if (!view.controls) view.controls = rvControls(view.nodes.head, view.job);
    view.controls.sync(row);
    rvSyncComposer(view, row);
  }

  function rvSyncComposer(view, row) {
    var controls = view.controls, box = view.nodes.composer;
    var mode = null;
    if (row.steerable === true && view.source) mode = 'ready';
    else if (row.steerable === null) mode = 'waiting';
    else if (row.steerable === false) mode = row.steer_reason || 'other';
    if (controls.mode !== mode) {
      controls.mode = mode;
      box.replaceChildren();
      controls.pin = null;
      if (mode === 'ready') controls.pin = rvComposer(view, row);
      else if (mode === 'waiting') rvInput(box, 'Waiting for the runner').disabled = true;
      else if (mode) add(box, el('span', 'rv-reason', STORY.steerLines[mode] || 'Steering is unavailable'));
    }
    var pin = controls.pin;
    if (!pin) return;
    pin.disabled = !ghRefs(row);
    if (pin.disabled) pin.checked = false;
    pin.title = pin.parentNode.title = pin.disabled ? 'This ticket has no GitHub issue or PR' : '';
  }
