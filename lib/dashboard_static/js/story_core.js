
  var DETAIL = {verbs: __VERBS__, hb: __HB__, order: {normal: 0, human: 1, stop: 2},
                first: 'ticket arrives', stop: '#f7768e', hop: '#c0caf5', who: ['script', 'claude', 'codex', 'cursor', 'grok'],
                trackers: __TRACKERS__,
                kinds: __KINDS__, liveKinds: __LIVEKINDS__, recordFlags: __RECORDFLAGS__, rowFromTicket: __ROWFROMTICKET__,
                panels: __PANELS__, endTint: __ENDTINT__, how: __HOW__,
                endPhases: __ENDPHASES__,
                phone: __PHONE__, journeySub: __JOURNEYSUB__, journeyTap: __JOURNEYTAP__,
                exposure: __EXPOSURE__};
  var SEL = {};
  var journeys = [];
  var reducedMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  var phoneQuery = window.matchMedia ? window.matchMedia(DETAIL.phone) : null;
  var journeyResize = typeof ResizeObserver === 'function' ? new ResizeObserver(fitJourneys) : null;
  if (phoneQuery && phoneQuery.addEventListener) phoneQuery.addEventListener('change', fitJourneys);
