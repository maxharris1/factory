  var ttDrawn = null;
  var ttTiles = new Map();
  var ttBack = 0;
  var ttLast = null;
  var ttScroll = null;
  var ttNeedScroll = true;
  var ttBound = null;
  var TT_PHONE = window.matchMedia ? window.matchMedia('(max-width:699.98px)') : null;
  var TT_LOOK = {done: ['decay', '#9ece6a'], progress: ['field', '#7aa2f7'], 'needs-you': ['static', '#ff9e64'],
    waiting: ['static', '#6b7399']};
  var TT_LEGEND = [
    ['done', 'the path already done'],
    ['flow', 'waiting for work in progress'],
    ['wait', 'waiting for something that is also waiting'],
    ['leftover', 'fixes a review left behind'],
  ];

  function ttAt(parent, cls, x, w) {
    var node = add(parent, el('div', cls));
    node.style.left = x + 'px';
    if (w) node.style.width = w + 'px';
    return node;
  }

  function ttBar(parent, band) {
    var bar = add(parent, el('span', 'mc-tt-bar'));
    bar.setAttribute('aria-hidden', 'true');
    Object.keys(band.bar).forEach(function (state) {
      if (band.bar[state]) add(bar, el('i', 'mc-tt-' + state)).style.flexGrow = band.bar[state];
    });
  }

  function ttBand(timeline, band, compact) {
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
    if (band.type && !compact) add(stats, el('span', 'mc-tt-type', band.type));
    ttBar(stats, band);
    add(compact ? stats : label, el('div', 'mc-tt-count', band.summary));
  }

  function ttPlace(node, box) {
    node.style.left = box.x + 'px';
    node.style.top = box.y + 'px';
    node.style.width = box.w + 'px';
    node.style.height = box.h + 'px';
    return node;
  }

  function ttTile(tile) {
    var look = TT_LOOK[tile.state];
    var node = el('a', 'mc-tt-tile');
    node.setAttribute('href', 'ticket.html#t=' + encodeURIComponent(tile.address));
    node.setAttribute('data-ticket', tile.key);
    node.setAttribute('data-state', tile.state);
    if (look) {
      add(node, PX.strip(tile.key, {effect: look[0], tint: look[1], still: tile.state !== 'progress', cell: 4,
        height: 12}));
    }
    var text = add(node, el('span', 'mc-tt-text'));
    var row = add(text, el('span', 'mc-tt-row'));
    var chip = tile.leftover ? 'leftover' : tile.type;
    if (chip) add(row, el('span', 'mc-tt-chip', chip));
    add(row, el('b', 'mc-tt-id', tile.label));
    add(text, el('span', 'mc-tt-title', tile.title));
    return node;
  }

  function ttPile(pile) {
    var node = el('button', 'mc-tt-pile');
    node.setAttribute('type', 'button');
    node.setAttribute('data-chain', pile.chain);
    add(node, PX.strip('pile-' + pile.chain, {effect: 'decay', tint: '#9ece6a', still: true, cell: 4, height: 12}));
    var text = add(node, el('span', 'mc-tt-text'));
    var row = add(text, el('span', 'mc-tt-row'));
    add(row, el('b', 'mc-tt-n', String(pile.count)));
    add(row, el('span', 'mc-tt-words', pile.words));
    if (pile.hint) add(text, el('span', 'mc-tt-hint', pile.hint));
    return node;
  }

  function ttLine(line) {
    var node = el('i', 'mc-tt-line');
    node.setAttribute('data-kind', line.kind);
    node.setAttribute('aria-hidden', 'true');
    if (line.h > line.w) node.classList.add('mc-tt-v');
    if (line.up) node.classList.add('mc-tt-up');
    return ttPlace(node, line);
  }

  function ttMark(cls, point, kind) {
    var node = el('i', cls);
    node.setAttribute('data-kind', kind);
    node.setAttribute('aria-hidden', 'true');
    node.style.left = point.x + 'px';
    node.style.top = point.y + 'px';
    return node;
  }

  function ttLegend() {
    var legend = el('div', 'mc-tt-legend');
    add(legend, el('span', null, 'A tile is a ticket. The strip on top is green when it is done, ' +
      'moving while it is in progress and grey while it waits.'));
    TT_LEGEND.forEach(function (entry) {
      var item = add(legend, el('span', 'mc-tt-legend-item'));
      var sample = add(item, el('i', 'mc-tt-sample'));
      sample.setAttribute('data-kind', entry[0]);
      sample.setAttribute('aria-hidden', 'true');
      add(item, document.createTextNode(entry[1]));
    });
    return legend;
  }

  function ttSentence(layout, days) {
    if (!layout.back) {
      return 'Now and what is ahead. The past is folded into a pile at the start of each chain.';
    }
    var oldest = layout.columns.find(function (col) { return col.kind === 'day'; });
    var day = oldest ? oldest.label.replace(/\s*·\s*today$/, '') : '';
    if (layout.back >= days) {
      return 'All the way back to ' + day + ', where the oldest chain began. Scroll sideways.';
    }
    return 'Back to ' + day + '. Scroll sideways.';
  }

  function ttControl(action, label) {
    var btn = el('button', 'mc-tt-btn', label);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-tt-back', action);
    return btn;
  }

  function ttTop(layout, days) {
    var top = el('div', 'mc-tt-top');
    add(top, el('span', 'mc-tt-say', ttSentence(layout, days)));
    if (layout.back < days) {
      add(top, ttControl('more', '\u25c2 One more day back'));
      add(top, ttControl('all', '\u25c2\u25c2 All the way back'));
    }
    if (layout.back > 0) add(top, ttControl('fold', 'Fold the past \u25b8'));
    return top;
  }

  function ttOnClick(ev) {
    if (!ttLast || !ev.target || !ev.target.closest) return;
    var btn = ev.target.closest('button');
    if (!btn) return;
    var action = btn.getAttribute('data-tt-back');
    if (!action && btn.classList.contains('mc-tt-pile')) action = 'more';
    if (!action) return;
    var days = (ttLast.d.tree && ttLast.d.tree.days) || 0;
    var next = action === 'fold' ? 0 : action === 'all' ? days : Math.min(days, ttBack + 1);
    if (next === ttBack) return;
    ttBack = next;
    ttNeedScroll = true;
    ttRender(ttLast.d, ttLast.project);
  }

  function ttRender(d, project) {
    var pane = byId('mc-tt');
    if (!pane) return;
    if (ttBound !== pane) {
      ttBound = pane;
      pane.addEventListener('click', ttOnClick);
    }
    ttLast = {d: d, project: project};
    var tree = d.tree;
    if (tree && project) {
      tree = {days: tree.days, chains: tree.chains.filter(function (chain) {
        return chain.id.startsWith(project + '#');
      })};
    }
    var days = (tree && tree.days) || 0;
    var compact = !!(TT_PHONE && TT_PHONE.matches);
    var layout = treeLayout(tree, {back: ttBack, compact: compact, now: d.generated_at_epoch});
    var key = layout.bands.length ? days + ':' + JSON.stringify(layout) : '';
    if (key === ttDrawn && pane.children.length) return;
    var prevScroll = ttScroll ? ttScroll.scrollLeft : null;
    ttDrawn = key;
    if (!layout.bands.length) {
      ttTiles = new Map();
      ttScroll = null;
      ttNeedScroll = true;
      var empty = el('div', 'mc-tt-empty');
      add(empty, el('b', null, 'No chains to show'));
      add(empty, el('span', null, 'When a ticket in this project is labelled ready, its chain appears here. ' +
        'Finished chains leave this view the day after they finish; the Table view keeps them.'));
      pane.replaceChildren(el('div', 'mc-tt-say',
        'Nothing in this project is in progress, waiting or finished in the last day.'), empty);
      return;
    }
    ttBack = layout.back;
    var scroll = el('div', compact ? 'mc-tt-scroll mc-tt-compact' : 'mc-tt-scroll');
    var timeline = add(scroll, el('div', 'mc-tt-timeline'));
    timeline.style.width = layout.width + 'px';
    timeline.style.height = layout.height + 'px';
    layout.bands.forEach(function (band) { ttBand(timeline, band, compact); });
    ttAt(timeline, 'mc-tt-now', layout.now.x, layout.now.w);
    layout.dividers.forEach(function (x) { ttAt(timeline, 'mc-tt-divider', x); });
    layout.columns.forEach(function (col) {
      var head = ttAt(timeline, 'mc-tt-head', col.x, col.w);
      head.setAttribute('data-col', col.key);
      var inner = add(head, el('div', 'mc-tt-head-inner'));
      add(inner, el('b', null, col.label));
      if (col.sub) add(inner, el('span', null, col.sub));
    });
    if (!compact) {
      var chains = add(timeline, el('div', 'mc-tt-chains'));
      add(chains, el('b', null, 'CHAINS OF TICKETS'));
      chains.style.width = layout.bands[0].label.w + 'px';
    }
    layout.lines.forEach(function (line) { add(timeline, ttLine(line)); });
    layout.arrows.forEach(function (arrow) { add(timeline, ttMark('mc-tt-arrow', arrow, arrow.kind)); });
    layout.caps.forEach(function (cap) { add(timeline, ttMark('mc-tt-cap', cap, cap.kind || 'done')); });
    var pilesByChain = Object.create(null);
    layout.piles.forEach(function (pile) { pilesByChain[pile.chain] = pile; });
    var tilesByChain = Object.create(null);
    layout.tiles.forEach(function (tile) {
      (tilesByChain[tile.chain] = tilesByChain[tile.chain] || []).push(tile);
    });
    var tiles = new Map();
    layout.bands.forEach(function (band) {
      var pile = pilesByChain[band.chain];
      if (pile) add(timeline, ttPlace(ttPile(pile), pile));
      (tilesByChain[band.chain] || []).slice().sort(function (a, b) {
        return a.x - b.x || a.y - b.y;
      }).forEach(function (tile) {
        var look = JSON.stringify([tile.state, tile.type, tile.leftover, tile.label, tile.title, tile.address]);
        var kept = ttTiles.get(tile.key);
        var node = kept && kept.look === look ? kept.node : ttTile(tile);
        tiles.set(tile.key, {look: look, node: node});
        add(timeline, ttPlace(node, tile));
      });
    });
    ttTiles = tiles;
    pane.replaceChildren(ttTop(layout, days), ttLegend(), scroll);
    scroll.scrollLeft = ttNeedScroll || prevScroll == null ? layout.scrollTo : prevScroll;
    ttNeedScroll = false;
    ttScroll = scroll;
    PX.bind();
  }

  if (TT_PHONE) {
    TT_PHONE.addEventListener('change', function () {
      if (!ttLast) return;
      ttNeedScroll = true;
      ttRender(ttLast.d, ttLast.project);
    });
  }
