# ops/testing: автоматические проверки до подключения SSP

Источник правды по пунктам и критериям - `docs/audit/pre_ssp_test_audit.md`. Здесь лежит то, что
проверяет эти пункты автоматически. Статусы в аудите обновляются вручную по JSON-отчёту (скрипты
ничего не пишут в репозиторий).

## Состав

| Файл | Назначение |
|---|---|
| `run_suite.py` | Запуск, guard-проверки, сводка, JSON-отчёт, коды выхода 0/1/2/3 |
| `scenarios.py` | Сценарии имитатора SSP, привязаны к ID аудита |
| `simclient.py` | HTTP-клиент (stdlib), генератор OpenRTB-запросов, проверка BidResponse и публичности URL |
| `report.py` | Модель результата PASS / FAIL / NOT TESTED / CONFIG |
| `selftest.py` | Самопроверка сценариев на локальном моке, без DSP и сети |

## Запуск

```bash
python ops/testing/selftest.py          # сначала: проверяет сами проверки

CENTRALDSP_TEST_MODE=1 python ops/testing/run_suite.py \
  --base-url https://STAGE_HOST --allow-host STAGE_HOST \
  --endpoint-key ENDPOINT_KEY --token PARTNER_TOKEN \
  --json-out /tmp/report.json
```

Токен можно передать переменной `CDSP_TEST_TOKEN`. Нужен тестовый SSP-партнёр на тестовом окружении.

## Правила безопасности

- Без `CENTRALDSP_TEST_MODE=1` и без совпадения хоста с `--allow-host` скрипт не шлёт запросов (exit 2).
- Все запросы идут с OpenRTB `test=1`: нет резерва бюджета и списаний.
- Мусорные запросы (RTB-03, RTB-04) идут на endpoint партнёра; используйте тестового партнёра.
- Опасные проверки (нагрузка, сбои, `test=0`) здесь не реализованы и допускаются только на изолированном стенде.

## Засев тестового стенда

`seed_stand.py` создаёт через API (dev-стенд, mock-ОРД) рекламодателя с пополнением через ledger,
кампанию с цепочкой ОРД, одобренный креатив 300x250 с erid и партнёров A..E (C на паузе, D с IP allowlist
198.51.100.7, E с qps_limit=3). Все имена с меткой `cdsp-test <run_id>`. Токены пишутся только в `--out`
(вне репозитория, права 0600).

```bash
CENTRALDSP_TEST_MODE=1 python ops/testing/seed_stand.py --api-url http://127.0.0.1:18000 \
  --allow-host 127.0.0.1 --out /tmp/cdsp-stand.json
CENTRALDSP_TEST_MODE=1 python ops/testing/run_suite.py --base-url https://STAGE_HOST --allow-host STAGE_HOST \
  --stand-file /tmp/cdsp-stand.json --scan-file /path/caddy.log --scan-file /path/bidder.log --json-out /tmp/report.json
```

`--base-url` должен указывать на публичный вход (Caddy): SSP-06/07 проверяют поведение прокси.

## Что покрыто сейчас

SSP-01, SSP-02, SSP-03, SSP-05, SSP-06, SSP-07, SSP-08 (всплеск 20 запросов, не нагрузка), SSP-09 (`--scan-file`),
RTB-01, RTB-02, RTB-03, RTB-04, RTB-07, RTB-08 (включая floor и конечность цены), RTB-09 (только структура,
PASS не ставится без контракта SSP), DEP-07 (схема, хост, порт, двойной `/api/api/`), ORD-02 (erid из БД в ответе).

Если у партнёра нет подходящей тестовой кампании (ответ 204), RTB-01/07/08 и DEP-07 получают
`NOT TESTED`, а не `PASS`. Без `--stand-file` сценарии SSP-03/05/06/08 и ORD-02 дают `NOT TESTED`.
Остальные пункты аудита без автоматизации отмечаются как `NOT TESTED`; флаг `--strict` включает их в итоговый код выхода.

## Стенд в GitHub Actions (`.github/workflows/stand.yml`)

Полный compose-стек из исходников с `--scale bidder-go=2` на эфемерном раннере (без секретов, трафик только на
`127.0.0.1`): selftest, проверка, что backend резолвит `bidder-go` в два адреса, `seed_stand.py`, `stand_revoke.py`
(SSP-10 на настоящих репликах, F-8), `stand_events.py` (EVT-02/03/04, MON-01/02/03/04/07/09/17, `test=0` на
искусственных деньгах) и скан токенов партнёров в логах стека (SSP-09). Отчёты (JSON, логи compose) сохраняются
артефактом `stand-reports`, токены партнёров в него не попадают. Запускается на PR (по путям) и вручную
(`workflow_dispatch`). Файлы: `ops/tests/compose.ci-stand.yml`, `ops/tests/stand.env`. Пройденное здесь = 🟡.
Нагрузка (N) и аварии (O) в workflow не запускаются; Playwright и k6 добавляются отдельными PR.
Что можно проверить только на сервере: `docs/audit/HANDOFF.md`, раздел 7.1.

## ZAP baseline (`.github/workflows/zap-baseline.yml`, ACC-10)

Пассивный скан локального стенда. Исключения: `ops/testing/zap/excluded_routes.txt`, стартовые URL: `seeds_*.txt`,
вердикт: `verdict.py` (High = FAIL, только GET), негативный контроль: `bad_target.py`.

## Коды выхода

| exit | Значение |
|---|---|
| 0 | PASS |
| 1 | FAIL: проверка выполнена, критерий нарушен |
| 2 | CONFIG: аргументы, guard, недоступный хост, неверные токен/ключ |
| 3 | NOT TESTED: доказательство получить не удалось |

## Следующие шаги

Callback-сценарии (win/burl/loss, дубли, подпись), деньги на `test=0` в изолированном стенде, k6-профили,
Playwright для кабинета. Каждый добавляется вместе с записью в `IMPLEMENTED_IDS` и тестом в `selftest.py`.

## Реестр проверок (AUT-01)

`checklist.yml`: каждый ID плана `docs/audit/pre_ssp_test_audit.md` имеет ссылку на тест или явный `NOT TESTED`.
