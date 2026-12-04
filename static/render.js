/* Safe Markdown -> HTML for the note view (audit SEC-04).
 *
 * Wiki text is untrusted (agents write it too). marked renders Markdown; we then make sure
 * nothing executable survives:
 *   - raw HTML in a note is shown as text, never interpreted;
 *   - links only to http(s)/mailto/relative/#anchor, images only http(s)/relative;
 *   - [[wikilinks]] become <span class="wl" data-wl="..."> (no inline JS), the page
 *     handles clicks on .wl with one event listener.
 * Works in the browser (window.HAWRender) and in node (tests): require("./render.js").
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.HAWRender = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";
  var ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return ESC[c]; }); }
  var UNESC = { amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'", "#x27": "'" };
  function unesc(s) {
    return String(s == null ? "" : s).replace(/&(amp|lt|gt|quot|#39|#x27);/g, function (m, e) { return UNESC[e]; });
  }

  // The browser drops tabs/newlines/control chars inside a URL scheme ("java\tscript:"),
  // so check the scheme on the same compacted form.
  function safeUrl(url, image) {
    var u = String(url == null ? "" : url).trim();
    var compact = u.replace(/[\u0000- \u007f-\u009f]/g, "");
    var m = /^([a-z][a-z0-9+.\-]*):/i.exec(compact);
    if (m) {
      var scheme = m[1].toLowerCase();
      var ok = image ? ["http", "https"] : ["http", "https", "mailto"];
      return ok.indexOf(scheme) >= 0 ? u : null;
    }
    if (/^[\\/]{2}/.test(compact)) return image ? null : u;   // protocol-relative: links only
    return u;
  }

  function renderer(marked) {
    var r = new marked.Renderer();
    r.html = function (html) { return esc(typeof html === "object" ? html.text : html); };
    r.link = function (href, title, text) {
      var u = safeUrl(href, false);
      if (u === null) return text;
      return '<a href="' + esc(u) + '"' + (title ? ' title="' + esc(unesc(title)) + '"' : "") +
        ' rel="noopener noreferrer">' + text + "</a>";
    };
    r.image = function (href, title, text) {
      var u = safeUrl(href, true);
      if (u === null) return esc(unesc(text));
      return '<img src="' + esc(u) + '" alt="' + esc(unesc(text)) + '"' +
        (title ? ' title="' + esc(unesc(title)) + '"' : "") + ' loading="lazy">';
    };
    return r;
  }

  // Apply fn only to text between tags (never inside tag attributes).
  function mapText(html, fn) {
    return html.split(/(<[^>]*>)/).map(function (part, i) { return i % 2 ? part : fn(part); }).join("");
  }

  function renderMarkdown(marked, text) {
    var h = marked ? marked.parse(text || "", { gfm: true, breaks: true, renderer: renderer(marked) })
                   : esc(text || "").replace(/\n/g, "<br>");
    return mapText(h, function (t) {
      t = t.replace(/==([^=<>]+)==/g, "<mark>$1</mark>");
      return t.replace(/\[\[([^\]]+)\]\]/g, function (m, target) {
        var disp = unesc(target).split("|")[0].trim();
        return '<span class="wl" data-wl="' + esc(disp) + '">' + esc(disp) + "</span>";
      });
    });
  }

  return { esc: esc, safeUrl: safeUrl, renderMarkdown: renderMarkdown };
});
