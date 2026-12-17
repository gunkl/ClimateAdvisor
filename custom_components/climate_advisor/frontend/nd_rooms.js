/* Issue #1353 (R3a PR 5) / #1930: the Rooms section on the Analysis tab - how each room sits against its own target
   between heating runs and compares with the main sensor while heating, who steered and when, and which register (or
   radiator / floor-loop valve) to adjust. Display only: Climate Advisor never moves a register or damper. This file
   loads GET rooms for the zone in view and hands it to the shared renderer (ca_rooms_view.js, also used by the Home
   Assistant dashboard card). The section stays hidden for a zone with no rooms. Every sentence is a catalog message
   (dashboard.rooms.*). */
(function () {
  'use strict';
  var $ = ND.$, esc = ND.esc, I = window.CAI18N;
  function T(key, params) { return I.t('dashboard.rooms.' + key, params); }
  var seq = 0, shown = false, view = null;

  // The section's HTML for one payload (also what the node tests read).
  function html(p) { return window.CARoomsView.html(p, { unit: p && p.unit }); }
  function render(p) {
    var section = $('analysis-rooms');
    var has = !!(p && p.rooms && p.rooms.length);
    section.hidden = !has;
    shown = has;
    if (!has) { view = null; return; }
    if (view) view.update(p);
    else view = window.CARoomsView.render($('an-rooms'), p, { unit: p.unit });
  }
  async function load() {
    if (ND.active !== 'analysis') return;
    var mine = ++seq;
    try {
      var p = await ND.api('rooms');
      if (mine === seq) render(p);
    } catch (e) {
      if (mine !== seq) return;
      if (e.status === 404 || e.status === 503 || e.starting || !shown) { if (!shown) $('analysis-rooms').hidden = true; return; }
      view = null;
      $('an-rooms').innerHTML = '<div class="err">' + esc(T('load_failed', { error: e.message })) + '</div>';
    }
  }

  ND.rooms = { load: load, html: html, render: render };
  ND.on('zone', function () { shown = false; view = null; $('analysis-rooms').hidden = true; load(); });
  ND.on('refresh', load);
  ND.on('state-changed', load);
  ND.on('poll', load);
})();
