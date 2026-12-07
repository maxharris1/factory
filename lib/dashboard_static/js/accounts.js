  var MCA = __MC_ACCOUNTS__;
  var mcDoctorCards = new Map();
  var mcAddCard = null;
  var mcSigninCards = new Map();
  var mcManageCards = new Map();
  var mcPairCards = new Map();
  var mcOpenManage = Object.create(null);
  var mcOpenPair = null;
  var mcLastHash = '';
  var mcSigninTicking = false;
  var mcDoctorAccountId = new RegExp(MCA.accountId);
  var mcDoctorDevice = new RegExp(MCA.deviceName);
  var mcSigninUrlRe = /^https:\/\/(claude\.com|auth\.openai\.com|cursor\.com|authenticator\.cursor\.sh|accounts\.google\.com)\//;
  var WINDOWS = ['five_hour', 'seven_day'];
  var WINDOW_NAMES = {five_hour: '5-hour', seven_day: '7-day'};
  var METER_CELLS = 20;
  function usageTone(x) { return x >= 0.5 ? 'ok' : x >= 0.2 ? 'warn' : 'bad'; }
  function accountName(e) { return e.label || e.account; }
  function accountView(e, now) {
    var fresh = WINDOWS.filter(function (w) { return e[w].state === 'ok'; });
    var planned = WINDOWS.filter(function (w) { return e[w].state !== 'not on plan'; });
    var v = {entry: e, limit: e.limit_label, pct: null, tone: null, tag: null, lit: 0};
    if (e.state === 'no telemetry') {
      v.windows = WINDOWS.map(function () { return [e.state, 'muted']; });
      v.resets = [e.state, 'muted'];
    } else {
      v.windows = WINDOWS.map(function (w) {
        if (fresh.indexOf(w) >= 0) return [halfUp(e[w].used * 100) + '% used', null];
        if (e[w].state === 'stale' && e[w].used !== null) {
          return [halfUp(e[w].used * 100) + '% used · stale, read ' + dur(now - e[w].observed_at) + ' ago', 'muted'];
        }
        return [e[w].state === 'not on plan' ? 'not on this plan' : e[w].state, 'muted'];
      });
      var ends = fresh.filter(function (w) { return e[w].resets_at !== null; })
        .map(function (w) { return e[w].resets_at; });
      v.resets = ends.length ? ['in ' + dur(Math.min.apply(null, ends) - now), null] : ['no reading', 'muted'];
    }
    if (e.limit_label || !fresh.length) {
      v.label = accountName(e) + ' headroom: ' +
        (e.limit_label || (e.state === 'no telemetry' ? 'no telemetry' : 'no reading'));
      return v;
    }
    var only = fresh.length === 1 && planned.length > 1 ? WINDOW_NAMES[fresh[0]] : null;
    v.pct = halfUp(e.headroom * 100);
    v.lit = Math.floor((2 * v.pct + 5) / 10);
    v.tone = only ? 'neutral' : usageTone(e.headroom);
    v.tag = only ? '(' + only + ' only)' : null;
    v.label = accountName(e) + ' headroom ' + v.pct + ' percent' + (only ? ', from the ' + only + ' window only' : '') +
      ': ' + v.lit + ' of ' + METER_CELLS + ' cells lit';
    return v;
  }
  function projectLine(p) {
    if (p.status !== 'ok' || !p.rounds) return 'ship mode and round cap: unknown (' + (p.reason || 'not read') + ')';
    return 'ship mode ' + p.ship + (p.approver ? ' (approver ' + p.approver + ')' : '') +
      ' · round cap ' + p.rounds.low + ' low, ' + p.rounds.high + ' high';
  }

  function mcHidden(node, on) {
    node.hidden = !!on;
  }

  function mcIsHttpUrl(s) {
    return typeof s === 'string' && (s.indexOf('http' + '://') === 0 || s.indexOf('https' + '://') === 0) && s.indexOf(' ') < 0;
  }

  function mcIsLocalCallbackUrl(s) {
    if (typeof s !== 'string' || s.indexOf('http' + '://') !== 0) return false;
    var rest = s.slice(7);
    return /^(localhost|127\.0\.0\.1):\d+\//.test(rest);
  }

  function mcParsePairHash() {
    if (typeof location === 'undefined' || !location.hash) return null;
    var m = /^#(?:signin|pair)=([^@]+)@(.+)$/.exec(location.hash);
    if (!m) return null;
    var acc = decodeURIComponent(m[1]), dev = decodeURIComponent(m[2]);
    if (!mcDoctorAccountId.test(acc) || !mcDoctorTarget(dev)) return null;
    return {account: acc, device: dev};
  }

  function mcSyncPairHash() {
    if (typeof location === 'undefined') return;
    var h = location.hash || '';
    if (h === mcLastHash) return;
    mcLastHash = h;
    var parsed = mcParsePairHash();
    if (parsed) mcOpenPair = parsed;
  }

  if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('hashchange', function () {
      if (!byId('mc-accounts')) return;
      mcSyncPairHash();
      if (typeof latest !== 'undefined' && latest) render(latest);
    });
  }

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
        declared[key] = {
          device: devName,
          status: entry.status,
          signinSupported: entry.signin_supported === true,
          signinFlow: mcAccountNonEmpty(entry.signin_flow),
          authMethod: mcAccountNonEmpty(entry.auth_method),
          subscriptionType: mcAccountNonEmpty(entry.subscription_type),
          checkedAt: typeof entry.checked_at === 'number' ? entry.checked_at : null,
          sameLoginAs: Array.isArray(entry.same_login_as) ? entry.same_login_as : [],
          ghStatus: mcAccountNonEmpty(entry.gh_status),
          held: entry.held === true,
          holdReason: mcAccountNonEmpty(entry.hold_reason),
          diagnostic: entry.diagnostic && typeof entry.diagnostic === 'object' ? entry.diagnostic : null,
        };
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
      return {
        key: key,
        device: item.name,
        state: state,
        signinSupported: !!pair && pair.device === item.name && pair.signinSupported,
        signinFlow: pair ? pair.signinFlow : null,
        authMethod: pair ? pair.authMethod : null,
        subscriptionType: pair ? pair.subscriptionType : null,
        checkedAt: pair ? pair.checkedAt : null,
        sameLoginAs: pair ? pair.sameLoginAs : [],
        ghStatus: pair ? pair.ghStatus : null,
        held: pair ? pair.held : false,
        holdReason: pair ? pair.holdReason : null,
        diagnostic: pair ? pair.diagnostic : null,
      };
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
        authMode: mcAccountNonEmpty(acc.auth_mode) || 'oauth',
        endpoint: mcAccountNonEmpty(acc.endpoint),
        endpointScope: mcAccountNonEmpty(acc.endpoint_scope),
        placement: mcAccountNonEmpty(acc.placement) || 'explicit',
        shardCount: typeof acc.shard_count === 'number' ? acc.shard_count : null,
        recommendedDevices: Array.isArray(acc.recommended_devices) ? acc.recommended_devices : null,
        maxJobs: typeof acc.max_jobs === 'number' ? acc.max_jobs : null,
        paused: !!acc.paused,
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
    if (req && req.pendingSecret && req.phase === 'done') {
      var pending = req.pendingSecret;
      req.pendingSecret = null;
      if (req.row && req.row.result === 'applied' && GH.on && GH.login) {
        var sreq = {phase: 'sending', field: 'secret'};
        c.reqs.push(sreq);
        ghPost('/api/accounts/secret', {account: pending.account, secret: pending.secret}, true).then(function (res) {
          if (res.status === 202 && mcAccountNonEmpty(res.data.id)) {
            sreq.id = res.data.id;
            sreq.phase = 'queued';
          } else {
            sreq.phase = 'error';
            sreq.text = 'secret error: ' + (res.error || 'http-' + res.status);
          }
          mcAddSync(c, latest);
        });
      }
    }
    var authMode = c.authMode.value || 'oauth';
    var placement = c.placement.value || 'explicit';
    var showEndpoint = authMode === 'endpoint';
    var showShard = placement === 'shard';
    var showSecret = authMode === 'api_key' || authMode === 'endpoint';
    mcHidden(c.extra, !showEndpoint && !showShard && !showSecret);
    mcHidden(c.endpointWrap, !showEndpoint);
    mcHidden(c.scopeWrap, !showEndpoint);
    mcHidden(c.shardWrap, !showShard);
    mcHidden(c.apiKeyWrap, !showSecret);
    mcHidden(c.devices, placement !== 'explicit');
    var willWalk = GH.on && GH.login && GH.accountSignin && authMode === 'oauth';
    c.button.textContent = willWalk ? 'Add and sign in everywhere' : 'Add account';
    var locked = !GH.on || !GH.login || c.reqs.some(mcOutstanding) || !!(req && req.signin);
    [c.id, c.harness, c.max, c.authMode, c.placement, c.endpoint, c.endpointScope, c.shardCount, c.apiKey, c.button]
      .concat(c.boxes).forEach(function (node) { mcDisable(node, locked); });
    mcRenderOut(c.out, c.reqs, false);
  }

  function mcAddField(fields, label, tag, attrs) {
    var wrap = add(fields, el('label', null, label));
    var input = add(wrap, el(tag));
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
    c.authMode = mcAddField(fields, 'auth', 'select', {'data-field': 'auth_mode'});
    MCA.authModes.forEach(function (pair) { add(c.authMode, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.authMode.value = MCA.authModes[0][0];
    c.placement = mcAddField(fields, 'placement', 'select', {'data-field': 'placement'});
    MCA.placements.forEach(function (pair) { add(c.placement, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.placement.value = MCA.placements[0][0];
    c.button = add(fields, el('button', 'mc-a-rt-btn', 'Add account'));
    c.button.setAttribute('type', 'button');
    c.button.setAttribute('data-op', 'add');
    c.extra = add(c.root, el('div', 'mc-a-add-extra'));
    mcHidden(c.extra, true);
    c.endpoint = mcAddField(c.extra, 'endpoint', 'input', {
      type: 'url', 'data-field': 'endpoint', placeholder: 'local or tailnet URL'
    });
    c.endpoint.value = '';
    c.endpointWrap = c.endpoint.parentNode;
    mcHidden(c.endpointWrap, true);
    c.endpointScope = mcAddField(c.extra, 'scope', 'select', {'data-field': 'endpoint_scope'});
    MCA.endpointScopes.forEach(function (pair) { add(c.endpointScope, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.endpointScope.value = MCA.endpointScopes[0][0];
    c.scopeWrap = c.endpointScope.parentNode;
    mcHidden(c.scopeWrap, true);
    c.shardCount = mcAddField(c.extra, 'shards', 'input', {
      type: 'number', 'data-field': 'shard_count', min: '1', max: '64', placeholder: '1–64'
    });
    c.shardCount.value = '';
    c.shardWrap = c.shardCount.parentNode;
    mcHidden(c.shardWrap, true);
    c.apiKey = mcAddField(c.extra, 'api key', 'input', {
      type: 'password', 'data-field': 'api_key', autocomplete: 'off', placeholder: 'write-only'
    });
    c.apiKey.value = '';
    c.apiKeyWrap = c.apiKey.parentNode;
    mcHidden(c.apiKeyWrap, true);
    c.devices = add(c.root, el('div', 'mc-a-add-devices'));
    c.devices.setAttribute('role', 'group');
    c.devices.setAttribute('aria-label', 'Devices');
    c.harness.addEventListener('change', function () {
      c.unticked.clear();
      c.boxKey = null;
      mcAddSync(c, latest);
    });
    c.authMode.addEventListener('change', function () { mcAddSync(c, latest); });
    c.placement.addEventListener('change', function () { mcAddSync(c, latest); });
    c.out = add(c.root, el('span', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    add(c.root, el('p', null, MCA.addNote));
    add(c.root, el('p', 'muted', MCA.checkNote));
    c.button.addEventListener('click', function () {
      if (c.button.disabled || !GH.on || !GH.login) return;
      var id = c.id.value.trim(), max = stCount(c.max.value);
      var authMode = c.authMode.value || 'oauth';
      var placement = c.placement.value || 'explicit';
      if (!mcDoctorAccountId.test(id) || max === null || MCA.signinHarnesses.indexOf(c.harness.value) < 0) {
        c.reqs = [{phase: 'error', text: 'Enter a valid account id and max jobs (1–64).'}];
        mcAddSync(c, latest);
        return;
      }
      var endpointVal = c.endpoint.value.trim();
      if (authMode === 'endpoint' && !mcIsHttpUrl(endpointVal)) {
        c.reqs = [{phase: 'error', text: 'Enter a valid endpoint URL.'}];
        mcAddSync(c, latest);
        return;
      }
      var shardVal = placement === 'shard' ? stCount(c.shardCount.value) : null;
      if (placement === 'shard' && shardVal === null) {
        c.reqs = [{phase: 'error', text: 'Enter a valid shard count (1–64).'}];
        mcAddSync(c, latest);
        return;
      }
      var req = {phase: 'sending'};
      c.reqs = [req];
      var signedInOn = placement === 'explicit'
        ? c.boxes.filter(function (box) { return box.checked; }).map(function (box) {
            return box.getAttribute('data-device');
          })
        : [];
      var body = {target: 'account', op: 'add', account: id, harness: c.harness.value, max_jobs: max,
        signed_in_on: signedInOn};
      if (authMode !== 'oauth') body.auth_mode = authMode;
      if (authMode === 'endpoint') {
        body.endpoint = endpointVal;
        body.endpoint_scope = c.endpointScope.value || 'local';
      }
      if (placement !== 'explicit') {
        body.placement = placement;
        if (placement === 'shard') body.shard_count = shardVal;
      }
      var rawSecret = c.apiKey.value.trim();
      if ((authMode === 'api_key' || authMode === 'endpoint') && rawSecret) {
        req.pendingSecret = {account: id, secret: rawSecret};
        c.apiKey.value = '';
      }
      if (GH.accountSignin && authMode === 'oauth' && body.signed_in_on.length) {
        req.signin = {account: id, harness: body.harness, devices: body.signed_in_on};
      }
      mcAddSync(c, latest);
      ghPost('/api/settings', body, true).then(function (res) {
        if (res.status === 202 && mcAccountNonEmpty(res.data.id)) {
          req.id = res.data.id;
          req.phase = 'queued';
        } else {
          req.phase = 'error';
          req.pendingSecret = null;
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
    var epoch = typeof at === 'number' ? at : Date.parse(String(at || '')) / 1000;
    if (!isFinite(epoch)) return '';
    var seconds = Math.max(0, Math.floor(epoch - Date.now() / 1000));
    return Math.floor(seconds / 60) + ':' + ('0' + seconds % 60).slice(-2) + ' left';
  }

  function mcSigninProvider(harness) {
    return harness === 'claude' ? 'Claude' : harness === 'codex' ? 'OpenAI Codex'
      : harness === 'cursor' ? 'Cursor' : harness === 'gemini' ? 'Google' : harness;
  }

  function mcAccountCaret() {
    var input = document.activeElement;
    var node = input;
    while (node && (!mcAddCard || node !== mcAddCard.root)) node = node.parentNode;
    var field = input && input.getAttribute('data-field');
    return input && (node || field === 'signin-code' || field === 'signin-callback')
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
    var headRow = add(item.slot, el('div', 'mc-a-signin-status'));
    add(headRow, el('span', null, s.device + ': ' + (v.state || 'accepted')));
    if (s.phase === 'active' && v.expires_at) {
      var leftText = mcSigninLeft(v.expires_at);
      if (leftText) item.left = add(headRow, el('span', 'muted', leftText));
    }
    if (s.error) add(item.slot, el('span', 'bad', 'error: ' + s.error));
    if (s.phase === 'active') {
      var url = String(v.url || '');
      var hasUrl = mcSigninUrlRe.test(url);
      var harness = item.card.row.harness;
      var provider = mcSigninProvider(harness);
      var flow = item.sq.signinFlow || (harness === 'claude' ? 'paste_code' : harness === 'gemini' ? 'localhost_callback' : 'device_approval');
      if (v.state === 'awaiting-callback') flow = 'localhost_callback';
      else if (v.state === 'awaiting-code') flow = 'paste_code';
      else if (v.state === 'awaiting-approval') flow = 'device_approval';
      var readyForInput = hasUrl || v.state === 'awaiting-code' || v.state === 'awaiting-callback' || v.state === 'awaiting-approval';
      if (!readyForInput) {
        var waitMsg = v.state === 'verifying'
          ? 'Verifying ' + provider + ' sign-in on ' + s.device + '…'
          : v.state === 'preparing'
            ? 'Preparing isolated account home on ' + s.device + '…'
            : v.state === 'launching'
              ? 'Connecting to ' + s.device + ' and starting ' + provider + ' CLI…'
              : v.state === 'awaiting-url'
                ? 'Waiting for ' + provider + ' on ' + s.device + ' to print the sign-in link…'
                : 'Starting ' + provider + ' OAuth on ' + s.device + '… Your sign-in link will appear here in a few seconds.';
        add(item.slot, el('p', 'mc-a-signin-step muted', waitMsg));
      } else {
        var step1 = add(item.slot, el('div', 'mc-a-signin-step'));
        if (hasUrl) {
          var a = add(step1, link('mc-a-signin-open', url));
          a.setAttribute('rel', 'noopener noreferrer');
          a.setAttribute('target', '_blank');
          a.textContent = 'Open ' + provider + ' sign-in \u2197';
        }
        if (flow === 'device_approval') {
          if (v.code) {
            var codeWrap = add(step1, el('span', 'mc-a-signin-code'));
            add(codeWrap, document.createTextNode('Device code: '));
            add(codeWrap, el('code', null, String(v.code)));
          }
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Open the link above, sign in (with MFA if prompted), and click Approve. ' +
            'Step 2: Waiting for approval \u2014 this finishes automatically with nothing to paste.'));
        } else if (flow === 'paste_code') {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Open the link above and sign in to ' + provider + '. ' +
            'Step 2: Copy the one-time confirmation code shown on screen (not an API key) and paste it below:'));
        } else if (flow === 'localhost_callback') {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Open the link above and sign in to ' + provider + '. ' +
            'Step 2: After your browser redirects to localhost, copy the full URL from your address bar and paste it below:'));
        }
      }
      var actions = add(item.slot, el('div', 'mc-m-levers'));
      if (readyForInput && flow === 'paste_code' && s.sent) add(actions, el('span', null, 'code sent \u2014 verifying…'));
      else if (readyForInput && flow === 'paste_code') {
        if (!s.input) {
          s.input = el('input', 'mc-m-in mc-m-pick');
          s.input.setAttribute('data-field', 'signin-code');
          s.input.setAttribute('autocomplete', 'off');
          s.input.setAttribute('placeholder', 'paste one-time OAuth code');
          s.input.setAttribute('aria-label', 'one-time OAuth code for ' + s.device);
        }
        add(actions, s.input);
        item.controls.push(mcSigninButton(actions, 'Finish sign-in', 'signin-code', function () {
          if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active' || s.busy || s.sent) return;
          var code = String(s.input.value || '').trim();
          if (code) mcSigninSubmit(item, s, 'code', {id: s.id, code: code});
          else { s.error = 'paste the one-time code shown after signing in'; mcSigninDraw(item); }
        }));
      } else if (readyForInput && flow === 'localhost_callback' && s.sent) {
        add(actions, el('span', null, 'callback sent \u2014 verifying…'));
      } else if (readyForInput && flow === 'localhost_callback') {
        if (!s.input) {
          s.input = el('input', 'mc-m-in mc-m-pick');
          s.input.setAttribute('data-field', 'signin-callback');
          s.input.setAttribute('autocomplete', 'off');
          s.input.setAttribute('placeholder', 'paste localhost redirect URL');
          s.input.setAttribute('aria-label', 'callback URL for ' + s.device);
        }
        add(actions, s.input);
        item.controls.push(mcSigninButton(actions, 'Finish sign-in', 'signin-callback', function () {
          if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active' || s.busy || s.sent) return;
          var cb = String(s.input.value || '').trim();
          if (mcIsLocalCallbackUrl(cb)) {
            mcSigninSubmit(item, s, 'callback', {id: s.id, url: cb});
          } else {
            s.error = 'paste the full localhost redirect URL from your browser address bar';
            mcSigninDraw(item);
          }
        }));
      }
      item.controls.push(mcSigninButton(actions, 'Cancel', 'signin-cancel', function () {
        mcSigninSubmit(item, s, 'cancel', {id: s.id});
      }));
      if (readyForInput && flow === 'paste_code') add(item.slot, el('span', 'muted', MCA.signinRemind));
      else if (readyForInput && flow === 'localhost_callback') add(item.slot, el('span', 'muted', MCA.callbackRemind));
    } else if (s.phase === 'done') {
      var doneState = String(v.state || '');
      if (doneState.indexOf('unreachable') >= 0) {
        add(item.slot, el('p', 'mc-a-signin-step muted',
          s.device + ' did not answer over SSH/Tailscale. Bring ' + s.device + ' online and click Sign in to try again.'));
      } else if (doneState.indexOf('relay-unreadable') >= 0) {
        add(item.slot, el('p', 'mc-a-signin-step bad',
          'Dashboard server cannot read sign-in relay files — check group/setgid (chmod 2770) on the relay directory.'));
      } else if (doneState.indexOf('no-attempt') >= 0) {
        add(item.slot, el('p', 'mc-a-signin-step muted',
          'Sign-in session expired or dashboard restarted. Click Sign in to start a fresh attempt.'));
      }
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
        ((op === 'code' || op === 'callback') && s.sent)) return;
    s.busy = true;
    s.error = null;
    mcSigninDraw(item);
    ghPost('/api/accounts/signin/' + op, body, true).then(function (res) {
      s.busy = false;
      if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active') return;
      if (res.status !== 202) s.error = res.error;
      else if (op === 'code' || op === 'callback') { s.sent = true; s.input = null; }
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
    var heading = card.scope && card.scope.size === 1
      ? 'Sign in: ' + card.row.id + '@' + Array.from(card.scope)[0]
      : 'Sign in everywhere: ' + card.row.id;
    add(header, el('b', null, heading));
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

  function mcSigninOpen(card, hostEl, scope, anchorPair) {
    card.done = false;
    card.stopped = false;
    card.scope = scope;
    card.anchorPair = anchorPair || null;
    card.items = new Map();
    if (!card.root) card.root = el('div', 'mc-a-signin');
    if (card.root.parentNode !== hostEl) add(hostEl, card.root);
    mcSigninReconcile(card);
    if (!mcSigninTicking) { mcSigninTicking = true; setInterval(mcSigninTick, 1000); }
  }

  function mcRenderSignin(rowEl, row, nextCards, selectedSq) {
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
        mcSigninOpen(card, rowEl, null, null);
        mcSigninPump();
      });
      card.button = b;
      mcDisable(b, mcSigninPending(card));
    }
    var anchoredHere = selectedSq && card.anchorPair === (row.id + '@' + selectedSq.device);
    if (scope) mcSigninOpen(card, rowEl, scope, null);
    else if (card.root && !anchoredHere) {
      add(rowEl, card.root);
      mcSigninReconcile(card);
    }
  }

  function mcPostAccountAction(state, url, body, label) {
    if (!GH.on || !GH.login || state.reqs.some(mcOutstanding)) return;
    var req = {field: label, phase: 'sending'};
    state.reqs = [req];
    render(latest);
    ghPost(url, body, true).then(function (res) {
      if (res.status === 202 && mcAccountNonEmpty(res.data.id)) {
        req.id = res.data.id;
        req.phase = 'queued';
      } else {
        req.phase = 'error';
        req.text = 'error: ' + (res.error || (res.status === 202 ? 'missing request id' : 'http-' + res.status));
      }
      render(latest);
    });
  }

  function mcRenderPairDrawer(rowEl, row, sq, d, nextSigninCards) {
    var key = row.id + '@' + sq.device;
    var state = mcPairCards.get(key);
    if (!state || state.login !== GH.login) {
      state = {login: GH.login, reqs: []};
      mcPairCards.set(key, state);
    }
    mcReconcile(state, d);
    var box = add(rowEl, el('div', 'mc-a-drawer'));
    box.setAttribute('data-pair', key);
    var head = add(box, el('div', 'mc-a-drawer-head'));
    add(head, el('b', null, key));
    var st = MCA.signStates[sq.state] || MCA.signStates.unchecked;
    add(head, chip(st[1], st[0]));
    var closeBtn = mcSigninButton(head, 'Close', 'close-pair', function () {
      mcOpenPair = null;
      render(latest);
    });
    closeBtn.setAttribute('aria-label', 'Close pair details for ' + key);
    var meta = add(box, el('dl', 'mc-a-diag-meta'));
    var facts = [
      ['auth mode', row.authMode],
      ['auth method', sq.authMethod || '—'],
      ['plan', sq.subscriptionType || row.plan || '—'],
      ['GitHub auth', sq.ghStatus || 'ok / unchecked'],
    ];
    if (row.endpoint) facts.push(['endpoint', row.endpoint + (row.endpointScope ? ' (' + row.endpointScope + ')' : '')]);
    facts.forEach(function (f) {
      var item = add(meta, el('div'));
      add(item, el('dt', null, f[0]));
      add(item, el('dd', null, f[1]));
    });
    if (sq.sameLoginAs && sq.sameLoginAs.length) {
      add(box, el('p', 'mc-a-diag-warn', 'Collision: same login as ' + sq.sameLoginAs.join(', ')));
    }
    if (sq.holdReason) {
      add(box, el('p', 'mc-a-diag-bad', 'Held: ' + sq.holdReason));
    }
    if (sq.diagnostic) {
      var diag = sq.diagnostic;
      var dbox = add(box, el('div', 'mc-a-diag-box'));
      var parts = [diag.source || 'doctor'];
      if (diag.cli_version) parts.push('cli ' + diag.cli_version);
      if (diag.fingerprint_short) parts.push('fp:' + diag.fingerprint_short);
      if (diag.gh_status) parts.push('gh:' + diag.gh_status);
      add(dbox, el('div', 'mc-a-diag-head', parts.join(' · ')));
      if (diag.detail) add(dbox, el('p', 'mc-a-diag-detail', diag.detail));
      if (diag.redacted_output) add(dbox, el('pre', 'mc-a-diag-out', diag.redacted_output));
    } else {
      add(box, el('p', 'muted', 'No diagnostics recorded yet. Run Check sign-in or Smoke probe.'));
    }
    if (row.canCheck && mcDoctorTarget(sq.device)) {
      var acts = add(box, el('div', 'mc-a-diag-actions'));
      var busy = state.reqs.some(mcOutstanding);
      if (GH.accountSignin && mcSigninTarget(row, sq)) {
        var siBtn = mcSigninButton(acts, 'Sign in', 'pair-signin', function () {
          var card = nextSigninCards.get(row.id) || mcSigninCards.get(row.id);
          if (!card || card.login !== GH.login) {
            card = {login: GH.login, items: new Map(), root: null, row: row};
            nextSigninCards.set(row.id, card);
            mcSigninCards.set(row.id, card);
          }
          card.row = row;
          mcSigninOpen(card, box, new Set([sq.device]), key);
          mcSigninPump();
        });
        mcDisable(siBtn, busy);
      }
      var pairOps = [
        ['Check sign-in', 'doctor'],
        ['Prepare / Repair', 'prepare'],
        ['Smoke probe', 'smoke-probe'],
        ['Refresh GH', 'refresh-gh'],
        ['Reset auth', 'reset-auth'],
        ['Sign out', 'signout'],
      ];
      pairOps.forEach(function (pair) {
        var b = mcSigninButton(acts, pair[0], 'pair-' + pair[1], function () {
          mcPostAccountAction(state, '/api/settings',
            {target: 'account', op: pair[1], account: row.id, device: sq.device}, pair[1]);
        });
        mcDisable(b, busy);
      });
      var out = add(box, el('span', 'mc-m-out'));
      out.setAttribute('role', 'status');
      mcRenderOut(out, state.reqs, true);
    }
    var anchored = nextSigninCards.get(row.id) || mcSigninCards.get(row.id);
    if (anchored && anchored.root && anchored.anchorPair === key) {
      add(box, anchored.root);
      mcSigninReconcile(anchored);
    }
  }

  function mcRenderManageDrawer(rowEl, row, d) {
    var state = mcManageCards.get(row.id);
    if (!state || state.login !== GH.login) {
      state = {login: GH.login, reqs: [], secretInput: null, maxInput: null};
      mcManageCards.set(row.id, state);
    }
    mcReconcile(state, d);
    var busy = state.reqs.some(mcOutstanding);
    var box = add(rowEl, el('div', 'mc-a-manage'));
    box.setAttribute('data-manage', row.id);
    var head = add(box, el('div', 'mc-a-drawer-head'));
    add(head, el('b', null, 'Manage ' + row.id));
    mcSigninButton(head, 'Close', 'close-manage', function () {
      delete mcOpenManage[row.id];
      render(latest);
    });
    var bar = add(box, el('div', 'mc-a-diag-actions'));
    var pauseBtn = mcSigninButton(bar, row.paused ? 'Resume' : 'Pause', 'set-paused', function () {
      mcPostAccountAction(state, '/api/settings',
        {target: 'account', op: 'set', account: row.id, field: 'paused', expect: row.paused, value: !row.paused}, 'paused');
    });
    mcDisable(pauseBtn, busy);
    var maxWrap = add(bar, el('label', 'mc-a-inline', 'max jobs'));
    var maxIn = add(maxWrap, el('input', 'mc-m-in'));
    maxIn.setAttribute('type', 'number');
    maxIn.setAttribute('min', '1');
    maxIn.setAttribute('max', '64');
    maxIn.setAttribute('data-field', 'manage-max-jobs');
    maxIn.value = row.maxJobs == null ? '' : String(row.maxJobs);
    mcDisable(maxIn, busy);
    var maxBtn = mcSigninButton(bar, 'Save max jobs', 'set-max-jobs', function () {
      var n = stCount(maxIn.value);
      if (n === null) {
        state.reqs = [{field: 'max_jobs', phase: 'error', text: 'Enter 1–64.'}];
        render(latest);
        return;
      }
      mcPostAccountAction(state, '/api/settings',
        {target: 'account', op: 'set', account: row.id, field: 'max_jobs', expect: row.maxJobs, value: n}, 'max_jobs');
    });
    mcDisable(maxBtn, busy);
    if (row.recommendedDevices) {
      var rebBtn = mcSigninButton(bar, 'Rebalance shards (' + row.recommendedDevices.join(', ') + ')', 'rebalance', function () {
        mcPostAccountAction(state, '/api/settings',
          {target: 'account', op: 'set', account: row.id, field: 'signed_in_on', expect: row.devices, value: row.recommendedDevices},
          'rebalance');
      });
      mcDisable(rebBtn, busy);
    }
    var devGroup = add(box, el('div', 'mc-a-add-devices'));
    var avail = mcAddDevices(d, row.harness).names;
    var checkedBoxes = avail.map(function (name) {
      var lbl = add(devGroup, el('label'));
      var cb = add(lbl, el('input'));
      cb.setAttribute('type', 'checkbox');
      cb.setAttribute('data-manage-device', name);
      cb.checked = row.devices.indexOf(name) >= 0;
      mcDisable(cb, busy);
      add(lbl, document.createTextNode(name));
      return cb;
    });
    if (avail.length) {
      var saveDevBtn = mcSigninButton(devGroup, 'Save devices', 'set-devices', function () {
        var next = checkedBoxes.filter(function (b) { return b.checked; }).map(function (b) {
          return b.getAttribute('data-manage-device');
        });
        mcPostAccountAction(state, '/api/settings',
          {target: 'account', op: 'set', account: row.id, field: 'signed_in_on', expect: row.devices, value: next}, 'devices');
      });
      mcDisable(saveDevBtn, busy);
    }
    var secBar = add(box, el('div', 'mc-a-diag-actions'));
    var secWrap = add(secBar, el('label', 'mc-a-inline', 'API key'));
    var secIn = add(secWrap, el('input', 'mc-m-in mc-m-pick'));
    secIn.setAttribute('type', 'password');
    secIn.setAttribute('autocomplete', 'off');
    secIn.setAttribute('data-field', 'rotate-secret');
    secIn.setAttribute('placeholder', 'write-only secret');
    mcDisable(secIn, busy);
    var secBtn = mcSigninButton(secBar, 'Push API key', 'push-secret', function () {
      var val = secIn.value.trim();
      if (!val) {
        state.reqs = [{field: 'secret', phase: 'error', text: 'Enter a secret to push.'}];
        render(latest);
        return;
      }
      secIn.value = '';
      mcPostAccountAction(state, '/api/accounts/secret', {account: row.id, secret: val}, 'secret');
    });
    mcDisable(secBtn, busy);
    add(secBar, el('span', 'muted', MCA.secretHint));
    var rmBar = add(box, el('div', 'mc-a-diag-actions'));
    var rmBtn = mcSigninButton(rmBar, 'Remove account', 'remove-account', function () {
      if (!row.paused) return;
      mcPostAccountAction(state, '/api/settings', {
        target: 'account', op: 'remove', account: row.id,
        expect: {harness: row.harness, max_jobs: row.maxJobs, paused: true, signed_in_on: row.devices}
      }, 'remove');
    });
    mcDisable(rmBtn, busy || !row.paused);
    if (!row.paused) add(rmBar, el('span', 'muted', 'Pause account before removing.'));
    var out = add(box, el('span', 'mc-m-out'));
    out.setAttribute('role', 'status');
    mcRenderOut(out, state.reqs, true);
  }

  function renderMcAccounts(d) {
    mcSyncPairHash();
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
        if (pair.signin_href) {
          var a = add(row, link(null, pair.signin_href));
          a.textContent = 'Sign in';
          if (GH.on && GH.login) {
            a.addEventListener('click', function () {
              mcOpenPair = {account: pair.account, device: pair.device};
              setTimeout(function () { if (latest) render(latest); }, 0);
            });
          }
        }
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
        if (row.authMode === 'api_key') add(who, chip('api key', 'muted'));
        else if (row.authMode === 'endpoint') add(who, chip('endpoint', 'muted'));
        if (row.placement === 'shard' && row.shardCount) add(who, chip('shard:' + row.shardCount, 'muted'));
        else if (row.placement === 'all') add(who, chip('all devices', 'muted'));
        if (row.paused) add(who, chip('paused', 'warn'));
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
        var selectedSq = null;
        row.squares.forEach(function (sq) {
          var st = MCA.signStates[sq.state];
          var interactive = !!(GH.on && GH.login);
          var dv = add(devs, el('span', 'mc-a-dv ' + st[0] + (interactive ? ' mc-a-dv-btn' : '')));
          dv.setAttribute('data-device', sq.device);
          dv.setAttribute('data-state', sq.state);
          if (interactive) {
            dv.setAttribute('role', 'button');
            dv.setAttribute('tabindex', '0');
            var togglePair = function () {
              if (mcOpenPair && mcOpenPair.account === row.id && mcOpenPair.device === sq.device) mcOpenPair = null;
              else mcOpenPair = {account: row.id, device: sq.device};
              render(latest);
            };
            dv.addEventListener('click', togglePair);
            dv.addEventListener('keydown', function (e) {
              if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); togglePair(); }
            });
          }
          if (mcOpenPair && mcOpenPair.account === row.id && mcOpenPair.device === sq.device) selectedSq = sq;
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
          if (GH.on && GH.login) {
            mcSigninButton(rowEl, mcOpenManage[row.id] ? 'Hide manage' : 'Manage', 'manage-account', function () {
              if (mcOpenManage[row.id]) delete mcOpenManage[row.id];
              else mcOpenManage[row.id] = true;
              render(latest);
            });
          }
        }
        mcRenderSignin(rowEl, row, nextSigninCards, selectedSq);
        if (GH.on && GH.login && selectedSq) mcRenderPairDrawer(rowEl, row, selectedSq, d, nextSigninCards);
        if (GH.on && GH.login && row.canCheck && mcOpenManage[row.id]) mcRenderManageDrawer(rowEl, row, d);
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
