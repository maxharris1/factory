  var MCA = __MC_ACCOUNTS__;
  var mcDoctorCards = new Map();
  var mcAddCard = null;
  var mcSigninCards = new Map();
  var mcSigninTicking = false;
  var mcDoctorAccountId = new RegExp(MCA.accountId);
  var mcDoctorDevice = new RegExp(MCA.deviceName);

  function mcAccountHarnessCls(h) {
    return MCA.harnessClasses.indexOf(h) >= 0 ? h : 'other';
  }

  function mcAccountNonEmpty(v) {
    return typeof v === 'string' && v ? v : null;
  }

  function mcIdentityKey(hash, fallback) {
    return typeof hash === 'string' && hash ? 'h:' + hash : 'n:' + fallback;
  }

  function mcAccountSquares(acc, d) {
    var devices = (d.slots && d.slots.devices) || [];
    var harness = acc.harness ? String(acc.harness) : '';
    var declared = Object.create(null);
    var declaredOrder = [];
    (acc.signed_in_on || []).forEach(function (entry) {
      if (entry && typeof entry === 'object' && entry.device) {
        var devName = String(entry.device);
        var key = mcIdentityKey(entry.device_hash, devName);
        if (!(key in declared)) declaredOrder.push(key);
        declared[key] = {device: devName, status: entry.status, signinSupported: entry.signin_supported === true};
      }
    });
    var probeDown = Object.create(null);
    devices.forEach(function (dev) {
      if (dev && typeof dev === 'object' && dev.name && mcReach(dev.probe)[0] === 'out of reach') {
        probeDown[mcIdentityKey(dev.device_hash, String(dev.name))] = true;
      }
    });
    var ordered = [];
    var seen = Object.create(null);
    devices.forEach(function (dev) {
      if (!dev || typeof dev !== 'object' || !dev.name) return;
      var name = String(dev.name);
      var key = mcIdentityKey(dev.device_hash, name);
      var runs = harness && (dev.harnesses || []).indexOf(harness) >= 0;
      if ((runs || (key in declared)) && !seen[key]) {
        seen[key] = true;
        ordered.push({key: key, name: name});
      }
    });
    declaredOrder.forEach(function (key) {
      if (!seen[key]) {
        seen[key] = true;
        ordered.push({key: key, name: declared[key].device});
      }
    });
    return ordered.map(function (item) {
      var key = item.key;
      var state;
      if (!(key in declared)) {
        state = 'absent';
      } else if (probeDown[key]) {
        state = 'unreachable';
      } else {
        var st = declared[key].status;
        if (typeof st === 'string' && Object.prototype.hasOwnProperty.call(MCA.signStates, st) && st !== 'absent') {
          state = st;
        } else {
          state = 'unchecked';
        }
      }
      var pair = declared[key];
      return {key: key, device: item.name, state: state, signinSupported: !!pair && pair.device === item.name && pair.signinSupported};
    });
  }

  function mcAccountsModel(d) {
    var usageByKey = Object.create(null);
    ((d.usage && d.usage.accounts) || []).forEach(function (entry) {
      if (entry && typeof entry === 'object' && entry.account) {
        usageByKey[mcIdentityKey(entry.account_hash, String(entry.account))] = entry;
      }
    });
    var now = d.generated_at_epoch;
    var rows = [];
    (d.accounts || []).forEach(function (acc) {
      if (!acc || typeof acc !== 'object') return;
      var accId = acc.id ? String(acc.id) : (acc.name ? String(acc.name) : '');
      var accHash = mcAccountNonEmpty(acc.account_hash);
      var harness = acc.harness ? String(acc.harness) : '';
      var plan = mcAccountNonEmpty(acc.plan);
      var usageEntry = usageByKey[mcIdentityKey(accHash, accId)];
      var room;
      if (usageEntry && now !== null && now !== undefined) {
        var fr = floorRoom(usageEntry, now);
        room = {left: fr.left, tone: fr.tone, lit: fr.lit, note: fr.note};
      } else {
        room = {left: 'n/a', tone: 'muted', lit: 0, note: ''};
      }
      var notTracked = mcAccountNonEmpty(acc.not_tracked);
      var detail = room.note || (notTracked ? 'not tracked: ' + notTracked : '');
      var windows = [plan, detail].filter(function (part) { return part; }).join(' · ');
      var ro = typeof acc.read_only === 'string' && Object.prototype.hasOwnProperty.call(MCA.readOnly, acc.read_only)
        ? acc.read_only : null;
      rows.push({
        id: accId,
        harness: harness,
        plan: plan,
        room: room,
        windows: windows,
        squares: mcAccountSquares(acc, d),
        readOnly: ro,
        canCheck: acc.read_only == null && harness !== MCA.external && typeof acc.id === 'string' &&
          mcDoctorAccountId.test(acc.id) && MCA.defaultIds.indexOf(acc.id) < 0,
        devices: Array.from(new Set((acc.signed_in_on || []).map(function (entry) {
          return entry && mcAccountNonEmpty(entry.device);
        }).filter(Boolean))),
        stripKey: 'head-' + harness + '-' + (accHash || accId),
      });
    });
    return rows;
  }

  function mcDoctorTarget(device) {
    return mcDoctorDevice.test(device) && device !== MCA.external;
  }

  function mcSyncDoctor(c, d) {
    mcReconcile(c, d);
    mcDisable(c.button, !GH.on || !GH.login || !c.devices.some(mcDoctorTarget) || c.reqs.some(mcOutstanding));
    c.out.replaceChildren();
    c.reqs.forEach(function (req) {
      var fmt = mcFormatReq(req);
      if (req.phase === 'done' && req.row.result === 'applied') {
        fmt = Object.prototype.hasOwnProperty.call(MCA.signStates, req.row.new)
          ? MCA.signStates[req.row.new] : MCA.signStates.unchecked;
      }
      add(c.out, el('span', 'mc-m-out-item ' + fmt[0], req.device + ': ' + fmt[1]));
    });
  }

  function mcDoctorCard(account) {
    var c = {devices: [], reqs: [], out: el('span', 'mc-m-out')};
    c.out.setAttribute('role', 'status');
    c.button = el('button', 'mc-a-rt-btn', 'Check sign-in');
    c.button.setAttribute('type', 'button');
    c.button.setAttribute('data-op', 'doctor');
    c.button.addEventListener('click', function () {
      if (c.button.disabled || !GH.on || !GH.login) return;
      c.reqs = c.devices.map(function (device) {
        return mcDoctorTarget(device) ? {device: device, phase: 'sending'}
          : {device: device, phase: 'error', text: 'Device name unavailable.'};
      });
      mcSyncDoctor(c, latest);
      c.reqs.forEach(function (req) {
        if (req.phase !== 'sending') return;
        var body = {target: 'account', op: 'doctor', account: account, device: req.device};
        ghPost('/api/settings', body, true).then(function (res) {
          if (res.status === 202 && mcAccountNonEmpty(res.data.id)) {
            req.phase = 'queued';
            req.id = res.data.id;
          } else {
            req.phase = 'error';
            req.text = 'error: ' + (res.error || (res.status === 202 ? 'missing request id' : 'http-' + res.status));
          }
          mcSyncDoctor(c, latest);
        });
      });
    });
    return c;
  }

  function mcAddDevices(d, harness) {
    var names = ((d.slots && d.slots.devices) || []).filter(function (dev) {
      return dev && (dev.harnesses || []).indexOf(harness) >= 0;
    }).map(function (dev) { return dev.name; });
    var valid = names.filter(function (name) { return typeof name === 'string' && mcDoctorTarget(name); });
    return {names: Array.from(new Set(valid)), unavailable: valid.length !== names.length};
  }

  function mcAddBoxes(c, d) {
    var devices = mcAddDevices(d, c.harness.value);
    var names = devices.names;
    var key = JSON.stringify(devices);
    if (key === c.boxKey) return;
    c.boxKey = key;
    c.devices.replaceChildren();
    c.boxes = names.map(function (name) {
      var label = add(c.devices, el('label'));
      var box = add(label, el('input'));
      box.setAttribute('type', 'checkbox');
      box.setAttribute('data-device', name);
      box.checked = !c.unticked.has(name);
      if (box.checked) box.setAttribute('checked', '');
      box.addEventListener('change', function () {
        if (box.checked) c.unticked.delete(name);
        else c.unticked.add(name);
      });
      add(label, document.createTextNode(name));
      return box;
    });
    if (devices.unavailable) add(c.devices, el('span', 'muted', MCA.unavailableDevices));
    else if (!names.length) add(c.devices, el('span', 'muted', 'No devices run this harness.'));
  }

  function mcAddSync(c, d) {
    mcReconcile(c, d);
    mcAddBoxes(c, d);
    var req = c.reqs[0];
    if (req && req.signin && !mcOutstanding(req) && (req.phase !== 'done' || req.row.result !== 'applied')) {
      req.signin = null;
    }
    c.button.textContent = GH.on && GH.login && GH.accountSignin ? 'Add and sign in everywhere' : 'Add account';
    var locked = !GH.on || !GH.login || c.reqs.some(mcOutstanding) || !!(req && req.signin);
    [c.id, c.harness, c.max, c.button].concat(c.boxes).forEach(function (node) { mcDisable(node, locked); });
    mcRenderOut(c.out, c.reqs, false);
  }

  function mcAddField(fields, label, tag, attrs) {
    var input = add(add(fields, el('label', null, label)), el(tag));
    Object.keys(attrs).forEach(function (key) { input.setAttribute(key, attrs[key]); });
    return input;
  }

  function mcAddBuild() {
    var c = {login: GH.login, root: el('div', 'mc-a-add'), unticked: new Set(), reqs: []};
    add(c.root, el('b', null, 'Add an account'));
    var fields = add(c.root, el('div', 'mc-a-add-fields'));
    c.id = mcAddField(fields, 'id', 'input', {type: 'text', 'data-field': 'id', placeholder: 'account id'});
    c.id.value = '';
    c.harness = mcAddField(fields, 'harness', 'select', {'data-field': 'harness'});
    MCA.signinHarnesses.forEach(function (h) { add(c.harness, el('option', null, h)).setAttribute('value', h); });
    c.harness.value = MCA.signinHarnesses[0];
    c.max = mcAddField(fields, 'max jobs', 'input', {
      type: 'number', 'data-field': 'max_jobs', min: '1', max: '64', placeholder: '1–64'
    });
    c.max.value = '';
    c.devices = add(c.root, el('div', 'mc-a-add-devices'));
    c.devices.setAttribute('role', 'group');
    c.devices.setAttribute('aria-label', 'Devices');
    c.harness.addEventListener('change', function () {
      c.unticked.clear();
      c.boxKey = null;
      mcAddSync(c, latest);
    });
    c.button = add(fields, el('button', 'mc-a-rt-btn', 'Add account'));
    c.button.setAttribute('type', 'button');
    c.button.setAttribute('data-op', 'add');
    c.out = add(c.root, el('span', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    add(c.root, el('p', null, MCA.addNote));
    add(c.root, el('p', 'muted', MCA.checkNote));
    c.button.addEventListener('click', function () {
      if (c.button.disabled || !GH.on || !GH.login) return;
      var id = c.id.value.trim(), max = stCount(c.max.value);
      if (!mcDoctorAccountId.test(id) || max === null || MCA.signinHarnesses.indexOf(c.harness.value) < 0) {
        c.reqs = [{phase: 'error', text: 'Enter a valid account id and max jobs (1–64).'}];
        mcAddSync(c, latest);
        return;
      }
      var req = {phase: 'sending'};
      c.reqs = [req];
      var body = {target: 'account', op: 'add', account: id, harness: c.harness.value, max_jobs: max,
        signed_in_on: c.boxes.filter(function (box) { return box.checked; }).map(function (box) {
          return box.getAttribute('data-device');
        })};
      if (GH.accountSignin && body.signed_in_on.length) {
        req.signin = {account: id, harness: body.harness, devices: body.signed_in_on};
      }
      mcAddSync(c, latest);
      ghPost('/api/settings', body, true).then(function (res) {
        if (res.status === 202 && mcAccountNonEmpty(res.data.id)) {
          req.id = res.data.id;
          req.phase = 'queued';
        } else {
          req.phase = 'error';
          req.text = 'error: ' + (res.error || (res.status === 202 ? 'missing request id' : 'http-' + res.status));
        }
        if (mcAddCard === c && req.signin) render(latest);
        else mcAddSync(c, latest);
      });
    });
    return c;
  }

  function mcAddSignin(row) {
    var req = mcAddCard && mcAddCard.reqs[0];
    var intent = req && req.signin;
    if (!intent || req.phase !== 'done' || req.row.result !== 'applied' ||
        row.id !== intent.account || row.harness !== intent.harness || !row.canCheck ||
        !intent.devices.every(function (device) { return row.devices.indexOf(device) >= 0; })) return null;
    req.signin = null;
    return new Set(intent.devices);
  }

  function mcSigninTarget(row, sq) {
    return row.canCheck && MCA.signinHarnesses.indexOf(row.harness) >= 0 && mcDoctorTarget(sq.device) &&
      sq.signinSupported;
  }

  function mcCanSignin(row, sq) {
    return mcSigninTarget(row, sq) && MCA.needsSignIn.indexOf(sq.state) >= 0;
  }

  function mcSigninLive(s) {
    return !!s && s.phase !== 'done';
  }

  function mcSigninCurrent(card) {
    return GH.on && GH.login && GH.accountSignin && GH.login === card.login &&
      mcSigninCards.get(card.row.id) === card;
  }

  function mcSigninEligible(item) {
    var card = item.card, sq = item.sq;
    return mcCanSignin(card.row, sq) || (card.scope && sq.state === 'unchecked' && mcSigninTarget(card.row, sq));
  }

  function mcSigninQueued(item) {
    var card = item.card;
    return !item.attempt && !item.notStarted && !item.skipped && (mcSigninEligible(item) ||
      (!card.scope && item.sq.state === 'unreachable' && mcSigninTarget(card.row, item.sq)));
  }

  function mcSigninPending(card) {
    return !card.done && Array.from(card.items.values()).some(function (item) {
      if (item.attempt) return mcSigninLive(item.attempt);
      return !card.stopped && mcSigninQueued(item);
    });
  }

  function mcSigninSync(item) {
    var card = item.card;
    var pending = mcSigninPending(card);
    if (card.root && !pending) card.done = true;
    if (card.button) mcDisable(card.button, !mcSigninCurrent(card) || pending);
    if (card.cancel) mcDisable(card.cancel, card.done || card.stopped);
    item.controls.forEach(function (b) { mcDisable(b, !mcSigninCurrent(card) || item.attempt.busy); });
  }

  function mcSigninButton(parent, label, op, click) {
    var b = ghButton(parent, label, click, 'mc-a-rt-btn');
    b.setAttribute('data-op', op);
    return b;
  }

  function mcSigninLeft(at) {
    var seconds = Math.max(0, Math.floor(at - Date.now() / 1000));
    return Math.floor(seconds / 60) + ':' + ('0' + seconds % 60).slice(-2) + ' left';
  }

  function mcAccountCaret() {
    var input = document.activeElement;
    var node = input;
    while (node && (!mcAddCard || node !== mcAddCard.root)) node = node.parentNode;
    return input && (node || input.getAttribute('data-field') === 'signin-code')
      ? {input: input, start: input.selectionStart, end: input.selectionEnd} : null;
  }

  function mcAccountRestore(caret) {
    if (!caret || !caret.input.isConnected) return;
    if (document.activeElement !== caret.input) caret.input.focus({preventScroll: true});
    if (typeof caret.start === 'number') caret.input.setSelectionRange(caret.start, caret.end);
  }

  function mcSigninDraw(item) {
    var s = item.attempt;
    if (!s) {
      item.panelKey = null;
      item.controls = [];
      item.left = null;
      var sq = item.sq;
      var queued = !item.card.done && !item.card.stopped && mcSigninQueued(item);
      var label = item.notStarted ? 'not started' : queued && mcSigninEligible(item) ? 'queued' : MCA.signStates[sq.state][1];
      if (queued && sq.state === 'unreachable') label += ' · it joins the list when ' + sq.device + ' answers again';
      item.slot.setAttribute('data-signin', sq.device);
      item.slot.replaceChildren();
      item.slot.textContent = sq.device + ': ' + label;
      mcSigninSync(item);
      return;
    }
    var v = s.view;
    var key = JSON.stringify([s.phase, s.error, s.sent, v.state, v.url, v.code, v.expires_at]);
    if (key === item.panelKey) {
      if (item.left) item.left.textContent = mcSigninLeft(v.expires_at);
      mcSigninSync(item);
      return;
    }
    item.panelKey = key;
    var caret = mcAccountCaret();
    var active = item.controls.indexOf(document.activeElement) >= 0 ? document.activeElement.getAttribute('data-op') : null;
    item.controls = [];
    item.left = null;
    item.slot.replaceChildren();
    item.slot.setAttribute('data-signin', s.device);
    add(item.slot, el('span', null, s.device + ': ' + (v.state || 'accepted')));
    if (s.error) add(item.slot, el('span', 'bad', 'error: ' + s.error));
    if (s.phase === 'active') {
      var url = String(v.url || '');
      if (/^https:\/\/(claude\.com|auth\.openai\.com)\//.test(url)) {
        var a = add(item.slot, link(null, url));
        a.setAttribute('rel', 'noopener noreferrer');
        a.setAttribute('target', '_blank');
        a.textContent = url;
      }
      if (item.card.row.harness === 'codex' && v.code) add(item.slot, el('code', null, String(v.code)));
      if (v.expires_at) item.left = add(item.slot, el('span', 'muted', mcSigninLeft(v.expires_at)));
      var actions = add(item.slot, el('div', 'mc-m-levers'));
      if (item.card.row.harness === 'claude' && s.sent) add(actions, el('span', null, 'code sent'));
      else if (item.card.row.harness === 'claude') {
        if (!s.input) {
          s.input = el('input', 'mc-m-in mc-m-pick');
          s.input.setAttribute('data-field', 'signin-code');
          s.input.setAttribute('autocomplete', 'off');
          s.input.setAttribute('placeholder', 'code');
          s.input.setAttribute('aria-label', 'code for ' + s.device);
        }
        add(actions, s.input);
        item.controls.push(mcSigninButton(actions, 'Send', 'signin-code', function () {
          if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active' || s.busy || s.sent) return;
          var code = String(s.input.value || '').trim();
          if (code) mcSigninSubmit(item, s, 'code', {id: s.id, code: code});
          else { s.error = 'enter the code'; mcSigninDraw(item); }
        }));
      }
      item.controls.push(mcSigninButton(actions, 'Cancel', 'signin-cancel', function () {
        mcSigninSubmit(item, s, 'cancel', {id: s.id});
      }));
      add(item.slot, el('span', 'muted', MCA.signinRemind));
    }
    mcSigninSync(item);
    mcAccountRestore(caret);
    var target = item.controls.find(function (b) { return b.getAttribute('data-op') === active; });
    if (target && !target.disabled) target.focus({preventScroll: true});
  }

  function mcSigninFinish(item, s, state, tooMany) {
    if (tooMany && !item.retried && !item.card.stopped) {
      item.retried = true;
      item.attempt = null;
    } else {
      s.phase = 'done';
      s.view = {state: state};
      s.input = null;
      s.error = null;
    }
    mcSigninDraw(item);
  }

  function mcSigninSubmit(item, s, op, body) {
    if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active' || s.busy ||
        (op === 'code' && s.sent)) return;
    s.busy = true;
    s.error = null;
    mcSigninDraw(item);
    ghPost('/api/accounts/signin/' + op, body, true).then(function (res) {
      s.busy = false;
      if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active') return;
      if (res.status !== 202) s.error = res.error;
      else if (op === 'code') { s.sent = true; s.input = null; }
      mcSigninDraw(item);
    });
  }

  function mcSigninPump() {
    mcSigninCards.forEach(function (card) {
      if (!mcSigninCurrent(card) || card.done || card.stopped) return;
      card.items.forEach(function (item) {
        if (!mcSigninQueued(item) || !mcSigninEligible(item)) return;
        var live = 0;
        mcSigninCards.forEach(function (c) {
          c.items.forEach(function (i) { if (mcSigninLive(i.attempt)) live++; });
        });
        if (live < 2) mcSigninStart(item);
      });
    });
  }

  function mcSigninTick() {
    mcSigninPump();
    mcSigninCards.forEach(function (card) {
      if (!mcSigninCurrent(card)) return;
      card.items.forEach(function (item) {
        var s = item.attempt;
        if (!s || s.phase !== 'active') return;
        mcSigninDraw(item);
        if (s.polling) return;
        s.polling = true;
        ghGet('/api/accounts/signin?id=' + encodeURIComponent(s.id)).then(function (res) {
          s.polling = false;
          if (!mcSigninCurrent(card) || item.attempt !== s) return;
          if (res.status === 404) mcSigninFinish(item, s, 'error: no-attempt');
          else if (res.ok && res.data.result) {
            mcSigninFinish(item, s, 'sign-in ' + res.data.result + (res.data.error ? ': ' + res.data.error : ''),
                           res.data.result === 'refused' && res.data.error === 'too-many');
          } else if (res.ok) { s.view = res.data; mcSigninDraw(item); }
        });
      });
    });
  }

  function mcSigninStart(item) {
    var card = item.card;
    if (!mcSigninCurrent(card) || card.stopped || !mcSigninQueued(item) || !mcSigninEligible(item)) return;
    var s = {device: item.sq.device, phase: 'starting', view: {state: 'Starting…'}, error: null,
             sent: false, busy: false, polling: false, input: null};
    item.attempt = s;
    item.panelKey = null;
    mcSigninDraw(item);
    ghPost('/api/accounts/signin', {account: card.row.id, device: s.device}, true).then(function (res) {
      if (!mcSigninCurrent(card) || item.attempt !== s) return;
      if (res.status !== 202 || !mcAccountNonEmpty(res.data.id)) {
        mcSigninFinish(item, s, 'error: ' + (res.error || 'missing attempt id'), res.error === 'too-many');
        return;
      }
      s.id = res.data.id;
      s.phase = 'active';
      s.view = {state: 'accepted'};
      mcSigninDraw(item);
    });
  }

  function mcSigninReconcile(card) {
    var nextItems = new Map();
    card.row.squares.forEach(function (sq) {
      if (card.scope && !card.scope.has(sq.device)) return;
      var item = card.items.get(sq.key);
      if (!item) {
        var slot = el('div', 'mc-a-signin-item mc-m-out');
        slot.setAttribute('role', 'status');
        item = {card: card, slot: slot, attempt: null, controls: [], retried: false};
      }
      item.sq = sq;
      if (card.scope && !item.attempt && !mcSigninEligible(item)) item.skipped = true;
      nextItems.set(sq.key, item);
    });
    card.items.forEach(function (item, key) {
      if (!nextItems.has(key) && (item.attempt || item.retried || item.notStarted)) {
        item.sq = Object.assign({}, item.sq, {state: 'absent', signinSupported: false});
        nextItems.set(key, item);
      }
    });
    card.items = nextItems;
    if (!mcSigninPending(card)) card.done = true;
    var header = el('div', 'mc-a-signin-head');
    add(header, el('b', null, 'Sign in everywhere: ' + card.row.id));
    card.cancel = mcSigninButton(header, 'Cancel', 'signin-walk-cancel', function () {
      if (!mcSigninCurrent(card) || card.cancel.disabled) return;
      card.stopped = true;
      card.items.forEach(function (item) { if (mcSigninQueued(item)) item.notStarted = true; });
      card.items.forEach(mcSigninDraw);
    });
    mcDisable(card.cancel, card.done || card.stopped);
    card.root.replaceChildren(header);
    card.items.forEach(function (item) {
      add(card.root, item.slot);
      mcSigninDraw(item);
    });
  }

  function mcSigninOpen(card, rowEl, scope) {
    card.done = false;
    card.stopped = false;
    card.scope = scope;
    card.items = new Map();
    if (!card.root) card.root = el('div', 'mc-a-signin');
    if (card.root.parentNode !== rowEl) add(rowEl, card.root);
    mcSigninReconcile(card);
    if (!mcSigninTicking) { mcSigninTicking = true; setInterval(mcSigninTick, 1000); }
  }

  function mcRenderSignin(rowEl, row, nextCards) {
    var enabled = GH.on && GH.login && GH.accountSignin;
    var missing = enabled ? row.squares.filter(function (sq) { return mcCanSignin(row, sq); }) : [];
    row.squares.forEach(function (sq) {
      if (MCA.needsSignIn.indexOf(sq.state) >= 0 && missing.indexOf(sq) < 0) {
        add(rowEl, el('span', 'muted', sq.device + ': sign in at the device'));
      }
    });
    if (!enabled) return;
    var card = mcSigninCards.get(row.id);
    if (!card || card.login !== GH.login || card.row.harness !== row.harness) {
      card = {login: GH.login, items: new Map(), root: null};
    }
    var scope = card.root && mcSigninPending(card) ? null : mcAddSignin(row);
    if (!missing.length && !card.root && !scope) return;
    card.row = row;
    nextCards.set(row.id, card);
    card.button = null;
    if (missing.length) {
      var b = mcSigninButton(rowEl, 'Sign in on ' + mcPlural(missing.length, 'device'), 'signin-everywhere', function () {
        if (b.disabled || card.button !== b || !mcSigninCurrent(card) || mcSigninPending(card)) return;
        mcSigninOpen(card, rowEl, null);
        mcSigninPump();
      });
      card.button = b;
      mcDisable(b, mcSigninPending(card));
    }
    if (scope) mcSigninOpen(card, rowEl, scope);
    else if (card.root) {
      add(rowEl, card.root);
      mcSigninReconcile(card);
    }
  }

  function renderMcAccounts(d) {
    var rows = mcAccountsModel(d);
    var caret = mcAccountCaret();
    var accRoot = panel('mc-accounts', 'Accounts', mcPlural(rows.length, 'account') + ' · ' + MCA.note);
    if (accRoot && !GH.started) { GH.started = true; ghStart(); }
    if (accRoot && GH.on) ghAuth(add(accRoot, el('div', 'mc-m-auth')));
    var pairs = mcAttentionPairs(d.accounts || []);
    if (accRoot && pairs.length) {
      var alerts = add(accRoot, el('ul', 'mc-a-alerts'));
      pairs.forEach(function (pair) {
        var row = add(alerts, el('li', 'mc-a-alert'));
        add(row, el('span', 'mc-a-pair', pair.account + '@' + pair.device));
        add(row, el('span', 'mc-a-status', pair.held ? 'held' : 'signed-out'));
        if (pair.signin_href) add(row, link(null, pair.signin_href)).textContent = 'Sign in';
      });
    }
    if (accRoot) {
      if (!mcAddCard || mcAddCard.login !== GH.login) mcAddCard = mcAddBuild();
      mcAddSync(mcAddCard, d);
    }
    var nextDoctorCards = new Map();
    var nextSigninCards = new Map();
    if (accRoot && rows.length) {
      var list = add(accRoot, el('div', 'mc-a-rows'));
      rows.forEach(function (row) {
        var rowEl = add(list, el('div', 'mc-a-row'));
        rowEl.setAttribute('data-account', row.id);
        rowEl.setAttribute('data-harness', row.harness);
        var who = add(rowEl, el('span', 'mc-a-who'));
        add(who, el('span', 'mc-a-chip mc-a-rt-h-' + mcAccountHarnessCls(row.harness), row.harness));
        add(who, el('b', 'mc-a-id', row.id));
        var room = add(rowEl, el('span', 'mc-a-room'));
        var meter = add(room, el('span', 'mc-a-meter'));
        meter.setAttribute('aria-hidden', 'true');
        add(meter, PX.strip(row.stripKey, {
          effect: 'meter',
          tint: FLOOR.tone_tint[row.room.tone] || FLOOR.tone_tint.muted,
          used: row.room.lit,
          slots: METER_CELLS,
          still: true,
          cell: 2,
          height: 8,
        }));
        add(room, el('b', 'mc-a-left ' + row.room.tone, row.room.left));
        add(rowEl, el('span', 'mc-a-win', row.windows));
        var devs = add(rowEl, el('span', 'mc-a-devs'));
        row.squares.forEach(function (sq) {
          var st = MCA.signStates[sq.state];
          var dv = add(devs, el('span', 'mc-a-dv ' + st[0]));
          dv.setAttribute('data-device', sq.device);
          dv.setAttribute('data-state', sq.state);
          var sqEl = add(dv, el('span', 'mc-a-sq'));
          sqEl.setAttribute('aria-hidden', 'true');
          add(dv, document.createTextNode(sq.device));
          add(dv, el('span', 'vh', ', ' + st[1]));
        });
        if (row.readOnly) {
          add(add(rowEl, el('span', 'mc-a-ro')), chip(MCA.readOnly[row.readOnly], 'muted'));
        }
        if (row.canCheck) {
          var card = (GH.login && mcDoctorCards.get(row.id)) || mcDoctorCard(row.id);
          nextDoctorCards.set(row.id, card);
          card.devices = row.devices;
          mcSyncDoctor(card, d);
          add(rowEl, card.button);
          add(rowEl, card.out);
        }
        mcRenderSignin(rowEl, row, nextSigninCards);
      });
    }
    mcDoctorCards = nextDoctorCards;
    mcSigninCards = nextSigninCards;
    mcSigninCards.forEach(function (card) { card.items.forEach(mcSigninSync); });
    mcSigninPump();
    if (accRoot) {
      mcAddSync(mcAddCard, d);
      add(accRoot, mcAddCard.root);
    }
    mcAccountRestore(caret);
    var root = panel('rules', 'Rules and limits', MCA.rules);
    if (!root) return;
    var rules = d.rules || [];
    if (!rules.length) add(root, el('p', 'empty', 'rules unavailable'));
    var ul = add(root, el('ul', 'mc-a-rules'));
    rules.concat([{key: 'self-heal', text: MCA.selfHeal}]).forEach(function (r) {
      var li = add(ul, el('li', 'mc-a-rule'));
      add(li, el('span', 'mc-a-k', r.key));
      add(li, el('span', 'mc-a-v', r.text));
    });
    add(root, el('div', 'sys-sub', 'projects'));
    var projects = d.projects || [];
    if (!projects.length) { add(root, el('p', 'empty', 'no projects loaded')); return; }
    var feed = add(root, el('ul', 'feed'));
    projects.forEach(function (p) {
      var li = add(feed, el('li'));
      add(li, el('span', 'ticket', p.repo));
      add(li, el('span', 'what', p.tracker));
      add(li, el('span', 'sys-proj', projectLine(p)));
    });
  }

  function mcScorecardRow(row) {
    function metric(value, format) { return value == null ? RP.text.unknown : format(value); }
    var values = [
      row.role, row.harness, row.model || RP.text.unknown, row.effort || RP.text.unknown,
      num(row.jobs), num(row.tickets), metric(row.r1_approve_pct, rpPct100),
      metric(row.avg_review_rounds, function (v) { return tenths(Math.floor(v * 10 + 0.5)); }),
      metric(row.fail_pct, rpPct100), metric(row.exit0_fail_pct, rpPct100),
      metric(row.avg_total_tokens, function (v) { return num(Math.floor(v + 0.5)); }),
      metric(row.median_elapsed_seconds, dur), metric(row.shadow_usd_per_ticket, usd)
    ];
    var list = el('dl', 'mc-a-score-row');
    RP.scorecard_cols.forEach(function (label, i) {
      var cell = add(list, el('div'));
      add(cell, el('dt', null, label));
      add(cell, el('dd', null, values[i]));
    });
    return list;
  }

  var mcScorecardBundle = null;
  function renderMcScorecard() {
    if (!byId('mc-a-scorecard')) return;
    loadEvals();
    tickers.push({run: loadEvals});
    if (EVALS.bundle === mcScorecardBundle) return;
    var root = panel('mc-a-scorecard', MCA.scorecardTitle, rpRollupSub());
    var rows = EVALS.bundle.model_scorecard;
    if (rows && rows.length) {
      rows.forEach(function (row) { add(root, mcScorecardRow(row)); });
    } else {
      add(root, el('p', 'empty', rows ? RP.text.empty_scorecard : RP.text.no_scorecard));
    }
    mcScorecardBundle = EVALS.bundle;
  }

  MC_SCREENS.accounts = [renderMcAccounts, renderMcScorecard];
