  var RV_NO_PIPE = 'This run has no live pipe to nudge';
  var RV_NO_STOP = 'Not stopped: this dashboard has no settings queue';
  var RV_PREVIEW_BYTES = 4096;

  function rvNudgeText(text) { return text.trim().replace(/\s+/g, ' '); }

  function rvNudgePreview(text) {
    var normalized = rvNudgeText(text);
    var encoded = new TextEncoder().encodeInto(normalized, new Uint8Array(RV_PREVIEW_BYTES));
    return normalized.slice(0, encoded.read).trimEnd();
  }

  function rvHarness(row) {
    var x = row.exposure || {}, t = row.telemetry || {};
    return [x.harness, t.harness, row.recipient].find(function (h) { return h && h !== 'unknown'; }) || 'runner';
  }

  function rvSettle(pending, record) {
    if (record.op !== 'nudge' || typeof record.text !== 'string') return null;
    var text = rvNudgeText(record.text);
    var index = pending.findIndex(function (item) {
      return item.actor === record.actor && item.text === text;
    });
    if (index < 0) return null;
    var item = pending.splice(index, 1)[0];
    if (record.status === 'rejected' || record.status === 'failed') {
      item.restored = true;
      if (item.input && item.input.isConnected && !(item.input.value || '').trim()) item.input.value = item.raw;
    }
    return item.node;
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
    var input = rvInput(box, 'Nudge ' + rvHarness(row));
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
      var item = {actor: GH.login, text: rvNudgePreview(text), raw: text, input: input, node: null, restored: false};
      pending.push(item);
      send.disabled = true;
      out.textContent = '';
      ghPost('/api/jobs/' + encodeURIComponent(view.job) + '/steer', payload, true).then(function (res) {
        var data = res.data;
        if (data.pin_error && inSignedOut(res)) {
          ghEnded('The message is queued, but it was not pinned: your GitHub sign-in has ended.');
          return;
        }
        if (view.pending !== pending) return;
        send.disabled = false;
        var index = pending.indexOf(item);
        if (!res.ok) {
          if (index >= 0) pending.splice(index, 1);
          out.textContent = res.error;
          return;
        }
        if (!item.restored && input.value === text) input.value = '';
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
    var box = add(head, el('div', 'rv-controls')), paused, steerable, pendingOp = null, stopId = null;
    var out = add(box, el('span', 'rv-result'));
    out.setAttribute('role', 'status');
    var toggle = sdButton(box, 'rv-toggle', 'Pause', function () { post(paused ? 'resume' : 'pause'); });
    var stop = sdButton(box, 'rv-stop', 'Stop', function () { confirming(true); });
    var confirmBox = add(box, el('span', 'rv-confirm'));
    add(confirmBox, el('span', 'rv-confirm-text', 'Stop this run? The ticket lands in your Inbox.'));
    var confirm = sdButton(confirmBox, 'rv-stop', 'Confirm stop', function () {
      confirming(false);
      post('stop');
    });
    var cancel = sdButton(confirmBox, 'rv-cancel', 'Cancel', function () { confirming(false); });
    confirmBox.hidden = true;
    box.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && stop.hidden) {
        e.preventDefault();
        confirming(false);
      }
    });

    function confirming(on) {
      stop.hidden = on;
      confirmBox.hidden = !on;
      (on ? cancel : stop).focus();
    }
    function post(op) {
      // A steer stop only ends the process, and the dispatcher then queues a second attempt.
      // The settings queue also parks the ticket.
      var stopping = op === 'stop';
      var path = stopping ? '/api/settings' : '/api/jobs/' + encodeURIComponent(job) + '/steer';
      var body = stopping ? {target: 'job', op: op, job_id: job} : {op: op};
      toggle.disabled = stop.disabled = confirm.disabled = true;
      pendingOp = op;
      if (stopping) stopId = null;
      out.textContent = '';
      ghPost(path, body, true).then(function (res) {
        stop.disabled = confirm.disabled = false;
        toggle.disabled = !steerable;
        if (!res.ok) {
          pendingOp = null;
          out.textContent = stopping && res.status === 404 ? RV_NO_STOP : res.error;
          return;
        }
        if (stopping) stopId = res.data.id;
        if (pendingOp === op) out.textContent = op + ' queued';
      });
    }
    function sync(row) {
      steerable = row.steerable === true;
      paused = ((row.telemetry || {}).attention || {}).paused === true;
      if (pendingOp === 'pause' && paused || pendingOp === 'resume' && !paused) {
        pendingOp = null;
        out.textContent = '';
      }
      settleStop();
      toggle.disabled = stop.disabled || !steerable;
      toggle.textContent = paused ? 'Resume' : 'Pause';
      toggle.setAttribute('aria-pressed', String(paused));
    }
    function settleStop() {
      var audit = stopId && ((latest.settings || {}).results || []).find(function (r) {
        return r.target === 'job' && r.id === stopId;
      });
      if (!audit) return;
      pendingOp = stopId = null;
      if (audit.result === 'applied') out.textContent = 'stopping';
      else out.textContent = audit.error === 'too-late' ? 'too late' : 'error: ' + (audit.error || audit.result);
    }
    function settle(record) {
      if (pendingOp && record.op === pendingOp && record.actor === GH.login && record.status !== 'queued') {
        pendingOp = null;
        out.textContent = '';
      }
    }
    return {box: box, sync: sync, settle: settle};
  }

  function rvClearSteer(view) {
    if (!view.controls) return;
    view.nodes.head.removeChild(view.controls.box);
    view.controls = null;
    view.nodes.composer.replaceChildren();
  }

  function rvSyncSteer(view, job) {
    if (!job || !job.started || !job.row.stoppable || !GH.login || !GH.steer || view.ended()) {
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
    else if (row.steerable === false) mode = row.steer_reason || (view.source ? 'other' : 'no-pipe');
    else if (view.state === 'gone' || !view.source && (row.steerable === true || row.telemetry)) mode = 'no-pipe';
    else if (row.steerable === null) mode = 'waiting';
    if (controls.mode !== mode) {
      controls.mode = mode;
      box.replaceChildren();
      controls.pin = null;
      if (mode === 'ready') controls.pin = rvComposer(view, row);
      else if (mode === 'waiting') rvInput(box, 'Waiting for the runner').disabled = true;
      else if (mode === 'no-pipe') add(box, el('span', 'rv-reason', RV_NO_PIPE));
      else if (mode) add(box, el('span', 'rv-reason', STORY.steerLines[mode] || 'Steering is unavailable'));
    }
    var pin = controls.pin;
    if (!pin) return;
    pin.disabled = !ghRefs(row);
    if (pin.disabled) pin.checked = false;
    pin.title = pin.parentNode.title = pin.disabled ? 'This ticket has no GitHub issue or PR' : '';
  }
