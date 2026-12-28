# ZONDik ↔ SEO Zond: протокол модуля (версія протоколу 1)

Модуль: `ua.seozond.zondik` (Chrome Native Messaging). Розширення під'єднується так:

```js
const port = chrome.runtime.connectNative('ua.seozond.zondik');
port.postMessage({ id: 1, type: 'ping', v: 1 });
port.onMessage.addListener(msg => { /* msg.id — той самий id, що в запиті */ });
```

Потрібен дозвіл `"nativeMessaging"` у manifest.json розширення. У `allowed_origins` модуля вбудовано ID `fhdglnejelpalmeiakhoohbeejcllcno`; додаткові ID (тестові збірки) можна вписати в SEO Zond → Інтеграції → Плагін ZONDik.

Кожна відповідь має `id` із запиту та `ok: true|false`. При `ok: false` є `error`:

| error | значення |
|---|---|
| `no_crawl` | немає жодного завершеного сканування |
| `url_not_found` | сторінки немає в жодному скануванні |
| `bad_url` | адреса не http(s) |
| `unknown_request` | невідомий `type` |
| `bad_request` / `too_large` | зіпсований запит / запит понад 4 МБ або відповідь понад 1 МБ |
| `app_not_found` / `launch_failed` | не вдалося запустити SEO Zond (`open`, `recrawl`, `crawl_start`) |

Дані беруться з найновішого завершеного сканування, де є ця адреса. Адреса нормалізується; якщо точного збігу немає, пробуються варіанти зі слешем / без і з www / без — знайдений варіант повертається в `url`, а запитаний — у `requested`. У старих файлах (до 1.2) нових даних немає — такі поля дорівнюють `null`. Налаштування сканування (cookie, проксі, ключі) модуль не повертає ніколи.

## ping
`{"id":1,"type":"ping"}` → `{"id":1,"ok":true,"app":"SEO ZOND","version":"1.2.0","protocol":1}`

## page
`{"id":2,"type":"page","url":"https://site.ua/a/"}` →
```json
{"id":2,"ok":true,"url":"https://site.ua/a","requested":"https://site.ua/a/","crawl":"20261222-184000_site.ua","crawl_date":"2026-12-22T18:40:00",
 "code":301,"final":200,"final_url":"https://site.ua/b","redirects":1,"chain":[{"url":"https://site.ua/a","code":301},{"url":"https://site.ua/b","code":200}],
 "error":null,"title":"…","canonical":"…","noindex_meta":false,"x_robots":null,
 "indexable":"Ні","index_reason":"не 200 (301)","click_depth":2,"path":["https://site.ua/","https://site.ua/cat"],
 "inlinks":14,"inlink_pages":9,"in_sitemap":true,"title_duplicates":{"count":2,"urls":["https://site.ua/c"]},
 "similar":[{"url":"https://site.ua/a-copy","verdict":"Дубль","similarity":0.97},{"url":"https://site.ua/a-red","verdict":"Уточнення","similarity":0.95}],"recrawled_at":null}
```
`click_depth`: число, `"—"` (посилання не сканувались) або `"не знайдено"`. `chain` — порожній без редиректів; крок JS-редиректу має `"code":null,"via":"js"`. `in_sitemap`: `true` / `false` / `null` (sitemap не знайдено). `similar` — масив усіх схожих сторінок вище порогу схожості (до 20 найближчих), від найбільшої ймовірності дубля: `{url, verdict, similarity, score}`, де `score` — ймовірність дубля 0–100. `null` — «Семантику» для цього сканування не запускали; `[]` — запускали, схожих немає. У скануваннях, проаналізованих до 1.2.3, у масиві лише одна найсхожіша сторінка.

## links
`{"id":7,"type":"links","v":1,"urls":["https://site.ua/a","https://site.ua/x"],"offset":0}` →
```json
{"id":7,"ok":true,"crawl":"…","crawl_date":"…","items":[
  {"url":"https://site.ua/a","code":301,"final":200,"to":"https://site.ua/b","noindex":false,"indexable":false,"pages":312},
  {"url":"https://site.ua/x","code":404,"final":404,"noindex":false,"indexable":false,"pages":3},
  {"url":"https://other.com/","code":403,"final":403,"unverified":true,"external":true,"pages":1},
  {"url":"https://site.ua/new","found":false}]}
```
`pages` — на скількох сторінках є посилання на цю адресу. `unverified: true` — чужий сайт відповів 401/403/429/999 («не вдалося перевірити»). `error` — тип помилки без відповіді. Якщо відповідь більша за ~900 КБ, вона приходить частинами: є `"next": N` — повторіть запит з `"offset": N`.

## inlinks
`{"id":3,"type":"inlinks","url":"…","offset":0}` → `{"ok":true,"url":"…","items":[{"from":"…","anchor":"…","image":false,"zone":"Верх","rel":"nofollow","count":1}],"total":540,"offset":0,"next":200}` — порціями по 200. `zone` — у якій третині сторінки стоїть посилання: «Верх», «Середина» або «Низ» (за місцем серед усіх посилань сторінки; у файлах 1.2.0 — старі значення «Меню», «Текст», «Підвал», «Хлібні крихти»).

## open
`{"id":4,"type":"open","url":"…"}` → `{"ok":true,"started":true}`. Відкриває SEO Zond на цій сторінці (`SEO_ZOND --open-url URL`); якщо вікно вже відкрите — переходить у ньому, другу копію не запускає.

## recrawl
`{"id":5,"type":"recrawl","url":"…"}` → `{"ok":true,"started":true}`. У фоні сканує одну сторінку й оновлює її в останньому скануванні (за кілька секунд `page` поверне нові дані та `recrawled_at`).

## crawl_start
`{"id":6,"type":"crawl_start","url":"https://site.ua/any/page"}` → `{"ok":true,"started":true,"crawl":"20261224-150256_site.ua","url":"https://site.ua/"}`.
Фонове сканування всього сайту (Spider від кореня, налаштування користувача, без правил Include). Якщо цей сайт уже сканується — `{"ok":true,"started":false,"already_running":true,"crawl":"…"}`.

## crawl_status
`{"id":8,"type":"crawl_status","crawl":"20261224-150256_site.ua"}` або `{"id":8,"type":"crawl_status","url":"https://site.ua/"}` →
```json
{"id":8,"ok":true,"crawl":"…","status":"running","alive":true,"phase":"crawl","processed":120,"total":480,"start_url":"https://site.ua/","crawl_date":"…"}
```
`status`: `starting` (файл ще не створено), `running`, `paused`, `interrupted`, `finished`, `stopped`. `phase` після обходу: `links` (перевірка кодів посилань), `analyze`, `done`. За `url` повертається поточне сканування сайту або останнє.
