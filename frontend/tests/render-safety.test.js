import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import { escapeHtml as adminEscapeHtml } from "../runpod-admin/lib.js";

const read = (name) => readFileSync(new URL(`../${name}`, import.meta.url), "utf8");
const app = read("app.js");

function grab(name) {
  const start = app.indexOf(`\nfunction ${name}(`);
  assert.ok(start >= 0, `${name} not found`);
  return app.slice(start, app.indexOf("\n}\n", start) + 3);
}

const NAMES = [
  "escapeHtml",
  "escapeAttr",
  "normalizeMarkdownTarget",
  "isSafeMarkdownTarget",
  "isExternalMarkdownTarget",
  "renderMarkdown",
];
const { escapeHtml, renderMarkdown } = new Function(
  "normalizeArtifactMarkdownPath",
  "TRANSPARENT_PIXEL_DATA_URI",
  `${NAMES.map(grab).join("\n")}\nreturn { escapeHtml, renderMarkdown };`
)((value) => String(value || ""), "data:image/gif;base64,AA");

test("escapeHtml is safe in text and in quoted attributes", () => {
  for (const fn of [escapeHtml, adminEscapeHtml]) {
    assert.equal(fn(`<a b="c" d='e'>&`), "&lt;a b=&quot;c&quot; d=&#39;e&#39;&gt;&amp;");
  }
});

// Every tag in the output must be one the renderer writes, with no event handler.
function assertInert(html) {
  // Quoted values are data; a handler only counts outside them.
  for (const tag of html.replace(/"[^"]*"/g, '""').match(/<[^>]*>/g) || []) {
    assert.doesNotMatch(tag, /\son\w+\s*=/i, tag);
  }
  assert.doesNotMatch(html, /(src|href)="\s*javascript:/i);
  assert.doesNotMatch(html, /<(script|iframe|svg)\b/i);
}

test("markdown keeps untrusted text inert", () => {
  for (const source of [
    `<img src=x onerror=alert(1)>`,
    `![a" onerror="alert(1)](x.png)`,
    "![`x\" onerror=\"alert(1)`](x.png)",
    "![a](x.png) `$& $' $\\` onerror=1`",
    "@@CODE_0@@ `<script>1</script>`",
    `![a](data:text/html,<script>1</script>)`,
    `![a](javascript:alert(1))`,
  ]) {
    assertInert(renderMarkdown(source));
  }
});

test("markdown still renders ordinary formatting", () => {
  const html = renderMarkdown("# Title\n\nA **bold** `x < y` costs $1 & more");
  assert.match(html, /<strong>bold<\/strong>/);
  assert.match(html, /<code[^>]*>x &lt; y<\/code>/);
  assert.match(html, /\$1 &amp; more/);
});

test("markdown does not fetch images from other hosts", () => {
  assert.doesNotMatch(renderMarkdown("![logo](https://example.org/a.png)"), /<img/);
  assert.doesNotMatch(renderMarkdown("![logo](//example.org/a.png)"), /<img/);
});

test("each page carries a content security policy without inline script", () => {
  for (const page of ["index.html", "guided.html", "runpod-admin/index.html", "logout-bridge.html"]) {
    const policy = read(page).match(/http-equiv="Content-Security-Policy" content="([^"]+)"/)?.[1] || "";
    const script = policy.match(/script-src ([^;]+)/)?.[1] || "";
    assert.ok(script, page);
    assert.doesNotMatch(script, /unsafe-inline|unsafe-eval|\*/, page);
    assert.match(policy, /object-src 'none'/, page);
    assert.match(policy, /base-uri 'none'/, page);
  }
});

test("the logout bridge policy matches its inline script", () => {
  const html = read("logout-bridge.html");
  const body = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  const digest = createHash("sha256").update(body).digest("base64");
  assert.ok(html.includes(`'sha256-${digest}'`), "update the hash after editing the script");
  assert.doesNotMatch(body, /return '\*'/);
});

test("pages load fonts from this site", () => {
  for (const css of ["styles.css", "theme.css", "guided.css", "runpod-admin/styles.css"]) {
    assert.doesNotMatch(read(css), /fonts\.googleapis|@import url\("?http/, css);
  }
});

test("signing out of the guided page ends the server session", () => {
  assert.match(read("guided.js"), /async function signOut\(\)[\s\S]*?\/auth\/logout/);
});

test("unfinished features are marked admin-only everywhere they are offered", () => {
  const html = read("index.html");
  for (const anchor of ['href="./guided.html"', 'id="tabBtnEvolution"', 'data-experiment-target="evolution"', 'id="homeContinueRoundBtn"']) {
    const at = html.indexOf(anchor);
    const tag = html.slice(html.lastIndexOf("<", at), html.indexOf(">", at));
    assert.match(tag, /data-admin-only/, anchor);
    assert.match(tag, /class="[^"]*\bhidden\b/, anchor);
  }
  assert.match(read("theme.css"), /\[data-admin-only\]\.hidden \{\s*display: none !important;/);
  assert.match(app, /ADMIN_TABS\.has\(raw\) && !isAdminUser\(\)\) return "home"/);
  assert.match(read("guided.js"), /user\.role !== "admin"/);
});
