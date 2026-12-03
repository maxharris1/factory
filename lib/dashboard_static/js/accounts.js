  var MCA = __MC_ACCOUNTS__;

  function renderMcAccounts(d) {
    panel('mc-accounts', 'Accounts', mcPlural((d.accounts || []).length, 'account') + ' · ' + MCA.note);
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
