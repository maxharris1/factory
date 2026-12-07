
  function renderLog(d) {
    var log = d.poller.log;
    var root = panel('log', 'poller.log', log.present ? 'written ' + dur(log.age_seconds) + ' before the snapshot' : 'absent');
    if (!root) return;
    add(root, el('p', 'sys-note', 'last ' + log.tail.length + ' lines, newest first, redacted'));
    var box = add(root, el('div', 'sys-log'));
    var kinds = logKinds(log.tail);
    log.tail.map(function (line, i) { return [line, kinds[i]]; }).reverse()
      .forEach(function (row) { add(box, el('div', row[1], row[0])); });
  }

  function renderRules(d) {
    var root = panel('rules', 'Rules and limits', 'read-only');
    if (!root) return;
    var rules = d.rules || [];
    if (!rules.length) add(root, el('p', 'empty', 'rules unavailable'));
    else {
      var ul = add(root, el('ul', 'sys-rules'));
      rules.forEach(function (r) {
        var li = add(ul, el('li'));
        add(li, el('span', 'key', r.key));
        add(li, el('span', 'text', r.text));
      });
    }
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
