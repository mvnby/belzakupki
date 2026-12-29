// Run with playwright-core and Chromium installed: node --test tests/manual_page_browser.test.cjs
// All procurement URLs are synthetic and intercepted before any external request.
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright-core");
const script = fs.readFileSync(path.resolve(__dirname, "../ops/honor/manual/read-page.js"), "utf8");
const gos = "https://goszakupki.by/tenders/posted?token=secret";
const ice = "https://icetrade.by/search/auctions";
const gosRow = (id, attrs = "") => `<tr ${attrs}><td>${id}</td>
  <td>Витебск <span style="display:none">secret</span><br>
  <a href="/marketing/view/${id}/?session=secret#details">Конд<span class="hlt">ицион</span>ер<span style="opacity:0">secret</span></a></td>
  <td>Тип</td><td>Подача предложений</td><td>31.12.2026<br>23:59</td></tr>`;
let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser.close(); });

async function read(url, html) {
  const page = await browser.newPage({ viewport: { width: 400, height: 300 } });
  try {
    let calls = 0;
    await page.route("**/*", route => {
      calls++;
      if (calls > 1 || route.request().url() !== url) return route.abort();
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: html });
    });
    await page.goto(url);
    const before = await page.content();
    const result = await page.evaluate(script);
    assert.equal(await page.content(), before);
    assert.equal(page.url(), url);
    assert.equal(calls, 1);
    assert.doesNotMatch(JSON.stringify(result), /secret/);
    return result;
  } finally { await page.close(); }
}

test("Goszakupki includes off-screen rows but excludes hidden fields and links", async () => {
  const html = `<div style="height:600px"></div><table><tbody>
    ${gosRow(1)}${gosRow(1)}${gosRow(2, "hidden")}${gosRow(3, 'style="opacity:0"')}
    ${gosRow(4, 'style="visibility:hidden"')}${gosRow(5, 'aria-hidden="true"')}
    ${gosRow(6).replace("/marketing", "https://goszakupki.by.example/marketing")}
    ${gosRow(7).replace("/marketing", "https://x@goszakupki.by/marketing")}
    ${gosRow(8).replace("/marketing", "/private")}
    ${gosRow(9).replace("31.12.2026", "???")}
  </tbody></table>`;
  assert.deepEqual(await read(gos, html), { source: "goszakupki_by", rows: [
    { url: "https://goszakupki.by/marketing/view/1", title: "Кондиционер",
      customer_name: "Витебск", status: "Подача предложений", deadline: "31.12.2026 23:59" },
  ] });
});

test("IceTrade only exports the public listing table", async () => {
  const row = `<tr><td><a href="/tenders/all/view/12">Монтаж сплит-систем</a></td>
    <td>ООО Сервис<input value="secret"></td><td></td><td>12</td><td>100</td><td>01.01.2027 17:30:59</td></tr>`;
  assert.deepEqual(await read(ice, `<table>${row.replace("12", "13")}</table><table id="auctions-list">${row}</table>`),
    { source: "icetrade_by", rows: [{ url: "https://icetrade.by/tenders/all/view/12",
      title: "Монтаж сплит-систем", customer_name: "ООО Сервис", status: "posted", deadline: "01.01.2027 17:30:59" }] });
});

test("Reject unrelated documents, challenges, hidden results and oversized pages", async () => {
  const table = `<table>${gosRow(10)}</table>`;
  for (const [url, html] of [
    ["https://goszakupki.by/account", table], ["https://goszakupki.by.example/tenders/posted", table],
    ["http://goszakupki.by/tenders/posted", table], [gos, "<title>CAPTCHA</title>" + table],
    [gos, '<input type="password">' + table], [gos, '<div hidden>' + table + '</div>'],
    [gos, '<table>' + Array.from({ length: 101 }, (_, i) => gosRow(i + 1)).join("") + '</table>'],
  ]) {
    const result = await read(url, html);
    assert.ok(result.error);
    assert.equal(result.rows, undefined);
  }
});
