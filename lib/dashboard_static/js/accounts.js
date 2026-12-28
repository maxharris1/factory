  var MCA = __MC_ACCOUNTS__;
  var mcDoctorCards = new Map();
  var mcAddCard = null;
  var mcSigninCards = new Map();
  var mcManageCards = new Map();
  var mcPairCards = new Map();
  var mcOpenManage = Object.create(null);
  var mcOpenMore = Object.create(null);
  var mcOpenPair = null;
  var mcAutoStartPair = null;
  var mcLastHash = '';
  var mcSigninTicking = false;
  var mcDoctorAccountId = new RegExp(MCA.accountId);
  var mcDoctorDevice = new RegExp(MCA.deviceName);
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

  var MC_ACC_ERRORS = {
    'running-job': 'A job is running on this account right now — wait a moment and try again.',
    'not-approver': 'Only the approver can make changes here.',
    'unreachable': 'Could not reach this device right now. Make sure it is powered on.',
    'changed': 'Settings changed elsewhere — refresh and try again.',
    'not-paused': 'Pause this account first before removing it.',
    'primary-device': 'This is a primary login on a device and cannot be removed here.',
    'default-account': 'This action is not available on a device default login.',
    'exists': 'An account with that name already exists.',
    'too-many': 'Too many sign-ins running at once — try again in a moment.',
    'no-attempt': 'That sign-in session expired. Click Sign in to start a fresh one.',
    'relay-unreadable': 'Sign-in relay folder permissions need attention on the host.',
    'no-session': 'Your GitHub session expired — sign in again at the top.',
    'network': 'Could not reach the dashboard server.',
  };

  function mcFriendlyAccErr(code) {
    if (!code) return '';
    var s = String(code);
    return MC_ACC_ERRORS[s] || s;
  }

  function mcCopyButton(parent, label, text) {
    var b = mcSigninButton(parent, label, 'copy-text', function () {
      if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () {
          b.textContent = 'Copied!';
          setTimeout(function () { b.textContent = label; }, 1500);
        }, function () {});
      }
    });
    return b;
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
    var m = /^#(signin|pair)=([^@]+)@(.+)$/.exec(location.hash);
    if (!m) return null;
    var acc = decodeURIComponent(m[2]), dev = decodeURIComponent(m[3]);
    if (!mcDoctorAccountId.test(acc) || !mcDoctorTarget(dev)) return null;
    return {account: acc, device: dev, autoStart: m[1] === 'signin'};
  }

  function mcSyncPairHash() {
    if (typeof location === 'undefined') return;
    var h = location.hash || '';
    if (h === mcLastHash) return;
    mcLastHash = h;
    var parsed = mcParsePairHash();
    if (parsed) {
      mcOpenPair = {account: parsed.account, device: parsed.device};
      if (parsed.autoStart) mcAutoStartPair = parsed.account + '@' + parsed.device;
    }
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
          command: mcAccountNonEmpty(entry.command),
          enabled: entry.device_enabled !== false,
          primary: entry.primary === true,
        };
      }
    });
    var probeDown = Object.create(null);
    var disabledDevs = Object.create(null);
    devices.forEach(function (dev) {
      if (!dev || typeof dev !== 'object' || !dev.name) return;
      var key = mcIdentityKey(dev.device_hash, String(dev.name));
      if (mcReach(dev.probe)[0] === 'out of reach') probeDown[key] = true;
      if (dev.enabled === false) disabledDevs[key] = true;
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
    var active = activeLocalDevices(d);
    return ordered.map(function (item) {
      var key = item.key;
      var pair = declared[key];
      var enabled = !disabledDevs[key] && (!pair || pair.enabled);
      var state;
      if (!pair) {
        state = 'absent';
      } else if (probeDown[key]) {
        state = 'unreachable';
      } else {
        var st = pair.status;
        if (typeof st === 'string' && Object.prototype.hasOwnProperty.call(MCA.signStates, st) && st !== 'absent') {
          state = st;
        } else {
          state = 'unchecked';
        }
      }
      return {
        key: key,
        device: item.name,
        state: state,
        enabled: enabled,
        hidden: !enabled && !active.has(item.name),
        primary: !!pair && pair.primary,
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
        command: pair ? pair.command : null,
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
      var accLabel = mcAccountNonEmpty(acc.label);
      var accHash = mcAccountNonEmpty(acc.account_hash);
      var harness = acc.harness ? String(acc.harness) : '';
      var plan = mcAccountNonEmpty(acc.plan);
      var usageEntry = usageByKey[mcIdentityKey(accHash, accId)];
      var room;
      if (usageEntry && now !== null && now !== undefined) {
        var fr = floorRoom(usageEntry, now);
        room = {left: fr.left, tone: fr.tone, lit: fr.lit, note: fr.note};
      } else {
        room = {left: '\u2014', tone: 'muted', lit: 0, note: ''};
      }
      var notTracked = mcAccountNonEmpty(acc.not_tracked);
      var detail = room.note || (notTracked ? 'not tracked: ' + notTracked : '');
      var windows = [plan, detail].filter(function (part) { return part; }).join(' · ');
      var ro = typeof acc.read_only === 'string' && Object.prototype.hasOwnProperty.call(MCA.readOnly, acc.read_only)
        ? acc.read_only : null;
      var validId = typeof acc.id === 'string' && mcDoctorAccountId.test(acc.id);
      var canCheck = acc.read_only !== 'external' && harness !== MCA.external && validId;
      var canManage = acc.read_only == null && harness !== MCA.external && validId && MCA.defaultIds.indexOf(acc.id) < 0;
      var allSquares = mcAccountSquares(acc, d);
      var squares = allSquares.filter(function (sq) { return !sq.hidden; });
      var allDeclared = Array.from(new Set((acc.signed_in_on || []).map(function (entry) {
        return entry && mcAccountNonEmpty(entry.device);
      }).filter(Boolean)));
      var enabledDeclared = squares.filter(function (sq) {
        return sq.state !== 'absent' && sq.enabled && allDeclared.indexOf(sq.device) >= 0;
      }).map(function (sq) { return sq.device; });
      rows.push({
        id: accId,
        label: accLabel,
        displayName: accLabel || accId,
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
        squares: squares,
        primaryDevices: allSquares.filter(function (sq) { return sq.primary; }).map(function (sq) { return sq.device; }),
        readOnly: ro,
        canCheck: canCheck,
        canManage: canManage,
        devices: allDeclared,
        checkDevices: enabledDeclared.length ? enabledDeclared : allDeclared,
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
    var active = activeLocalDevices(d);
    var hidden = [];
    var raw = ((d.slots && d.slots.devices) || []).filter(function (dev) {
      if (!dev || (dev.harnesses || []).indexOf(harness) < 0) return false;
      if (dev.enabled !== false || active.has(dev.name)) return true;
      hidden.push(dev.name);
      return false;
    });
    var items = [];
    var seen = Object.create(null);
    var validCount = 0;
    raw.forEach(function (dev) {
      var name = dev.name;
      if (typeof name === 'string' && mcDoctorTarget(name)) {
        validCount++;
        if (!seen[name]) {
          seen[name] = true;
          items.push({name: name, enabled: dev.enabled !== false});
        }
      }
    });
    return {
      items: items,
      names: items.map(function (x) { return x.name; }),
      hidden: hidden,
      unavailable: validCount !== raw.length,
    };
  }

  function mcAddBoxes(c, d) {
    var devices = mcAddDevices(d, c.harness.value);
    var items = devices.items;
    var key = JSON.stringify(devices);
    if (key === c.boxKey) return;
    c.boxKey = key;
    c.devices.replaceChildren();
    c.boxes = items.map(function (item) {
      var name = item.name;
      var label = add(c.devices, el('label', item.enabled ? null : 'muted'));
      var box = add(label, el('input'));
      box.setAttribute('type', 'checkbox');
      box.setAttribute('data-device', name);
      box.checked = item.enabled ? !c.unticked.has(name) : c.ticked.has(name);
      if (box.checked) box.setAttribute('checked', '');
      box.addEventListener('change', function () {
        if (box.checked) {
          c.unticked.delete(name);
          c.ticked.add(name);
        } else {
          c.unticked.add(name);
          c.ticked.delete(name);
        }
      });
      add(label, document.createTextNode(item.enabled ? name : name + ' (off)'));
      return box;
    });
    if (devices.unavailable) add(c.devices, el('span', 'muted', MCA.unavailableDevices));
    else if (!items.length) add(c.devices, el('span', 'muted', 'No devices run this harness.'));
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
    var details = el('details', 'mc-a-add-details');
    add(details, el('summary', 'mc-a-add-toggle', '+ Add account'));
    var root = add(details, el('div', 'mc-a-add'));
    var c = {login: GH.login, details: details, root: root, unticked: new Set(), ticked: new Set(), reqs: []};
    var fields = add(c.root, el('div', 'mc-a-add-fields'));
    c.id = mcAddField(fields, 'Account name', 'input', {type: 'text', 'data-field': 'id', placeholder: 'e.g. claude-work'});
    c.id.value = '';
    c.harness = mcAddField(fields, 'Provider', 'select', {'data-field': 'harness'});
    MCA.signinHarnesses.forEach(function (h) { add(c.harness, el('option', null, h)).setAttribute('value', h); });
    c.harness.value = MCA.signinHarnesses[0];
    c.max = mcAddField(fields, 'Max jobs', 'input', {
      type: 'number', 'data-field': 'max_jobs', min: '1', max: '64', placeholder: '1\u201364'
    });
    c.max.value = '';
    c.button = add(fields, el('button', 'mc-a-rt-btn', 'Add account'));
    c.button.setAttribute('type', 'button');
    c.button.setAttribute('data-op', 'add');
    c.devices = add(c.root, el('div', 'mc-a-add-devices'));
    c.devices.setAttribute('role', 'group');
    c.devices.setAttribute('aria-label', 'Devices');
    var adv = add(c.root, el('details', 'mc-a-add-adv'));
    add(adv, el('summary', null, 'Advanced options (API key, local endpoint, sharding)'));
    var advFields = add(adv, el('div', 'mc-a-add-fields'));
    c.authMode = mcAddField(advFields, 'Auth', 'select', {'data-field': 'auth_mode'});
    MCA.authModes.forEach(function (pair) { add(c.authMode, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.authMode.value = MCA.authModes[0][0];
    c.placement = mcAddField(advFields, 'Placement', 'select', {'data-field': 'placement'});
    MCA.placements.forEach(function (pair) { add(c.placement, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.placement.value = MCA.placements[0][0];
    c.extra = add(adv, el('div', 'mc-a-add-extra'));
    mcHidden(c.extra, true);
    c.endpoint = mcAddField(c.extra, 'Endpoint', 'input', {
      type: 'url', 'data-field': 'endpoint', placeholder: 'local or tailnet URL'
    });
    c.endpoint.value = '';
    c.endpointWrap = c.endpoint.parentNode;
    mcHidden(c.endpointWrap, true);
    c.endpointScope = mcAddField(c.extra, 'Scope', 'select', {'data-field': 'endpoint_scope'});
    MCA.endpointScopes.forEach(function (pair) { add(c.endpointScope, el('option', null, pair[1])).setAttribute('value', pair[0]); });
    c.endpointScope.value = MCA.endpointScopes[0][0];
    c.scopeWrap = c.endpointScope.parentNode;
    mcHidden(c.scopeWrap, true);
    c.shardCount = mcAddField(c.extra, 'Shards', 'input', {
      type: 'number', 'data-field': 'shard_count', min: '1', max: '64', placeholder: '1\u201364'
    });
    c.shardCount.value = '';
    c.shardWrap = c.shardCount.parentNode;
    mcHidden(c.shardWrap, true);
    c.apiKey = mcAddField(c.extra, 'API key', 'input', {
      type: 'password', 'data-field': 'api_key', autocomplete: 'off', placeholder: 'write-only'
    });
    c.apiKey.value = '';
    c.apiKeyWrap = c.apiKey.parentNode;
    mcHidden(c.apiKeyWrap, true);
    c.harness.addEventListener('change', function () {
      c.unticked.clear();
      c.ticked.clear();
      c.boxKey = null;
      mcAddSync(c, latest);
    });
    c.authMode.addEventListener('change', function () { mcAddSync(c, latest); });
    c.placement.addEventListener('change', function () { mcAddSync(c, latest); });
    c.out = add(c.root, el('span', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    add(c.root, el('p', null, MCA.addNote));
    c.button.addEventListener('click', function () {
      if (c.button.disabled || !GH.on || !GH.login) return;
      var id = c.id.value.trim(), max = stCount(c.max.value);
      var authMode = c.authMode.value || 'oauth';
      var placement = c.placement.value || 'explicit';
      if (!mcDoctorAccountId.test(id) || max === null || MCA.signinHarnesses.indexOf(c.harness.value) < 0) {
        c.reqs = [{phase: 'error', text: 'Enter a valid account name (letters, numbers, hyphens) and max jobs (1\u201364).'}];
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
        c.reqs = [{phase: 'error', text: 'Enter a valid shard count (1\u201364).'}];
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
    return sq.enabled && mcSigninTarget(row, sq) && MCA.needsSignIn.indexOf(sq.state) >= 0;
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
    if (card.explicit) return mcSigninTarget(card.row, sq);
    return mcCanSignin(card.row, sq) || (card.scope && sq.state === 'unchecked' && mcSigninTarget(card.row, sq));
  }

  function mcSigninQueued(item) {
    var card = item.card;
    return !item.attempt && !item.notStarted && !item.skipped && (mcSigninEligible(item) ||
      (!card.scope && item.sq.enabled && item.sq.state === 'unreachable' && mcSigninTarget(card.row, item.sq)));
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

  function mcSigninButton(parent, label, op, click, cls) {
    var b = ghButton(parent, label, click, cls || 'mc-a-rt-btn');
    b.setAttribute('data-op', op);
    return b;
  }

  function mcSigninLeft(at) {
    var epoch = typeof at === 'number' ? at : Date.parse(String(at || '')) / 1000;
    if (!isFinite(epoch)) return '';
    var seconds = Math.max(0, Math.floor(epoch - Date.now() / 1000));
    return Math.floor(seconds / 60) + ':' + ('0' + seconds % 60).slice(-2) + ' left';
  }

  function mcSigninLink(harness, url) {
    return Object.prototype.hasOwnProperty.call(MCA.signinUrls, harness) && new RegExp(MCA.signinUrls[harness]).test(url);
  }

  function mcSigninProvider(harness) {
    return harness === 'claude' ? 'Claude' : harness === 'codex' ? 'OpenAI Codex'
      : harness === 'cursor' ? 'Cursor' : harness === 'gemini' ? 'Google' : harness;
  }

  function mcAccountCaret() {
    var input = document.activeElement;
    var node = input;
    while (node && (!mcAddCard || node !== mcAddCard.details)) node = node.parentNode;
    var field = input && input.getAttribute('data-field');
    return input && (node || field === 'signin-code' || field === 'signin-callback' ||
      field === 'manage-max-jobs' || field === 'rotate-secret')
      ? {input: input, start: input.selectionStart, end: input.selectionEnd} : null;
  }

  function mcAccountRestore(caret) {
    if (!caret || !caret.input.isConnected) return;
    if (document.activeElement !== caret.input) caret.input.focus({preventScroll: true});
    if (typeof caret.start === 'number') {
      try { caret.input.setSelectionRange(caret.start, caret.end); } catch (_) {}
    }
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
    if (s.error) add(item.slot, el('span', 'bad', 'error: ' + mcFriendlyAccErr(s.error)));
    if (s.phase === 'active') {
      var url = String(v.url || '');
      var harness = item.card.row.harness;
      var hasUrl = mcSigninLink(harness, url);
      var provider = mcSigninProvider(harness);
      var flow = item.sq.signinFlow || (harness === 'claude' ? 'paste_code' : harness === 'gemini' ? 'localhost_callback' : 'device_approval');
      if (v.state === 'awaiting-callback') flow = 'localhost_callback';
      else if (v.state === 'awaiting-code') flow = 'paste_code';
      else if (v.state === 'awaiting-approval') flow = 'device_approval';
      var readyForInput = hasUrl || v.state === 'awaiting-code' || v.state === 'awaiting-callback' || v.state === 'awaiting-approval';
      if (!readyForInput) {
        var waitMsg = v.state === 'verifying'
          ? 'Checking your ' + provider + ' sign-in on ' + s.device + '\u2026'
          : v.state === 'preparing'
            ? 'Setting up the account folder on ' + s.device + '\u2026'
            : v.state === 'launching'
              ? 'Connecting to ' + s.device + ' and starting ' + provider + '\u2026'
              : v.state === 'awaiting-url'
                ? 'Waiting for ' + provider + ' on ' + s.device + ' to generate your sign-in link\u2026'
                : 'Starting ' + provider + ' OAuth on ' + s.device + '\u2026 Your sign-in link will appear here in a few seconds.';
        add(item.slot, el('p', 'mc-a-signin-step muted', waitMsg));
      } else {
        if (hasUrl) {
          var step1 = add(item.slot, el('div', 'mc-a-signin-step'));
          var a = add(step1, link('mc-a-signin-open', url));
          a.setAttribute('rel', 'noopener noreferrer');
          a.setAttribute('target', '_blank');
          a.textContent = 'Open ' + provider + ' sign-in \u2197';
          if (flow === 'device_approval' && v.code) {
            var codeWrap = add(step1, el('span', 'mc-a-signin-code'));
            add(codeWrap, document.createTextNode('Code: '));
            add(codeWrap, el('code', null, String(v.code)));
            mcCopyButton(codeWrap, 'Copy code', String(v.code));
          }
        } else {
          add(item.slot, el('p', 'mc-a-signin-step bad',
            'No valid ' + provider + ' sign-in link was received. Cancel and retry, or use the manual command under More troubleshooting & details.'));
        }
        if (hasUrl && flow === 'device_approval') {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Click the link above, sign in (with MFA if prompted), and click Approve. ' +
            'Step 2: Waiting for approval \u2014 this finishes automatically with nothing to paste.'));
        } else if (hasUrl && flow === 'paste_code') {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Click the link above and sign in to ' + provider + '. ' +
            'Step 2: Copy the one-time confirmation code shown on screen and paste it below:'));
        } else if (hasUrl && flow === 'localhost_callback') {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Step 1: Click the link above and sign in to ' + provider + '. ' +
            'Step 2: Your browser will redirect to a localhost page that may say "can\u2019t be reached" \u2014 that\u2019s normal. ' +
            'Copy the full URL from your address bar and paste it below:'));
        }
      }
      var actions = add(item.slot, el('div', 'mc-m-levers'));
      if (readyForInput && flow === 'paste_code' && s.sent) add(actions, el('span', null, 'code sent \u2014 verifying\u2026'));
      else if (readyForInput && flow === 'paste_code') {
        if (!s.input) {
          s.input = el('input', 'mc-m-in mc-m-pick');
          s.input.setAttribute('data-field', 'signin-code');
          s.input.setAttribute('autocomplete', 'off');
          s.input.setAttribute('placeholder', 'paste one-time code');
          s.input.setAttribute('aria-label', 'one-time OAuth code for ' + s.device);
        }
        add(actions, s.input);
        item.controls.push(mcSigninButton(actions, 'Finish sign-in', 'signin-code', function () {
          if (!mcSigninCurrent(item.card) || item.attempt !== s || s.phase !== 'active' || s.busy || s.sent) return;
          var code = String(s.input.value || '').trim();
          if (code) mcSigninSubmit(item, s, 'code', {id: s.id, code: code});
          else { s.error = 'Paste the one-time code shown after signing in.'; mcSigninDraw(item); }
        }, 'mc-a-rt-btn mc-a-btn-primary'));
      } else if (readyForInput && flow === 'localhost_callback' && s.sent) {
        add(actions, el('span', null, 'callback sent \u2014 verifying\u2026'));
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
            s.error = 'Paste the full localhost redirect URL from your browser address bar.';
            mcSigninDraw(item);
          }
        }, 'mc-a-rt-btn mc-a-btn-primary'));
      }
      item.controls.push(mcSigninButton(actions, 'Cancel', 'signin-cancel', function () {
        mcSigninSubmit(item, s, 'cancel', {id: s.id});
      }));
      if (readyForInput && flow === 'paste_code') add(item.slot, el('span', 'muted', MCA.signinRemind));
      else if (readyForInput && flow === 'localhost_callback') add(item.slot, el('span', 'muted', MCA.callbackRemind));
    } else if (s.phase === 'done') {
      var doneState = String(v.state || '');
      if (doneState.indexOf('sign-in ok') === 0) {
        add(item.slot, el('p', 'mc-a-signin-step ok', 'Signed in on ' + s.device + '. Ready to run jobs.'));
      } else {
        if (doneState.indexOf('unreachable') >= 0) {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            s.device + ' did not respond over SSH/Tailscale. Make sure it is powered on, then try again.'));
        } else if (doneState.indexOf('relay-unreadable') >= 0) {
          add(item.slot, el('p', 'mc-a-signin-step bad',
            'Dashboard server cannot read sign-in relay files \u2014 check group/setgid (chmod 2770) on the relay directory.'));
        } else if (doneState.indexOf('no-attempt') >= 0) {
          add(item.slot, el('p', 'mc-a-signin-step muted',
            'Sign-in session expired or dashboard restarted. Click Try again to start a fresh attempt.'));
        } else if (doneState.indexOf('running-job') >= 0) {
          add(item.slot, el('p', 'mc-a-signin-step muted', MC_ACC_ERRORS['running-job']));
        }
        if (item.card.explicit && mcSigninCurrent(item.card)) {
          var retryRow = add(item.slot, el('div', 'mc-m-levers'));
          mcSigninButton(retryRow, 'Try again', 'signin-retry', function () {
            mcSigninOpen(item.card, item.card.root.parentNode, new Set([s.device]), item.card.anchorPair, true);
            mcSigninPump();
          });
        }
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
    var s = {device: item.sq.device, phase: 'starting', view: {state: 'Starting\u2026'}, error: null,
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
      if (!card.scope && !sq.enabled) return;
      var item = card.items.get(sq.key);
      if (!item) {
        var slot = el('div', 'mc-a-signin-item mc-m-out');
        slot.setAttribute('role', 'status');
        item = {card: card, slot: slot, attempt: null, controls: [], retried: false};
      }
      item.sq = sq;
      if (card.scope && !card.explicit && !item.attempt && !mcSigninEligible(item)) item.skipped = true;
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
      ? 'Sign in: ' + card.row.displayName + ' on ' + Array.from(card.scope)[0]
      : 'Sign in everywhere: ' + card.row.id;
    add(header, el('b', null, heading));
    if (!card.explicit) {
      card.cancel = mcSigninButton(header, 'Cancel', 'signin-walk-cancel', function () {
        if (!mcSigninCurrent(card) || card.cancel.disabled) return;
        card.stopped = true;
        card.items.forEach(function (item) { if (mcSigninQueued(item)) item.notStarted = true; });
        card.items.forEach(mcSigninDraw);
      });
      mcDisable(card.cancel, card.done || card.stopped);
    } else {
      card.cancel = null;
    }
    card.root.replaceChildren(header);
    card.items.forEach(function (item) {
      add(card.root, item.slot);
      mcSigninDraw(item);
    });
  }

  function mcSigninOpen(card, hostEl, scope, anchorPair, explicit) {
    card.done = false;
    card.stopped = false;
    card.scope = scope;
    card.explicit = !!explicit;
    card.anchorPair = anchorPair || null;
    card.items = new Map();
    if (!card.root) card.root = el('div', 'mc-a-signin');
    if (hostEl && card.root.parentNode !== hostEl) add(hostEl, card.root);
    mcSigninReconcile(card);
    if (!mcSigninTicking) { mcSigninTicking = true; setInterval(mcSigninTick, 1000); }
  }

  function mcRenderSignin(rowEl, row, nextCards, selectedSq) {
    var enabled = GH.on && GH.login && GH.accountSignin;
    var missing = enabled ? row.squares.filter(function (sq) { return mcCanSignin(row, sq); }) : [];
    row.squares.forEach(function (sq) {
      if (sq.enabled && MCA.needsSignIn.indexOf(sq.state) >= 0 && missing.indexOf(sq) < 0) {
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
        mcSigninOpen(card, rowEl, null, null, false);
        mcSigninPump();
      }, 'mc-a-rt-btn mc-a-btn-primary');
      card.button = b;
      mcDisable(b, mcSigninPending(card));
    }
    var anchoredHere = selectedSq && card.anchorPair === (row.id + '@' + selectedSq.device);
    if (scope) mcSigninOpen(card, rowEl, scope, null, false);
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
        req.text = 'error: ' + mcFriendlyAccErr(res.error || (res.status === 202 ? 'missing request id' : 'http-' + res.status));
      }
      render(latest);
    });
  }

  function mcRenderAccOut(out, reqs) {
    out.replaceChildren();
    reqs.forEach(function (req) {
      var fmt = mcFormatReq(req);
      var msg = fmt[1];
      if (req.phase === 'done' && req.row) {
        if (req.row.result === 'applied' && req.field === 'doctor' &&
            Object.prototype.hasOwnProperty.call(MCA.signStates, req.row.new)) {
          fmt = MCA.signStates[req.row.new];
          msg = fmt[1];
        } else if (req.row.result === 'refused' || req.row.result === 'failed') {
          var friendly = mcFriendlyAccErr(req.row.error);
          if (friendly && friendly !== req.row.error) msg = req.row.result + ': ' + friendly;
        }
      }
      add(out, el('span', 'mc-m-out-item ' + fmt[0], (req.field ? req.field + ': ' : '') + msg));
    });
  }

  function mcPairGuidance(row, sq) {
    if (!sq.enabled) {
      return ['muted', sq.device + ' is turned off on the Health & devices tab. Turn it on before signing in.'];
    }
    var ghBroken = (sq.ghStatus && sq.ghStatus !== 'ok') || (sq.holdReason && sq.holdReason.indexOf('gh') >= 0);
    if (ghBroken) {
      return ['warn', 'GitHub access on ' + sq.device + ' needs a refresh. Click Fix GitHub access below.'];
    }
    if (sq.state === 'mismatch') {
      var who = sq.sameLoginAs && sq.sameLoginAs.length ? sq.sameLoginAs.join(', ') : 'another account';
      return ['warn', sq.device + ' is signed into the same login as ' + who + '. Click Sign in now and pick the right account.'];
    }
    if (sq.state === 'signed-out') {
      return ['bad', 'This account is signed out on ' + sq.device + '. Click Sign in now below to reconnect it.'];
    }
    if (sq.state === 'unreachable') {
      return ['bad', sq.device + ' is not reachable right now. Check that it is powered on and connected, then click Check status.'];
    }
    if (sq.holdReason) {
      return ['warn', 'Jobs are paused on this device: ' + sq.holdReason];
    }
    if (sq.state === 'unchecked') {
      return ['muted', 'Not checked yet on ' + sq.device + '. Click Check status to verify sign-in.'];
    }
    if (sq.state === 'ok') {
      return ['ok', 'Signed in and ready on ' + sq.device + (sq.primary ? ' (device primary login).' : '.')];
    }
    return ['muted', 'This account is not enabled on ' + sq.device + '.'];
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
    var titleWrap = add(head, el('div', 'mc-a-drawer-title'));
    add(titleWrap, el('b', null, row.displayName + ' on ' + sq.device));
    var st = !sq.enabled ? ['muted', 'device off'] : (MCA.signStates[sq.state] || MCA.signStates.unchecked);
    add(titleWrap, chip(st[1], st[0]));
    if (sq.primary) add(titleWrap, chip('primary login', 'muted'));
    var closeBtn = mcSigninButton(head, 'Close', 'close-pair', function () {
      mcOpenPair = null;
      render(latest);
    });
    closeBtn.setAttribute('aria-label', 'Close pair details for ' + key);

    var existingCard = nextSigninCards.get(row.id) || mcSigninCards.get(row.id);
    var signinActive = !!(existingCard && existingCard.root && existingCard.anchorPair === key && mcSigninPending(existingCard));
    var guide = signinActive
      ? ['ok', 'Sign-in is in progress below \u2014 follow the steps to finish connecting ' + sq.device + '.']
      : mcPairGuidance(row, sq);
    add(box, el('p', 'mc-a-guide ' + guide[0], guide[1]));

    var busy = state.reqs.some(mcOutstanding);
    var canAct = row.canCheck && mcDoctorTarget(sq.device);
    var ghBroken = (sq.ghStatus && sq.ghStatus !== 'ok') || (sq.holdReason && sq.holdReason.indexOf('gh') >= 0);

    function startPairSignin() {
      var card = nextSigninCards.get(row.id) || mcSigninCards.get(row.id);
      if (!card || card.login !== GH.login) {
        card = {login: GH.login, items: new Map(), root: null, row: row};
        nextSigninCards.set(row.id, card);
        mcSigninCards.set(row.id, card);
      }
      card.row = row;
      mcSigninOpen(card, box, new Set([sq.device]), key, true);
      mcSigninPump();
    }

    if (canAct) {
      var acts = add(box, el('div', 'mc-a-diag-actions'));
      if (GH.accountSignin && mcSigninTarget(row, sq)) {
        var siLabel = sq.state === 'ok' ? 'Re-sign in' : 'Sign in now';
        var siCls = sq.state === 'ok' ? 'mc-a-rt-btn' : 'mc-a-rt-btn mc-a-btn-primary';
        var siBtn = mcSigninButton(acts, siLabel, 'pair-signin', startPairSignin, siCls);
        mcDisable(siBtn, busy || !sq.enabled || signinActive);
      }
      var docBtn = mcSigninButton(acts, 'Check status', 'pair-doctor', function () {
        mcPostAccountAction(state, '/api/settings',
          {target: 'account', op: 'doctor', account: row.id, device: sq.device}, 'doctor');
      });
      mcDisable(docBtn, busy);
      if (ghBroken) {
        var ghBtn = mcSigninButton(acts, 'Fix GitHub access', 'pair-refresh-gh', function () {
          mcPostAccountAction(state, '/api/settings',
            {target: 'account', op: 'refresh-gh', account: row.id, device: sq.device}, 'refresh-gh');
        }, 'mc-a-rt-btn mc-a-btn-primary');
        mcDisable(ghBtn, busy);
      }
      var out = add(box, el('span', 'mc-m-out'));
      out.setAttribute('role', 'status');
      mcRenderAccOut(out, state.reqs);
    }

    if (mcAutoStartPair === key) {
      mcAutoStartPair = null;
      if (canAct && sq.enabled && !busy && GH.accountSignin && mcSigninTarget(row, sq)) {
        startPairSignin();
      }
    }

    var anchored = nextSigninCards.get(row.id) || mcSigninCards.get(row.id);
    if (anchored && anchored.root && anchored.anchorPair === key) {
      add(box, anchored.root);
      mcSigninReconcile(anchored);
    }

    var more = add(box, el('details', 'mc-a-more'));
    if (mcOpenMore[key]) more.setAttribute('open', '');
    more.addEventListener('toggle', function () {
      if (more.open) mcOpenMore[key] = true;
      else delete mcOpenMore[key];
    });
    add(more, el('summary', null, 'More troubleshooting & details'));
    var moreBody = add(more, el('div', 'mc-a-more-body'));

    if (canAct) {
      var troubleOps = [
        ['Fix GitHub access', 'refresh-gh', 'Re-syncs the GitHub token on this device so git and PRs work.'],
        ['Test CLI & setup', 'smoke-probe', 'Runs a quick test of the CLI and account setup.'],
      ];
      if (!sq.primary) {
        troubleOps.push(['Repair account folder', 'prepare', 'Creates or repairs the isolated login folder on this device.']);
      }
      troubleOps.push(['Sign out', 'signout', 'Signs this account out on ' + sq.device + '.']);
      if (!sq.primary) {
        troubleOps.push(['Reset saved login', 'reset-auth', 'Clears saved login files so you can start completely fresh.']);
      }
      var opList = add(moreBody, el('div', 'mc-a-op-list'));
      troubleOps.forEach(function (item) {
        var r = add(opList, el('div', 'mc-a-op-row'));
        var b = mcSigninButton(r, item[0], 'pair-' + item[1], function () {
          mcPostAccountAction(state, '/api/settings',
            {target: 'account', op: item[1], account: row.id, device: sq.device}, item[1]);
        });
        mcDisable(b, busy);
        add(r, el('span', 'muted', item[2]));
      });
    }

    if (sq.command) {
      var cmdBox = add(moreBody, el('div', 'mc-a-cmd-box'));
      add(cmdBox, el('div', 'mc-a-diag-head', 'Manual terminal sign-in command'));
      var cmdRow = add(cmdBox, el('div', 'mc-a-cmd-row'));
      add(cmdRow, el('code', 'mc-a-cmd', sq.command));
      mcCopyButton(cmdRow, 'Copy command', sq.command);
    }

    var meta = add(moreBody, el('dl', 'mc-a-diag-meta'));
    var facts = [
      ['auth mode', row.authMode],
      ['auth method', sq.authMethod || '\u2014'],
      ['plan', sq.subscriptionType || row.plan || '\u2014'],
      ['GitHub auth', sq.ghStatus || 'ok / unchecked'],
    ];
    if (row.endpoint) facts.push(['endpoint', row.endpoint + (row.endpointScope ? ' (' + row.endpointScope + ')' : '')]);
    facts.forEach(function (f) {
      var item = add(meta, el('div'));
      add(item, el('dt', null, f[0]));
      add(item, el('dd', null, f[1]));
    });
    if (sq.diagnostic) {
      var diag = sq.diagnostic;
      var dbox = add(moreBody, el('div', 'mc-a-diag-box'));
      var parts = [diag.source || 'doctor'];
      if (diag.cli_version) parts.push('cli ' + diag.cli_version);
      if (diag.fingerprint_short) parts.push('fp:' + diag.fingerprint_short);
      if (diag.gh_status) parts.push('gh:' + diag.gh_status);
      add(dbox, el('div', 'mc-a-diag-head', parts.join(' · ')));
      if (diag.detail) add(dbox, el('p', 'mc-a-diag-detail', diag.detail));
      if (diag.redacted_output) add(dbox, el('pre', 'mc-a-diag-out', diag.redacted_output));
    }
  }

  function mcRenderManageDrawer(rowEl, row, d) {
    var state = mcManageCards.get(row.id);
    if (!state || state.login !== GH.login) {
      var maxInput = el('input', 'mc-m-in');
      maxInput.setAttribute('type', 'number');
      maxInput.setAttribute('min', '1');
      maxInput.setAttribute('max', '64');
      maxInput.setAttribute('data-field', 'manage-max-jobs');
      var secInput = el('input', 'mc-m-in mc-m-pick');
      secInput.setAttribute('type', 'password');
      secInput.setAttribute('autocomplete', 'off');
      secInput.setAttribute('data-field', 'rotate-secret');
      secInput.setAttribute('placeholder', 'paste API key');
      state = {
        login: GH.login, reqs: [],
        maxInput: maxInput, maxDirty: false, lastMax: null,
        secInput: secInput,
        devicesDraft: null, devicesDirty: false, lastDevicesKey: '',
        apiOpen: false,
      };
      maxInput.addEventListener('input', function () { state.maxDirty = true; });
      maxInput.addEventListener('change', function () { state.maxDirty = true; });
      mcManageCards.set(row.id, state);
    }
    mcReconcile(state, d);
    var busy = state.reqs.some(mcOutstanding);

    // Sync drafts from server snapshot only when user isn't mid-edit (or server value changed after save).
    var serverMax = row.maxJobs == null ? '' : String(row.maxJobs);
    if (!state.maxDirty || serverMax !== state.lastMax) {
      if (!state.maxDirty) state.maxInput.value = serverMax;
      state.lastMax = serverMax;
    }
    var primarySet = new Set(row.primaryDevices);
    var devKey = JSON.stringify(row.devices);
    if (!state.devicesDraft || (!state.devicesDirty && devKey !== state.lastDevicesKey)) {
      state.devicesDraft = new Set(row.devices);
      state.lastDevicesKey = devKey;
    } else if (devKey !== state.lastDevicesKey && !busy) {
      state.devicesDraft = new Set(row.devices);
      state.devicesDirty = false;
      state.lastDevicesKey = devKey;
    }

    var box = add(rowEl, el('div', 'mc-a-manage'));
    box.setAttribute('data-manage', row.id);
    var head = add(box, el('div', 'mc-a-drawer-head'));
    add(head, el('b', null, 'Settings: ' + row.displayName));
    mcSigninButton(head, 'Close', 'close-manage', function () {
      delete mcOpenManage[row.id];
      render(latest);
    });

    var bar = add(box, el('div', 'mc-a-diag-actions'));
    var pauseBtn = mcSigninButton(bar, row.paused ? 'Resume account' : 'Pause account', 'set-paused', function () {
      mcPostAccountAction(state, '/api/settings',
        {target: 'account', op: 'set', account: row.id, field: 'paused', expect: row.paused, value: !row.paused}, 'paused');
    });
    mcDisable(pauseBtn, busy);
    var maxWrap = add(bar, el('label', 'mc-a-inline', 'Max jobs'));
    add(maxWrap, state.maxInput);
    mcDisable(state.maxInput, busy);
    var maxBtn = mcSigninButton(bar, 'Save max jobs', 'set-max-jobs', function () {
      var n = stCount(state.maxInput.value);
      if (n === null) {
        state.reqs = [{field: 'max_jobs', phase: 'error', text: 'Enter a number from 1 to 64.'}];
        render(latest);
        return;
      }
      state.maxDirty = false;
      mcPostAccountAction(state, '/api/settings',
        {target: 'account', op: 'set', account: row.id, field: 'max_jobs', expect: row.maxJobs, value: n}, 'max_jobs');
    });
    mcDisable(maxBtn, busy);
    if (row.recommendedDevices) {
      var rebBtn = mcSigninButton(bar, 'Rebalance shards (' + row.recommendedDevices.join(', ') + ')', 'rebalance', function () {
        state.devicesDirty = false;
        mcPostAccountAction(state, '/api/settings',
          {target: 'account', op: 'set', account: row.id, field: 'signed_in_on', expect: row.devices, value: row.recommendedDevices},
          'rebalance');
      });
      mcDisable(rebBtn, busy);
    }

    var devGroup = add(box, el('div', 'mc-a-add-devices'));
    add(devGroup, el('span', 'mc-a-manage-lbl', 'Devices:'));
    var addable = mcAddDevices(d, row.harness);
    var avail = addable.items;
    var checkedBoxes = avail.map(function (item) {
      var name = item.name;
      var isPrimary = primarySet.has(name);
      var lbl = add(devGroup, el('label', (!item.enabled && !isPrimary) ? 'muted' : null));
      var cb = add(lbl, el('input'));
      cb.setAttribute('type', 'checkbox');
      cb.setAttribute('data-manage-device', name);
      cb.checked = isPrimary || state.devicesDraft.has(name);
      mcDisable(cb, busy || isPrimary);
      cb.addEventListener('change', function () {
        state.devicesDirty = true;
        if (cb.checked) state.devicesDraft.add(name);
        else state.devicesDraft.delete(name);
      });
      var suffix = isPrimary ? ' (primary login)' : (!item.enabled ? ' (off)' : '');
      add(lbl, document.createTextNode(name + suffix));
      return cb;
    });
    if (avail.length) {
      var saveDevBtn = mcSigninButton(devGroup, 'Save devices', 'set-devices', function () {
        var next = checkedBoxes.filter(function (b) { return b.checked; }).map(function (b) {
          return b.getAttribute('data-manage-device');
        }).concat(addable.hidden.filter(function (name) { return row.devices.indexOf(name) >= 0; }));
        state.devicesDirty = false;
        mcPostAccountAction(state, '/api/settings',
          {target: 'account', op: 'set', account: row.id, field: 'signed_in_on', expect: row.devices, value: next}, 'devices');
      });
      mcDisable(saveDevBtn, busy);
    }

    var showSecretDirect = row.authMode === 'api_key' || row.authMode === 'endpoint';
    var secHost = box;
    if (!showSecretDirect) {
      var apiDetails = add(box, el('details', 'mc-a-sub'));
      if (state.apiOpen) apiDetails.setAttribute('open', '');
      apiDetails.addEventListener('toggle', function () { state.apiOpen = apiDetails.open; });
      add(apiDetails, el('summary', null, 'API key (advanced)'));
      secHost = apiDetails;
    }
    var secBar = add(secHost, el('div', 'mc-a-diag-actions'));
    var secWrap = add(secBar, el('label', 'mc-a-inline', 'API key'));
    add(secWrap, state.secInput);
    mcDisable(state.secInput, busy);
    var secBtn = mcSigninButton(secBar, 'Push API key', 'push-secret', function () {
      var val = state.secInput.value.trim();
      if (!val) {
        state.reqs = [{field: 'secret', phase: 'error', text: 'Paste a key first.'}];
        render(latest);
        return;
      }
      state.secInput.value = '';
      mcPostAccountAction(state, '/api/accounts/secret', {account: row.id, secret: val}, 'secret');
    });
    mcDisable(secBtn, busy);
    add(secBar, el('span', 'muted', MCA.secretHint));

    var rmBar = add(box, el('div', 'mc-a-diag-actions'));
    var hasPrimary = primarySet.size > 0;
    var rmBtn = mcSigninButton(rmBar, 'Remove account', 'remove-account', function () {
      if (!row.paused || hasPrimary) return;
      mcPostAccountAction(state, '/api/settings', {
        target: 'account', op: 'remove', account: row.id,
        expect: {harness: row.harness, max_jobs: row.maxJobs, paused: true, signed_in_on: row.devices}
      }, 'remove');
    });
    mcDisable(rmBtn, busy || !row.paused || hasPrimary);
    if (hasPrimary) {
      var primaryNames = row.squares.filter(function (sq) { return sq.primary; }).map(function (sq) { return sq.device; });
      if (primaryNames.length < primarySet.size) primaryNames.push('a turned-off device');
      add(rmBar, el('span', 'muted', 'Primary login on ' + primaryNames.join(', ') + ' \u2014 cannot be removed here.'));
    } else if (!row.paused) {
      add(rmBar, el('span', 'muted', 'Pause this account first before removing it.'));
    }
    var out = add(box, el('span', 'mc-m-out'));
    out.setAttribute('role', 'status');
    mcRenderAccOut(out, state.reqs);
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
        add(row, el('span', 'mc-a-status', pair.held ? 'needs attention' : 'signed out'));
        if (pair.signin_href) {
          var a = add(row, link('mc-a-alert-btn', pair.signin_href));
          a.textContent = 'Sign in';
          if (GH.on && GH.login) {
            a.addEventListener('click', function () {
              mcOpenPair = {account: pair.account, device: pair.device};
              mcAutoStartPair = pair.account + '@' + pair.device;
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
        var nameWrap = add(who, el('span', 'mc-a-name'));
        add(nameWrap, el('b', 'mc-a-id', row.displayName));
        if (row.label && row.label !== row.id) add(nameWrap, el('span', 'mc-a-subid', row.id));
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
          var isOpen = !!(mcOpenPair && mcOpenPair.account === row.id && mcOpenPair.device === sq.device);
          var cls = (!sq.enabled ? 'mc-a-dv muted is-off' : 'mc-a-dv ' + st[0]) +
            (interactive ? ' mc-a-dv-btn' : '') + (isOpen ? ' is-open' : '');
          var dv = add(devs, el('span', cls));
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
          if (isOpen) selectedSq = sq;
          var sqEl = add(dv, el('span', 'mc-a-sq'));
          sqEl.setAttribute('aria-hidden', 'true');
          var suffix = !sq.enabled ? ' · off' : (sq.state === 'signed-out' ? ' · sign in' : (sq.state === 'mismatch' ? ' · wrong login' : ''));
          add(dv, document.createTextNode(sq.device + suffix));
          add(dv, el('span', 'vh', ', ' + (!sq.enabled ? 'device off' : st[1])));
        });
        if (row.readOnly) {
          add(add(rowEl, el('span', 'mc-a-ro')), chip(MCA.readOnly[row.readOnly], 'muted'));
        }
        if (row.canCheck) {
          var card = (GH.login && mcDoctorCards.get(row.id)) || mcDoctorCard(row.id);
          nextDoctorCards.set(row.id, card);
          card.devices = row.checkDevices;
          mcSyncDoctor(card, d);
          add(rowEl, card.button);
          add(rowEl, card.out);
          if (GH.on && GH.login && row.canManage) {
            mcSigninButton(rowEl, mcOpenManage[row.id] ? 'Close settings' : 'Settings', 'manage-account', function () {
              if (mcOpenManage[row.id]) delete mcOpenManage[row.id];
              else mcOpenManage[row.id] = true;
              render(latest);
            });
          }
        }
        mcRenderSignin(rowEl, row, nextSigninCards, selectedSq);
        if (GH.on && GH.login && selectedSq) mcRenderPairDrawer(rowEl, row, selectedSq, d, nextSigninCards);
        if (GH.on && GH.login && row.canManage && mcOpenManage[row.id]) mcRenderManageDrawer(rowEl, row, d);
      });
    }
    mcDoctorCards = nextDoctorCards;
    mcSigninCards = nextSigninCards;
    mcSigninCards.forEach(function (card) { card.items.forEach(mcSigninSync); });
    mcSigninPump();
    if (accRoot) {
      mcAddSync(mcAddCard, d);
      add(accRoot, mcAddCard.details);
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
