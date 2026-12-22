/* assets/motion.js — shared interaction layer for the Cigar Lounge web pages.
   Pairs with assets/motion.css. Three jobs:
     1. Spotlight: track the cursor over cards and expose it as --mx/--my.
     2. Podium:    mark the top three rows of each ranking list (lm-p1/2/3).
     3. Count-up:  stat tiles tick up from 0 the first time their number appears.
   Pages render their data AFTER a fetch, so a MutationObserver re-runs the podium and
   count-up passes whenever new content lands. Safe to include on any page: it only
   touches elements it recognises, and does nothing under prefers-reduced-motion except
   the static podium colours. */
(function () {
  'use strict';
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // ── 1. Spotlight ─────────────────────────────────────────────────────────────────
  var SPOT = '.card,.stat,.season,.tcard,.cblock,.about,.panel,.step';
  if (!reduce) {
    document.addEventListener('pointermove', function (e) {
      var el = e.target && e.target.closest ? e.target.closest(SPOT) : null;
      if (!el) return;
      var r = el.getBoundingClientRect();
      el.style.setProperty('--mx', (e.clientX - r.left) + 'px');
      el.style.setProperty('--my', (e.clientY - r.top) + 'px');
    }, { passive: true });
    document.addEventListener('pointerout', function (e) {
      var el = e.target && e.target.closest ? e.target.closest(SPOT) : null;
      if (el && !(e.relatedTarget && el.contains(e.relatedTarget))) {
        el.style.setProperty('--mx', '-999px');
        el.style.setProperty('--my', '-999px');
      }
    }, { passive: true });
  }

  // ── 2. Podium ────────────────────────────────────────────────────────────────────
  // Ranking rows that are ordered best-first: Stats Lab player/board rankings, Hall of
  // Fame standings + category tops. Only the first three siblings of each list.
  var RANKED = ['.rkrow', '.brow', '.stand > li', '.ctrow'];
  var MEDALS = { '\uD83E\uDD47': 1, '\uD83E\uDD48': 2, '\uD83E\uDD49': 3 };   // 🥇 🥈 🥉

  function setPodium(el, n) {
    if (el.classList.contains('lm-p' + n)) return;
    el.classList.remove('lm-p1', 'lm-p2', 'lm-p3');
    el.classList.add('lm-p' + n);
  }

  function podiumPass() {
    RANKED.forEach(function (sel) {
      var seen = new Set();
      document.querySelectorAll(sel).forEach(function (row) {
        var parent = row.parentElement;
        if (!parent || seen.has(parent)) return;
        seen.add(parent);
        var siblings = Array.prototype.filter.call(parent.children, function (c) { return c.matches(sel); });
        siblings.forEach(function (s, i) {
          if (i < 3) setPodium(s, i + 1);
          else s.classList.remove('lm-p1', 'lm-p2', 'lm-p3');
        });
      });
    });
    // Chivgami-style rows that already carry a medal emoji in their rank cell. Rows
    // without one (e.g. "Latest lines", a chronological feed) are left alone.
    document.querySelectorAll('.row > .r').forEach(function (cell) {
      var n = MEDALS[(cell.textContent || '').trim()];
      if (n) setPodium(cell.parentElement, n);
    });
  }

  // ── 3. Count-up ──────────────────────────────────────────────────────────────────
  var COUNT = '.stat .n, [data-countup]';
  var NUM_RX = /^\s*\d[\d,]*\s*$/;      // plain integers only ("7,337"); text like "Season 4" is skipped
  var io = ('IntersectionObserver' in window) ? new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      if (en.isIntersecting) { io.unobserve(en.target); animateCount(en.target); }
    });
  }, { threshold: 0.4 }) : null;

  function animateCount(el) {
    var finalText = el.textContent.trim();
    var target = parseInt(finalText.replace(/,/g, ''), 10);
    if (!isFinite(target) || target <= 0) { el.dataset.lmCounted = finalText; return; }
    var withCommas = finalText.indexOf(',') !== -1 || target >= 1000;
    var dur = Math.min(1400, 600 + Math.log10(target + 1) * 220);
    var t0 = null;
    el.dataset.lmAnimating = '1';
    function frame(ts) {
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / dur);
      var eased = 1 - Math.pow(1 - p, 3);           // easeOutCubic
      var v = Math.round(target * eased);
      el.textContent = withCommas ? v.toLocaleString('en-US') : String(v);
      if (p < 1) { requestAnimationFrame(frame); }
      else {
        el.textContent = finalText;                 // land exactly on the page's own text
        el.dataset.lmCounted = finalText;
        delete el.dataset.lmAnimating;
      }
    }
    requestAnimationFrame(frame);
  }

  function countPass() {
    document.querySelectorAll(COUNT).forEach(function (el) {
      if (el.dataset.lmAnimating || el.childElementCount) return;
      var txt = el.textContent.trim();
      if (!NUM_RX.test(txt) || el.dataset.lmCounted === txt || el.dataset.lmQueued === txt) return;
      if (reduce || !io) { el.dataset.lmCounted = txt; return; }
      el.dataset.lmQueued = txt;
      io.observe(el);
    });
  }

  // ── Wiring ───────────────────────────────────────────────────────────────────────
  var pending = false;
  function schedule() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(function () {
      pending = false;
      try { podiumPass(); } catch (e) { /* never break the page */ }
      try { countPass(); } catch (e) { /* never break the page */ }
    });
  }

  function start() {
    schedule();
    new MutationObserver(function (muts) {
      // Ignore the count-up's own text writes.
      for (var i = 0; i < muts.length; i++) {
        var t = muts[i].target;
        var host = t.nodeType === 3 ? t.parentElement : t;
        if (!(host && host.dataset && host.dataset.lmAnimating)) { schedule(); return; }
      }
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
