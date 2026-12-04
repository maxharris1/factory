  var MCA = __MC_ACCOUNTS__;
  var mcDoctorCards = new Map();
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
        declared[key] = {device: devName, status: entry.status};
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
      return {device: item.name, state: state};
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

  function renderMcAccounts(d) {
    var rows = mcAccountsModel(d);
    var accRoot = panel('mc-accounts', 'Accounts', mcPlural(rows.length, 'account') + ' · ' + MCA.note);
    if (accRoot && !GH.started) { GH.started = true; ghStart(); }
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
    var nextDoctorCards = new Map();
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
      });
    }
    mcDoctorCards = nextDoctorCards;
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
    function metric(value, format) { return value === null ? RP.text.unknown : format(value); }
    var values = [
      row.role, row.harness, row.model || RP.text.unknown, row.effort || RP.text.unknown,
      num(row.jobs), num(row.tickets), metric(row.r1_approve_pct, rpPct100),
      metric(row.avg_review_rounds, function (v) { return tenths(Math.floor(v * 10 + 0.5)); }),
      metric(row.fail_pct, rpPct100), metric(row.median_elapsed_seconds, dur), metric(row.shadow_usd_per_ticket, usd)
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
