"""
Этап B ревью: защита денег и сервера (№1, №16, №18, №19, №25, №36, №37, №38, №40, №51, №54)
и решения владельца: журнал (решение 4), контакты дистрибьютора (решение 3).
"""

import asyncio
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pardus import bot
from pardus.api import create_api
from pardus.assistant import BUDGET_EXCEEDED, GENERIC_ERROR, SYSTEM_PROMPT, Assistant
from pardus.config import ConfigError, Settings
from pardus.contacts import DISTRIBUTOR_LINE, privacy_notice
from pardus.factory import App
from pardus.limits import RateLimiter
from pardus.logsafe import RedactingFormatter, redact
from pardus.search import SearchIndex, load_chunks
from pardus.storage import Storage, csv_safe, normalize_question

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "knowledge" / "chunks.jsonl"
SALT = "test-salt-0123456789abcdef"


@pytest.fixture(scope="module")
def chunks():
    return load_chunks(CHUNKS)


class FakeChat:
    def __init__(self, reply="Масса 2,5 кг [1].", delay=0.0, exc=None):
        self.reply, self.delay, self.exc, self.calls = reply, delay, exc, []

    def __call__(self, messages):
        self.calls.append(messages)
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.reply


def make_settings(tmp_path, **kw) -> Settings:
    base = Settings(openai_api_key="sk-test", db_path=tmp_path / "t.db", index_dir=tmp_path / "index",
                    chunks_path=CHUNKS, log_salt=SALT, rate_per_minute=100, rate_per_day=1000,
                    session_per_minute=100, session_per_day=1000, daily_llm_limit=0)
    return replace(base, **kw)


def factory(chat, chunks):
    def build(s: Settings) -> App:
        s.validate_for_service()
        storage = Storage(s.db_path, salt=s.log_salt, retention_days=s.log_retention_days)
        idx = SearchIndex(chunks)
        a = Assistant(idx, chat, storage, top_k=s.top_k, model_name="m", daily_llm_limit=s.daily_llm_limit)
        return App(s, None, idx, storage, a)
    return build


def client_for(tmp_path, chunks, chat=None, ip="10.0.0.1", **kw):
    s = make_settings(tmp_path, **kw)
    return TestClient(create_api(s, factory(chat or FakeChat(), chunks)), client=(ip, 5000)), s


Q = {"message": "Сколько весит Пардус-Р?"}


# ── №1: CORS только для своих доменов ──

def test_cors_only_allowed_origins(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks, allowed_origins=("https://clinic.example",))
    with c:
        pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
        evil = c.options("/chat", headers={"Origin": "https://evil.example", **pre})
        good = c.options("/chat", headers={"Origin": "https://clinic.example", **pre})
        r = c.post("/chat", json=Q, headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in evil.headers
    assert good.headers.get("access-control-allow-origin") == "https://clinic.example"
    assert "access-control-allow-origin" not in r.headers


def test_no_cors_by_default(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks)
    with c:
        r = c.post("/chat", json=Q, headers={"Origin": "https://evil.example"})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers


# ── №1: лимиты на IP и на сессию ──

def test_rate_limit_per_ip(tmp_path, chunks):
    c, s = client_for(tmp_path, chunks, rate_per_minute=3)
    with c:
        codes = [c.post("/chat", json={"message": f"Масса Пардус-Р {i}"}).status_code for i in range(5)]
        last = c.post("/chat", json=Q)
    assert codes == [200, 200, 200, 429, 429]
    assert int(last.headers["Retry-After"]) > 0 and "Подождите" in last.json()["detail"]
    other = TestClient(c.app, client=("10.0.0.2", 5000))
    with other:
        assert other.post("/chat", json=Q).status_code == 200          # другой IP не задет


def test_rate_limit_per_session(tmp_path, chunks):
    c, s = client_for(tmp_path, chunks, session_per_minute=2)
    sid = "0b6f0a5e-5d1e-4d43-9a57-2f5b3c1d9e01"
    codes = []
    with c:
        for i in range(3):
            ip_client = TestClient(c.app, client=(f"10.1.0.{i}", 5000))    # разные IP, одна сессия
            codes.append(ip_client.post("/chat", json={"message": f"вопрос {i} Пардус-Р", "session_id": sid}).status_code)
    assert codes == [200, 200, 429]


def test_rate_limiter_windows():
    now = [0.0]
    rl = RateLimiter(per_minute=2, per_day=3, clock=lambda: now[0])
    assert rl.allow("a")[0] and rl.allow("a")[0]
    ok, retry = rl.allow("a")
    assert not ok and 0 < retry <= 60
    now[0] = 61
    assert rl.allow("a")[0]                     # минута прошла
    now[0] = 130
    ok, retry = rl.allow("a")
    assert not ok and retry > 3600             # сутки: 3 из 3
    rl2 = RateLimiter(1, 10, max_keys=100)
    for i in range(1000):
        rl2.allow(f"sid:{i}")
    assert len(rl2._hits) == 100               # поток случайных ключей не растит память


# ── №1: суточный бюджет вызовов модели ──

def test_daily_budget_refuses_politely(tmp_path, chunks):
    chat = FakeChat()
    c, _ = client_for(tmp_path, chunks, chat=chat, daily_llm_limit=2)
    with c:
        a1 = c.post("/chat", json={"message": "Сколько весит Пардус-Р?"}).json()
        c.post("/chat", json={"message": "Габариты Пардус-Р?"})
        a3 = c.post("/chat", json={"message": "Гарантия на Пардус-Р?"}).json()
        again = c.post("/chat", json={"message": "Сколько весит Пардус-Р?"}).json()
    assert len(chat.calls) == 2
    assert a3["answer"] == BUDGET_EXCEEDED and "https://rzvit.ru/" in a3["answer"]
    assert again["from_cache"] and again["answer"] == a1["answer"]     # кеш бюджет не тратит


def test_budget_shared_between_processes(tmp_path):
    a, b = Storage(tmp_path / "t.db", salt=SALT), Storage(tmp_path / "t.db", salt=SALT)
    got = [(a if i % 2 else b).try_consume_llm(3) for i in range(6)]
    assert got.count(True) == 3 and a.llm_calls_today() == 3
    assert Storage(tmp_path / "u.db").try_consume_llm(0)               # 0 — без лимита


# ── №1: кеш не обходится пробелом, символом нулевой ширины, формой записи ──

@pytest.mark.parametrize("variant", [
    "сколько  ВЕСИТ пардус-р",
    "Сколько весит Пардус-Р?​",
    "Сколько​ весит Пардус-Р",
    "Сколько весит, Пардус-Р?",
    "Сколько весит Пардус-Р?",
    "Сколько весит Пардус–Р!!!",
    "Сколько весит Пардус Р",
    "﻿Сколько весит Пардус-Р　?",
    "  Сколько весит Пардус-Р?  ",
])
def test_cache_not_bypassed(tmp_path, chunks, variant):
    chat = FakeChat()
    a = Assistant(SearchIndex(chunks), chat, Storage(tmp_path / "t.db", salt=SALT), model_name="m")
    a.answer("Сколько весит Пардус-Р?")
    again = a.answer(variant)
    assert again.from_cache and len(chat.calls) == 1, normalize_question(variant)


def test_cache_normalization_keeps_numbers_apart():
    assert normalize_question("Масса 2,5 кг") == normalize_question("масса 2.5 кг")
    assert normalize_question("Масса 2,5 кг") != normalize_question("Масса 25 кг")
    assert normalize_question("55-65 кВ") == normalize_question("55 – 65 кВ")
    assert normalize_question("55-65 кВ") != normalize_question("5565 кВ")


# ── №25, №37, №40, №51: что уходит наружу ──

def test_docs_and_openapi_closed(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks)
    with c:
        assert [c.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404, 404, 404]


def test_health_reveals_nothing(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks)
    with c:
        assert c.get("/health").json() == {"status": "ok"}


def test_exception_text_not_shown(tmp_path, chunks):
    chat = FakeChat(exc=RuntimeError("secret /opt/pardus/.env sk-abcdefghijklmnop"))
    c, s = client_for(tmp_path, chunks, chat=chat)
    with c:
        r = c.post("/chat", json=Q)
    assert r.status_code == 200 and r.json()["answer"] == GENERIC_ERROR
    assert "secret" not in r.text and "sk-" not in r.text
    row = sqlite3.connect(s.db_path).execute("SELECT error FROM logs").fetchone()
    assert row[0] == "RuntimeError"


def test_session_id_bounded(tmp_path, chunks):
    c, s = client_for(tmp_path, chunks)
    with c:
        huge = c.post("/chat", json={**Q, "session_id": "S" * 5_000_000})
        junk = c.post("/chat", json={**Q, "session_id": "<script>" * 10})
        good = c.post("/chat", json={**Q, "session_id": "0b6f0a5e-5d1e-4d43-9a57-2f5b3c1d9e01"})
    assert huge.status_code == 422 and len(huge.content) < 300
    assert re.fullmatch(r"[0-9a-f-]{36}", junk.json()["session_id"])          # мусор заменён
    assert good.json()["session_id"] == "0b6f0a5e-5d1e-4d43-9a57-2f5b3c1d9e01"
    lens = [r[0] for r in sqlite3.connect(s.db_path).execute("SELECT length(user_hash) FROM logs")]
    assert lens and all(n == 32 for n in lens)


def test_validation_error_does_not_echo_input(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks)
    with c:
        r = c.post("/chat", json={"message": "x" * 100_000})
    assert r.status_code == 422 and len(r.content) < 300 and "xxxx" not in r.text


def test_lone_surrogate_is_400_not_500(tmp_path, chunks):
    c, _ = client_for(tmp_path, chunks)
    with c:
        r = c.post("/chat", content=b'{"message": "\\ud800 \\u043c\\u0430\\u0441\\u0441\\u0430"}',
                   headers={"Content-Type": "application/json"})
    assert r.status_code in (400, 422) and "ud800" not in r.text    # было 500


# ── решение 4: журнал ──

def test_journal_has_no_username_and_hashes_ids(tmp_path):
    st = Storage(tmp_path / "t.db", salt=SALT)
    st.log(channel="telegram", question="Вопрос?", user_id="987654321", device="pardus-r", answer="Ответ")
    st.log(channel="telegram", question="Ещё", user_id="987654321")
    cols = [r[1] for r in st._conn.execute("PRAGMA table_info(logs)")]
    assert "username" not in cols and "user_id" not in cols and "user_hash" in cols
    hashes = [r[0] for r in st._conn.execute("SELECT user_hash FROM logs")]
    assert hashes[0] == hashes[1] and "987654321" not in hashes[0] and len(hashes[0]) == 32
    st._conn.execute("PRAGMA wal_checkpoint(FULL)")
    assert b"987654321" not in (tmp_path / "t.db").read_bytes()
    assert Storage(tmp_path / "o.db", salt="other-salt-0123456789").user_hash("telegram", "987654321") != hashes[0]
    assert Storage(tmp_path / "n.db").user_hash("telegram", "987654321") is None      # без соли не храним


def test_journal_retention(tmp_path):
    st = Storage(tmp_path / "t.db", salt=SALT, retention_days=90)
    st.log(channel="widget", question="старый", user_id="s1")
    st.log(channel="widget", question="свежий", user_id="s1")
    st._conn.execute("UPDATE logs SET ts = datetime('now', '-91 days') WHERE question='старый'")
    st._conn.execute("UPDATE logs SET ts = datetime('now', '-89 days') WHERE question='свежий'")
    st._conn.commit()
    st._last_purge = 0                         # прошли сутки — следующая запись запустит очистку
    st.log(channel="widget", question="новый", user_id="s1")
    assert [r[0] for r in st._conn.execute("SELECT question FROM logs ORDER BY id")] == ["свежий", "новый"]
    st._conn.execute("UPDATE logs SET ts = datetime('now', '-100 days')")
    st._conn.commit()
    Storage(tmp_path / "t.db", salt=SALT)      # очистка при старте
    assert st._conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 0


def test_old_journal_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL DEFAULT (datetime('now')),
        channel TEXT NOT NULL, user_id TEXT, username TEXT, question TEXT NOT NULL, device TEXT, answer TEXT,
        sources TEXT, from_cache INTEGER NOT NULL DEFAULT 0, response_ms INTEGER, error TEXT);
        INSERT INTO logs(channel,user_id,username,question) VALUES ('telegram','111222333','ivan_petrov','В?');""")
    conn.commit()
    conn.close()
    st = Storage(db, salt=SALT)
    cols = [r[1] for r in st._conn.execute("PRAGMA table_info(logs)")]
    assert "username" not in cols and "user_hash" in cols and "warning" in cols
    assert st._conn.execute("SELECT user_hash, question FROM logs").fetchone() == (None, "В?")


# ── №36: CSV без формул ──

def test_csv_formula_injection(tmp_path):
    st = Storage(tmp_path / "t.db", salt=SALT)
    for q in ['=HYPERLINK("http://evil","x")', "+1+1", "-2+3", "@SUM(A1)", "\tTAB", "Обычный вопрос"]:
        st.log(channel="widget", question=q, user_id="s")
    text = st.export_csv().decode("utf-8-sig")
    cells = [line.split(";")[4] for line in text.splitlines()[1:]]
    assert all(c.startswith(("'", '"\'')) for c in cells[:5]), cells
    assert cells[5] == "Обычный вопрос"
    assert csv_safe(5) == 5 and csv_safe("") == ""


# ── конфигурация: без LOG_SALT сервис не стартует (код 78) ──

def test_service_requires_log_salt(tmp_path, chunks, monkeypatch):
    with pytest.raises(ConfigError):
        make_settings(tmp_path, log_salt="").validate_for_service()
    from pardus import serve
    monkeypatch.setattr(serve, "get_settings", lambda: make_settings(tmp_path, log_salt="short"))
    assert serve.main() == 78


def test_serve_runs_uvicorn_hardened(tmp_path, monkeypatch):
    """№54 (без заголовка Server) и доверие X-Forwarded-For только от nginx."""
    import uvicorn
    from pardus import serve
    seen = {}
    monkeypatch.setattr(serve, "get_settings", lambda: make_settings(tmp_path))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    assert serve.main() == 0
    assert seen["server_header"] is False and seen["proxy_headers"] is True
    assert seen["forwarded_allow_ips"] == "127.0.0.1" and seen["host"] == "127.0.0.1"


# ── №38: токен и ключ не попадают в логи ──

@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        root.addHandler(h)
    root.setLevel(level)


def test_redaction():
    token = "1234567890:AAH-abcdefghijklmnopqrstuvwxyz12345"
    msg = f"POST https://api.telegram.org/bot{token}/getMe key=sk-proj-AbCdEf1234567890"
    out = redact(msg)
    assert token not in out and "sk-proj" not in out and "getMe" in out
    rec = logging.LogRecord("x", logging.ERROR, "f", 1, "token %s", (token,), None)
    assert token not in RedactingFormatter("%(message)s").format(rec)


def test_invalid_token_exits_78_without_printing_token(tmp_path, monkeypatch, capsys, restore_logging):
    from telegram.error import InvalidToken
    token = "1234567890:AAH-abcdefghijklmnopqrstuvwxyz12345"

    class FakeApp:
        def run_polling(self, **kw):
            raise InvalidToken(f"The token `{token}` was rejected by the server.")

    monkeypatch.setattr(bot, "get_settings", lambda: make_settings(tmp_path, telegram_bot_token=token))
    monkeypatch.setattr(bot, "create_app", lambda s: object())
    monkeypatch.setattr(bot, "build_application", lambda s, a: FakeApp())
    assert bot.main() == 78
    out = capsys.readouterr()
    assert token not in out.err + out.out and "отклонил токен" in out.err


# ── №16: бот параллелен для разных пользователей, последователен для одного; лимит на пользователя ──

class _Msg:
    def __init__(self, sink):
        self.sink = sink

    async def reply_text(self, text, reply_markup=None):
        self.sink.append(text)


def _update(uid, sink):
    async def send_action(_):
        return None
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid), effective_chat=SimpleNamespace(send_action=send_action),
                           effective_message=_Msg(sink), message=_Msg(sink))


def _ctx(application, user_data):
    return SimpleNamespace(application=application, user_data=user_data)


def _bot_app(tmp_path, chunks, chat, **kw):
    s = make_settings(tmp_path, telegram_bot_token="1:x", **kw)
    app = factory(chat, chunks)(s)
    application = SimpleNamespace(bot_data={"app": app, "limiter": RateLimiter(s.rate_per_minute, s.rate_per_day)})
    return application, app


def test_bot_concurrency_settings(tmp_path, chunks):
    s = make_settings(tmp_path, telegram_bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    application = bot.build_application(s, factory(FakeChat(), chunks)(s))
    assert application.concurrent_updates == bot.CONCURRENT_UPDATES > 1


def test_bot_users_parallel_same_user_serial(tmp_path, chunks):
    chat = FakeChat(delay=0.5)
    application, _ = _bot_app(tmp_path, chunks, chat)
    sink = []

    async def run(uids):
        t0 = time.time()
        await asyncio.gather(*[bot._answer(_update(u, sink), _ctx(application, {}), f"Масса Пардус-Р {i}")
                               for i, u in enumerate(uids)])
        return time.time() - t0

    assert asyncio.run(run([1, 2, 3])) < 1.2              # три пользователя — параллельно
    sink.clear()

    async def same_user():
        await asyncio.gather(*[bot._answer(_update(7, sink), _ctx(application, {}), q)
                               for q in ("Габариты Пардус-Р", "Гарантия Пардус-Р")])
    calls = len(chat.calls)
    asyncio.run(same_user())
    # один пользователь — не параллельно: второй вопрос, пока идёт первый, отклоняется (финал, Н2)
    assert len(chat.calls) == calls + 1 and sink.count(bot.BUSY) == 1


def test_bot_rate_limit_per_user(tmp_path, chunks):
    chat = FakeChat()
    application, _ = _bot_app(tmp_path, chunks, chat, rate_per_minute=3)
    sink = []

    async def run():
        for i in range(5):
            await bot._answer(_update(42, sink), _ctx(application, {}), f"Масса Пардус-Р {i}")
        await bot._answer(_update(43, sink), _ctx(application, {}), "Масса Пардус-Р другой")

    asyncio.run(run())
    assert len(chat.calls) == 4 and sink.count(bot.RATE_LIMITED) == 2


def test_bot_logs_hash_not_id(tmp_path, chunks):
    application, app = _bot_app(tmp_path, chunks, FakeChat())
    asyncio.run(bot._answer(_update(555000111, []), _ctx(application, {}), "Масса Пардус-Р"))
    row = app.storage._conn.execute("SELECT user_hash, channel FROM logs").fetchone()
    assert row[1] == "telegram" and row[0] and "555000111" not in row[0]


# ── решения 3 и 4: тексты для пользователя ──

NOTICE = "Не указывайте данные пациентов. Вопросы хранятся 90 дней для улучшения ответов и обрабатываются сервисом OpenAI."


def test_privacy_notice_and_distributor_in_bot():
    assert privacy_notice(90) == NOTICE
    text = bot.start_text(90)
    assert NOTICE in text and "https://rzvit.ru/" in text and "info@rzvit.ru" not in text
    assert "https://rzvit.ru/" in bot.HELP_TEXT


def test_prompt_points_to_distributor():
    assert "к производителю" not in SYSTEM_PROMPT
    assert "ООО «Развитие»" in SYSTEM_PROMPT and "https://rzvit.ru/" in SYSTEM_PROMPT and "info@rzvit.ru" not in SYSTEM_PROMPT


def test_widget_texts_match_backend():
    js = (ROOT / "static" / "widget.js").read_text(encoding="utf-8")
    js_flat = re.sub(r"'\s*\+\s*'", "", js)               # склеить 'a' + 'b'
    assert NOTICE in js_flat and DISTRIBUTOR_LINE in js_flat
    html = (ROOT / "static" / "widget.html").read_text(encoding="utf-8")
    assert "https://rzvit.ru/" in html and "info@rzvit.ru" not in html and NOTICE.split(".")[0] in html
    assert "onclick=" not in html and "<script>" not in html             # совместимо с CSP script-src 'self'


def test_no_distributor_phone_in_code():
    for f in [ROOT / "pardus" / "contacts.py", ROOT / "pardus" / "assistant.py", ROOT / "pardus" / "bot.py",
              ROOT / "static" / "widget.js", ROOT / "static" / "widget.html"]:
        assert not re.search(r"\+7[\s(]*\d{3}", f.read_text(encoding="utf-8")), f


@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_widget_links_only_distributor():
    js = (ROOT / "static" / "widget.js").read_text(encoding="utf-8")
    funcs = "\n".join(re.search(r"(  function %s\(.*?\n  \})" % n, js, re.S).group(1) for n in ("linkifyDistributor", "escHtml"))
    script = funcs + """
const cases = ["Сайт https://rzvit.ru/ и почта info@rzvit.ru",
               "<img src=x onerror=alert(1)> https://evil.example/rzvit.ru.html javascript:alert(1)"];
console.log(JSON.stringify(cases.map(c => linkifyDistributor(escHtml(c)))));"""
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30).stdout)
    assert out[0].count("<a ") == 1 and 'href="https://rzvit.ru/"' in out[0] and "mailto:" not in out[0]
    assert out[0].endswith(" info@rzvit.ru")                 # почта — простой текст, rzvit.ru в ней не ссылка
    assert "<img" not in out[1] and "evil.example" in out[1] and 'href="https://evil' not in out[1]


# ── №18, №19: деплой ──

def test_systemd_units_hardened():
    for name, module in [("pardus-api", "pardus.serve"), ("pardus-bot", "pardus.bot")]:
        unit = (ROOT / "deploy" / f"{name}.service").read_text(encoding="utf-8")
        for line in ["EnvironmentFile=/etc/pardus/pardus.env", "NoNewPrivileges=yes", "ProtectSystem=strict",
                     "ProtectHome=yes", "PrivateTmp=yes", "ReadWritePaths=/opt/pardus/data", "CapabilityBoundingSet=",
                     "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX", "RestartPreventExitStatus=78",
                     "Restart=on-failure", "UMask=0077", f"-m {module}"]:
            assert line in unit, (name, line)
        assert "Restart=always" not in unit


def test_nginx_config():
    conf = (ROOT / "deploy" / "nginx-pardus.conf").read_text(encoding="utf-8")
    for line in ["listen 443 ssl", "ssl_certificate ", "Strict-Transport-Security", "client_max_body_size 16k",
                 "limit_req  zone=pardus_chat", "limit_req_zone", "server_tokens off", "X-Content-Type-Options",
                 "location ~ ^/(docs|redoc|openapi\\.json)(/|$) { return 404; }", "proxy_hide_header Server",
                 "return 301 https://"]:
        assert line in conf, line
    assert "$proxy_add_x_forwarded_for" not in conf.replace("# не $proxy_add_x_forwarded_for", "")


def test_dotenv_does_not_override_environment():
    assert "override=False" in (ROOT / "pardus" / "config.py").read_text(encoding="utf-8")
