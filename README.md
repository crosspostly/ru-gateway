# ru-gateway

HTTP-выход из России через Yandex Cloud Function. Без VPN, туннелей и TUN.

Функция `d4e2c9sj0brk7vr3vfl7` принимает POST JSON `{url, method, headers, body}`
и делает запрос из пула Яндекса (страна RU), возвращая `{status, headers, body_b64}`.
Без параметров отдаёт `{ip, country}`.

- `proxy.py` — код функции (Yandex Cloud Functions, python312, entrypoint `proxy.main`)
- `ruclient.py` — клиент: `RuGateway().fetch(url)` и `ru_route_handler()` для Playwright
- `shim.py` + `test_local.py` — локальная проверка без деплоя (15 проверок)

## Деплой (Cloud Shell)

```
curl -sLO https://raw.githubusercontent.com/crosspostly/ru-gateway/main/gateway.zip
yc serverless function version create --function-id d4e2c9sj0brk7vr3vfl7 \
  --runtime python312 --entrypoint proxy.main --source-path ./gateway.zip \
  --memory 512m --execution-timeout 60s
```
