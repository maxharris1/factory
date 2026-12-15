  var ttDrawn = null;

  function ttAt(parent, cls, x, w) {
    var node = add(parent, el('div', cls));
    node.style.left = x + 'px';
    if (w) node.style.width = w + 'px';
    return node;
  }

  function ttBand(timeline, band) {
    var row = add(timeline, el('div', 'mc-tt-band'));
    row.setAttribute('data-chain', band.chain);
    if (band.finished) row.classList.add('mc-tt-finished');
    row.style.top = band.y + 'px';
    row.style.height = band.h + 'px';
    var label = add(row, el('div', 'mc-tt-label'));
    label.style.width = band.label.w + 'px';
    label.style.height = band.label.h + 'px';
    var name = add(label, el('div', 'mc-tt-name', band.name));
    if (band.more) add(name, el('span', null, ' and ' + band.more + ' more'));
    var stats = add(label, el('div', 'mc-tt-stats'));
    if (band.type) add(stats, el('span', 'mc-tt-type', band.type));
    var bar = add(stats, el('span', 'mc-tt-bar'));
    bar.setAttribute('aria-hidden', 'true');
    Object.keys(band.bar).forEach(function (state) {
      if (band.bar[state]) add(bar, el('i', 'mc-tt-' + state)).style.flexGrow = band.bar[state];
    });
    add(label, el('div', 'mc-tt-count', band.summary));
  }

  function ttRender(d, project) {
    var pane = byId('mc-tt');
    if (!pane) return;
    var tree = d.tree;
    if (tree && project) {
      tree = {days: tree.days, chains: tree.chains.filter(function (chain) {
        return chain.id.startsWith(project + '#');
      })};
    }
    var layout = treeLayout(tree, {back: 0, compact: false, now: d.generated_at_epoch});
    var key = layout.bands.length ? JSON.stringify(layout) : '';
    if (key === ttDrawn && pane.children.length) return;
    ttDrawn = key;
    if (!layout.bands.length) {
      var empty = el('div', 'mc-tt-empty');
      add(empty, el('b', null, 'No chains to show'));
      add(empty, el('span', null, 'When a ticket in this project is labelled ready, its chain appears here. ' +
        'Finished chains leave this view the day after they finish; the Table view keeps them.'));
      pane.replaceChildren(el('div', 'mc-tt-say',
        'Nothing in this project is in progress, waiting or finished in the last day.'), empty);
      return;
    }
    var scroll = el('div', 'mc-tt-scroll');
    var timeline = add(scroll, el('div', 'mc-tt-timeline'));
    timeline.style.width = layout.width + 'px';
    timeline.style.height = layout.height + 'px';
    layout.bands.forEach(function (band) { ttBand(timeline, band); });
    ttAt(timeline, 'mc-tt-now', layout.now.x, layout.now.w);
    layout.dividers.forEach(function (x) { ttAt(timeline, 'mc-tt-divider', x); });
    layout.columns.forEach(function (col) {
      var head = ttAt(timeline, 'mc-tt-head', col.x, col.w);
      head.setAttribute('data-col', col.key);
      add(head, el('b', null, col.label));
      if (col.sub) add(head, el('span', null, col.sub));
    });
    var chains = add(timeline, el('div', 'mc-tt-chains'));
    add(chains, el('b', null, 'CHAINS OF TICKETS'));
    chains.style.width = layout.bands[0].label.w + 'px';
    pane.replaceChildren(el('div', 'mc-tt-say',
      'Now and what is ahead. The past is folded into a pile at the start of each chain.'), scroll);
  }
