# Исправления по итогам ревью

Ветка `review-fixes` (от `main`, где лежит проект до исправлений и отчёты ревью).
Номера находок — по [SUMMARY.md](SUMMARY.md). Ключа OpenAI в среде разработки нет:
модель и эмбеддинги проверены локальным моком OpenAI, к которому ходит настоящий клиент `openai` 3.63
(`tests/mock_openai.py`). Проверка на настоящей модели — в разделе «Команды для владельца» (в конце).

## Этап A. Блокеры развёртывания

| № | Что сделано | Файлы | Тест |
|---|---|---|---|
| 2 | README клонирует `https://github.com/julipel/Pardus.git`, ветку `review-fixes` (до слияния в `main`). Других ссылок на старый репозиторий в коде, деплое и комментариях нет (grep). В `review/*.md` ссылки оставлены — это доказательства ревью | README.md | `test_readme_points_to_new_repository` |
| 20 | `requirements.in` (прямые зависимости, верхние границы мажоров) → `requirements.lock` (uv, `--universal`, хеши, версии = те, на которых проходят тесты). `requirements.txt` теперь ссылается на lock, pytest вынесен в `requirements-dev.txt`. Минимальный Python поднят до 3.12: numpy 2.5.5 не поддерживает 3.11 | requirements.in/.lock/.txt, requirements-dev.txt, README.md | `test_lock_file_is_pinned_with_hashes`, `test_runtime_modules_import` |
| 26 | Причина ошибки модели (класс, HTTP-код, код OpenAI, `param`, `request_id`) пишется в лог и в колонку `error` журнала; пользователь видит понятный текст. Квота и rate limit определяются по классу исключения, а не по подстроке. `temperature` по умолчанию не передаётся; моделям `o*`, `gpt-5+` не передаётся никогда; если API отверг параметр — повтор без него и запоминание | pardus/llm.py, pardus/config.py, pardus/assistant.py, env.example | `test_temperature_not_sent_by_default`, `test_reasoning_models_never_get_temperature`, `test_temperature_rejected_is_retried_without_it`, `test_error_reason_is_logged_and_kept`, `test_quota_message`, `test_journal_gets_error_reason_not_user_text` |
| 27 | Таймауты: чат 40 с, эмбеддинги 15 с, connect 5 с, 1 повтор (было 600 с × 3). 40 × 2 < 90 с `proxy_read_timeout` nginx. Настраиваются `LLM_TIMEOUT`, `EMBED_TIMEOUT`, `LLM_MAX_RETRIES` | pardus/llm.py, pardus/config.py | `test_chat_timeout_is_bounded`, `test_default_timeouts_fit_nginx` |
| 43 | Скрипты переключают stdout/stderr в UTF-8 (`pardus/textio.py`), eval не падает в консоли cp1251 | eval/run_eval.py, scripts/*.py | `test_eval_runs_with_cp1251_console` |
| 14 | Индекс — один файл `data/index/index.npz` (векторы + meta: версия, id фрагментов, размерность), запись во временный файл + `fsync` + `os.replace`. При загрузке сверяются версия, список id, число строк, размерность, NaN; при любом несоответствии или битом файле — BM25 и WARNING в лог. Собирает индекс только `scripts.build_index` под файловой блокировкой (второй запуск — код 2). Сервисы при старте только загружают. `/reindex` в боте перечитывает индекс с диска. Версия кеша в режиме BM25 теперь зависит от фрагментов (раньше была константа `bm25-only`, и после смены базы кеш отдавал старые ответы) | pardus/search.py, pardus/filelock.py, pardus/factory.py, scripts/build_index.py, pardus/bot.py | `test_index_roundtrip_and_validation`, `test_truncated_index_degrades_to_bm25`, `test_inconsistent_index_degrades_to_bm25`, `test_concurrent_writer_never_gives_torn_index`, `test_second_build_is_locked`, `test_build_index_while_locked_raises`, `test_service_start_does_not_build_index`, `test_build_index_script_then_service_loads_it` |
| 13 | Вектор вопроса считается один раз на запрос (раньше при сравнении — 2–3 раза). Сбой эмбеддинга (сеть, квота, 5xx, неверная размерность) → поиск только BM25, ответ выдаётся, в журнал пишется `warning`, ответ не кешируется | pardus/search.py, pardus/assistant.py, pardus/storage.py, pardus/api.py, pardus/bot.py | `test_embedding_failure_falls_back_to_bm25`, `test_wrong_dimension_query_falls_back`, `test_query_embedded_once_per_question`, `test_api_logs_embedding_fallback` |

**Попутно (одна строка в переписанной функции).** В векторной ветке поиска перебираются только
разрешённые для аппарата фрагменты (№34 из этапа 4). Раньше маска ставила чужим `-1`, но при малом
числе разрешённых они всё равно попадали в топ-40 RRF. Тест `test_vector_branch_respects_device_filter`.

**Журнал:** добавлена колонка `logs.warning` (миграция `ALTER TABLE` для существующих БД).

### Проверено

- `pytest -q`: 54 passed (было 26).
- `python -m eval.run_eval` в обычной консоли без `PYTHONIOENCODING`: маршрутизация 31/31, поиск 28/28.
- `requirements.lock` установлен в чистый venv с `pip install --require-hashes`, на нём `pytest -q` — 52 passed
  (до добавления двух последних тестов).
- Смоук на настоящем `uvicorn` + настоящий клиент `openai` против мока
  (`scratchpad/stageA/smoke.py`):
  - старт без индекса: 0 вызовов эмбеддингов, WARNING в логе, `/health` → `hybrid: false`, `/chat` отвечает;
  - `scripts.build_index` → код 0, после рестарта `hybrid: true`;
  - эмбеддинг вопроса отдаёт 503 → `/chat` 200 с ответом, в журнале
    `warning = "эмбеддинг вопроса: InternalServerError status_code=503"`;
  - модель зависает → ответ пользователю через 2,5 с (`LLM_TIMEOUT=1`, 2 попытки), в логе `APITimeoutError`.

### Не сделано / ограничения

- Lock собран для Python 3.12+ (Linux и Windows; `uvloop` на Linux не проверялся — на Windows он не ставится).
- Повторный запрос при `insufficient_quota` делает сам клиент `openai`, если сервер не прислал
  `x-should-retry: false`. Итого не больше 2 запросов (было 3).
- Процедура обновления с релизными каталогами и откатом из INF перенесена в этап B: она завязана на новые
  юниты systemd и `/etc/pardus/pardus.env`.
- API после `/reindex` в боте индекс не перечитывает: нужен рестарт `pardus-api` (№15, этап 4). Бот прямо пишет это админу.

## Этап B. Защита денег и сервера

| № | Что сделано | Файлы | Тест |
|---|---|---|---|
| 1 | **Лимиты в приложении:** скользящее окно (минута и сутки) на IP — `RATE_PER_MINUTE=6`, `RATE_PER_DAY=120`; на сессию виджета — `SESSION_PER_MINUTE=4`, `SESSION_PER_DAY=60`; на пользователя Telegram — те же, что на IP. Ответ 429 с `Retry-After`. Число ключей в памяти ограничено, поэтому поток случайных `session_id` не съест память. **CORS** только для `ALLOWED_ORIGINS` (по умолчанию — никому, кроме своего домена). **Суточный бюджет** `DAILY_LLM_LIMIT=300` вызовов модели на бота и API вместе: счётчик в SQLite, атомарный `UPDATE … WHERE llm_calls < limit`, проверяется до эмбеддинга и модели; при исчерпании — вежливый отказ со ссылкой на дистрибьютора. **Кеш:** ключ нормализуется — NFKC, невидимые и управляющие символы, регистр, ё/е, все виды дефисов, пунктуация; числа не склеиваются («2,5» = «2.5» ≠ «25») | pardus/limits.py, pardus/api.py, pardus/bot.py, pardus/storage.py, pardus/assistant.py, pardus/config.py | `test_cors_only_allowed_origins`, `test_no_cors_by_default`, `test_rate_limit_per_ip`, `test_rate_limit_per_session`, `test_rate_limiter_windows`, `test_daily_budget_refuses_politely`, `test_budget_shared_between_processes`, `test_cache_not_bypassed` (9 вариантов), `test_cache_normalization_keeps_numbers_apart`, `test_bot_rate_limit_per_user` |
| 18 | nginx: TLS 1.2/1.3, HSTS, nosniff, Referrer-Policy, Permissions-Policy, CSP; `client_max_body_size 16k`; `limit_req` 6 r/m (burst 5) и `limit_conn` на `/chat`; таймауты; `/docs`, `/redoc`, `/openapi.json` → 404; `/health` только с localhost; `X-Forwarded-For $remote_addr`, чтобы клиент не подделал IP; анонимизация IP в access-логе. В приложении документация выключена. На демо-странице нет inline-JS (кнопки через `data-pardus-open`), иначе CSP `script-src 'self'` её сломал бы | deploy/nginx-pardus.conf, pardus/api.py, static/widget.html, static/widget.js | `test_nginx_config`, `test_docs_and_openapi_closed`, `test_widget_texts_match_backend` |
| 19 | Юниты по образцу INF: `EnvironmentFile=/etc/pardus/pardus.env` (root:pardus 0640), `NoNewPrivileges`, `ProtectSystem=strict`, `ReadWritePaths=/opt/pardus/data`, `PrivateTmp`, `CapabilityBoundingSet=`, `RestrictAddressFamilies`, `SystemCallFilter`, `MemoryMax`, `UMask=0077`, `Restart=on-failure` + `StartLimit*` + `RestartPreventExitStatus=78`. `load_dotenv(override=False)`: переменные из systemd важнее `.env`. API стартует через `python -m pardus.serve` | deploy/*.service, pardus/config.py, pardus/serve.py, README.md | `test_systemd_units_hardened`, `test_dotenv_does_not_override_environment` |
| 25 | Пользователь видит только подготовленный текст `LLMError` или общий «Не удалось получить ответ…». Разбор ответа OpenAI перенесён внутрь `try`. Необработанное исключение в API → JSON 500 без трейса | pardus/assistant.py, pardus/llm.py, pardus/api.py | `test_exception_text_not_shown` |
| 37 | `session_id` длиннее 128 символов → 422; принимается только `[A-Za-z0-9-]{8,64}`, иначе сервер выдаёт новый UUID. В журнал попадает только HMAC (32 символа) | pardus/api.py | `test_session_id_bounded` |
| 38 | `InvalidToken` перехватывается: в лог пишется «Telegram отклонил токен» без текста исключения, код выхода 78 (без цикла рестартов). Все логи бота и API проходят через `RedactingFormatter`, который вырезает токены Telegram и ключи `sk-…`; httpx и httpcore — не ниже WARNING | pardus/bot.py, pardus/logsafe.py, pardus/serve.py | `test_invalid_token_exits_78_without_printing_token`, `test_redaction` |
| 40 | `/health` → `{"status": "ok"}`; подробности (индекс, модель, кеш, вызовы за сутки) — в `/stats` для админов | pardus/api.py, pardus/bot.py | `test_health_reveals_nothing` |
| 51 | Ошибка валидации → 422 `{"detail": "Некорректный запрос", "fields": [...]}` без эха ввода; одиночный суррогат → 422 вместо 500; `message` не длиннее 1000 символов | pardus/api.py | `test_validation_error_does_not_echo_input`, `test_lone_surrogate_is_400_not_500` |
| 54 | uvicorn: `server_header=False`, `proxy_headers` только от 127.0.0.1; nginx: `server_tokens off` и `proxy_hide_header Server` | pardus/serve.py, deploy/nginx-pardus.conf | `test_serve_runs_uvicorn_hardened` |
| 16 | `concurrent_updates(8)`; обновления одного пользователя идут по очереди через `asyncio.Lock` (нет гонки за выбранный аппарат и отложенный вопрос); лимит вопросов на пользователя | pardus/bot.py | `test_bot_concurrency_settings`, `test_bot_users_parallel_same_user_serial`, `test_bot_rate_limit_per_user` |
| 36 | Ячейки CSV, которые начинаются с `=`, `+`, `-`, `@`, табуляции, перевода строки или `\|`, экранируются апострофом | pardus/storage.py | `test_csv_formula_injection` |

**Решение 4 (журнал).**
- Колонки: время, канал, `user_hash`, вопрос, аппарат, ответ, источники, из кеша, время ответа, ошибка, предупреждение.
- `username` удалён (миграция `DROP COLUMN`), `user_id` переименован в `user_hash`.
- Telegram ID и `session_id` хранятся как HMAC-SHA256(`LOG_SALT`, «канал:ID») — первые 32 символа. Без соли ID не сохраняется, а сервис без `LOG_SALT` длиной от 16 символов не стартует (код 78). Старые записи с открытым ID при миграции обнуляются.
- `LOG_RETENTION_DAYS=90`: очистка при старте и не реже раза в сутки (при записи в журнал).
- Уведомление «Не указывайте данные пациентов…» есть в `/start`, в приветствии виджета и на демо-странице, рядом — дистрибьютор.
- Тесты: `test_journal_has_no_username_and_hashes_ids`, `test_journal_retention`, `test_old_journal_is_migrated`, `test_service_requires_log_salt`, `test_bot_logs_hash_not_id`, `test_privacy_notice_and_distributor_in_bot`.

**Решение 3 (дистрибьютор).**
- В `pardus/contacts.py`: ООО «Развитие», https://rzvit.ru/, info@rzvit.ru, без телефонов.
- В промпте при отсутствии ответа — «обратиться к официальному дистрибьютору …» вместо «к производителю».
- Ссылка есть в `/start`, `/help`, приветствии виджета, CTA и подвале демо-страницы и в отказе по бюджету.
- В виджете кликабельны только адреса дистрибьютора, остальные ссылки из ответа модели остаются текстом. Это защита от ссылок, подсунутых через prompt injection.
- Тесты: `test_prompt_points_to_distributor`, `test_widget_texts_match_backend`, `test_no_distributor_phone_in_code`, `test_widget_links_only_distributor` (node).

**Обновление и откат.** `deploy/update.sh <ref>` по шагам:
1. бэкап `pardus.db` через `sqlite3 .backup` (хранится 14 дней);
2. checkout;
3. `pip install --require-hashes`;
4. `build_index`;
5. pytest;
6. рестарт;
7. проверка `/health`.

Если тесты или `/health` не прошли, скрипт сам откатывается. `--rollback` возвращает предыдущий коммит. Вместо релизных каталогов из INF выбран вариант на git: он проще, а откат и бэкап те же. README переписан под эту схему.

**Попутно (нужно для бюджета, общего для двух процессов).** SQLite переведён в режим WAL с `busy_timeout=15000` (часть №35). Без этого счётчик бюджета ловил бы «database is locked» при записи из бота и API одновременно.

### Проверено

- `pytest -q`: 97 passed.
- `python -m eval.run_eval`: маршрутизация 31/31, поиск 28/28.
- `python -m scripts.load_check`: настоящий `python -m pardus.serve` + мок OpenAI, разные IP через `X-Forwarded-For`:
  ```
  ✓ лимит на IP: 200×6, 429×14, вызовов модели 6
  ✓ лимит на сессию: 200×4, 429×4
  ✓ кеш не обходится: вызовов модели 1 на 8 написаний
  ✓ суточный бюджет: всего вызовов модели 12 из лимита 12, вежливых отказов 29
  ```
- `bash -n deploy/update.sh`: синтаксис в порядке.

### Не сделано / ограничения

- **nginx и systemd на реальном сервере не проверены:** на Windows нет `nginx -t` и `systemd-analyze`.
  Команды проверки — в «Командах для владельца». Если numpy упадёт с `MemoryDenyWriteExecute=yes`, эту строку нужно убрать.
- Лимиты в приложении хранятся в памяти процесса: после рестарта обнуляются, у бота и API они свои.
  Общий для обоих только суточный бюджет (SQLite). Для одного VPS этого достаточно.
- Срок «90 дней» в тексте виджета и демо-страницы записан строкой. При смене `LOG_RETENTION_DAYS`
  его нужно поправить вручную; тест следит за совпадением с бэкендом для значения 90.
- 152-ФЗ (локализация БД в РФ, уведомление РКН о трансграничной передаче в OpenAI) — юридическое решение,
  кодом не закрывается. Журнал теперь псевдонимизирован, но вопросы — свободный текст и могут содержать ПДн.
- «Пардус‑Р» с неразрывным дефисом (U+2011) не распознаётся как аппарат — это №3, этап D.
