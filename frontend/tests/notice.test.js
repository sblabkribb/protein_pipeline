import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// 저장소 스텁을 먼저 깔고 모듈을 늦게 읽는다 (chat-providers.test.js 와 같은 이유).
const store = new Map();
globalThis.localStorage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
  removeItem: (key) => store.delete(key),
};

const {
  NOTICE_BODY_CLASS,
  NOTICE_DISMISS_KEY,
  NOTICE_ELEMENT_ID,
  NOTICE_HEIGHT_VAR,
  buildNotice,
  isActive,
  isDismissed,
  isExternalLink,
  markDismissed,
  normaliseLevel,
  parseNotice,
  parseNotices,
  pickNotice,
  safeLink,
  startNotice,
  textFor,
} = await import("../lib/notice.js");

const SITE = "https://rapid.kbiofoundry.kr/";

const NOTICE = {
  id: "2026-12-29-a",
  message_ko: "서버를 손봤습니다",
  message_en: "The server was updated",
};

const json = (value) => JSON.stringify(value);

test("a missing notice.json is served as index.html, and that is not a notice", () => {
  const html = '<!doctype html>\n<html lang="en"><head></head><body></body></html>';
  assert.equal(parseNotice(html, "text/html; charset=utf-8"), null);
  // Content-Type 이 없어도 본문 모양만으로 걸러야 한다.
  assert.equal(parseNotice(html, ""), null);
});

test("an empty file, whitespace and broken JSON all mean no notice", () => {
  assert.equal(parseNotice("", "application/json"), null);
  assert.equal(parseNotice("   \n ", "application/json"), null);
  assert.equal(parseNotice("{ not json", "application/json"), null);
  assert.equal(parseNotice(null, "application/json"), null);
});

test("a notice needs an id and something to say", () => {
  assert.equal(parseNotice(json({ message_ko: "id 가 없다" }), "application/json"), null);
  assert.equal(parseNotice(json({ id: "a" }), "application/json"), null);
  assert.equal(parseNotice(json({ id: "  ", message_en: "blank id" }), "application/json"), null);
});

test("a plain object, an array and a notices list all parse", () => {
  assert.equal(parseNotice(json(NOTICE), "application/json").id, "2026-12-29-a");
  assert.equal(parseNotice(json([NOTICE]), "application/json").id, "2026-12-29-a");
  assert.equal(parseNotice(json({ notices: [NOTICE] }), "application/json").id, "2026-12-29-a");
});

test("closing one notice does not bury the next one in the same file", () => {
  store.clear();
  const body = json({ notices: [{ ...NOTICE, id: "A" }, { ...NOTICE, id: "B", message_ko: "새 공지" }] });
  const live = parseNotices(body, "application/json");
  assert.deepEqual(live.map((n) => n.id), ["A", "B"]);
  assert.equal(pickNotice(live).id, "A");
  markDismissed(live[0]);
  assert.equal(pickNotice(live).id, "B", "B must still be shown after A was closed");
  markDismissed(live[1]);
  assert.equal(pickNotice(live), null);
  store.clear();
});

test("a single dismissed id left over from the old format is still understood", () => {
  store.clear();
  globalThis.localStorage.setItem(NOTICE_DISMISS_KEY, "2026-12-29-a");
  assert.equal(isDismissed(parseNotice(json(NOTICE), "application/json")), true);
  store.clear();
});

test("the first ACTIVE entry wins, not simply the first entry", () => {
  const stale = { ...NOTICE, id: "old", ends_at: "2020-01-01T00:00:00Z" };
  const live = { ...NOTICE, id: "now" };
  const picked = parseNotice(json({ notices: [stale, live] }), "application/json");
  assert.equal(picked.id, "now");
});

test("starts_at and ends_at bound the window, and an unreadable date means no bound", () => {
  const at = Date.parse("2026-12-29T12:00:00Z");
  assert.equal(isActive({ starts_at: "2026-12-30T00:00:00Z", ends_at: "" }, at), false);
  assert.equal(isActive({ starts_at: "", ends_at: "2026-12-29T00:00:00Z" }, at), false);
  assert.equal(isActive({ starts_at: "2026-12-01T00:00:00Z", ends_at: "2027-01-01T00:00:00Z" }, at), true);
  assert.equal(isActive({ starts_at: "언젠가", ends_at: "나중에" }, at), true);
});

test("an unknown level falls back to info instead of hiding the notice", () => {
  assert.equal(normaliseLevel("warn"), "warn");
  assert.equal(normaliseLevel("CRITICAL"), "critical");
  assert.equal(normaliseLevel("보통"), "info");
  assert.equal(normaliseLevel(undefined), "info");
});

test("only http(s) links survive, and they are resolved rather than prefix-matched", () => {
  assert.equal(safeLink("https://rapid.kbiofoundry.kr/guided.html", SITE), "https://rapid.kbiofoundry.kr/guided.html");
  assert.equal(safeLink("/guided.html", SITE), "https://rapid.kbiofoundry.kr/guided.html");
  assert.equal(safeLink("javascript:alert(1)", SITE), "");
  assert.equal(safeLink("\tjavascript:alert(1)", SITE), "");
  assert.equal(safeLink("data:text/html,<script>", SITE), "");
  assert.equal(safeLink("", SITE), "");
});

test("a backslash cannot smuggle an off-site link past the same-site check", () => {
  // 브라우저는 역슬래시를 슬래시로 읽는다. "/\\evil.com" 은 https://evil.com 으로 간다.
  for (const sneaky of ["/\\evil.com", "/\\\\evil.com", "//evil.example.com"]) {
    const href = safeLink(sneaky, SITE);
    assert.ok(href, `${sneaky} resolves to a real http(s) address`);
    assert.equal(isExternalLink(href, SITE), true, `${sneaky} must be seen as OFF-site`);
  }
  assert.equal(isExternalLink(safeLink("/guided.html", SITE), SITE), false);
});

test("the shown language falls back to whichever field the operator filled in", () => {
  const only_ko = parseNotice(json({ id: "a", message_ko: "한국어만" }), "application/json");
  assert.equal(textFor(only_ko, "en").message, "한국어만");
  assert.equal(textFor(only_ko, "ko").message, "한국어만");
  const both = parseNotice(json(NOTICE), "application/json");
  assert.equal(textFor(both, "ko").message, "서버를 손봤습니다");
  assert.equal(textFor(both, "en").message, "The server was updated");
});

test("dismissal is remembered by id, and a NEW id shows again", () => {
  store.clear();
  const first = parseNotice(json(NOTICE), "application/json");
  assert.equal(isDismissed(first), false);
  markDismissed(first);
  assert.deepEqual(JSON.parse(globalThis.localStorage.getItem(NOTICE_DISMISS_KEY)), ["2026-12-29-a"]);
  assert.equal(isDismissed(first), true);
  const second = parseNotice(json({ ...NOTICE, id: "2026-12-30-b" }), "application/json");
  assert.equal(isDismissed(second), false, "a new notice must not inherit the old dismissal");
  store.clear();
});

test("a notice marked dismissible:false is never counted as dismissed", () => {
  store.clear();
  const fixed = parseNotice(json({ ...NOTICE, dismissible: false }), "application/json");
  markDismissed(fixed);
  assert.equal(isDismissed(fixed), false);
  store.clear();
});

// --- 띠 그리기 -------------------------------------------------------------
// 이 저장소에는 jsdom 이 없다. buildNotice 가 쓰는 만큼만 흉내 낸다.
function fakeDoc() {
  const make = (tag) => ({
    tag,
    children: [],
    attrs: {},
    textContent: "",
    className: "",
    // innerHTML 을 쓰면 그 자리에서 터진다 - 운영자가 쓴 글은 절대 HTML 로 들어가면 안 된다.
    set innerHTML(value) { throw new Error(`innerHTML was used: ${value}`); },
    appendChild(child) { this.children.push(child); return child; },
    setAttribute(key, value) { this.attrs[key] = String(value); },
    querySelector(selector) {
      const want = selector.replace(".", "");
      const hit = (node) => (node.className === want ? node
        : node.children.reduce((found, kid) => found || hit(kid), null));
      return hit(this);
    },
  });
  return { createElement: make };
}

// startNotice/mount 까지 돌리기 위한, 조금 더 자란 문서 흉내.
function liveDoc() {
  const doc = {};
  const node = (tag) => {
    const self = {
      tag,
      id: "",
      className: "",
      tagType: "",
      children: [],
      attrs: {},
      handlers: {},
      textContent: "",
      isConnected: false,
      offsetHeight: 60,
      style: { props: {}, setProperty(key, value) { this.props[key] = value; } },
      classList: {
        names: new Set(),
        add(name) { this.names.add(name); },
        remove(name) { this.names.delete(name); },
        contains(name) { return this.names.has(name); },
      },
      set innerHTML(value) { throw new Error(`innerHTML was used: ${value}`); },
      setAttribute(key, value) { self.attrs[key] = String(value); },
      appendChild(child) { self.children.push(child); child.isConnected = true; return child; },
      insertBefore(child) { self.children.unshift(child); child.isConnected = true; return child; },
      addEventListener(type, fn) { self.handlers[type] = fn; },
      remove() {
        self.isConnected = false;
        for (const parent of [doc.body, doc.head]) {
          const at = parent.children.indexOf(self);
          if (at >= 0) parent.children.splice(at, 1);
        }
      },
      querySelector(selector) {
        const want = selector.replace(".", "");
        const hit = (n) => (n.className === want ? n : n.children.reduce((found, kid) => found || hit(kid), null));
        return hit(self);
      },
      get firstChild() { return self.children[0] || null; },
    };
    return self;
  };
  doc.createElement = node;
  doc.body = node("body");
  doc.head = node("head");
  doc.documentElement = node("html");
  doc.documentElement.lang = "en";
  doc.body.isConnected = true;
  doc.head.isConnected = true;
  // 실제 index.html 처럼 body 에 이미 무언가 들어 있어야, "맨 앞에 넣는다"는 주장이 뜻을 가진다.
  doc.body.appendChild(node("header"));
  doc.getElementById = (id) => {
    const hit = (n) => (n.id === id ? n : n.children.reduce((found, kid) => found || hit(kid), null));
    return hit(doc.body) || hit(doc.head);
  };
  doc.addEventListener = () => {};
  return doc;
}

const flatten = (node, out = []) => {
  out.push(node);
  node.children.forEach((kid) => flatten(kid, out));
  return out;
};

test("the strip is built from textContent only, with the level and a close button", () => {
  const notice = parseNotice(json({ ...NOTICE, level: "warn", title_ko: "점검" }), "application/json");
  const strip = buildNotice(fakeDoc(), notice, "ko");
  assert.equal(strip.tag, "div");
  assert.equal(strip.id, NOTICE_ELEMENT_ID);
  assert.equal(strip.attrs.role, "note");
  assert.equal(strip.attrs["data-level"], "warn");
  const nodes = flatten(strip);
  assert.ok(nodes.some((n) => n.textContent === "점검"), "the title is shown");
  assert.ok(nodes.some((n) => n.textContent === "서버를 손봤습니다"), "the message is shown");
  const close = strip.querySelector(".site-notice-close");
  assert.ok(close, "a dismissible notice has a close button");
  assert.equal(close.attrs["aria-label"], "닫기");
});

test("markup in an operator's message stays text", () => {
  const notice = parseNotice(json({ id: "x", message_en: '<img src=x onerror="alert(1)">' }), "application/json");
  const strip = buildNotice(fakeDoc(), notice, "en");
  const shown = flatten(strip).find((n) => n.className === "site-notice-message");
  assert.equal(shown.textContent, '<img src=x onerror="alert(1)">');
});

test("an external link opens safely; dismissible:false drops the close button", () => {
  const notice = parseNotice(
    json({ ...NOTICE, link: "https://example.org/x", link_label_en: "Details", dismissible: false }),
    "application/json",
  );
  const strip = buildNotice(fakeDoc(), notice, "en");
  const link = strip.querySelector(".site-notice-link");
  assert.equal(link.href, "https://example.org/x");
  assert.equal(link.textContent, "Details");
  assert.equal(link.target, "_blank");
  assert.equal(link.rel, "noopener noreferrer");
  assert.equal(strip.querySelector(".site-notice-close"), null);
});

// --- 배선 -----------------------------------------------------------------

test("index.html loads the notice module, and the example file parses", () => {
  const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.match(html, /<script type="module" src="\.\/lib\/notice\.js\?v=[^"]+"><\/script>/);
  const example = readFileSync(new URL("../notice.example.json", import.meta.url), "utf8");
  const parsed = parseNotice(example, "application/json");
  assert.ok(parsed && parsed.id, "notice.example.json must be a usable notice");
  assert.ok(textFor(parsed, "ko").message, "the example carries Korean text");
  assert.ok(textFor(parsed, "en").message, "the example carries English text");
});

test("startNotice never throws and renders nothing when there is no usable notice", async () => {
  const reply = (body, type, ok = true) => async () => ({
    ok,
    headers: { get: () => type },
    text: async () => body,
  });
  const cases = [
    reply("<!doctype html><html></html>", "text/html"),
    reply("", "application/json"),
    reply("{ broken", "application/json"),
    reply(json({ message_ko: "id 가 없다" }), "application/json"),
    reply("{}", "application/json", false),
    async () => { throw new Error("offline"); },
    async () => null,
  ];
  for (const fetcher of cases) {
    const doc = liveDoc();
    assert.equal(await startNotice(doc, fetcher), null);
    assert.equal(doc.getElementById(NOTICE_ELEMENT_ID), null);
    assert.equal(doc.body.classList.contains(NOTICE_BODY_CLASS), false);
  }
  // 브라우저가 아니면(document 가 없으면) 아무 일도 하지 않는다.
  assert.equal(await startNotice(null, async () => ({ ok: true })), null);
});

test("startNotice mounts the strip, and the close button really records the dismissal", async () => {
  store.clear();
  const doc = liveDoc();
  const fetcher = async () => ({
    ok: true,
    headers: { get: () => "application/json" },
    text: async () => json(NOTICE),
  });
  const shown = await startNotice(doc, fetcher);
  assert.equal(shown.id, "2026-12-29-a");
  const strip = doc.getElementById(NOTICE_ELEMENT_ID);
  assert.ok(strip, "the strip is in the document");
  assert.equal(doc.body.children[0], strip, "it is the first thing in <body>");
  assert.equal(doc.body.classList.contains(NOTICE_BODY_CLASS), true);
  assert.ok(doc.head.children.some((n) => n.tag === "style"), "its stylesheet was injected");

  strip.querySelector(".site-notice-close").handlers.click();
  assert.equal(doc.getElementById(NOTICE_ELEMENT_ID), null, "the strip is gone");
  assert.equal(doc.body.classList.contains(NOTICE_BODY_CLASS), false, "the body class is cleared");
  assert.equal(doc.documentElement.style.props[NOTICE_HEIGHT_VAR], "0px", "the height variable is reset");
  assert.equal(isDismissed(shown), true, "the dismissal was written down");

  // 다시 열어도 같은 공지는 뜨지 않는다.
  const again = liveDoc();
  assert.equal(await startNotice(again, fetcher), null);
  assert.equal(again.getElementById(NOTICE_ELEMENT_ID), null);
  store.clear();
});
