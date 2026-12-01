
  // --- machine page (#2458) ----------------------------------------------------

  function mcPlural(n, noun) { return n + ' ' + noun + (n === 1 ? '' : 's'); }

  var MC_FAULTS = {
    down: function (items) {
      var facts = items.filter(function (x) { return x.kind === 'down'; }).map(function (x) {
        return [x.what + ' on ' + x.device, x.reason];
      });
      return facts.length ? {kind: 'down', title: mcPlural(facts.length, 'component') + ' down', facts: facts} : null;
    }
  };

  function mcNeeds(d) {
    var health = d.health || {};
    var items = brokenItems(d);
    var faults = Object.keys(MC_FAULTS).map(function (kind) { return MC_FAULTS[kind](items); })
      .filter(function (f) { return f; });
    return {known: !!health.known, error: health.error || null, faults: faults};
  }

  function renderMachine(d) {
    var root = byId('mc-fix');
    if (!root) return;
    var needs = mcNeeds(d);
    var count = needs.faults.reduce(function (n, f) { return n + f.facts.length; }, 0);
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
      var list = add(box, el('ul', 'mc-m-facts'));
      f.facts.forEach(function (fact) {
        var item = add(list, el('li'));
        add(item, el('span', 'mc-m-what', fact[0]));
        add(item, el('span', 'mc-m-why', fact[1]));
      });
    });
  }
