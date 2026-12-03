# Пардус — RAG-консультант по документации

Telegram-бот и веб-виджет, которые отвечают на вопросы врачей, рентгенолаборантов, инженеров
и закупщиков по официальной документации двух рентгеновских систем ООО «Петерконсалт»:

| | «Пардус-Р» | «Пардус-У» |
|---|---|---|
| Тип | система портативная, аппарат острофокусный | система переносная |
| ТУ | 26.60.11-113-52128258-2024 | 26.60.11-114-52128258-2025 |
| РУ | Г004-00110-00/02416525 | Г004-00110-00/04753046 |

В обе системы входят одинаковые детектор Futuraytec FRV1417W и ПО FutureView.

## Как это работает

```
вопрос ─► определение аппарата ─► гибридный поиск ─► GPT ─► ответ + источники
           Р / У / оба / общее      BM25 + эмбеддинги        [1] РЭ «Пардус-У», 3.1, стр. 32
           (или кнопки выбора)      фильтр по аппарату
```

1. **Аппарат.** Определяется по вопросу («пардус у», «Pardus-R»). Вопросы о сравнении идут по обоим
   аппаратам, вопросы только про детектор или FutureView — по общим документам. Если аппарат не назван,
   бот спрашивает. Выбор запоминается на сессию; сменить его можно командой `/device` или назвав
   аппарат в вопросе. Поиск физически не видит фрагменты другого аппарата, поэтому смешать
   характеристики модель не может.
2. **Поиск.** BM25 ловит точные слова и числа (кВ, номера РУ, модели), эмбеддинги — смысл.
   Результаты объединяются через Reciprocal Rank Fusion. Векторная БД не нужна: ~340 фрагментов
   лежат в `numpy`-массиве в памяти.
3. **Ответ.** Модель отвечает только по найденным фрагментам и ставит ссылки `[n]`.
   Список источников (документ, раздел, страница PDF) собирается кодом из этих ссылок,
   а не придумывается моделью.
4. **Кеш и журнал** хранятся в одном SQLite-файле. Ключ кеша включает аппарат и версию базы,
   поэтому после обновления документов старые ответы не выдаются.

## Документы базы знаний

| id | Документ | Аппарат | Текст |
|---|---|---|---|
| `pardus-r_manual` | Руководство по эксплуатации | Р | текстовый слой |
| `pardus-r_passport` | Паспорт | Р | текстовый слой |
| `pardus-r_registry` | Выписка из реестра медизделий | Р | текстовый слой |
| `pardus-u_manual` | Руководство по эксплуатации | У | текстовый слой |
| `pardus-u_passport` | Паспорт | У | текстовый слой |
| `pardus-u_registry` | Выписка из реестра медизделий | У | текстовый слой |
| `detector_manual` | РЭ детектора FRV1417W | общий | OCR скана |
| `detector_ru` | РУ на детектор | общий | OCR скана |
| `futureview_manual` | РЭ ПО FutureView | общий | OCR (текст в кривых) |

Описание всех документов — в `sources.yaml`. Фрагменты из сканов помечены: модель предупреждена,
что в них возможны ошибки в цифрах, и при расхождении опирается на текстовые документы.
Характеристики детектора есть чистым текстом и в РЭ обоих аппаратов.

## Структура

```
pardus/
  ingest.py      PDF → постраничный текст (pdftotext / tesseract), чистка колонтитулов
  chunking.py    разделы по нумерации («3.1. …») или заголовкам КАПСОМ → фрагменты с метаданными
  devices.py     определение аппарата по вопросу
  search.py      BM25 + эмбеддинги + RRF, фильтр по аппарату
  assistant.py   промпт, ответ, ссылки на источники, кеш
  llm.py         обёртка OpenAI
  storage.py     SQLite: кеш и журнал запросов
  factory.py     сборка всего вместе
  bot.py         Telegram-бот
  api.py         FastAPI для веб-виджета
knowledge/
  pages/*.md     извлечённый текст по страницам — можно читать и править
  chunks.jsonl   фрагменты для поиска
sources/         исходные PDF (в git не попадают)
sources.yaml     реестр документов
scripts/         build_kb.py (PDF → knowledge), build_index.py (эмбеддинги)
eval/            контрольные вопросы с эталонами и скрипт проверки
static/          виджет и демо-страница
deploy/          systemd и nginx
```

## Запуск на сервере

Нужен Python 3.12+ (Ubuntu 24.04, Debian 13).

Репозиторий: https://github.com/julipel/Pardus.git. Пока исправления по ревью не слиты в `main`,
разворачивайте ветку `review-fixes` (после слияния уберите `-b review-fixes`).

```bash
sudo useradd -r -m -d /opt/pardus pardus          # если ещё нет
sudo -u pardus git clone -b review-fixes https://github.com/julipel/Pardus.git /opt/pardus
cd /opt/pardus
sudo -u pardus python3 -m venv .venv
sudo -u pardus .venv/bin/pip install --require-hashes -r requirements.lock
sudo -u pardus cp env.example .env && sudo -u pardus nano .env      # ключи

sudo -u pardus .venv/bin/python -m scripts.build_index             # эмбеддинги (меньше цента)
sudo -u pardus .venv/bin/pip install -r requirements-dev.txt       # pytest — только для проверки
sudo -u pardus .venv/bin/python -m pytest -q                       # тесты

sudo cp deploy/pardus-bot.service deploy/pardus-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pardus-bot pardus-api
journalctl -u pardus-bot -f
```

Виджет и API слушают `127.0.0.1:8000`. Наружу их отдаёт nginx: пример для поддомена — в
`deploy/nginx-pardus.conf`. Демо-страница открывается на `/`, проверка состояния — `/health`.

Подключение виджета на любой сайт:

```html
<script src="https://pardus.example.com/static/widget.js"
        data-api-url="https://pardus.example.com"
        data-title="Консультант «Пардус»"
        data-color="#1a6fc4"></script>
```

## Обновление базы знаний

Текст из PDF извлекается локально (на сервере это не нужно), в git коммитится готовый `knowledge/`.

```bash
# нужны poppler-utils и tesseract-ocr + tesseract-ocr-rus
# Ubuntu: sudo apt install poppler-utils tesseract-ocr tesseract-ocr-rus

python -m scripts.build_kb                 # все документы из sources.yaml
python -m scripts.build_kb --chunks-only   # после ручной правки knowledge/pages/*.md
python -m eval.run_eval                    # проверить маршрутизацию и поиск
```

Новый документ: положите PDF в `sources/`, добавьте запись в `sources.yaml`, запустите `build_kb`.
Ошибку OCR можно исправить прямо в `knowledge/pages/<id>.md` и пересобрать с `--chunks-only`.

На сервере после `git pull`:

```bash
.venv/bin/pip install --require-hashes -r requirements.lock      # если менялся lock
.venv/bin/python -m scripts.build_index && sudo systemctl restart pardus-bot pardus-api
```

Индекс эмбеддингов (`data/index/index.npz`) собирает только `scripts.build_index`: запись атомарная,
второй одновременный запуск завершится с кодом 2. Сервисы индекс только загружают. Если его нет или он
не соответствует `knowledge/chunks.jsonl` и модели эмбеддингов, они работают на одном BM25 и пишут
предупреждение в журнал (`journalctl -u pardus-api | grep "Индекс эмбеддингов"`). Если OpenAI не отдал
эмбеддинг вопроса, ответ строится по BM25, в журнале запросов у него заполнено поле `warning`.

## Зависимости

`requirements.in` — прямые зависимости с границами мажорных версий, `requirements.lock` — точные версии
с хешами, на которых проходят тесты. Обновление:

```bash
pip install uv
uv pip compile requirements.in --universal --python-version 3.12 --generate-hashes -o requirements.lock
pip install --require-hashes -r requirements.lock && python -m pytest -q
```

## Проверка качества

`eval/questions.yaml` содержит 31 вопрос с эталонами, сверенными с документацией. Среди них
вопросы с похожими параметрами у разных аппаратов: там проверяется, что в ответе нет цифр
другого аппарата.

```bash
python -m eval.run_eval            # маршрутизация + поиск (без API)
python -m eval.run_eval --llm -v   # плюс ответы модели
```

## Telegram-команды

| Команда | Кто | Что делает |
|---|---|---|
| `/start`, `/help` | все | приветствие, примеры вопросов |
| `/device` | все | выбрать или сменить аппарат |
| `/stats` | админы | запросы, кеш, ошибки, разбивка по аппаратам и каналам |
| `/logs` | админы | журнал запросов в CSV |
| `/reindex` | админы | перечитать индекс с диска (после `scripts.build_index`) и сбросить кеш |

Админы задаются в `TELEGRAM_ADMIN_IDS`. CSV-журнал содержит тексты вопросов пользователей,
передавайте его осторожно.

## Ограничения

- Таблицы извлекаются как текст: двухколоночные таблицы характеристик читаются хорошо,
  многоколоночные (ЭМС, маркировка) хуже.
- В OCR-документах (детектор, FutureView) возможны ошибки распознавания. Перед продакшеном
  стоит вычитать `knowledge/pages/detector_manual.md`.
- Бот не помнит предыдущие вопросы, только выбранный аппарат. Уточняющие вопросы вроде
  «а у второго?» стоит формулировать полностью.
- Ответы не заменяют консультацию врача-рентгенолога и документацию производителя.
