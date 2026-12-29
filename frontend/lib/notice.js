/**
 * 사이트 공지 띠.
 *
 * 운영자는 서버에서 /opt/protein_pipeline/frontend/notice.json 한 파일만 고치면 된다.
 * 배포(git checkout --force + git clean -fd)는 그 파일을 건드리지 않는다 —
 * .gitignore 의 `*.json` 에 걸려 추적 대상이 아니고, clean 에 -x 가 없기 때문이다.
 *
 * 주의: 운영 Caddy 는 없는 경로에 404 가 아니라 200 + index.html 을 돌려준다.
 * 그래서 notice.json 이 없을 때 fetch 는 성공하고 본문은 HTML 이다.
 * parseNotice 는 그 경우를 "공지 없음"으로 다루며 절대 예외를 던지지 않는다.
 *
 * 이 파일은 app.js 와 독립이다. index.html 이 자기 <script type="module"> 로 직접 읽으므로
 * 로그인 전이든 app.js 가 죽었든 공지는 뜬다.
 */

export const NOTICE_URL = "./notice.json";
export const NOTICE_DISMISS_KEY = "kbf.notice.dismissed.v1";
export const NOTICE_LEVELS = ["info", "warn", "critical"];
export const NOTICE_HEIGHT_VAR = "--kbf-notice-h";
export const NOTICE_ELEMENT_ID = "kbfSiteNotice";
export const NOTICE_BODY_CLASS = "has-site-notice";

const CLOSE_LABEL = { ko: "닫기", en: "Close" };
const REGION_LABEL = { ko: "사이트 공지", en: "Site notice" };

const text = (value) => (typeof value === "string" ? value.trim() : "");

/** 알 수 없는 level 은 info 로 떨어뜨린다 — 운영자 오타가 띠를 못 뜨게 만들면 안 된다. */
export function normaliseLevel(value) {
  const level = text(value).toLowerCase();
  return NOTICE_LEVELS.includes(level) ? level : "info";
}

export const FALLBACK_BASE = "https://rapid.kbiofoundry.kr/";

const baseHref = (base) => base || globalThis.location?.href || FALLBACK_BASE;

/**
 * http(s) 로 풀리는 주소만 허용하고, 푼 절대 주소를 돌려준다.
 *
 * 앞글자만 보고 판단하면 안 된다: "/\\evil.com" 은 "/" 로 시작하지만 브라우저는
 * 역슬래시를 슬래시로 읽어 https://evil.com 으로 간다. URL 로 풀어 버리면
 * 그런 주소는 '외부'로 정확히 드러나고, javascript: 같은 스킴은 그대로 걸러진다.
 */
export function safeLink(value, base) {
  const raw = text(value);
  if (!raw) return "";
  let url;
  try {
    url = new URL(raw, baseHref(base));
  } catch {
    return "";
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return "";
  return url.href;
}

/** 사이트 밖으로 나가는 주소인지. 그런 주소만 새 탭 + noopener 로 연다. */
export function isExternalLink(href, base) {
  if (!href) return false;
  try {
    return new URL(href, baseHref(base)).origin !== new URL(baseHref(base)).origin;
  } catch {
    return false;
  }
}

const field = (entry, base, lang) => {
  const wanted = text(entry[`${base}_${lang}`]);
  if (wanted) return wanted;
  const other = lang === "ko" ? "en" : "ko";
  return text(entry[`${base}_${other}`]) || text(entry[base]);
};

/** 한 항목을 공지로 정규화한다. 쓸 수 없으면 null. */
function toNotice(entry) {
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) return null;
  const id = text(entry.id);
  if (!id) return null;
  const hasMessage = ["message_ko", "message_en", "message", "title_ko", "title_en", "title"]
    .some((key) => text(entry[key]));
  if (!hasMessage) return null;
  return {
    id,
    level: normaliseLevel(entry.level),
    title_ko: text(entry.title_ko), title_en: text(entry.title_en), title: text(entry.title),
    message_ko: text(entry.message_ko), message_en: text(entry.message_en), message: text(entry.message),
    link: safeLink(entry.link),
    link_label_ko: text(entry.link_label_ko),
    link_label_en: text(entry.link_label_en),
    link_label: text(entry.link_label),
    starts_at: text(entry.starts_at),
    ends_at: text(entry.ends_at),
    dismissible: entry.dismissible !== false,
  };
}

const moment = (value) => {
  const at = Date.parse(value);
  return Number.isNaN(at) ? null : at;
};

/** starts_at / ends_at 창 안인지. 읽을 수 없는 날짜는 제한이 없는 것으로 본다. */
export function isActive(notice, now = Date.now()) {
  if (!notice) return false;
  const from = moment(notice.starts_at);
  if (from !== null && now < from) return false;
  const until = moment(notice.ends_at);
  if (until !== null && now >= until) return false;
  return true;
}

/**
 * 응답 본문을 공지로 바꾼다. 공지가 없거나 본문이 공지가 아니면 null.
 * 어떤 입력에도 예외를 던지지 않는다.
 */
function activeNotices(body, contentType, now) {
  const payload = text(body);
  if (!payload) return [];
  // Caddy 의 SPA 폴백(200 + index.html)과 그 밖의 비(非)JSON 응답을 먼저 거른다.
  if (contentType && !/\bjson\b/i.test(contentType)) return [];
  if (payload[0] !== "{" && payload[0] !== "[") return [];
  let raw;
  try {
    raw = JSON.parse(payload);
  } catch {
    return [];
  }
  let entries;
  if (Array.isArray(raw)) entries = raw;
  else if (raw && Array.isArray(raw.notices)) entries = raw.notices;
  else entries = [raw];
  return entries.map(toNotice).filter((notice) => notice && isActive(notice, now));
}

/** 지금 띄울 수 있는 공지 전부. 없으면 빈 배열. */
export function parseNotices(body, contentType = "", now = Date.now()) {
  return activeNotices(body, contentType, now);
}

/** 지금 띄울 수 있는 첫 공지. 없으면 null. */
export function parseNotice(body, contentType = "", now = Date.now()) {
  return activeNotices(body, contentType, now)[0] || null;
}

/**
 * 아직 닫지 않은 첫 공지를 고른다.
 *
 * 닫기 판정을 고르기 전에 하지 않으면, 사용자가 예전 공지를 닫아 둔 것 때문에
 * 그 뒤에 올린 새 공지까지 묻힌다.
 */
export function pickNotice(notices, storage = store()) {
  for (const notice of notices || []) {
    if (!isDismissed(notice, storage)) return notice;
  }
  return null;
}

/** 화면에 쓸 ko/en 문구를 고른다. 한쪽만 채워져 있으면 그쪽을 쓴다. */
export function textFor(notice, lang) {
  const want = lang === "ko" ? "ko" : "en";
  return {
    title: field(notice, "title", want),
    message: field(notice, "message", want),
    linkLabel: field(notice, "link_label", want) || notice.link,
  };
}

const store = () => {
  try {
    return globalThis.localStorage || null;
  } catch {
    return null;
  }
};

/** 닫아 둔 id 목록. 예전에 쓰던 홑값도 읽어 준다. */
export function dismissedIds(storage = store()) {
  if (!storage) return [];
  let raw;
  try {
    raw = storage.getItem(NOTICE_DISMISS_KEY);
  } catch {
    return [];
  }
  const value = text(raw);
  if (!value) return [];
  if (value[0] !== "[") return [value];
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.filter((id) => text(id)) : [];
  } catch {
    return [];
  }
}

export function isDismissed(notice, storage = store()) {
  if (!notice || !notice.dismissible) return false;
  return dismissedIds(storage).includes(notice.id);
}

export function markDismissed(notice, storage = store()) {
  if (!notice || !storage) return false;
  const kept = dismissedIds(storage).filter((id) => id !== notice.id);
  kept.push(notice.id);
  try {
    // 저장소가 꽉 차지 않도록 최근 것만 남긴다.
    storage.setItem(NOTICE_DISMISS_KEY, JSON.stringify(kept.slice(-20)));
    return true;
  } catch {
    return false;
  }
}

const STYLE = `
#${NOTICE_ELEMENT_ID} {
  position: sticky;
  top: 0;
  z-index: 21;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 10px clamp(16px, 2.2vw, 40px);
  border-bottom: 1px solid rgba(201, 109, 87, 0.42);
  background: #fff3e8;
  color: #8a301b;
  font-size: 13px;
  line-height: 1.5;
}
#${NOTICE_ELEMENT_ID}[data-level="info"] {
  border-bottom-color: rgba(24, 41, 46, 0.14);
  background: #e8f7f4;
  color: #10484a;
}
#${NOTICE_ELEMENT_ID}[data-level="critical"] {
  border-bottom-color: #d9480f;
  background: #fde8e0;
  color: #8a1f0b;
}
#${NOTICE_ELEMENT_ID} .site-notice-body { flex: 1 1 auto; min-width: 0; }
/* 운영자가 긴 글을 붙여 넣어도 화면을 덮지 않는다. */
#${NOTICE_ELEMENT_ID} { max-height: 40vh; overflow-y: auto; }
#${NOTICE_ELEMENT_ID} .site-notice-title { font-weight: 700; }
#${NOTICE_ELEMENT_ID} .site-notice-message { white-space: pre-wrap; overflow-wrap: anywhere; }
#${NOTICE_ELEMENT_ID} .site-notice-link { color: inherit; font-weight: 600; }
#${NOTICE_ELEMENT_ID} .site-notice-close {
  flex: 0 0 auto;
  min-width: 28px;
  height: 28px;
  padding: 0 8px;
  border: 1px solid currentColor;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font-size: 12px;
  cursor: pointer;
}
body.${NOTICE_BODY_CLASS} .topbar { top: var(${NOTICE_HEIGHT_VAR}, 0px); }
body.${NOTICE_BODY_CLASS} .copilot-drawer { top: calc(78px + var(${NOTICE_HEIGHT_VAR}, 0px)); }
/* styles.css 는 720px 아래에서 서랍을 70px 에 둔다. 그 기준선을 그대로 따라간다. */
@media (max-width: 720px) {
  body.${NOTICE_BODY_CLASS} .copilot-drawer { top: calc(70px + var(${NOTICE_HEIGHT_VAR}, 0px)); }
}
/* theme.css 의 .login-gate 는 calc(100vh - 160px) 다. 띠 높이만큼 더 줄여야 스크롤바가 안 생긴다. */
body.${NOTICE_BODY_CLASS} .login-gate { min-height: calc(100vh - 160px - var(${NOTICE_HEIGHT_VAR}, 0px)); }
/* theme.css 가 76px 로 잡아 둔 앵커 여백도 띠만큼 밀어야 제목이 상단바에 가리지 않는다. */
body.${NOTICE_BODY_CLASS} .app-shell { scroll-margin-top: calc(76px + var(${NOTICE_HEIGHT_VAR}, 0px)); }
body.${NOTICE_BODY_CLASS}[data-session="active"] #${NOTICE_ELEMENT_ID} { margin-left: var(--nav-width); }
@media (max-width: 980px) {
  body.${NOTICE_BODY_CLASS}[data-session="active"] #${NOTICE_ELEMENT_ID} { margin-left: 0; }
}
`;

/** 띠 요소를 만든다. 텍스트는 전부 textContent 로만 넣는다. */
export function buildNotice(doc, notice, lang) {
  const { title, message, linkLabel } = textFor(notice, lang);
  const strip = doc.createElement("div");
  strip.id = NOTICE_ELEMENT_ID;
  strip.setAttribute("role", "note");
  strip.setAttribute("data-level", notice.level);
  strip.setAttribute("aria-label", lang === "ko" ? REGION_LABEL.ko : REGION_LABEL.en);

  const body = doc.createElement("div");
  body.className = "site-notice-body";
  if (title) {
    const head = doc.createElement("div");
    head.className = "site-notice-title";
    head.textContent = title;
    body.appendChild(head);
  }
  if (message) {
    const line = doc.createElement("div");
    line.className = "site-notice-message";
    line.textContent = message;
    body.appendChild(line);
  }
  if (notice.link) {
    const link = doc.createElement("a");
    link.className = "site-notice-link";
    link.href = notice.link;
    link.textContent = linkLabel;
    if (isExternalLink(notice.link)) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    body.appendChild(link);
  }
  strip.appendChild(body);

  if (notice.dismissible) {
    const close = doc.createElement("button");
    close.type = "button";
    close.className = "site-notice-close";
    close.textContent = "\u00d7";
    close.setAttribute("aria-label", lang === "ko" ? CLOSE_LABEL.ko : CLOSE_LABEL.en);
    strip.appendChild(close);
  }
  return strip;
}

/** <html lang> 을 먼저 보고, 없으면 app.js 가 쓰는 localStorage 키를 본다. */
export function currentLang(doc = globalThis.document, storage = store()) {
  // 사용자가 고른 언어가 먼저다. index.html 은 lang="en" 으로 고정 출발하므로,
  // app.js 가 뜨기 전이나 app.js 가 죽은 뒤에는 <html lang> 만 봐서는 한국어를 알 수 없다.
  try {
    const chosen = text(storage && storage.getItem("kbf.lang")).toLowerCase();
    if (chosen === "ko" || chosen === "en") return chosen;
  } catch {
    /* 저장소를 못 읽으면 문서의 lang 으로 간다. */
  }
  const fromDoc = text(doc && doc.documentElement && doc.documentElement.lang).toLowerCase();
  if (fromDoc.startsWith("ko")) return "ko";
  return "en";
}

const BASE_SCROLL_PADDING = 76;

function measure(doc, strip) {
  const height = strip && strip.isConnected ? strip.offsetHeight : 0;
  doc.documentElement.style.setProperty(NOTICE_HEIGHT_VAR, `${height}px`);
  // scroll-padding-top 은 html 에 걸려 있어 body 클래스로는 못 덮는다. 여기서 직접 민다.
  doc.documentElement.style.scrollPaddingTop = `${BASE_SCROLL_PADDING + height}px`;
}

function mount(doc, notice) {
  let strip = null;
  const stop = [];
  const take_down = () => {
    stop.forEach((off) => {
      try {
        off();
      } catch {
        /* 내려가는 길에 난 오류로 페이지를 망가뜨리지 않는다. */
      }
    });
    stop.length = 0;
    doc.body.classList.remove(NOTICE_BODY_CLASS);
    doc.documentElement.style.setProperty(NOTICE_HEIGHT_VAR, "0px");
    doc.documentElement.style.scrollPaddingTop = `${BASE_SCROLL_PADDING}px`;
  };
  const draw = () => {
    const previous = doc.getElementById(NOTICE_ELEMENT_ID);
    if (previous) previous.remove();
    strip = buildNotice(doc, notice, currentLang(doc));
    const close = strip.querySelector(".site-notice-close");
    if (close) {
      close.addEventListener("click", () => {
        markDismissed(notice);
        strip.remove();
        take_down();
      });
    }
    doc.body.insertBefore(strip, doc.body.firstChild);
    doc.body.classList.add(NOTICE_BODY_CLASS);
    measure(doc, strip);
  };

  draw();

  // app.js 의 언어 전환은 <html lang> 을 바꾼다. 그걸 보고 다시 그린다.
  if (typeof globalThis.MutationObserver === "function") {
    const watch = new globalThis.MutationObserver(() => {
      if (doc.getElementById(NOTICE_ELEMENT_ID)) draw();
    });
    watch.observe(doc.documentElement, { attributes: true, attributeFilter: ["lang"] });
    stop.push(() => watch.disconnect());
  }
  if (typeof globalThis.ResizeObserver === "function") {
    const watch = new globalThis.ResizeObserver(() => measure(doc, doc.getElementById(NOTICE_ELEMENT_ID)));
    watch.observe(doc.body);
    stop.push(() => watch.disconnect());
  }
  if (typeof globalThis.addEventListener === "function") {
    const onResize = () => measure(doc, doc.getElementById(NOTICE_ELEMENT_ID));
    globalThis.addEventListener("resize", onResize);
    stop.push(() => globalThis.removeEventListener("resize", onResize));
  }
  return take_down;
}

/** 공지를 읽어 띠를 올린다. 무슨 일이 있어도 페이지를 막지 않는다. */
export async function startNotice(doc = globalThis.document, fetcher = globalThis.fetch) {
  if (!doc || typeof fetcher !== "function") return null;
  let notice = null;
  try {
    const res = await fetcher(NOTICE_URL, { cache: "no-store" });
    if (!res || !res.ok) return null;
    notice = pickNotice(parseNotices(await res.text(), res.headers?.get?.("content-type") || ""));
  } catch {
    return null;
  }
  if (!notice) return null;
  if (doc.getElementById(NOTICE_ELEMENT_ID)) return null;
  const style = doc.createElement("style");
  style.id = "kbfSiteNoticeStyle";
  style.textContent = STYLE;
  doc.head.appendChild(style);
  if (doc.body) mount(doc, notice);
  else doc.addEventListener("DOMContentLoaded", () => mount(doc, notice), { once: true });
  return notice;
}

// 브라우저에서만 스스로 돈다. node 테스트에서는 document 가 없어 아무 일도 하지 않는다.
if (typeof globalThis.document !== "undefined" && typeof globalThis.fetch === "function") {
  startNotice();
}
