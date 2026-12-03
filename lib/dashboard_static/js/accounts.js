  var MCA = __MC_ACCOUNTS__;

  function mcAccountHarnessCls(h) {
    return MCA.harnessClasses.indexOf(h) >= 0 ? h : 'other';
  }

  function mcAccountNonEmpty(v) {
    return typeof v === 'string' && v ? v : null;
  }

  function mcAccountSquares(acc, d) {
    var devices = (d.slots && d.slots.devices) || [];
    var harness = acc.harness ? String(acc.harness) : '';
    var declared = Object.create(null);
    var declaredOrder = [];
    (acc.signed_in_on || []).forEach(function (entry) {
      if (entry && typeof entry === 'object' && entry.device) {
        var devName = String(entry.device);
        if (!(devName in declared)) declaredOrder.push(devName);
        declared[devName] = entry.status;
      }
    });
    var probeDown = Object.create(null);
    devices.forEach(function (dev) {
      if (dev && typeof dev === 'object' && dev.name && mcReach(dev.probe)[0] === 'out of reach') {
        probeDown[String(dev.name)] = true;
      }
    });
    var ordered = [];
    var seen = Object.create(null);
    devices.forEach(function (dev) {
      if (!dev || typeof dev !== 'object' || !dev.name) return;
      var name = String(dev.name);
      var runs = harness && (dev.harnesses || []).indexOf(harness) >= 0;
      if ((runs || (name in declared)) && !seen[name]) {
        seen[name] = true;
        ordered.push(name);
      }
    });
    declaredOrder.forEach(function (name) {
      if (!seen[name]) {
        seen[name] = true;
        ordered.push(name);
      }
    });
    return ordered.map(function (name) {
      var state;
      if (!(name in declared)) {
        state = 'absent';
      } else if (probeDown[name]) {
        state = 'unreachable';
      } else {
        var st = declared[name];
        if (typeof st === 'string' && Object.prototype.hasOwnProperty.call(MCA.signStates, st) && st !== 'absent') {
          state = st;
        } else {
          state = 'unchecked';
        }
      }
      return {device: name, state: state};
    });
  }

  function mcAccountsModel(d) {
    var usageById = Object.create(null);
    ((d.usage && d.usage.accounts) || []).forEach(function (entry) {
      if (entry && typeof entry === 'object' && entry.account) {
        usageById[String(entry.account)] = entry;
      }
    });
    var now = d.generated_at_epoch;
    var rows = [];
    (d.accounts || []).forEach(function (acc) {
      if (!acc || typeof acc !== 'object') return;
      var accId = acc.id ? String(acc.id) : (acc.name ? String(acc.name) : '');
      var harness = acc.harness ? String(acc.harness) : '';
      var plan = mcAccountNonEmpty(acc.plan);
      var usageEntry = usageById[accId];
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
      });
    });
    return rows;
  }

  function renderMcAccounts(d) {
    var rows = mcAccountsModel(d);
    var accRoot = panel('mc-accounts', 'Accounts', mcPlural(rows.length, 'account') + ' · ' + MCA.note);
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
        add(meter, PX.strip('head-' + row.harness + '-' + row.id, {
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
      });
    }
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
  MC_SCREENS.accounts = [renderMcAccounts];
