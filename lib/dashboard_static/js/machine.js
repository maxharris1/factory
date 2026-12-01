
  // --- machine page (#2458) ----------------------------------------------------

  function mcPlural(n, noun) { return n + ' ' + noun + (n === 1 ? '' : 's'); }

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
      var intervals = {};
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
        return {kind: 'unreachable', title: x.name + ' cannot be reached', facts: facts, chips: chips, count: 1};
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

  function renderMachine(d) {
    var root = byId('mc-fix');
    if (!root) return;
    var needs = mcNeeds(d);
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
    });
  }
