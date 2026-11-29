(function (root) {
  'use strict';
  var MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  function html(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return MAP[c]; });
  }
  function githubUrl(url) {
    var s = String(url == null ? '' : url);
    return /^https:\/\/github\.com\//.test(s) ? s : '';
  }
  root.CAEscape = { html: html, githubUrl: githubUrl };
})(typeof window !== 'undefined' ? window : globalThis);
