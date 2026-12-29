// Evaluated in the top-level WebView2 document only after a manual click.
// Return public listing fields only. Never return HTML, query strings or form values.
(() => {
  "use strict";
  const page = new URL(location.href);
  const gos = page.origin === "https://goszakupki.by" && /^\/tenders\/posted\/?$/.test(page.pathname);
  const ice = page.origin === "https://icetrade.by" && /^\/search\/auctions\/?$/.test(page.pathname);
  if (window !== window.top || page.username || page.password || (!gos && !ice)) {
    return { error: "Откройте список закупок на Госзакупках или IceTrade." };
  }

  const visible = element => {
    if (!element || element.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
    if (element.checkVisibility && !element.checkVisibility({ opacityProperty: true, visibilityProperty: true })) {
      return false;
    }
    const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(element).visibility === "visible";
  };

  const blockers = '[role="dialog"][aria-modal="true"],dialog[open],input[type="password"],' +
    'iframe[src*="captcha" i],.g-recaptcha,.h-captcha,.cf-turnstile';
  if (/^(captcha|капча|проверка безопасности|verification|вход|авторизация|login|access denied)/i.test(document.title.trim())
      || Array.from(document.querySelectorAll(blockers)).some(visible)) {
    return { error: "Завершите проверку на сайте и откройте результаты поиска." };
  }

  // Read rendered text, keeping split highlights together and excluding hidden
  // descendants (including opacity:0 text that innerText can otherwise expose).
  function text(root, stopAt) {
    if (!visible(root)) return "";
    const tree = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    let value = "";
    for (let node = tree.nextNode(); node && node !== stopAt; node = tree.nextNode()) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (visible(node.parentElement) && !node.parentElement.closest('input,textarea,select,script,style')) {
          value += node.nodeValue;
        }
      } else if (node.tagName === "BR" || getComputedStyle(node).display === "block") {
        value += " ";
      }
    }
    return value.replace(/\s+/g, " ").trim();
  }

  // Match belzakupki's canonical procurement paths. The API validates again.
  const path = gos
    ? /^\/(?:marketing|etrade|request|single-source|single-source-reference|limited|auction|other|two-stage-first|two-stage-second)\/view\/[1-9]\d*\/?$/
    : /^\/tenders\/all\/view\/[1-9]\d*\/?$/;
  const rows = [];
  const seen = new Set();
  for (const tr of document.querySelectorAll(gos ? "table tbody tr" : "table#auctions-list tbody tr")) {
    if (!visible(tr) || tr.querySelector("th") || tr.cells.length < (gos ? 5 : 6)) continue;
    const cell = tr.cells[gos ? 1 : 0];
    const link = Array.from(cell.querySelectorAll("a[href]")).find(a =>
      visible(a) && a.protocol === "https:" && a.origin === page.origin &&
      !a.username && !a.password && path.test(a.pathname));
    if (!link) continue;
    const url = page.origin + link.pathname.replace(/\/$/, "");
    const title = text(link);
    const customer_name = gos ? text(cell, link) : text(tr.cells[1]);
    const deadline = text(tr.cells[gos ? 4 : 5]).match(/\b\d{2}\.\d{2}\.\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\b/)?.[0];
    const status = gos ? text(tr.cells[3]) : "posted";
    if (!title || !customer_name || !deadline || !status || seen.has(url)) continue;
    if (url.length > 1000 || title.length > 1000 || customer_name.length > 500 || status.length > 64) continue;
    seen.add(url);
    rows.push({ url, title, customer_name, deadline, status });
    if (rows.length > 100) {
      return { error: "На странице больше 100 закупок. Уменьшите число строк в настройках поиска." };
    }
  }
  if (!rows.length) return { error: "Нет видимых закупок со сроком подачи. Проверьте страницу поиска." };
  return { source: gos ? "goszakupki_by" : "icetrade_by", rows };
})()
