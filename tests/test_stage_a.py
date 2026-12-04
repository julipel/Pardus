"""
Этап A ревью: №13, №14, №20, №26, №27, №43.
Каждый тест воспроизводит находку из review/*.md и без исправления падал бы.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from mock_openai import MockOpenAI, error
from pardus.assistant import Assistant
from pardus.config import Settings
from pardus.devices import BOTH, PARDUS_R, PARDUS_U
from pardus.factory import build_index, create_app
from pardus.filelock import LockBusy, exclusive_lock
from pardus.llm import LLMError, OpenAIClient, model_accepts_temperature
from pardus.search import INDEX_FILE, SearchIndex, load_chunks
from pardus.storage import Storage

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "knowledge" / "chunks.jsonl"


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    # В окружении задан HTTP(S)_PROXY: без NO_PROXY клиент идёт к моку через прокси и получает 403.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture(scope="module")
def chunks():
    return load_chunks(CHUNKS)


def settings_for(url: str, tmp_path: Path, **kw) -> Settings:
    base = Settings(openai_api_key="sk-test", openai_base_url=url, model_name="gpt-4.1-mini",
                    index_dir=tmp_path / "index", db_path=tmp_path / "t.db", chunks_path=CHUNKS,
                    llm_timeout=5.0, embed_timeout=5.0, log_salt="test-salt-0123456789abcdef")
    return replace(base, **kw)


def fake_embedder(dim=16, calls=None):
    def embed(texts):
        if calls is not None:
            calls.append(list(texts))
        rows = []
        for t in texts:
            rng = np.random.default_rng(abs(hash(t)) % (2 ** 32))
            rows.append(rng.normal(size=dim))
        return np.array(rows, dtype=np.float32)
    return embed


# ── №43: вывод eval в любой кодировке консоли ──

def test_eval_runs_with_cp1251_console():
    env = dict(os.environ, PYTHONIOENCODING="cp1251")
    env.pop("PYTHONUTF8", None)
    r = subprocess.run([sys.executable, "-m", "eval.run_eval"], cwd=ROOT, env=env,
                       capture_output=True, timeout=300)
    err = r.stderr.decode("utf-8", "replace")
    assert "UnicodeEncodeError" not in err, err[-500:]
    assert "Маршрутизация" in r.stdout.decode("utf-8", "replace")


# ── №26: temperature и причина ошибки ──

def test_temperature_not_sent_by_default(tmp_path):
    assert Settings.from_env.__func__  # from_env существует
    assert Settings().temperature is None
    with MockOpenAI() as m:
        OpenAIClient(settings_for(m.url, tmp_path)).chat([{"role": "user", "content": "x"}])
        assert "temperature" not in m.chat_requests()[0]


@pytest.mark.parametrize("model", ["gpt-5-mini", "gpt-6-luna", "o3-mini", "o4-mini"])
def test_reasoning_models_never_get_temperature(tmp_path, model):
    assert not model_accepts_temperature(model)
    with MockOpenAI() as m:
        OpenAIClient(settings_for(m.url, tmp_path, model_name=model, temperature=0.1)).chat(
            [{"role": "user", "content": "x"}])
        assert "temperature" not in m.chat_requests()[0]


def test_temperature_rejected_is_retried_without_it(tmp_path, caplog):
    def handler(path, body):
        if "temperature" in body:
            return error(400, "Unsupported value: 'temperature'", code="unsupported_value", param="temperature")
        return None
    with MockOpenAI(handler, reply="Готово") as m:
        c = OpenAIClient(settings_for(m.url, tmp_path, model_name="some-new-model", temperature=0.1))
        assert c.chat([{"role": "user", "content": "x"}]) == "Готово"
        assert c.chat([{"role": "user", "content": "x"}]) == "Готово"
        reqs = m.chat_requests()
        assert ["temperature" in b for b in reqs] == [True, False, False]   # третий раз уже не шлём


def test_error_reason_is_logged_and_kept(tmp_path, caplog):
    def handler(path, body):
        return error(401, "Incorrect API key provided", code="invalid_api_key", type_="invalid_request_error")
    with MockOpenAI(handler) as m:
        c = OpenAIClient(settings_for(m.url, tmp_path))
        with pytest.raises(LLMError) as ei:
            c.chat([{"role": "user", "content": "x"}])
    assert "AuthenticationError" in ei.value.code and "invalid_api_key" in ei.value.code
    assert "AuthenticationError" in caplog.text
    assert "sk-test" not in caplog.text and "sk-test" not in ei.value.code


def test_quota_message(tmp_path):
    def handler(path, body):
        return error(429, "You exceeded your current quota", code="insufficient_quota", type_="insufficient_quota")
    with MockOpenAI(handler) as m:
        c = OpenAIClient(settings_for(m.url, tmp_path))
        with pytest.raises(LLMError) as ei:
            c.chat([{"role": "user", "content": "x"}])
        assert "баланс" in str(ei.value)
        assert len(m.chat_requests()) <= 2


# ── №27: таймауты и число попыток ──

def test_chat_timeout_is_bounded(tmp_path):
    def handler(path, body):
        time.sleep(3)
        return None
    with MockOpenAI(handler) as m:
        c = OpenAIClient(settings_for(m.url, tmp_path, llm_timeout=0.5))
        t0 = time.time()
        with pytest.raises(LLMError) as ei:
            c.chat([{"role": "user", "content": "x"}])
        elapsed = time.time() - t0
    assert "Timeout" in ei.value.code
    assert elapsed < 5, elapsed
    assert len(m.chat_requests()) == 2           # 1 попытка + 1 повтор, не 3


def test_default_timeouts_fit_nginx():
    s = Settings()
    assert s.llm_timeout * (s.llm_max_retries + 1) < 90     # proxy_read_timeout в nginx
    assert s.embed_timeout <= 15


# ── №14: индекс — атомарная запись, проверка при загрузке, сборка только скриптом ──

def test_index_roundtrip_and_validation(tmp_path, chunks):
    emb = fake_embedder()
    idx = SearchIndex.build(chunks, emb, "m1")
    idx.save(tmp_path)
    assert list(tmp_path.iterdir()) == [tmp_path / INDEX_FILE]          # временных файлов не осталось
    ok = SearchIndex.load(chunks, emb, "m1", tmp_path)
    assert ok.status == "ok" and not ok.is_stale and ok.version == idx.version

    assert SearchIndex.load(chunks, emb, "m2", tmp_path).is_stale                  # сменили модель
    assert SearchIndex.load(chunks[:-3], emb, "m1", tmp_path).is_stale             # изменились фрагменты
    assert SearchIndex.load(chunks, None, "m1", tmp_path).is_stale                 # нет клиента
    assert SearchIndex.load(chunks, emb, "m1", tmp_path / "nope").is_stale         # нет индекса


def test_truncated_index_degrades_to_bm25(tmp_path, chunks):
    emb = fake_embedder()
    SearchIndex.build(chunks, emb, "m1").save(tmp_path)
    f = tmp_path / INDEX_FILE
    f.write_bytes(f.read_bytes()[: f.stat().st_size // 2])
    idx = SearchIndex.load(chunks, emb, "m1", tmp_path)
    assert idx.is_stale and "не читается" in idx.status
    assert idx.search("масса", PARDUS_R)                                           # поиск работает


def test_inconsistent_index_degrades_to_bm25(tmp_path, chunks):
    """Ревьюер: npy короче на 3 строки при верной версии → IndexError на каждом запросе."""
    emb = fake_embedder()
    idx = SearchIndex.build(chunks, emb, "m1")
    idx.emb = idx.emb[:-3]
    idx.save(tmp_path)
    loaded = SearchIndex.load(chunks, emb, "m1", tmp_path)
    assert loaded.is_stale and "не согласован" in loaded.status
    assert loaded.search("масса", PARDUS_U)


def test_concurrent_writer_never_gives_torn_index(tmp_path, chunks):
    """Ревьюер: писатель перезаписывает индекс, читатели получали EOFError/обрезанный JSON/300≠336."""
    emb = fake_embedder()
    a = SearchIndex.build(chunks, emb, "m1")
    b = SearchIndex.build(chunks[:300], emb, "m1")
    a.save(tmp_path)
    stop = threading.Event()
    statuses, errors = [], []

    def writer():
        i = 0
        while not stop.is_set():
            try:
                (a if i % 2 else b).save(tmp_path)
            except Exception as e:  # noqa: BLE001
                errors.append("writer: " + repr(e))
            i += 1

    def reader():
        for _ in range(60):
            try:
                statuses.append(SearchIndex.load(chunks, emb, "m1", tmp_path).status)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

    w = threading.Thread(target=writer)
    w.start()
    readers = [threading.Thread(target=reader) for _ in range(3)]
    for r in readers:
        r.start()
    for r in readers:
        r.join()
    stop.set()
    w.join()
    assert not errors, errors[:3]
    assert set(statuses) <= {"ok", "bm25-only: индекс устарел (фрагменты или модель изменились)"}, set(statuses)


def test_second_build_is_locked(tmp_path):
    lock = tmp_path / ".build.lock"
    with exclusive_lock(lock):
        code = ("import sys; from pathlib import Path; sys.path.insert(0, r'%s');"
                "from pardus.filelock import exclusive_lock, LockBusy\n"
                "try:\n    exclusive_lock(Path(r'%s')).__enter__(); print('acquired')\n"
                "except LockBusy:\n    print('busy')") % (ROOT, lock)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout
    assert out.strip() == "busy"
    with exclusive_lock(lock):          # после освобождения снова берётся
        pass


def test_build_index_while_locked_raises(tmp_path):
    s = settings_for("http://127.0.0.1:9/v1", tmp_path)
    with exclusive_lock(s.index_dir / ".build.lock"):
        with pytest.raises(LockBusy):
            build_index(s, OpenAIClient(s))


def test_service_start_does_not_build_index(tmp_path):
    """Раньше create_app без индекса сам считал эмбеддинги (оба сервиса сразу, гонка и двойная оплата)."""
    with MockOpenAI() as m:
        app = create_app(settings_for(m.url, tmp_path))
        assert app.index.is_stale and "нет файла" in app.index.status
        assert not [p for p, _ in m.requests if p.endswith("/embeddings")]
        assert not (tmp_path / "index").exists()


def test_build_index_script_then_service_loads_it(tmp_path):
    with MockOpenAI() as m:
        s = settings_for(m.url, tmp_path)
        build_index(s, OpenAIClient(s))
        app = create_app(s)
        assert app.index.status == "ok"


# ── №13: сбой эмбеддинга вопроса → BM25, запись в журнал, не 500 и не молчание ──

def _hybrid_index(chunks, tmp_path, embedder):
    SearchIndex.build(chunks, fake_embedder(), "m1").save(tmp_path)
    return SearchIndex.load(chunks, embedder, "m1", tmp_path)


class FakeChat:
    def __init__(self, reply="Масса 2,5 кг [1]."):
        self.reply, self.calls = reply, []

    def __call__(self, messages):
        self.calls.append(messages)
        return self.reply


def test_embedding_failure_falls_back_to_bm25(tmp_path, chunks):
    good = fake_embedder()

    def broken(texts):
        if len(texts) == 1:                 # вопрос пользователя
            raise LLMError("Ошибка эмбеддингов", code="APIConnectionError")
        return good(texts)

    idx = _hybrid_index(chunks, tmp_path, broken)
    assert idx.status == "ok"
    st = Storage(tmp_path / "t.db")
    chat = FakeChat()
    ans = Assistant(idx, chat, st, model_name="m").answer("Сколько весит Пардус-Р?")
    assert ans.error is None and ans.text.startswith("Масса") and ans.sources
    assert ans.warning and "APIConnectionError" in ans.warning
    assert chat.calls                                            # модель получила контекст из BM25
    assert st.stats()["cache_size"] == 0                         # неполный ответ не кешируется


def test_wrong_dimension_query_falls_back(tmp_path, chunks):
    idx = _hybrid_index(chunks, tmp_path, fake_embedder(dim=8))     # индекс 16, запрос 8
    ans = Assistant(idx, FakeChat()).answer("Сколько весит Пардус-У?")
    assert ans.warning and "форма" in ans.warning and ans.error is None


def test_query_embedded_once_per_question(tmp_path, chunks):
    calls = []
    idx = _hybrid_index(chunks, tmp_path, fake_embedder(calls=calls))
    Assistant(idx, FakeChat()).answer("Чем Пардус-Р отличается от Пардус-У?")
    assert len(calls) == 1                     # раньше: по разу на каждый аппарат при сравнении


def test_vector_branch_respects_device_filter(tmp_path, chunks):
    idx = _hybrid_index(chunks, tmp_path, fake_embedder())
    q, _ = idx.embed_query("масса")
    for device, other in [(PARDUS_R, PARDUS_U), (PARDUS_U, PARDUS_R)]:
        hits = idx.search("zzzz", device, top_k=50, qvec=q)       # BM25 пуст — только векторная ветка
        assert hits and all(h.chunk.device != other for h in hits)


def test_api_logs_embedding_fallback(tmp_path, chunks, monkeypatch):
    """Через настоящий FastAPI: эмбеддинг вопроса падает → 200, ответ, запись warning в журнал."""
    from fastapi.testclient import TestClient
    from pardus.api import create_api

    def handler(path, body):
        if path.endswith("/embeddings") and len(body["input"]) == 1:
            return error(500, "boom", type_="server_error")
        return None

    with MockOpenAI(handler, reply="Масса 2,5 кг [1].", dim=16) as m:
        s = settings_for(m.url, tmp_path, llm_max_retries=0)
        build_index(s, OpenAIClient(s))
        with TestClient(create_api(s)) as client:
            r = client.post("/chat", json={"message": "Сколько весит Пардус-Р?"})
        assert r.status_code == 200, r.text
        assert "2,5 кг" in r.json()["answer"]
    with Storage(s.db_path)._conn as conn:
        row = conn.execute("SELECT warning, error FROM logs").fetchone()
    assert row[0] and "InternalServerError" in row[0] and row[1] is None


# ── №20: зависимости запинены с хешами ──

def test_lock_file_is_pinned_with_hashes():
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    reqs = [l for l in lock.splitlines() if l and not l.startswith((" ", "#", "\t"))]
    assert reqs
    for line in reqs:
        assert re.match(r"^[A-Za-z0-9_.\-\[\]]+==[^ ]+", line), line
    assert lock.count("--hash=sha256:") >= len(reqs)
    names = {l.split("==")[0].lower() for l in reqs}
    assert {"openai", "fastapi", "starlette", "python-telegram-bot", "uvicorn", "numpy"} <= names
    assert "pytest" not in names                                   # dev-зависимости отдельно


def test_runtime_modules_import():
    import pardus.api  # noqa: F401
    import pardus.bot  # noqa: F401


# ── №2: README разворачивает этот репозиторий ──

def test_readme_points_to_new_repository():
    files = [ROOT / "README.md", *(ROOT / "deploy").iterdir(), *(ROOT / "pardus").glob("*.py"),
             *(ROOT / "scripts").glob("*.py"), ROOT / "env.example"]
    for f in files:
        assert "Pardus-R_rag_bot" not in f.read_text(encoding="utf-8"), f
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "git clone https://github.com/julipel/Pardus.git" in readme
    assert "review-fixes" not in readme          # исправления слиты в main (PR #1)


def test_journal_gets_error_reason_not_user_text(tmp_path, chunks):
    """№26: в журнале по всем ошибкам было одно и то же «Не удалось получить ответ…»."""
    def boom(_):
        raise LLMError("Не удалось получить ответ от модели, попробуйте позже.",
                       code="BadRequestError status_code=400 param=temperature")
    ans = Assistant(SearchIndex(chunks), boom).answer("Масса Пардус-Р?")
    assert ans.text.startswith("Не удалось") and "param=temperature" in ans.error
