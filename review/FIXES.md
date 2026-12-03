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
