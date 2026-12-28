
  var MC = __MC_MACHINE__;
  MC.cards = Object.create(null);
  MC.faultReqs = Object.create(null);
  MC.orch = Object.create(null);
  MC.offOpen = false;
  var MC_COMP_TONE = {up: 'ok', stale: 'warn', down: 'bad'};
  var BROKEN_STATES = [['down', 'bad'], ['stale', 'warn']];
  var MC_FIELD_LABELS = {slot_max: 'max jobs', enabled: 'power', drain: 'finish jobs'};
  function matrixKey(c) { return c.bot ? c.component + ' · ' + c.bot : c.component; }
  function validAnchor(v) { return typeof v === 'string' && /^[A-Za-z0-9_-]+$/.test(v) ? v : null; }
  function noWaiterText(n) {
    return 'no waiter for ' + n.harness + ': ' + n.count + ' queued job' + (n.count === 1 ? '' : 's') + ' (' + n.jobs.join(', ') + ')';
  }
  function brokenItems(d) {
    var rows = agedHealth(d).rows.filter(function (c) { return c.configured !== false; });
    var items = [];
    BROKEN_STATES.forEach(function (pair) {
      var state = pair[0];
      rows.forEach(function (c) {
        if (c.state !== state) return;
        var age = c.last_seen_age_seconds === undefined ? null : c.last_seen_age_seconds;
        var anchor = validAnchor(c.anchor);
        items.push({kind: state, what: matrixKey(c), device: c.device, tone: pair[1],
                    for_seconds: age, last_seen_et: c.last_seen_et || null,
                    reason: c.reason || (age === null ? 'never seen' : ''), anchor: anchor ? 'broken-' + anchor : null});
      });
    });
    ((d.health || {}).no_waiter || []).forEach(function (n) {
      var anchor = validAnchor(n.anchor);
      items.push({kind: 'no-waiter', what: 'queued job · ' + n.harness, device: null, tone: 'bad',
                  for_seconds: null, last_seen_et: null, reason: noWaiterText(n), anchor: anchor ? 'broken-' + anchor : null});
    });
    return items;
  }
  var LOG_KINDS = [[/exit rc=(?!0\b)\d+/, 'bad'], [/Traceback/, 'bad'], [/\b\w*(?:Error|Exception):/, 'bad'],
                   [/\b(?:ERROR|CRITICAL)\b/, 'bad'], [/\b(?:WARNING|WARN)\b/, 'warn'], [/another orch poll owns/, 'warn'],
                   [/poller start/, 'start']];
  function logKinds(lines) {
    var traceback = false;
    return lines.map(function (line) {
      if (traceback && /^\s/.test(line)) return 'bad';
      traceback = line.indexOf('Traceback') >= 0;
      for (var i = 0; i < LOG_KINDS.length; i++) if (LOG_KINDS[i][0].test(line)) return LOG_KINDS[i][1];
      return null;
    });
  }
  function stValue(v) { return v === null || v === undefined ? '—' : String(v); }

  function mcPlural(n, noun) { return n + ' ' + noun + (n === 1 ? '' : 's'); }

  function mcFriendlyError(err) {
    if (!err) return '';
    var text = String(err);
    if (MC.errors && Object.prototype.hasOwnProperty.call(MC.errors, text)) return MC.errors[text];
    if (text.indexOf('drain it first') >= 0) return 'Finish running jobs first (click Finish jobs), then turn off.';
    return text;
  }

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
        if (down) chips.push(mcPlural(down, 'service') + ' down');
        if (x.enabled && typeof x.slot_max === 'number') {
          chips.push(mcPlural(x.slot_max, 'slot') + ' unavailable');
        }
        var interval = intervals[x.name];
        var at = probe.answered_at;
        var facts = [
          ['Last checked ' + dur(probe.tried_age_seconds) + ' ago',
           interval === null || interval === undefined ? 'interval unknown' : 'checks every ' + dur(interval)],
          ['Error', probe.error || 'no answer recorded'],
          ['Last online', at === null || at === undefined ? 'never' : dur(d.generated_at_epoch - at) + ' ago']
        ];
        var disable = x.enabled ? {field: 'enabled', value: true, locked: mcLock(x, 'enabled')} : null;
        return {kind: 'unreachable', title: x.name + ' is offline', facts: facts, chips: chips,
                count: 1, device: x.name, disable: disable};
      });
    },
    down: function (d, items) {
      var away = mcOutOfReach(d).map(function (x) { return x.name; });
      var facts = items.filter(function (x) { return x.kind === 'down' && away.indexOf(x.device) < 0; })
        .map(function (x) { return [x.what + ' on ' + x.device, x.reason]; });
      return facts.length ? [{kind: 'down', title: mcPlural(facts.length, 'service') + ' down', facts: facts,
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
      var facts = [['Latest version', health.code_version]].concat(rows.map(function (c) {
        return [matrixKey(c) + ' on ' + c.device + ' runs ' + c.version, mcHealText(c.heal, now)];
      }));
      return [{kind: 'old-code', title: mcPlural(rows.length, 'service') + ' on older software', facts: facts,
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

  function mcFaultKey(f) {
    return JSON.stringify([f.kind, f.device == null ? null : f.device]);
  }

  function mcNeeds(d) {
    var health = d.health || {};
    var items = brokenItems(d);
    var faults = Object.keys(MC_FAULTS).reduce(function (all, kind) {
      return all.concat(MC_FAULTS[kind](d, items));
    }, []);
    var published = Object.create(null);
    (d.machine_faults || []).forEach(function (f) { published[mcFaultKey(f)] = f; });
    faults.forEach(function (f) { f.handoff = published[mcFaultKey(f)]; });
    return {known: !!health.known, error: health.error || null, faults: faults};
  }

  function mcReach(probe) {
    if (!probe) return ['not probed', 'muted'];
    if (probe.answered === true) return ['reachable', 'ok'];
    if (probe.answered === false && probe.tried_at != null) return ['out of reach', 'bad'];
    return ['not probed', 'muted'];
  }

  var MC_ACTIONS = ['restart', 'update-code', 'bootstrap'];

  function mcLatest(d, name, targets) {
    var rows = (d.settings || {}).results || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var r = rows[i];
      if (r && r.device === name && targets.indexOf(r.target == null ? null : r.target) >= 0) return r;
    }
    return null;
  }

  function mcResultSuffix(r) {
    if (r.result === 'superseded') return 'replaced by a newer change';
    if (r.result !== 'pending') return '';
    if (r.waiting) return MC.waiting;
    return (r.pending || []).length ? 'restarting ' + r.pending.join(', ') : '';
  }

  function mcResultSummary(r) {
    if (!r) return MC.noChanges;
    var rawField = r.field || '—';
    var field = MC_FIELD_LABELS[rawField] || rawField;
    var parts = ['Last change (' + r.result + '): ' + field + ' ' + stValue(r.previous) + ' → ' + stValue(r.new)];
    if (r.error) parts.push(mcFriendlyError(r.error));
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

  function mcRestartOptions(rows) {
    var services = [];
    rows.forEach(function (c) {
      var service = c.component === 'waiter' ? (MC.bots.indexOf(c.bot) >= 0 ? 'waiter:' + c.bot : null)
        : Object.prototype.hasOwnProperty.call(MC.services, c.component) ? MC.services[c.component] : null;
      if (service !== null && services.indexOf(service) < 0) services.push(service);
    });
    var waiters = services.some(function (s) { return s.indexOf('waiter:') === 0; }) ? [['waiters', 'All workers']] : [];
    return waiters.concat(services.map(function (s) { return [s, s.split(':').join(' · ')]; }));
  }

  function mcCardStatus(enabled, reach, drain, heldN, problems, local) {
    if (!enabled) return ['Off', 'muted'];
    if (reach === 'out of reach') return ['Offline', 'bad'];
    if (drain) return heldN ? ['Finishing jobs', 'warn'] : ['Paused', 'ok'];
    if (problems.some(function (p) { return p[1] === 'bad'; })) return ['Needs attention', 'bad'];
    if (problems.length) return ['Attention', 'warn'];
    if (reach === 'reachable' || local) return ['Online', 'ok'];
    return ['Ready', 'muted'];
  }

  function mcHealthSummary(enabled, reach, known, comps, problems) {
    if (!enabled) return ['Turned off — not taking new jobs.', 'muted'];
    if (reach === 'out of reach') return ['Not responding over Tailscale.', 'bad'];
    if (problems.length) {
      var up = comps.filter(function (pair) { return pair[1] === 'ok'; }).length;
      var tail = up ? ' · ' + mcPlural(up, 'other service') + ' running' : '';
      return [mcPlural(problems.length, 'service') + ' need attention' + tail,
              problems.some(function (p) { return p[1] === 'bad'; }) ? 'bad' : 'warn'];
    }
    if (comps.length) return ['All ' + mcPlural(comps.length, 'service') + ' running normally', 'ok'];
    return known ? ['No services configured', 'muted'] : ['Checking service health…', 'muted'];
  }

  function mcDevices(d) {
    var slots = d.slots || {};
    var h = d.health || {};
    var known = !!h.known;
    var compRows = known ? agedHealth(d).rows.filter(function (c) { return c.configured !== false; }) : [];
    var active = activeLocalDevices(d);
    var all = (slots.devices || []).map(function (x) {
      var reach = mcReach(x.probe);
      var slotMax = x.slot_max === undefined ? null : x.slot_max;
      var heldN = x.held || 0;
      var enabled = !!x.enabled;
      var drain = !!x.drain;
      var local = !!x.local;
      var rows = compRows.filter(function (c) { return c.device === x.name; });
      var comps = rows.map(function (c) { return [matrixKey(c), MC_COMP_TONE[c.state] || 'muted']; });
      var problems = comps.filter(function (pair) { return pair[1] === 'bad' || pair[1] === 'warn'; });
      var status = mcCardStatus(enabled, reach[0], drain, heldN, problems, local);
      var summary = mcHealthSummary(enabled, reach[0], known, comps, problems);
      return {
        name: x.name,
        role: local ? 'Main host' : 'Worker',
        status_label: status[0],
        status_tone: status[1],
        reach: reach[0],
        reach_tone: reach[1],
        held: !enabled && !heldN ? '0 jobs' : heldN + ' / ' + (slotMax === null ? '—' : String(slotMax)) + ' jobs',
        enabled: enabled,
        drain: drain,
        drain_chip: drain ? (heldN ? ['Finishing jobs', 'warn'] : ['Paused', 'ok']) : null,
        slot_max: slotMax,
        comps: comps,
        problems: problems,
        health_summary: summary[0],
        health_tone: summary[1],
        note: mcResultSummary(mcLatest(d, x.name, [null])),
        levers: mcLevers(x),
        restart: mcRestartOptions(rows),
        away: reach[0] === 'out of reach' ? x.name + ' must be online to run repair, update, or restart.' : null,
        action: mcLatest(d, x.name, MC_ACTIONS)
      };
    });
    var cards = all.filter(function (c) { return c.enabled || active.has(c.name); });
    var off = all.filter(function (c) { return cards.indexOf(c) < 0; });
    var activeCount = cards.filter(function (c) { return c.enabled; }).length;
    var totalSlots = cards.reduce(function (n, c) {
      return n + (c.enabled && typeof c.slot_max === 'number' ? c.slot_max : 0);
    }, 0);
    var totalComps = cards.reduce(function (n, c) { return n + c.comps.length; }, 0);
    return {cards: cards, off: off, active_count: activeCount, total_slots: totalSlots, total_comps: totalComps,
            machines_yml: slots.machines_yml || 'absent'};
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
    if (req.phase === 'sending') return ['', 'Sending request…'];
    if (req.phase === 'error') return ['bad', req.text];
    if (req.phase === 'queued') return ['ok', MC.queued];
    return mcDeviceRowText(req.row);
  }

  function mcRowText(r) {
    var restart = r.target === 'restart';
    var ran = restart && (r.restarted || []).length ? ['restarted ' + r.restarted.join(', ')] : [];
    var pending = r.pending || [];
    var notes = r.waiting ? [MC.waiting] : pending.length
      ? [restart ? pending.join('; ') : 'restart pending: ' + pending.join(', ')] : [];
    var why = r.error ? [String(r.error)] : [];
    if (r.result === 'applied') {
      var moved = r.target === 'update-code' && r.new ? ['at ' + r.new] : [];
      var boot = r.target === 'bootstrap' && r.new ? [String(r.new)] : [];
      return ['ok', ['applied'].concat(ran, moved, boot, why).join(' · ')];
    }
    if (r.result === 'pending' || r.result === 'refused' || r.result === 'failed') {
      var details = ran.concat(notes, why);
      var tone = r.result === 'pending' ? 'warn' : 'bad';
      return [tone, details.length ? r.result + ': ' + details.join(' · ') : r.result];
    }
    if (r.result === 'superseded') {
      return ['muted', r.superseded_by ? 'superseded by ' + r.superseded_by : 'superseded'];
    }
    return ['muted', r.error ? r.result + ': ' + r.error : String(r.result || '')];
  }

  function mcDeviceRowText(r) {
    var restart = r.target === 'restart';
    var ran = restart && (r.restarted || []).length ? ['restarted ' + r.restarted.join(', ')] : [];
    var pending = r.pending || [];
    var notes = r.waiting ? [MC.waiting] : pending.length
      ? [restart ? pending.join('; ') : 'restarting ' + pending.join(', ')] : [];
    var why = r.error ? [mcFriendlyError(r.error)] : [];
    if (r.result === 'applied') {
      var moved = r.target === 'update-code' && r.new ? ['updated to ' + r.new] : [];
      var boot = r.target === 'bootstrap' && r.new ? [String(r.new)] : [];
      var detail = ran.concat(moved, boot, why).join(' · ');
      return ['ok', detail ? 'Done · ' + detail : 'Saved'];
    }
    if (r.result === 'pending' || r.result === 'refused' || r.result === 'failed') {
      var details = ran.concat(notes, why);
      var tone = r.result === 'pending' ? 'warn' : 'bad';
      var prefix = r.result === 'pending' ? 'Applying' : 'Could not apply';
      return [tone, details.length ? prefix + ': ' + details.join(' · ') : prefix];
    }
    if (r.result === 'superseded') {
      return ['muted', 'Replaced by a newer change'];
    }
    return ['muted', r.error ? r.result + ': ' + mcFriendlyError(r.error) : String(r.result || '')];
  }

  function mcReconcile(c, d) {
    var rows = (d && d.settings && d.settings.results) || [];
    c.reqs.forEach(function (req) {
      if (!req.id) return;
      if (req.phase !== 'queued' && !(req.phase === 'done' && req.row && req.row.result === 'pending')) return;
      for (var i = rows.length - 1; i >= 0; i--) {
        if (rows[i] && rows[i].target !== 'job' && rows[i].id === req.id) {
          req.phase = 'done';
          req.row = rows[i];
          return;
        }
      }
    });
  }

  function mcReconcileFaults(d) {
    var rows = (d.settings || {}).results || [];
    Object.keys(MC.faultReqs).forEach(function (key) {
      var req = MC.faultReqs[key];
      if (!req.id || !mcOutstanding(req)) return;
      for (var i = rows.length - 1; i >= 0; i--) {
        var row = rows[i];
        if (row && row.id === req.id && row.target === 'owner' && row.field === 'fault') {
          req.phase = 'done';
          req.row = row;
          return;
        }
      }
    });
  }

  function mcSendFault(f) {
    var key = mcFaultKey(f);
    var existing = MC.faultReqs[key];
    if (!GH.on || !GH.login || (existing && mcOutstanding(existing))) return;
    var current = (latest.machine_faults || []).find(function (row) { return mcFaultKey(row) === key; });
    if (!current || current.handed_at) return;
    var req = MC.faultReqs[key] = {phase: 'sending'};
    render(latest);
    ghPost('/api/settings', {target: 'owner', op: 'fault', fault: f.kind,
                            device: f.device == null ? null : f.device}, true).then(function (res) {
      if (!GH.on || !GH.login || MC.faultReqs[key] !== req) return;
      if (res.status === 202) {
        req.phase = 'queued';
        req.id = res.data && typeof res.data.id === 'string' && res.data.id ? res.data.id : null;
      } else {
        req.phase = 'error';
        req.text = mcFriendlyError(res.error);
      }
      render(latest);
    });
  }

  function mcRenderHandoff(box, f) {
    var req = MC.faultReqs[mcFaultKey(f)];
    if (!f.handoff && !req) return;
    var act = add(box, el('p', 'mc-m-act'));
    if (f.handoff && f.handoff.handed_at) {
      add(act, el('span', 'mc-m-out muted', 'Driver has it since ' + f.handoff.handed_at));
    } else if (f.handoff) {
      var btn = ghButton(act, 'Hand it to the driver', function () {
        if (!btn.disabled) mcSendFault(f);
      }, 'mc-m-btn');
      btn.setAttribute('data-field', 'fault');
      btn.setAttribute('data-fault', f.kind);
      btn.setAttribute('data-device', f.device == null ? '' : f.device);
      mcDisable(btn, !GH.on || !GH.login || (req && mcOutstanding(req)));
    }
    var out = add(act, el('span', 'mc-m-out'));
    out.setAttribute('role', 'status');
    mcRenderOut(out, req ? [req] : [], false);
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
      var label = MC_FIELD_LABELS[req.field] || req.field;
      var text = labelField ? label + ': ' + fmt[1] : fmt[1];
      var item = add(node, el('span', fmt[0] ? 'mc-m-out-item ' + fmt[0] : 'mc-m-out-item', text));
      item.setAttribute('data-field', req.field);
    });
  }

  function mcSyncOut(c) {
    var action = c.card && c.card.action;
    var tracked = c.reqs.some(function (r) { return MC_ACTIONS.indexOf(r.field) >= 0; });
    mcRenderOut(c.out, action && !tracked ? c.reqs.concat([{field: action.target, phase: 'done', row: action}]) : c.reqs, true);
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
      c.drain.textContent = card.drain ? 'Resume jobs' : 'Finish jobs';
      c.drain.setAttribute('aria-pressed', String(!!card.drain));
      c.drain.hidden = !card.enabled && !card.drain;
      mcDisable(c.drain, !!drainLever.locked || readOnly || busy);
      c.enabled.textContent = card.enabled ? 'Turn off' : 'Turn on';
      c.enabled.className = card.enabled ? 'mc-m-btn' : 'mc-m-btn mc-m-go';
      c.enabled.setAttribute('aria-pressed', String(!!card.enabled));
      mcDisable(c.enabled, !!enabledLever.locked || readOnly || busy);
      var options = JSON.stringify(card.restart);
      if (c.options !== options) {
        c.options = options;
        var chosen = c.pick.value;
        c.pick.replaceChildren();
        [['', 'Choose a service…']].concat(card.restart).forEach(function (o) {
          add(c.pick, el('option', null, o[1])).setAttribute('value', o[0]);
        });
        c.pick.value = card.restart.some(function (o) { return o[0] === chosen; }) ? chosen : '';
      }
      mcDisable(c.pick, readOnly || busy || !!card.away);
      mcDisable(c.restart, readOnly || busy || !!card.away);
      mcDisable(c.update, readOnly || busy || !!card.away);
      mcDisable(c.bootstrap, readOnly || busy || !!card.away);
      c.comps.replaceChildren();
      if (card.comps.length) {
        card.comps.forEach(function (pair) {
          var item = add(c.comps, el('span', 'mc-m-comp ' + pair[1]));
          add(item, el('span', 'mc-m-sq')).setAttribute('aria-hidden', 'true');
          add(item, document.createTextNode(pair[0]));
        });
        if (!c.comps.parentNode) c.troubleBody.insertBefore(c.comps, c.note);
      } else if (c.comps.parentNode) {
        c.comps.parentNode.removeChild(c.comps);
      }
      c.note.textContent = card.note;
      c.locks.replaceChildren();
      var locks = card.levers.filter(function (lever) { return lever.locked; })
        .map(function (lever) { return [lever.field, lever.locked]; });
      if (card.away) locks.push(['restart', card.away]);
      locks.forEach(function (lock) {
        add(c.locks, el('p', 'mc-m-lock', lock[1])).setAttribute('data-locked', lock[0]);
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

  function mcSend(c, field, body) {
    if (!GH.on || !GH.login || mcBusy(c)) return;
    var lever = mcLever(c, field);
    if (lever && lever.locked) return;
    var req = mcTrack(c, {field: field, value: body.value, phase: 'sending', id: null, text: null, row: null});
    mcSync(c);
    ghPost('/api/settings', body, true).then(function (res) {
      if (!GH.on || !GH.login) { c.reqs = []; mcSync(c); return; }
      if (c.reqs.indexOf(req) < 0) return;
      if (res.status === 202) {
        req.phase = 'queued';
        req.id = res.data && typeof res.data.id === 'string' && res.data.id ? res.data.id : null;
        if (latest) mcReconcile(c, latest);
      } else {
        req.phase = 'error';
        req.text = mcFriendlyError(res.error);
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
      mcTrack(c, {field: 'slot_max', value: null, phase: 'error', id: null, text: mcFriendlyError('bad-value'), row: null});
      mcSync(c);
      return;
    }
    mcSend(c, 'slot_max', {device: c.name, field: 'slot_max', expect: c.card.slot_max, value: n});
  }

  function mcToggle(c, field, btn) {
    if (btn.disabled || !GH.on || !GH.login || mcBusy(c)) return;
    var lever = mcLever(c, field);
    if (lever && lever.locked) return;
    var cur = field === 'drain' ? c.card.drain : c.card.enabled;
    mcSend(c, field, {device: c.name, field: field, expect: cur, value: !cur});
  }

  function mcRestart(c) {
    if (c.restart.disabled || !GH.on || !GH.login || mcBusy(c)) return;
    if (!c.pick.value) {
      mcTrack(c, {field: 'restart', phase: 'error', id: null, text: 'Choose a service to restart first.', row: null});
      mcSync(c);
      return;
    }
    mcSend(c, 'restart', {target: 'restart', device: c.name, component: c.pick.value});
  }

  function mcUpdate(c) {
    if (c.update.disabled) return;
    mcSend(c, 'update-code', {target: 'update-code', device: c.name});
  }

  function mcBootstrap(c) {
    if (c.bootstrap.disabled) return;
    mcSend(c, 'bootstrap', {target: 'bootstrap', device: c.name});
  }

  function mcBuild(name) {
    var c = {name: name, root: el('div', 'mc-m-ctl'), shown: undefined, options: null, card: null, reqs: [],
             faultBtn: null, faultOut: null, faultLocked: false};
    var levers = add(c.root, el('div', 'mc-m-levers mc-m-primary'));
    var label = add(levers, el('label', 'mc-m-slots'));
    add(label, document.createTextNode('Max jobs'));
    c.slot = add(label, el('input', 'mc-m-in'));
    c.slot.setAttribute('type', 'number');
    c.slot.setAttribute('min', '1');
    c.slot.setAttribute('max', '64');
    c.slot.setAttribute('data-field', 'slot_max');
    c.slot.setAttribute('aria-label', 'Max jobs for ' + name);
    c.apply = ghButton(levers, 'Save', function () { mcApply(c); }, 'mc-m-btn');
    c.apply.setAttribute('data-field', 'apply');
    c.drain = ghButton(levers, '', function () { mcToggle(c, 'drain', c.drain); }, 'mc-m-btn');
    c.drain.setAttribute('data-field', 'drain');
    c.enabled = ghButton(levers, '', function () { mcToggle(c, 'enabled', c.enabled); }, 'mc-m-btn');
    c.enabled.setAttribute('data-field', 'enabled');
    c.locks = el('div', 'mc-m-locks');
    c.out = add(c.root, el('div', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    c.trouble = add(c.root, el('details', 'mc-m-trouble'));
    add(c.trouble, el('summary', null, 'Troubleshoot & details'));
    c.troubleBody = add(c.trouble, el('div', 'mc-m-trouble-body'));
    var bootRow = add(c.troubleBody, el('div', 'mc-m-trouble-row'));
    c.bootstrap = ghButton(bootRow, 'Repair setup', function () { mcBootstrap(c); }, 'mc-m-btn');
    c.bootstrap.setAttribute('data-field', 'bootstrap');
    add(bootRow, el('span', 'mc-m-hint', 'Fixes GitHub access, account folders, and checks sign-ins.'));
    var updRow = add(c.troubleBody, el('div', 'mc-m-trouble-row'));
    c.update = ghButton(updRow, 'Update software', function () { mcUpdate(c); }, 'mc-m-btn');
    c.update.setAttribute('data-field', 'update-code');
    add(updRow, el('span', 'mc-m-hint', 'Pulls the latest Factory code onto this machine.'));
    var rstRow = add(c.troubleBody, el('div', 'mc-m-trouble-row'));
    var pickLabel = add(rstRow, el('label', 'mc-m-slots'));
    add(pickLabel, document.createTextNode('Restart'));
    c.pick = add(pickLabel, el('select', 'mc-m-in mc-m-pick'));
    c.pick.setAttribute('data-field', 'component');
    c.pick.setAttribute('aria-label', 'Service to restart on ' + name);
    c.restart = ghButton(rstRow, 'Restart', function () { mcRestart(c); }, 'mc-m-btn');
    c.restart.setAttribute('data-field', 'restart');
    c.comps = el('div', 'mc-m-comps');
    c.note = add(c.troubleBody, el('p', 'mc-m-card-note'));
    return c;
  }

  function mcCardState(name) {
    return MC.cards[name] || (MC.cards[name] = mcBuild(name));
  }

  function renderMachineFix(root, needs) {
    var count = needs.faults.reduce(function (n, f) { return n + f.count; }, 0);
    var unknown = needs.error ? 'Health is unknown: ' + needs.error + '.' : 'Health is unknown.';
    root.replaceChildren();
    var head = add(root, el('h2'));
    add(head, el('span', null, 'Needs fixing'));
    if (!needs.faults.length) {
      if (!needs.known) {
        add(root, el('p', 'empty', unknown));
      } else {
        var ok = add(root, el('p', 'mc-m-all-ok'));
        add(ok, el('span', 'mc-m-dot ok')).setAttribute('aria-hidden', 'true');
        add(ok, document.createTextNode('Nothing needs fixing.'));
      }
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
        var btn = ghButton(act, 'Turn off ' + f.device, function () {
          if (btn.disabled || !GH.on || !GH.login || f.disable.locked || mcBusy(c)) return;
          mcSend(c, 'enabled', {device: f.device, field: 'enabled', expect: true, value: false});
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
      mcRenderHandoff(box, f);
    });
    if (!needs.known) add(root, el('p', 'empty', unknown));
  }

  function renderMachineDevices(root, dev) {
    var count = dev.cards.length
      ? mcPlural(dev.active_count, 'active device') + ' of ' + dev.cards.length + ' · ' +
        mcPlural(dev.total_slots, 'job slot')
      : '0 devices';
    root.replaceChildren();
    var head = add(root, el('h2'));
    add(head, el('span', null, 'Devices'));
    add(head, el('span', 'count', count));
    if (GH.on) ghAuth(add(root, el('div', 'mc-m-auth')));
    else add(root, el('p', 'mc-m-note', MC.readOnly));
    if (dev.cards.length) renderMachineCards(root, dev.cards);
    else if (!dev.off.length) add(root, el('p', 'empty', 'no devices: machines.yml ' + dev.machines_yml));
    if (!dev.off.length) return;
    var off = add(root, el('details', 'mc-m-trouble mc-m-off'));
    if (MC.offOpen) off.setAttribute('open', '');
    off.addEventListener('toggle', function () { MC.offOpen = off.open; });
    add(off, el('summary', null, 'Turned off (' + dev.off.length + ')'));
    renderMachineCards(off, dev.off);
  }

  function renderMachineCards(root, list) {
    var cards = add(root, el('div', 'mc-m-cards'));
    list.forEach(function (card) {
      var cls = card.reach === 'out of reach' && card.enabled ? 'mc-m-card bad'
        : !card.enabled ? 'mc-m-card is-off' : 'mc-m-card';
      var art = add(cards, el('article', cls));
      art.setAttribute('data-device', card.name);
      var ch = add(art, el('div', 'mc-m-card-head'));
      add(ch, el('h3', null, card.name));
      add(ch, chip(card.status_label, card.status_tone));
      add(ch, chip(card.role, 'muted'));
      add(ch, el('span', 'mc-m-held', card.held));
      var sum = add(art, el('p', 'mc-m-summary ' + card.health_tone));
      add(sum, el('span', 'mc-m-dot ' + card.health_tone)).setAttribute('aria-hidden', 'true');
      add(sum, document.createTextNode(card.health_summary));
      if (card.enabled && card.problems.length) {
        var probs = add(art, el('div', 'mc-m-comps mc-m-problems'));
        card.problems.forEach(function (pair) {
          var item = add(probs, el('span', 'mc-m-prob ' + pair[1]));
          add(item, el('span', 'mc-m-sq')).setAttribute('aria-hidden', 'true');
          add(item, document.createTextNode(pair[0]));
        });
      }
      var c = mcCardState(card.name);
      mcSync(c);
      add(art, c.root);
    });
  }

  var MC_POLL_TONE = {ok: 'ok', late: 'warn', stale: 'bad'};
  var MC_BUDGET_TONE = {ok: 'ok', deferring: 'warn', exhausted: 'bad', rate_limited: 'bad'};
  var MC_STATE_RANK = {down: 0, stale: 1, unknown: 2, up: 3};

  var MC_PLUMBING = [
    function (d) {
      var h = d.poller.health || {state: 'unknown'};
      var cycle = h.last_cycle_age_seconds;
      var text = cycle === null || cycle === undefined ? 'cycle time unknown (live push off)'
        : 'last cycle ' + dur(cycle) + ' ago';
      return {key: 'poll', chip: [h.state, MC_POLL_TONE[h.state] || 'muted'], parts: [[text, null]]};
    },
    function (d) {
      var e = d.poller.errors;
      var parts = [[num(e.last_hour), e.last_hour ? 'bad' : 'ok'], [' in the last hour · ', null],
                   [num(e.last_day), 'num'], [' in 24 h', null]];
      if (e.recent.length) {
        parts.push([' · latest: ' + e.recent[0].error + ' ' + dur(e.recent[0].age_seconds) + ' ago', null]);
      }
      return {key: 'poll errors', chip: null, parts: parts};
    },
    function (d) {
      var b = d.poller.linear_budget;
      if (!b) return {key: 'Linear budget', chip: ['unknown', 'muted'], parts: [['no Linear budget read', null]]};
      var deferrals = b.deferrals_last_hour || 0;
      var hits = (b.exhausted_last_hour || 0) + (b.rate_limited_last_hour || 0);
      return {key: 'Linear budget', chip: [b.state.replace(/_/g, ' '), MC_BUDGET_TONE[b.state] || 'muted'], parts: [
        [num(deferrals), deferrals ? 'warn' : 'ok'],
        [' deferrals in the last hour · ' + num(hits) + ' limit hits · ' + num(b.requests_per_hour) + ' req/h, ' +
         num(b.complexity_per_hour) + ' complexity/h', null]
      ]};
    },
    function (d) {
      var w = d.poller.linear_webhook;
      if (!w) return {key: 'Linear webhook', chip: ['off', 'muted'], parts: [['no listener has run here', null]]};
      var age = w.last_received_age_seconds;
      var received = age === null || age === undefined ? 'never received' : 'last received ' + dur(age) + ' ago';
      if (w.last_event) received += ' (' + w.last_event + ')';
      var chipPair = w.warning ? ['missed', 'bad'] : w.note ? ['quiet', 'muted'] : ['ok', 'ok'];
      var tail = w.warning || 'nothing missed by the last reconcile';
      return {key: 'Linear webhook', chip: chipPair, parts: [[received + ' · ' + tail, null]]};
    },
    function (d) {
      var f = d.feeder;
      if (!f) return {key: 'feeder', chip: ['none', 'muted'], parts: [['no feeder has run here', null]]};
      var failed = (f.items || []).filter(function (x) { return x.state === 'error'; }).length;
      var text = num(f.fed) + ' fed · ' + num(f.eligible) + ' labelled ready · ' + num(f.waiting_capacity) +
        ' waiting for a slot · ' + num(f.waiting_blocked) + ' blocked';
      if (failed) text += ' · ' + num(failed) + ' failed';
      var w = d.poller.linear_webhook;
      if (w) text += ' · dirty queue ' + num(w.dirty);
      return {key: 'feeder', chip: failed ? ['error', 'bad'] : ['ok', 'ok'], parts: [[text, null]]};
    },
    function (d) {
      var h = d.health || {};
      var rows = agedHealth(d).rows.filter(function (c) {
        return (c.component === 'dashboard' || c.component === 'dashboard-push') && c.configured !== false;
      });
      var log = d.poller.log;
      var written = log.present ? 'the log was written ' + dur(log.age_seconds) + ' before this snapshot'
        : 'poller.log is absent';
      var tone = ['unknown', 'muted'], status = 'no dashboard component reported';
      if (h.known && rows.length) {
        var rank = function (s) { return s in MC_STATE_RANK ? MC_STATE_RANK[s] : 2; };
        var worst = rows.map(function (c) { return c.state; }).reduce(function (a, b) { return rank(b) < rank(a) ? b : a; });
        tone = [worst, MC_COMP_TONE[worst] || 'muted'];
        status = rows.every(function (c) { return c.state === 'up'; })
          ? rows.map(function (c) { return c.component; }).join(' and ') + (rows.length === 1 ? ' is' : ' are') + ' up'
          : rows.map(function (c) { return c.component + ' ' + c.state; }).join(', ');
      }
      var parts = [[status + ' · ' + written, null]];
      var script = h.dashboard_http_script || {};
      if (script.status === 'different' && script.warning) parts.push([' · ' + script.warning, 'warn']);
      return {key: 'dashboard', chip: tone, parts: parts};
    }
  ];

  function renderMachinePlumbing(d) {
    var root = panel('mc-plumb', 'Plumbing', 'how tickets get in and out');
    if (!root) return;
    MC_PLUMBING.forEach(function (build) {
      var pipe = build(d);
      var row = add(root, el('div', 'mc-m-kv'));
      add(row, el('span', 'mc-m-k', pipe.key));
      if (pipe.chip) add(row, chip(pipe.chip[0], pipe.chip[1]));
      var v = add(row, el('span', 'mc-m-v'));
      pipe.parts.forEach(function (part) {
        add(v, part[1] === null ? document.createTextNode(part[0]) : el('b', part[1], part[0]));
      });
    });
  }

  function mcLogLines(root, lines) {
    var box = add(root, el('div', 'mc-m-log'));
    lines.forEach(function (row) { add(box, el('div', row[1], row[0])); });
  }

  function renderMachineLog(d) {
    var root = panel('mc-log', 'poller.log', 'newest first, redacted · errors and warnings only');
    if (!root) return;
    var log = d.poller.log;
    var kinds = logKinds(log.tail);
    var lines = log.tail.map(function (line, i) { return [line, kinds[i]]; }).reverse();
    var flagged = lines.filter(function (row) { return row[1] === 'bad' || row[1] === 'warn'; });
    if (!log.present) { add(root, el('p', 'empty', 'poller.log is absent')); return; }
    if (!lines.length) { add(root, el('p', 'empty', 'poller.log is empty')); return; }
    if (flagged.length) mcLogLines(root, flagged);
    else add(root, el('p', 'empty', 'no errors or warnings in the last ' + mcPlural(lines.length, 'line')));
    mcLogLines(details(root, 'mc-log-all', 'Show all ' + mcPlural(lines.length, 'line'), 'mc-m-all'), lines);
  }

  function mcOrchBuild(row) {
    var c = {root: el('div', 'mc-m-kv'), row: row, shown: undefined, reqs: []};
    c.root.setAttribute('data-orch', row.field);
    var label = add(c.root, el('label', 'mc-m-slots', row.label));
    c.input = add(label, el('input', 'mc-m-in'));
    c.input.setAttribute('type', 'number');
    ['min', 'max', 'step'].forEach(function (key) { c.input.setAttribute(key, String(row[key])); });
    c.save = ghButton(c.root, 'Save', function () { mcOrchSave(c); }, 'mc-m-btn');
    c.save.setAttribute('data-field', row.field);
    c.hint = add(c.root, el('span', 'mc-m-hint'));
    c.out = add(c.root, el('span', 'mc-m-out'));
    c.out.setAttribute('role', 'status');
    return c;
  }

  // The value and fingerprint sent are the ones this row last drew.
  function mcOrchSave(c) {
    if (c.save.disabled || !GH.on || !GH.login) return;
    var text = c.input.value.trim(), n = /^[0-9]+$/.test(text) ? Number(text) : null, row = c.row;
    var req = {field: row.field, phase: 'sending', id: null, text: null, row: null};
    c.reqs = [req];
    if (n === null || n < row.min || n > row.max || (n - row.min) % row.step) {
      req.phase = 'error';
      req.text = row.step > 1 ? 'Enter ' + row.min + ' or ' + row.max + '.'
        : 'Enter a whole number between ' + row.min + ' and ' + row.max + '.';
      mcOrchSync(c);
      return;
    }
    mcOrchSync(c);
    ghPost('/api/settings', {target: 'orch', field: row.field, expect: row.value, value: n, config: c.config}, true)
      .then(function (res) {
        if (c.reqs[0] !== req) return;
        if (res.status === 202) {
          req.phase = 'queued';
          req.id = res.data && typeof res.data.id === 'string' ? res.data.id : null;
        } else {
          req.phase = 'error';
          var was = row.value === null ? 'not set' : row.value;
          req.text = res.error === 'changed' && res.data && 'now' in res.data
            ? res.data.now === was ? 'Other settings were edited since this page loaded. Nothing was saved. Try again.'
            : 'Changed elsewhere: this page showed ' + was + ', it is now ' +
              res.data.now + '. Nothing was saved.'
            : res.error === 'bad-value' ? 'That value is not allowed here.' : mcFriendlyError(res.error);
        }
        mcOrchSync(c);
      });
  }

  function mcOrchSync(c) {
    var off = !GH.on || !GH.login || c.reqs.some(mcOutstanding);
    mcDisable(c.input, off);
    mcDisable(c.save, off);
    var req = c.reqs[0] || (c.last ? {phase: 'done', row: c.last} : null);
    var said = req && req.phase === 'queued' ? ['warn', MC.orchQueued]
      : (req && req.row && MC.orchResults[req.row.result]) || mcFormatReq(req);
    c.out.className = said[0] ? 'mc-m-out ' + said[0] : 'mc-m-out';
    c.out.textContent = said[1];
  }

  function renderMachineOrch(d) {
    var root = panel('mc-orch', 'Factory settings');
    if (!root) return;
    var shown = d.orch_settings;
    if (!shown) { add(root, el('p', 'empty', MC.orchAbsent)); return; }
    add(root, el('p', 'mc-m-note', MC.orchNote));
    var results = (d.settings || {}).results || [];
    shown.fields.forEach(function (row) {
      var c = MC.orch[row.field] || (MC.orch[row.field] = mcOrchBuild(row));
      c.row = row;
      c.config = shown.config;
      if (c.shown !== row.value) {
        c.shown = row.value;
        c.input.value = row.value === null ? '' : String(row.value);
        c.input.setAttribute('value', c.input.value);
      }
      c.hint.textContent = row.value === null && row.default !== null ? 'not set, ' + row.default + ' is used' : '';
      c.last = results.filter(function (r) { return r && r.target === 'orch' && r.field === row.field; }).pop() || null;
      if (!GH.login) c.reqs = [];
      mcReconcile(c, d);
      mcOrchSync(c);
      add(root, c.root);
    });
  }

  function renderMachine(d) {
    renderMachineOrch(d);
    renderMachinePlumbing(d);
    renderMachineLog(d);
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
    dev.cards.concat(dev.off).forEach(function (card) {
      var c = mcCardState(card.name);
      c.card = card;
      mcReconcile(c, d);
    });
    if (!GH.login) MC.faultReqs = Object.create(null);
    mcReconcileFaults(d);
    if (fixRoot) renderMachineFix(fixRoot, mcNeeds(d));
    if (devRoot) renderMachineDevices(devRoot, dev);
  }
