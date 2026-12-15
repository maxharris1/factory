  function treeColumns(tree, opts) {
    var compact = !!opts.compact;
    var CW = compact ? 208 : 236, GX = compact ? 28 : 40, PX = CW + GX, X0 = compact ? 12 : 246;
    var days = tree ? tree.days : 0;
    var back = opts.back === 'all' ? days : Math.max(0, Math.min(Number(opts.back) || 0, days));
    var DONE = 'done', NOW = {progress: 1, 'needs-you': 1};

    var dayFmt = new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', year: 'numeric', month: 'numeric', day: 'numeric'});
    var ETDAY = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', weekday: 'short', month: 'short', day: 'numeric'});
    var today = {};
    dayFmt.formatToParts(new Date(opts.now * 1000)).forEach(function (p) { today[p.type] = Number(p.value); });
    function dayName(ago) {
      return ETDAY.format(new Date(Date.UTC(today.year, today.month - 1, today.day - ago, 12)));
    }
    function shownDay(n) { return n.state === DONE && n.done_days_ago != null && n.done_days_ago < back; }
    function lastDone(ch) {
      return ch.tickets.reduce(function (m, n) { return n.state === DONE && n.done_days_ago < m ? n.done_days_ago : m; }, Infinity);
    }
    function finished(ch) { return ch.tickets.every(function (n) { return n.state === DONE; }); }

    var src = ((tree && tree.chains) || []).filter(function (ch) {
      return !finished(ch) || lastDone(ch) < Math.max(back, 1);
    });
    if (!src.length) return {back: back, width: 0, scrollTo: 0, columns: [], now: null, dividers: [], chains: []};

    var maxSub = {}, perDay = {}, depthMax = 1, anyEarlier = false, anyLast = false;
    var plans = src.map(function (ch) {
      var by = {}, waitedOn = {}, depth = {}, sub = {}, zone = {}, piled = [];
      ch.tickets.forEach(function (n) { by[n.key] = n; });
      ch.tickets.forEach(function (n) {
        if (n.state !== DONE) n.depends_on.forEach(function (d) { waitedOn[d] = true; });
      });
      function deps(n) { return n.depends_on.filter(function (d) { return by[d]; }).map(function (d) { return by[d]; }); }
      function dep(n) {
        if (n.state === DONE || NOW[n.state]) return 0;
        if (depth[n.key] == null) {
          depth[n.key] = 1;
          depth[n.key] = 1 + deps(n).reduce(function (m, d) { return Math.max(m, dep(d)); }, 0);
        }
        return depth[n.key];
      }
      function sb(n) {
        if (sub[n.key] == null) {
          sub[n.key] = 0;
          sub[n.key] = 1 + deps(n).reduce(function (m, d) {
            return shownDay(d) && d.done_days_ago === n.done_days_ago ? Math.max(m, sb(d)) : m;
          }, -1);
        }
        return sub[n.key];
      }
      ch.tickets.forEach(function (n) {
        if (NOW[n.state]) zone[n.key] = {col: 'now', sub: 0};
        else if (n.state !== DONE) {
          depthMax = Math.max(depthMax, dep(n));
          zone[n.key] = {col: 'ahead-' + dep(n), sub: 0};
        } else if (shownDay(n)) {
          var d = n.done_days_ago;
          zone[n.key] = {col: 'day-' + d, sub: sb(n)};
          maxSub[d] = Math.max(maxSub[d] || 0, sb(n));
          perDay[d] = (perDay[d] || 0) + 1;
        } else if (back === 0 && waitedOn[n.key]) {
          zone[n.key] = {col: 'last-done', sub: 0};
          anyLast = true;
        } else piled.push(n);
      });
      if (piled.length || ch.older_done) anyEarlier = true;
      return {ch: ch, zone: zone, piled: piled};
    });

    var columns = [], dividers = [], right = X0;
    function add(key, kind, span, label, sub) {
      var x = right;
      columns.push({key: key, kind: kind, x: x, w: span * PX - GX, label: label, sub: sub});
      right += span * PX;
      return x;
    }
    if (anyEarlier) add('earlier', 'earlier', 1, 'Earlier', 'folded away');
    if (anyLast) add('last-done', 'last-done', 1, 'Last done', 'what came right before');
    for (var d = back - 1; d >= 0; d--) {
      dividers.push(add('day-' + d, 'day', (maxSub[d] || 0) + 1, dayName(d) + (d === 0 ? ' · today' : ''), (perDay[d] || 0) + ' done') - GX / 2);
    }
    var nowX = add('now', 'now', 1, 'Now', 'in progress');
    for (var k = 1; k <= depthMax; k++) {
      add('ahead-' + k, 'ahead', 1, k === 1 ? 'Next in line' : ordinal(k) + ' in line', k === 2 ? 'waiting on two in a row' : k === 1 ? 'waiting on one thing' : '');
    }
    var width = right - GX + 24;
    var scrollTo = Math.max(0, compact ? nowX - 76 : nowX - X0 - PX * (back > 0 ? 2 : 4));

    var chains = plans.map(function (P) {
      var ch = P.ch, c = {done: ch.older_done, progress: 0, needsYou: 0, waiting: 0, notStarted: 0};
      var tickets = ch.older_done, ticketsDone = ch.older_done, progress = 0, leftoverProgress = 0;
      var KEY = {done: 'done', progress: 'progress', 'needs-you': 'needsYou', waiting: 'waiting', 'not-started': 'notStarted'};
      ch.tickets.forEach(function (n) {
        if (n.leftover && n.state === DONE) return;
        c[KEY[n.state]]++;
        if (n.leftover) { if (n.state === 'progress') leftoverProgress++; return; }
        tickets++;
        if (n.state === DONE) ticketsDone++;
        if (n.state === 'progress') progress++;
      });
      var done = finished(ch), solo = tickets === 1 && ticketsDone === 0;
      var bits = [ticketsDone === tickets ? (tickets === 1 ? '1 ticket done' : 'All ' + tickets + ' done') :
        ticketsDone ? ticketsDone + ' of ' + tickets + ' done' :
          solo ? (progress ? '1 ticket in progress' : '1 ticket') : tickets + ' tickets'];
      if (progress && !solo) bits.push(progress + ' in progress');
      if (c.needsYou) bits.push(c.needsYou + (c.needsYou === 1 ? ' needs you' : ' need you'));
      if (c.waiting) bits.push(c.waiting + ' waiting');
      if (leftoverProgress) bits.push(plural(leftoverProgress, 'leftover') + ' in progress');
      if (c.notStarted) bits.push(plural(c.notStarted, 'leftover') + ' not started');

      var hidden = P.piled.length + ch.older_done;
      var hiddenTickets = hidden - P.piled.filter(function (n) { return n.leftover; }).length;
      var count = hiddenTickets || hidden;
      var pile = hidden ? {
        count: count,
        words: (hiddenTickets ? 'ticket' : 'leftover') + (count === 1 ? '' : 's') + ' done',
        hint: back < days ? 'Show one more day back' : null
      } : null;

      return {
        chain: ch.id, finished: done, name: ch.name, more: ch.more, type: ch.type,
        summary: bits.join(' · ') + (done ? ' · finished ' + dayName(lastDone(ch)) : ''),
        bar: c,
        tickets: ch.tickets.filter(function (n) { return P.zone[n.key]; }).map(function (n) {
          return {key: n.key, col: P.zone[n.key].col, sub: P.zone[n.key].sub};
        }),
        pile: pile
      };
    });

    return {back: back, width: width, scrollTo: scrollTo, columns: columns, now: {x: nowX - GX / 2, w: PX}, dividers: dividers, chains: chains};

    function plural(n, word) { return n + ' ' + word + (n === 1 ? '' : 's'); }
    function ordinal(n) {
      var tens = n % 100, ones = n % 10;
      return n + (tens > 10 && tens < 14 ? 'th' : ones === 1 ? 'st' : ones === 2 ? 'nd' : ones === 3 ? 'rd' : 'th');
    }
  }

  function treeLayout(tree, opts) {
    var compact = !!opts.compact;
    var CW = compact ? 208 : 236, GX = compact ? 28 : 40, PX = CW + GX, X0 = compact ? 12 : 246;
    var NH = 88, PY = 100, HEAD = 50, PAD = 14, CAP = compact ? 62 : 0, MIN = compact ? 0 : 132;
    var NOW = {progress: 1, 'needs-you': 1};
    var cols = treeColumns(tree, opts);
    var out = Object.assign({}, cols, {height: 0, bands: [], tiles: [], piles: [], lines: [], arrows: [], caps: []});
    if (!cols.chains.length) return out;

    var colX = {};
    cols.columns.forEach(function (c) { colX[c.key] = c.x; });
    var source = {};
    tree.chains.forEach(function (ch) { source[ch.id] = ch; });

    function num(key) { return Number(key.slice(key.lastIndexOf('#') + 1)) || 0; }
    function run(x1, y1, w, h, kind, up) { out.lines.push({kind: kind, x: x1, y: y1, w: w, h: h, up: up}); }
    function line(x1, y1, x2, y2, kind) {
      var head = kind === 'flow' || kind === 'wait', end = head ? x2 - 8 : x2, xm = x2 - GX / 2;
      if (y1 === y2) run(x1, y1 - 1, end - x1, 2, kind, false);
      else {
        run(x1, y1 - 1, xm - x1, 2, kind, false);
        run(xm - 1, Math.min(y1, y2), 2, Math.abs(y2 - y1), kind, y2 < y1);
        run(xm, y2 - 1, end - xm, 2, kind, false);
      }
      if (head) out.arrows.push({kind: kind, x: end, y: y2 - 5});
    }
    function kindOf(from, to) {
      if (to.leftover) return 'leftover';
      if (!from || from.state === 'done') return 'done';
      return NOW[from.state] ? 'flow' : 'wait';
    }

    function place(order, pile) {
      function pass() {
        var byCol = {};
        order.forEach(function (o) { (byCol[o.ci] = byCol[o.ci] || []).push(o); });
        Object.keys(byCol).map(Number).sort(function (a, b) { return a - b; }).forEach(function (ci) {
          var col = byCol[ci], top = 0;
          col.forEach(function (o) {
            var ds = o.deps.filter(function (x) { return x.ci < ci && x.pos != null; });
            var open = ds.filter(function (x) { return x.n.state !== 'done'; });
            if (open.length && !o.n.leftover) ds = open;
            if (o.want != null && !ds.length) o.des = o.want;
            else if (ds.length) o.des = ds.reduce(function (s, x) { return s + x.pos; }, 0) / ds.length;
            else o.des = top++;
          });
          var prev = -1;
          col.sort(function (a, b) {
            return Math.round(a.des) - Math.round(b.des) || a.n.leftover - b.n.leftover || a.des - b.des || a.num - b.num;
          }).forEach(function (o) { o.pos = Math.max(Math.round(o.des), prev + 1); prev = o.pos; });
        });
      }
      pass();
      order.forEach(function (o) {
        var kids = order.filter(function (x) { return x.ci > o.ci && !x.n.leftover && x.deps.indexOf(o) >= 0; });
        var left = o.deps.some(function (x) { return x.ci < o.ci; });
        if (o.n.state !== 'progress' && !left && kids.length) {
          o.want = kids.reduce(function (s, x) { return s + x.pos; }, 0) / kids.length;
        }
      });
      order.forEach(function (o) { o.pos = null; });
      pass();
      var mn = Infinity, mx = 0;
      order.forEach(function (o) { mn = Math.min(mn, o.pos); });
      if (pile) {
        var joined = order.filter(function (o) { return o.viaPile; });
        pile.pos = joined.length ? Math.round(joined.reduce(function (s, o) { return s + o.pos; }, 0) / joined.length) : mn === Infinity ? 0 : mn;
        mn = Math.min(mn, pile.pos);
      }
      order.concat(pile ? [pile] : []).forEach(function (o) { o.pos -= mn; mx = Math.max(mx, o.pos); });
      return mx + 1;
    }

    var y = HEAD;
    cols.chains.forEach(function (C) {
      var by = {}, objs = {};
      source[C.chain].tickets.forEach(function (n) { by[n.key] = n; });
      var order = C.tickets.map(function (t) {
        var x = colX[t.col] + t.sub * PX;
        return objs[t.key] = {n: by[t.key], x: x, ci: (x - X0) / PX, num: num(t.key)};
      }).sort(function (a, b) { return a.ci - b.ci || a.num - b.num; });
      order.forEach(function (o) {
        o.deps = o.n.depends_on.map(function (d) { return objs[d]; }).filter(Boolean);
        o.viaPile = o.n.depends_on.some(function (d) { return by[d] && !objs[d]; });
      });
      var pile = C.pile ? {} : null;
      var rows = place(order, pile);
      var top = y + CAP + PAD, h = CAP + Math.max(MIN, PAD * 2 + rows * PY - (PY - NH));
      function at(o) { return top + o.pos * PY; }

      var last = null;
      order.forEach(function (o) {
        var n = o.n, ty = at(o);
        if (!last || o.x > last.x || (o.x === last.x && ty < last.y)) last = {x: o.x, y: ty};
        o.deps.forEach(function (d) {
          if (d.ci < o.ci) line(d.x + CW, at(d) + NH / 2, o.x, ty + NH / 2, kindOf(d.n, n));
        });
        if (o.viaPile && pile) line(colX.earlier + CW, at(pile) + NH / 2, o.x, ty + NH / 2, kindOf(null, n));
        out.tiles.push({key: n.key, chain: C.chain, x: o.x, y: ty, w: CW, h: NH, state: n.state, type: n.type,
          leftover: n.leftover, label: n.label, title: n.title, address: n.address});
      });
      if (pile) {
        out.piles.push({chain: C.chain, x: colX.earlier, y: at(pile), w: CW, h: NH,
          count: C.pile.count, words: C.pile.words, hint: C.pile.hint});
      }
      if (C.finished && cols.back === tree.days && last) {
        run(last.x + CW, last.y + NH / 2 - 1, 16, 2, 'done', false);
        out.caps.push({x: last.x + CW + 16, y: last.y + NH / 2 - 5});
      }
      out.bands.push({chain: C.chain, y: y, h: h, finished: C.finished, name: C.name, more: C.more, type: C.type,
        summary: C.summary, bar: C.bar, label: compact ? {w: 342, h: CAP} : {w: 226, h: h}});
      y += h + 10;
    });
    out.height = y - 10 + 12;
    return out;
  }
