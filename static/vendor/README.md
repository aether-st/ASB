# Сторонние библиотеки (vendored)

| Файл | Источник | Версия | Лицензия |
|---|---|---|---|
| `html5-qrcode.min.js` | https://unpkg.com/html5-qrcode@2.3.8/html5-qrcode.min.js | 2.3.8 | Apache-2.0 (проект [mebjas/html5-qrcode](https://github.com/mebjas/html5-qrcode)) |

Почему локально, а не с CDN:

* приложение заявлено как локальное и работающее без интернета — сканирование штрихкода
  не должно ломаться при отсутствии сети;
* внешний `<script src="https://unpkg.com/...">` означает исполнение чужого кода в окне
  приложения (риск цепочки поставок) и не проходит Content-Security-Policy `script-src 'self'`.

Контрольная сумма (sha256) — при обновлении версии обязательно обновить обе строки:

```
660b12437b1d747e3e68b8be0685c08cb728140110ad213f167b14b66f8b1d8e  html5-qrcode.min.js
```

Обновление:

```bash
curl -sS -o static/vendor/html5-qrcode.min.js https://unpkg.com/html5-qrcode@<версия>/html5-qrcode.min.js
sha256sum static/vendor/html5-qrcode.min.js
```
