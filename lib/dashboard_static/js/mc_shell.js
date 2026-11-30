
  function renderMcInbox(d) {
    var badge = byId('mc-inbox-n');
    if (!badge) return;
    var count = ckInboxTickets(d).length;
    badge.textContent = String(count);
    badge.hidden = !count;
    byId('mc-inbox-say').textContent = count ? ', ' + count + ' waiting on you' : '';
  }
