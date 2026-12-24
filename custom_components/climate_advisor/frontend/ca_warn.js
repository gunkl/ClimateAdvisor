/* Issue #1928 / #1930: the one warning look, and the hover tooltips that go with it, shared by the dashboard (ND.warnIcon
   and ND.warnMark delegate here) and the Rooms view (ca_rooms_view.js), which also runs inside a Home Assistant
   dashboard card's shadow root. Depends only on window.CAI18N.

   CAWarn.icon(text)   a small warning triangle in a real button; its text shows on hover, focus or tap
   CAWarn.info(text)   the same behaviour with an "i" (more information, not a problem)
   CAWarn.tip(html, label, text)  any trigger (e.g. the Steering pill) with the same tooltip; `html` is trusted markup
   CAWarn.mark()       the decorative triangle that starts an action banner (no button, hidden from assistive tech)
   CAWarn.css          the rules above as a string, for a shadow root that does not see the page's stylesheet
   CAWarn.follow(root) makes hover and focus work inside that shadow root

   The tooltip floats above the page (position: fixed, placed from the trigger's box, kept 8px inside the viewport,
   above the trigger when there is no room below, following scroll and resize), so showing it never changes the size of
   its section or adds a scroll bar. Escape or a tap elsewhere closes it; one is open at a time. Never add a new
   warning box (tests/test_warning_triangle_1928.py). */
(function () {
  'use strict';
  var root = typeof window !== 'undefined' ? window : this;
  var WARN_SVG = '<svg class="wi-svg" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">' +
    '<path d="M8 1.6 15 14.2H1Z" stroke-width="1.4" stroke-linejoin="round" style="fill:var(--wi-bg,var(--warnbg,#fff4e5));stroke:var(--wi-c,var(--warn,#8a4600))"/>' +
    '<path d="M8 6v4" stroke-width="1.6" stroke-linecap="round" style="fill:none;stroke:var(--wi-c,var(--warn,#8a4600))"/>' +
    '<circle cx="8" cy="12.1" r="0.95" style="fill:var(--wi-c,var(--warn,#8a4600))"/></svg>';
  var INFO_SVG = '<svg class="wi-svg" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">' +
    '<circle cx="8" cy="8" r="6.6" fill="none" stroke="currentColor" stroke-width="1.4"/>' +
    '<rect x="7.3" y="7" width="1.4" height="4.6" rx=".6" fill="currentColor"/><circle cx="8" cy="4.9" r=".9" fill="currentColor"/></svg>';
  var seq = 0, open = null, bound = false;

  function I() { return root.CAI18N; }
  function esc(s) { return I().esc(s == null ? '' : String(s)); }
  function wrap(kind, label, inner, text) {
    bind();
    var id = 'wi-tip-' + (++seq);
    return '<span class="wi' + kind + '"><button type="button" class="wi-btn" aria-label="' + esc(label) +
      '" aria-describedby="' + id + '">' + inner + '</button><span class="wi-tip" role="tooltip" id="' + id + '" hidden>' +
      esc(text) + '</span></span>';
  }

  var CAWarn = root.CAWarn = {
    svg: WARN_SVG,
    icon: function (text) { return wrap('', I().t('dashboard.core.warning'), WARN_SVG, text); },
    info: function (text) { return wrap(' wi-info', I().t('dashboard.core.more_info'), INFO_SVG, text); },
    tip: function (triggerHtml, label, text) { return wrap(' wi-tipw', label, triggerHtml, text); },
    mark: function () { return '<span class="wi-mark" aria-hidden="true">' + WARN_SVG + '</span>'; },
    css: '.wi{display:inline-flex;vertical-align:middle}' +
      '.wi-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;margin:-2px 0;padding:0;border:0;border-radius:4px;background:transparent;cursor:pointer;color:inherit;font:inherit}' +
      '.wi-btn::after{content:"";position:absolute;inset:-12px}' +
      '.wi-btn:focus-visible{outline:2px solid var(--warn,#8a4600);outline-offset:1px}' +
      '.wi-svg{display:block;width:16px;height:16px}' +
      '.wi-info .wi-btn{color:var(--muted,var(--secondary-text-color,#6b6a66))}' +
      '.wi-info .wi-btn:focus-visible,.wi-tipw .wi-btn:focus-visible{outline-color:var(--s1,#1a64ba)}' +
      '.wi-tipw .wi-btn{width:auto;height:auto;margin:0;border-radius:99px}' +
      '.wi-tipw .wi-btn::after{inset:-8px -2px}' +
      '.wi-tip{position:fixed;z-index:60;max-width:min(280px,calc(100vw - 16px));padding:8px 10px;border-radius:8px;' +
      'background:var(--panel,var(--card-background-color,#fff));color:var(--ink,var(--primary-text-color,#0b0b0b));' +
      'border:1px solid var(--warn,#8a4600);box-shadow:0 4px 14px rgba(0,0,0,.18);font-size:13px;font-weight:400;' +
      'line-height:1.45;text-align:start;white-space:pre-line;overflow-wrap:anywhere}' +
      '.wi-info .wi-tip,.wi-tipw .wi-tip{border-color:var(--rule,var(--divider-color,#e4e3df))}' +
      '.wi-tip[hidden]{display:none}' +
      '.wi-mark{display:inline-flex;flex:none;align-self:flex-start;margin-block-start:1px}',
    // tooltips in a card: call once with its shadow root
    follow: function (node) { if (typeof ShadowRoot !== 'undefined' && node instanceof ShadowRoot) follow(node); },
    // for tests and the page: place / close the open tooltip
    place: function (w) { place(w || open); },
    hide: function () { if (open) hide(open); }
  };

  function place(w) {
    if (!w) return;
    var btn = w.querySelector('.wi-btn'), tip = w.querySelector('.wi-tip');
    if (!btn || !tip || tip.hidden) return;
    var doc = document.documentElement, vw = doc.clientWidth || root.innerWidth, vh = root.innerHeight;
    tip.style.maxWidth = Math.max(120, Math.min(280, vw - 16)) + 'px';
    // measure at the viewport's corner, so its width is not squeezed by where the trigger sits
    tip.style.insetBlockStart = '0px';
    tip.style.insetInlineStart = '0px';
    var r = btn.getBoundingClientRect(), wd = tip.offsetWidth, h = tip.offsetHeight;
    var x = Math.min(Math.max(8, r.left + r.width / 2 - wd / 2), Math.max(8, vw - wd - 8));
    var y = r.bottom + 6;
    if (y + h > vh - 8 && r.top - h - 6 >= 8) y = r.top - h - 6;
    var rtl = (root.getComputedStyle ? root.getComputedStyle(tip).direction : '') === 'rtl';
    tip.style.insetBlockStart = y + 'px';
    tip.style.insetInlineStart = (rtl ? vw - x - wd : x) + 'px'; // fixed: measured from the viewport's start edge
  }
  function show(w, pinned) {
    if (open && open !== w) hide(open);
    var tip = w.querySelector('.wi-tip');
    if (!tip) return;
    tip.hidden = false;
    w.classList.add('open');
    if (pinned) w.classList.add('pinned');
    open = w;
    place(w);
  }
  function hide(w) {
    var tip = w && w.querySelector('.wi-tip');
    if (tip) tip.hidden = true;
    if (w) w.classList.remove('open', 'pinned');
    if (open === w) open = null;
  }
  // the .wi a pointer or focus event is on; composedPath() reaches inside a card's shadow root
  function wiOf(e) {
    var path = e.composedPath ? e.composedPath() : [e.target];
    for (var i = 0; i < path.length; i++) {
      var el = path[i];
      if (el && el.classList && el.classList.contains('wi')) return el;
    }
    return null;
  }
  function onBtn(e) {
    var path = e.composedPath ? e.composedPath() : [e.target];
    return path.some(function (el) { return el && el.classList && el.classList.contains('wi-btn'); });
  }
  // A pointer or focus that moves inside one shadow root is never told to the page around it, so a card's root is
  // followed itself (Issue #2055); hearing the same move twice changes nothing.
  function follow(node) {
    node.addEventListener('mouseover', function (e) { var w = wiOf(e); if (w && w !== open) show(w, false); });
    node.addEventListener('mouseout', function (e) {
      var w = wiOf(e);
      if (!w || w !== open || w.classList.contains('pinned')) return;
      // the pointer may only have moved between the trigger's own parts: check once it has landed
      setTimeout(function () {
        if (w !== open || w.classList.contains('pinned') || w.matches(':hover') || w.matches(':focus-within')) return;
        hide(w);
      }, 0);
    });
    node.addEventListener('focusin', function (e) { var w = wiOf(e); if (w && w !== open) show(w, false); });
    node.addEventListener('focusout', function (e) {
      var w = wiOf(e);
      if (w && w === open && !w.classList.contains('pinned') && !w.contains(e.relatedTarget) && !w.matches(':hover')) hide(w);
    });
  }
  function bind() {
    if (bound || typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
    bound = true;
    follow(document);
    document.addEventListener('click', function (e) {
      var w = wiOf(e);
      if (w && onBtn(e)) { // a tap or click toggles (a phone has no hover)
        if (w === open && w.classList.contains('pinned')) hide(w); else show(w, true);
      } else if (open && !w) hide(open);
    });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && open) hide(open); });
    root.addEventListener('resize', function () { if (open) place(open); });
    root.addEventListener('scroll', function () { if (open) place(open); }, true);
  }
})();
