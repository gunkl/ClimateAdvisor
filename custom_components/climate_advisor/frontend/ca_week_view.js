/* Issues #2004 / #2008: the 7-day calendar of sleep hours and comfort periods, one renderer for the Status tab's
   "Next 24 hours" card (nd_status.js) and the dashboard card custom:climate-advisor-schedule-card (ca_rooms_card.js),
   where it runs inside the card's shadow root. Depends on window.CAI18N and window.CAWarn (the floating tooltip) only.

   CAWeekView.render(container, week, opts) -> { update(week), show(view), view() }
     week            the server's calendar (schedule_week.py): today first, times in household minutes after midnight
                     week.sleep_times (optional, awake_schedule_live.view): where the wake-up and bedtime come from and
                     what looks wrong in that schedule: a triangle on the day it is about, or under the calendar
     opts.styleRoot  the document or shadow root that gets the styles
     opts.head       the element that gets the view switch (default: a row above the calendar)
     opts.list       an element that is a third view, "Next 24 hours", and the one shown first
     opts.onView     called with 'list', 'day' or 'week' whenever the view changes

   Week shows the names of the periods, Day their times and temperatures too; every block has the details in a tooltip
   (hover, tap or focus). On a narrow container the week is colours only, and without opts.list the day comes first. */
(function () {
  'use strict';
  var root = typeof window !== 'undefined' ? window : this;
  var NARROW = 560; // px: below this a week column has no room for a name
  var HEIGHT = { week: 264, day: 360 };
  var VIEWS = ['list', 'day', 'week'];
  var LABEL = 15; // px: a block shorter than one line of text shows its colour only
  var COLORS = ['--c3', '--c5', '--c4', '--c1', '--c2']; // blue and orange last: they read as cooling and heating

  function t(key, params) { return root.CAI18N.t(key, params); }
  function esc(s) { return root.CAI18N.esc(s == null ? '' : String(s)); }
  function iso(s) { return '\u2068' + s + '\u2069'; } // a user's own words inside a sentence, whatever their direction
  function clock(minute) {
    var m = minute % 1440;
    return root.CAI18N.fmt.wallTime(('0' + Math.floor(m / 60)).slice(-2) + ':' + ('0' + m % 60).slice(-2));
  }
  function dayName(date, style) {
    var o = style === 'long' ? { weekday: 'long', day: 'numeric', month: 'long' } : { weekday: 'short' };
    o.timeZone = 'UTC';
    var p = date.split('-');
    return new Intl.DateTimeFormat(root.CAI18N.lang, o).format(new Date(Date.UTC(+p[0], p[1] - 1, +p[2], 12)));
  }
  function deg(v) { return root.CAI18N.fmt.number(v, { maximumFractionDigits: 1 }); }
  function times(x) {
    return x.all_day ? t('dashboard.week.all_day') : t('dashboard.week.times', { start: clock(x.start), end: clock(x.end) });
  }
  function pair(w, p) { return iso(deg(p.heat) + '\u00a0/\u00a0' + deg(p.cool) + w.unit); }

  function block(w, day, n, b, big) {
    var asleep = b.what === 'sleep', p = asleep ? w.sleep : w.periods[b.what];
    var name = asleep ? t('dashboard.week.asleep') : p.name;
    var when = times(b), px = (b.to - b.from) / 1440 * HEIGHT[big ? 'day' : 'week'];
    var where = n ? dayName(day.date, 'long') : t('dashboard.week.today');
    var lines = [name, asleep ? when : t('dashboard.week.on_day', { day: where, times: when }),
      t('dashboard.week.temps', { heat: iso(deg(p.heat) + w.unit), cool: iso(deg(p.cool) + w.unit) })];
    (b.notes || []).forEach(function (o) {
      var who = { period: iso(w.periods[o.period].name), times: iso(times(o)) };
      lines.push(o.by === 'sleep' ? t('dashboard.week.sleep_first', who)
        : t('dashboard.week.other_first', { period: who.period, times: who.times, winner: iso(w.periods[o.by].name) }));
    });
    var text = '';
    if (px >= LABEL && big) {
      text = '<b><bdi>' + esc(name) + '</bdi></b> ' + esc(t('dashboard.week.on_day', { day: when, times: pair(w, p) }));
    } else if (px >= LABEL && !asleep) text = '<bdi>' + esc(name) + '</bdi>';
    return '<div class="wk-b' + (asleep ? ' asleep' : '') + '" style="top:' + b.from / 14.4 + '%;height:' + (b.to - b.from) / 14.4 + '%' +
      (asleep ? '' : ';--b:var(' + COLORS[b.what % COLORS.length] + ')') + '">' +
      root.CAWarn.tip('<span class="wk-t' + (px < 34 ? ' one' : '') + '">' + text + '</span>', name + ', ' + (asleep ? where + ', ' : '') + lines[1], lines.join('\n')) + '</div>';
  }
  function column(w, n, big) {
    return '<div class="wk-col">' + w.days[n].blocks.map(function (b) { return block(w, w.days[n], n, b, big); }).join('') +
      (n ? '' : '<i class="wk-now" style="top:' + w.minute / 14.4 + '%"></i>') + '</div>';
  }
  function problems(w) { return (w.sleep_times && w.sleep_times.problems) || []; }
  // The triangle beside a day's name (never inside its button), for the problems about that weekday (Monday is 0).
  function dayWarning(w, n) {
    var p = w.days[n].date.split('-'), weekday = (new Date(Date.UTC(+p[0], p[1] - 1, +p[2])).getUTCDay() + 6) % 7;
    var mine = problems(w).filter(function (x) { return x.days.indexOf(weekday) >= 0; });
    return mine.length ? root.CAWarn.icon(mine.map(function (x) { return root.CAI18N.tw(x.msg); }).join('\n')) : '';
  }
  // "Wake-up time and bedtime: from Family awake", with the problems that are about no single day.
  function source(sleepTimes) {
    if (!sleepTimes) return '';
    var rest = (sleepTimes.problems || []).filter(function (x) { return !x.days.length; });
    return '<div class="wk-src">' + esc(root.CAI18N.tw(sleepTimes.source_msg)) +
      (rest.length ? ' ' + root.CAWarn.icon(rest.map(function (x) { return root.CAI18N.tw(x.msg); }).join('\n')) : '') + '</div>';
  }
  function dayButton(w, n, chosen, label) {
    return '<button type="button" class="wk-d' + (n ? '' : ' today') + '" data-day="' + n + '"' +
      (chosen == null ? '' : ' aria-pressed="' + (chosen === n) + '"') + (n ? '' : ' aria-current="date"') +
      ' aria-label="' + esc(dayName(w.days[n].date, 'long')) + '">' + esc(label) + '</button>';
  }
  function untimed(w) {
    return w.untimed.map(function (u) {
      var who = { period: iso(w.periods[u.period].name) };
      if (u.reason === 'on_off') return '<div>' + esc(t('dashboard.week.on_off', who)) + '</div>';
      if (u.reason === 'empty') return '<div>' + esc(t('dashboard.week.empty', who)) + '</div>';
      return '<div>' + esc(t('dashboard.week.unreadable', who)) + ' ' + root.CAWarn.icon(t('dashboard.week.unreadable_effect')) + '</div>';
    }).join('');
  }

  // The calendar's markup for one view ('day' or 'week').
  function html(w, view, day, narrow) {
    var big = view === 'day', kind = big ? 'day' : 'week', all = w.days.map(function (_d, n) { return n; });
    var hours = '<div class="wk-h" aria-hidden="true">' + [3, 6, 9, 12, 15, 18, 21].map(function (h) {
      return '<span style="top:' + h / 0.24 + '%">' + esc(clock(h * 60)) + '</span>';
    }).join('') + '</div>';
    var name = function (n) { return n || big || narrow ? dayName(w.days[n].date, 'short') : t('dashboard.week.today'); };
    return '<div class="wk-days ' + kind + '">' + all.map(function (n) {
      return '<div class="wk-dc">' + dayButton(w, n, big ? day : null, name(n)) + dayWarning(w, n) + '</div>';
    }).join('') + '</div>' +
      '<div class="wk-cal ' + kind + '">' + hours + (big ? [day] : all).map(function (n) { return column(w, n, big); }).join('') + '</div>' +
      '<div class="wk-foot">' + source(w.sleep_times) + untimed(w) + '<div>' + esc(t('dashboard.week.other', { temps: pair(w, w.other) })) +
      ' <a href="/config/helpers" target="_top">' + esc(t('dashboard.week.edit')) + '</a></div></div>';
  }

  var CSS = '.wk-seg{display:inline-flex;flex-wrap:wrap;background:var(--chip);border-radius:8px;padding:3px}' +
    '.wk-seg button{font:inherit;font-size:13px;border:0;background:none;color:var(--ink2);padding:4px 12px;border-radius:6px;cursor:pointer}' +
    '.wk-seg button[aria-pressed=true]{background:var(--s1);color:var(--on-s1)}' +
    '.wk-top{display:flex;justify-content:flex-end;margin-block-end:8px}.wk-top:empty{display:none}' +
    '.wk{--wk-home:#ecebe6;--wk-sleep:#c9cbd6;--wk-now:#c93a39}' +
    ':root[data-theme=dark] .wk,:host([dark]) .wk{--wk-home:#2f2f2c;--wk-sleep:#474a5c;--wk-now:#f2867f}' +
    '@media(prefers-color-scheme:dark){:root:not([data-theme=light]) .wk{--wk-home:#2f2f2c;--wk-sleep:#474a5c;--wk-now:#f2867f}}' +
    '.wk-days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px;margin-block:8px 4px}.wk-days.week{padding-inline-start:56px}' +
    '.wk-dc{display:flex;align-items:center;justify-content:center;min-width:0}.wk.narrow .wk-dc{flex-direction:column;justify-content:flex-start}' +
    '.wk-dc .wi-btn::after{inset:-2px -8px -12px}' + // the wide tap area must not cover the day's own button
    '.wk-d{font:inherit;font-size:13px;min-width:0;flex:1 1 auto;border:0;background:none;color:var(--ink2);padding:5px 0;border-radius:6px;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
    '.wk-d:hover{background:var(--chip)}.wk-d.today{font-weight:700;color:var(--ink)}.wk.narrow .wk-d{flex:none;width:100%}.wk-d[aria-pressed=true]{background:var(--s1);color:var(--on-s1)}' +
    '.wk-seg button:focus-visible,.wk-d:focus-visible{outline:2px solid var(--s1);outline-offset:1px}' +
    '.wk-cal{display:grid;grid-template-columns:52px repeat(7,minmax(0,1fr));gap:4px;height:' + HEIGHT.week + 'px}' +
    '.wk-cal.day{grid-template-columns:52px minmax(0,1fr);height:' + HEIGHT.day + 'px}' +
    '.wk-h{position:relative;font-size:11px;color:var(--muted)}.wk-h span{position:absolute;inset-inline-end:4px;transform:translateY(-50%);white-space:nowrap}' +
    '.wk-col{position:relative;background:var(--wk-home);border-radius:6px;overflow:hidden}' +
    '.wk .wk-b{position:absolute;inset-inline:0;min-height:3px;background:var(--b);color:var(--on-s1)}.wk .wk-b.asleep{background:var(--wk-sleep);color:var(--ink)}' +
    '.wk .wk-b .wi{display:flex;width:100%;height:100%}' +
    '.wk .wk-b .wi-btn{width:100%;height:100%;border-radius:0;align-items:flex-start;justify-content:flex-start;overflow:hidden}.wk .wk-b .wi-btn::after{content:none}' +
    '.wk .wk-b .wi-btn:focus-visible{outline:2px solid var(--ink);outline-offset:-2px}' +
    '.wk .wk-b .wi-tip{white-space:pre-line}.wk .wk-b .wi-tip::first-line{font-weight:600}' +
    '.wk-t{display:block;width:100%;padding:2px 6px;font-size:12px;line-height:15px;text-align:start;overflow-wrap:break-word}' +
    '.wk-t.one{padding-block:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}' +
    '.wk.narrow .week .wk-t{display:none}.wk.narrow .week .wk-d{font-size:11px;overflow:visible}' +
    '.wk-now{position:absolute;inset-inline:0;height:2px;margin-top:-1px;background:var(--wk-now);pointer-events:none}' +
    '.wk-foot{font-size:13px;line-height:1.5;color:var(--muted);margin-block-start:10px}.wk-foot a{color:var(--s1)}';

  function injectStyles(target) {
    if (!target || target.querySelector('style[data-ca-week]')) return;
    var st = document.createElement('style');
    st.setAttribute('data-ca-week', '');
    st.textContent = root.CAWarn.css + CSS;
    (target.head || target).appendChild(st);
    if (root.CAWarn.follow) root.CAWarn.follow(target);
  }

  function render(container, week, opts) {
    opts = opts || {};
    injectStyles(opts.styleRoot || document);
    var w = week, drawn = '', day = 0, narrow = false, view = opts.list ? 'list' : null;
    container.textContent = '';
    var top = opts.head || container.appendChild(el('wk-top'));
    var seg = top.appendChild(el('wk-seg')), body = container.appendChild(el('wk'));
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', t('dashboard.week.views'));
    function el(cls) { var d = document.createElement('div'); d.className = cls; return d; }

    function measure() {
      var px = body.clientWidth;
      if (!px) return; // hidden: keep what it was
      narrow = px < NARROW;
      body.classList.toggle('narrow', narrow);
      if (!view) view = narrow ? 'day' : 'week';
      draw();
    }
    function draw() {
      var views = [['day', t('dashboard.week.day')], ['week', t('dashboard.week.week')]];
      if (opts.list) views.unshift(['list', t('dashboard.core.plan_title')]);
      var next = views.map(function (v) {
        return '<button type="button" data-view="' + v[0] + '" aria-pressed="' + (v[0] === view) + '">' + esc(v[1]) + '</button>';
      }).join('');
      if (seg._was !== next) replace(seg, next, 'data-view');
      if (opts.list) opts.list.hidden = view !== 'list';
      body.hidden = view === 'list';
      next = view === 'list' || !view ? '' : html(w, view, day, narrow);
      // tooltip ids are numbered afresh every time, so compare without them: an unchanged calendar is left alone, and
      // an open tooltip or the keyboard's place survives the minute's refresh
      var same = next.replace(/wi-tip-\d+/g, '');
      if (same === drawn) return;
      drawn = same;
      root.CAWarn.hide();
      replace(body, next, 'data-day');
    }
    // New markup, with the keyboard kept on the button it was on.
    function replace(host, markup, attr) {
      var on = host.getRootNode().activeElement, at = on && host.contains(on) ? on.getAttribute(attr) : null;
      host.innerHTML = markup;
      host._was = markup;
      if (at !== null) { var b = host.querySelector('[' + attr + '="' + at + '"]'); if (b) b.focus({ preventScroll: true }); }
    }
    function show(next, n) {
      view = next;
      if (n != null) day = n;
      draw();
      measure();
      if (opts.onView) opts.onView(view);
    }
    seg.addEventListener('click', function (e) {
      var b = e.target.closest('[data-view]');
      if (b) show(VIEWS[VIEWS.indexOf(b.getAttribute('data-view'))]);
    });
    body.addEventListener('click', function (e) {
      var b = e.target.closest('[data-day]');
      if (b) show('day', +b.getAttribute('data-day'));
    });
    if (root.ResizeObserver) new root.ResizeObserver(measure).observe(body);
    draw();
    measure();
    return {
      update: function (next) { w = next; draw(); },
      show: show,
      view: function () { return view; }
    };
  }

  root.CAWeekView = { render: render, html: html, source: source, css: CSS };
})();
