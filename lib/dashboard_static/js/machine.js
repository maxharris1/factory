
  var MC = __MC_MACHINE__;
  MC.cards = Object.create(null);
  var MC_COMP_TONE = {up: 'ok', stale: 'warn', down: 'bad'};

  function mcPlural(n, noun) { return n + ' ' + noun + (n === 1 ? '' : 's'); }

  function mcLock(x, field) {
    return (x.local_overrides || []).indexOf(field) >= 0 ? field + ' is set in ' + MC.localFile : null;
  }

  function mcOutOfReach(d) {
    return ((d.slots || {}).devices || []).filter(function (x) {
      return x.probe && x.probe.answered === false && x.probe.tried_at != null;
    });
  }

  function mcHealText(heal, now) {
    if (!heal) return 'unknown';
    if (heal.decision === 'unknown') return 'unknown: ' + heal.reason;
    var until = heal.until;
    return heal.reason + (typeof until === 'number' && until > now ? ', next try in ' + dur(until - now) : '');
  }

  var MC_FAULTS = {
    unreachable: function (d, items) {
      var intervals = Object.create(null);
      ((d.health || {}).components || []).forEach(function (c) {
        if (c.component === 'device-probe') intervals[c.device] = c.interval_seconds;
      });
      return mcOutOfReach(d).map(function (x) {
        var probe = x.probe;
        var down = items.filter(function (i) {
          return i.kind === 'down' && i.device === x.name && i.what !== 'device-probe';
        }).length;
        var chips = [];
        if (down) chips.push(mcPlural(down, 'component') + ' down');
        if (x.enabled && typeof x.slot_max === 'number') {
          chips.push(mcPlural(x.slot_max, 'slot') + ' out of the pool');
        }
        var interval = intervals[x.name];
        var at = probe.answered_at;
        var facts = [
          ['Last try ' + dur(probe.tried_age_seconds) + ' ago',
           interval === null || interval === undefined ? 'interval unknown' : 'tried every ' + dur(interval)],
          ['Answered', probe.error || 'no answer recorded'],
          ['Last answered', at === null || at === undefined ? 'never' : dur(d.generated_at_epoch - at) + ' ago']
        ];
        var disable = x.enabled ? {field: 'enabled', value: true, locked: mcLock(x, 'enabled')} : null;
        return {kind: 'unreachable', title: x.name + ' cannot be reached', facts: facts, chips: chips,
                count: 1, device: x.name, disable: disable};
      });
    },
    down: function (d, items) {
      var away = mcOutOfReach(d).map(function (x) { return x.name; });
      var facts = items.filter(function (x) { return x.kind === 'down' && away.indexOf(x.device) < 0; })
        .map(function (x) { return [x.what + ' on ' + x.device, x.reason]; });
      return facts.length ? [{kind: 'down', title: mcPlural(facts.length, 'component') + ' down', facts: facts,
                              chips: [], count: facts.length}] : [];
    },
    'old-code': function (d) {
      var health = d.health || {};
      var now = d.generated_at_epoch;
      var away = mcOutOfReach(d).map(function (x) { return x.name; });
      var rows = (health.components || []).filter(function (c) {
        return c.stale_code && c.configured !== false && c.state !== 'down' && away.indexOf(c.device) < 0;
      });
      if (!rows.length) return [];
      var facts = [['Checkout', health.code_version]].concat(rows.map(function (c) {
        return [matrixKey(c) + ' on ' + c.device + ' runs ' + c.version, mcHealText(c.heal, now)];
      }));
      return [{kind: 'old-code', title: mcPlural(rows.length, 'component') + ' on old code', facts: facts,
               chips: [], count: rows.length}];
    },
    'ci-pool': function (d) {
      var failing = ((d.ci_pool || {}).reads || []).filter(function (r) { return r.ok === false; });
      if (!failing.length) return [];
      var queued = (d.ci_lane || {}).queued || 0;
      var facts = failing.map(function (r) {
        return [r.repo, (r.error || 'no error recorded') + ', ' + dur(r.age_seconds) + ' ago'];
      });
      return [{kind: 'ci-pool', title: 'CI runner pool: ' + mcPlural(failing.length, 'read') + ' failing',
               facts: facts, chips: queued > 0 ? [mcPlural(queued, 'PR') + ' waiting on a runner'] : [],
               count: failing.length}];
    }
  };

  function mcNeeds(d) {
    var health = d.health || {};
    var items = brokenItems(d);
    var faults = Object.keys(MC_FAULTS).reduce(function (all, kind) {
      return all.concat(MC_FAULTS[kind](d, items));
    }, []);
    return {known: !!health.known, error: health.error || null, faults: faults};
  }

  function mcReach(probe) {
    if (!probe) return ['not probed', 'muted'];
    if (probe.answered === true) return ['reachable', 'ok'];
    if (probe.answered === false && probe.tried_at != null) return ['out of reach', 'bad'];
    return ['not probed', 'muted'];
  }

  function mcDeviceResult(d, name) {
    var rows = (d.settings || {}).results || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var r = rows[i];
      if (r && r.device === name && r.target !== 'account' && r.target !== 'routing') return r;
    }
    return null;
  }

  function mcResultSuffix(r) {
    if (r.result === 'superseded') return r.superseded_by ? 'superseded by ' + r.superseded_by : '';
    if (r.result !== 'pending') return '';
    if (r.waiting) return MC.waiting;
    return (r.pending || []).length ? 'restart pending: ' + r.pending.join(', ') : '';
  }

  function mcResultSummary(r) {
    if (!r) return MC.noChanges;
    var parts = ['last change ' + r.result + ': ' + (r.field || '—') + ' ' + stValue(r.previous) + ' → ' + stValue(r.new)];
    var when = r.applied_at || r.requested_at;
    if (when) parts.push(String(when));
    if (r.error) parts.push(String(r.error));
    var suffix = mcResultSuffix(r);
    if (suffix) parts.push(suffix);
    return parts.join(' · ');
  }

  function mcLevers(x) {
    return [
      {field: 'slot_max', value: x.slot_max === undefined ? null : x.slot_max, locked: mcLock(x, 'slot_max')},
      {field: 'drain', value: !!x.drain, locked: mcLock(x, 'drain')},
      {field: 'enabled', value: !!x.enabled, locked: mcLock(x, 'enabled')}
    ];
  }

  function mcDevices(d) {
    var slots = d.slots || {};
    var h = d.health || {};
    var known = !!h.known;
    var compRows = known ? agedHealth(d).rows.filter(function (c) { return c.configured !== false; }) : [];
    var cards = (slots.devices || []).map(function (x) {
      var reach = mcReach(x.probe);
      var slotMax = x.slot_max === undefined ? null : x.slot_max;
      var heldN = x.held || 0;
      var drain = !!x.drain;
      var comps = compRows.filter(function (c) { return c.device === x.name; }).map(function (c) {
        return [matrixKey(c), MC_COMP_TONE[c.state] || 'muted'];
      });
      var up = comps.filter(function (pair) { return pair[1] === 'ok'; }).length;
      var compSummary = comps.length ? up + ' of ' + comps.length + ' up' : (known ? 'no components' : 'health unknown');
      return {
        name: x.name,
        role: x.local ? 'local · orch host' : 'remote',
        reach: reach[0],
        reach_tone: reach[1],
        held: heldN + ' of ' + (slotMax === null ? '—' : String(slotMax)) + ' slots held',
        enabled: !!x.enabled,
        drain: drain,
        drain_chip: drain ? (heldN ? ['draining', 'warn'] : ['drained', 'ok']) : null,
        slot_max: slotMax,
        comps: comps,
        note: compSummary + ' · ' + mcResultSummary(mcDeviceResult(d, x.name)),
        levers: mcLevers(x)
      };
    });
    var totalSlots = cards.reduce(function (n, c) { return n + (typeof c.slot_max === 'number' ? c.slot_max : 0); }, 0);
    var totalComps = cards.reduce(function (n, c) { return n + c.comps.length; }, 0);
    return {cards: cards, total_slots: totalSlots, total_comps: totalComps, machines_yml: slots.machines_yml || 'absent'};
  }

  function mcDisable(node, on) {
    node.disabled = !!on;
    if (on) node.setAttribute('disabled', '');
    else node.removeAttribute('disabled');
  }

  function mcBusy(c) {
    return c.reqs.some(function (r) { return r.phase === 'sending'; });
  }

  function mcOutstanding(req) {
    return req.phase === 'sending' || req.phase === 'queued' || (req.phase === 'done' && req.row && req.row.result === 'pending');
  }

  function mcTrack(c, req) {
    c.reqs = c.reqs.filter(function (r) { return r.field !== req.field || mcOutstanding(r); });
    c.reqs.push(req);
    return req;
  }

  function mcLever(c, field) {
    if (!c.card) return null;
    for (var i = 0; i < c.card.levers.length; i++) {
      if (c.card.levers[i].field === field) return c.card.levers[i];
    }
    return null;
  }

  function mcFormatReq(req) {
    if (!req) return ['', ''];
    if (req.phase === 'sending') return ['', 'sending…'];
    if (req.phase === 'error') return ['bad', req.text];
    if (req.phase === 'queued') return ['ok', MC.queued];
    var r = req.row;
    if (r.result === 'applied') return ['ok', 'applied'];
    if (r.result === 'pending') {
      var detail = r.waiting ? MC.waiting : (r.pending || []).length ? 'restart pending: ' + r.pending.join(', ') : (r.error || '');
      return ['warn', detail ? 'pending: ' + detail : 'pending'];
    }
    if (r.result === 'refused' || r.result === 'failed') {
      return ['bad', r.error ? r.result + ': ' + r.error : r.result];
    }
    if (r.result === 'superseded') {
      return ['muted', r.superseded_by ? 'superseded by ' + r.superseded_by : 'superseded'];
    }
    return ['muted', r.error ? r.result + ': ' + r.error : String(r.result || '')];
  }

  function mcReconcile(c, d) {
    var rows = (d && d.settings && d.settings.results) || [];
    c.reqs.forEach(function (req) {
      if (!req.id) return;
      if (req.phase !== 'queued' && !(req.phase === 'done' && req.row && req.row.result === 'pending')) return;
      for (var i = rows.length - 1; i >= 0; i--) {
        if (rows[i] && rows[i].id === req.id) {
          req.phase = 'done';
          req.row = rows[i];
          return;
        }
      }
    });
  }

  function mcRenderOut(node, reqs, labelField) {
    node.replaceChildren();
    if (!reqs.length) {
      node.className = 'mc-m-out';
      return;
    }
    if (reqs.length === 1) {
      var fmt = mcFormatReq(reqs[0]);
      node.className = fmt[0] ? 'mc-m-out ' + fmt[0] : 'mc-m-out';
      node.textContent = fmt[1];
      return;
    }
    node.className = 'mc-m-out';
    reqs.forEach(function (req) {
      var fmt = mcFormatReq(req);
      var text = labelField ? req.field + ': ' + fmt[1] : fmt[1];
      var item = add(node, el('span', fmt[0] ? 'mc-m-out-item ' + fmt[0] : 'mc-m-out-item', text));
      item.setAttribute('data-field', req.field);
    });
  }

  function mcSyncOut(c) {
    mcRenderOut(c.out, c.reqs, true);
    if (c.faultOut) {
      mcRenderOut(c.faultOut, c.reqs.filter(function (r) { return r.field === 'enabled' && r.value === false; }), false);
    }
  }

  function mcSync(c) {
    var card = c.card;
    var readOnly = !GH.on || !GH.login;
    var busy = mcBusy(c);
    if (card) {
      var slotLever = card.levers[0], drainLever = card.levers[1], enabledLever = card.levers[2];
      if (c.shown !== card.slot_max) {
        c.shown = card.slot_max;
        var val = card.slot_max === null || card.slot_max === undefined ? '' : String(card.slot_max);
        c.slot.value = val;
        c.slot.setAttribute('value', val);
      }
      mcDisable(c.slot, !!slotLever.locked || readOnly || busy);
      mcDisable(c.apply, !!slotLever.locked || readOnly || busy);
      c.drain.textContent = card.drain ? 'Stop draining' : 'Drain';
      c.drain.setAttribute('aria-pressed', String(!!card.drain));
      mcDisable(c.drain, !!drainLever.locked || readOnly || busy);
      c.enabled.textContent = card.enabled ? 'Disable' : 'Enable';
      c.enabled.setAttribute('aria-pressed', String(!!card.enabled));
      mcDisable(c.enabled, !!enabledLever.locked || readOnly || busy);
      c.locks.replaceChildren();
      card.levers.forEach(function (lever) {
        if (!lever.locked) return;
        var p = add(c.locks, el('p', 'mc-m-lock', lever.locked));
        p.setAttribute('data-locked', lever.field);
      });
      if (c.locks.children.length) {
        if (!c.locks.parentNode) c.root.insertBefore(c.locks, c.out);
      } else if (c.locks.parentNode) {
        c.locks.parentNode.removeChild(c.locks);
      }
    }
    if (c.faultBtn) mcDisable(c.faultBtn, !!c.faultLocked || readOnly || busy);
    mcSyncOut(c);
  }

  function mcSend(c, field, expect, value) {
    if (!GH.on || !GH.login || mcBusy(c)) return;
    var lever = mcLever(c, field);
    if (lever && lever.locked) return;
    var req = mcTrack(c, {field: field, value: value, phase: 'sending', id: null, text: null, row: null});
    mcSync(c);
    ghPost('/api/settings', {device: c.name, field: field, expect: expect, value: value}, true).then(function (res) {
      if (!GH.on || !GH.login) { c.reqs = []; mcSync(c); return; }
      if (c.reqs.indexOf(req) < 0) return;
      if (res.status === 202) {
        req.phase = 'queued';
        req.id = res.data && typeof res.data.id === 'string' && res.data.id ? res.data.id : null;
        if (latest) mcReconcile(c, latest);
      } else {
        req.phase = 'error';
        req.text = 'error: ' + res.error;
      }
      mcSync(c);
    });
  }

  function mcApply(c) {
    if (c.apply.disabled || !GH.on || !GH.login || mcBusy(c)) return;
    var lever = mcLever(c, 'slot_max');
    if (lever && lever.locked) return;
    var n = stCount(c.slot.value);
    if (n === null) {
      mcTrack(c, {field: 'slot_max', value: null, phase: 'error', id: null, text: 'error: bad-value', row: null});
      mcSync(c);
      return;
    }
    mcSend(c, 'slot_max', c.card.slot_max, n);
  }

  function mcToggle(c, field, btn) {
    if (btn.disabled || !GH.on || !GH.login || mcBusy(c)) return;
    var lever = mcLever(c, field);
    if (lever && lever.locked) return;
    var cur = field === 'drain' ? c.card.drain : c.card.enabled;
    mcSend(c, field, cur, !cur);
  }

  function mcBuild(name) {
    var c = {name: name, root: el('div', 'mc-m-ctl'), shown: undefined, card: null, reqs: [],
             faultBtn: null, faultOut: null, faultLocked: false};
    var levers = add(c.root, el('div', 'mc-m-levers'));
    var label = add(levers, el('label', 'mc-m-slots'));
    add(label, document.createTextNode('slots'));
    c.slot = add(label, el('input', 'mc-m-in'));
    c.slot.setAttribute('type', 'number');
    c.slot.setAttribute('min', '1');
    c.slot.setAttribute('max', '64');
    c.slot.setAttribute('data-field', 'slot_max');
    c.slot.setAttribute('aria-label', 'slot_max for ' + name);
    c.apply = ghButton(levers, 'Apply', function () { mcApply(c); }, 'mc-m-btn');
    c.apply.setAttribute('data-field', 'apply');
    c.drain = ghButton(levers, '', function () { mcToggle(c, 'drain', c.drain); }, 'mc-m-btn');
    c.drain.setAttribute('data-field', 'drain');
    c.enabled = ghButton(levers, '', function () { mcToggle(c, 'enabled', c.enabled); }, 'mc-m-btn');
    c.enabled.setAttribute('data-field', 'enabled');
    c.locks = el('div', 'mc-m-locks');
    c.out = add(c.root, el('div', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    return c;
  }

  function mcCardState(name) {
    return MC.cards[name] || (MC.cards[name] = mcBuild(name));
  }

  function renderMachineFix(root, needs) {
    var count = needs.faults.reduce(function (n, f) { return n + f.count; }, 0);
    root.replaceChildren();
    var head = add(root, el('h2'));
    add(head, el('span', null, 'Needs fixing'));
    if (!needs.known) {
      add(root, el('p', 'empty', needs.error ? 'Health is unknown: ' + needs.error + '.' : 'Health is unknown.'));
      return;
    }
    if (!count) {
      add(root, el('p', 'empty', 'Nothing needs fixing.'));
      return;
    }
    add(head, el('span', 'count bad', count));
    needs.faults.forEach(function (f) {
      var box = add(root, el('div', 'mc-m-fault'));
      add(box, el('h3', null, f.title));
      if (f.chips.length) {
        var chips = add(box, el('p', 'mc-m-chips'));
        f.chips.forEach(function (text) { add(chips, chip(text, 'bad')); });
      }
      var list = add(box, el('ul', 'mc-m-facts'));
      f.facts.forEach(function (fact) {
        var item = add(list, el('li'));
        add(item, el('span', 'mc-m-what', fact[0]));
        add(item, el('span', 'mc-m-why', fact[1]));
      });
      if (f.disable && f.device !== null) {
        var c = mcCardState(f.device);
        var act = add(box, el('p', 'mc-m-act'));
        var btn = ghButton(act, 'Take ' + f.device + ' out of the pool', function () {
          if (btn.disabled || !GH.on || !GH.login || f.disable.locked || mcBusy(c)) return;
          mcSend(c, 'enabled', true, false);
        }, 'mc-m-btn mc-m-warn');
        btn.setAttribute('data-device', f.device);
        btn.setAttribute('data-field', 'enabled');
        if (f.disable.locked) {
          var lock = add(act, el('span', 'mc-m-lock', f.disable.locked));
          lock.setAttribute('data-locked', 'enabled');
        }
        var out = add(act, el('span', 'mc-m-out'));
        out.setAttribute('role', 'status');
        c.faultBtn = btn;
        c.faultOut = out;
        c.faultLocked = !!f.disable.locked;
        mcSync(c);
      }
    });
  }

  function renderMachineDevices(root, dev) {
    var count = dev.cards.length
      ? mcPlural(dev.cards.length, 'device') + ' · ' + mcPlural(dev.total_slots, 'slot') + ' · ' +
        mcPlural(dev.total_comps, 'component')
      : '0 devices';
    root.replaceChildren();
    var head = add(root, el('h2'));
    add(head, el('span', null, 'Devices'));
    add(head, el('span', 'count', count));
    if (GH.on) ghAuth(add(root, el('div', 'mc-m-auth')));
    else add(root, el('p', 'mc-m-note', MC.readOnly));
    if (!dev.cards.length) {
      add(root, el('p', 'empty', 'no devices: machines.yml ' + dev.machines_yml));
      return;
    }
    var cards = add(root, el('div', 'mc-m-cards'));
    dev.cards.forEach(function (card) {
      var art = add(cards, el('article', card.reach === 'out of reach' ? 'mc-m-card bad' : 'mc-m-card'));
      art.setAttribute('data-device', card.name);
      var ch = add(art, el('div', 'mc-m-card-head'));
      add(ch, el('h3', null, card.name));
      add(ch, chip(card.role, 'muted'));
      add(ch, chip(card.reach, card.reach_tone));
      if (!card.enabled) add(ch, chip('disabled', 'warn'));
      if (card.drain_chip) add(ch, chip(card.drain_chip[0], card.drain_chip[1]));
      add(ch, el('span', 'mc-m-held', card.held));
      if (card.comps.length) {
        var comps = add(art, el('div', 'mc-m-comps'));
        card.comps.forEach(function (pair) {
          var item = add(comps, el('span', 'mc-m-comp ' + pair[1]));
          add(item, el('span', 'mc-m-sq')).setAttribute('aria-hidden', 'true');
          add(item, document.createTextNode(pair[0]));
        });
      }
      add(art, el('p', 'mc-m-card-note', card.note));
      var c = mcCardState(card.name);
      mcSync(c);
      add(art, c.root);
    });
  }

  function renderMachine(d) {
    var fixRoot = byId('mc-fix');
    var devRoot = byId('mc-devices');
    if (!fixRoot && !devRoot) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    Object.keys(MC.cards).forEach(function (name) {
      var c = MC.cards[name];
      c.faultBtn = null;
      c.faultOut = null;
      c.faultLocked = false;
      if (!GH.login) c.reqs = [];
    });
    var dev = mcDevices(d);
    dev.cards.forEach(function (card) {
      var c = mcCardState(card.name);
      c.card = card;
      mcReconcile(c, d);
    });
    if (fixRoot) renderMachineFix(fixRoot, mcNeeds(d));
    if (devRoot) renderMachineDevices(devRoot, dev);
  }
