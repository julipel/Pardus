"""
Ассистент: вопрос → определение аппарата → поиск → ответ со ссылками.

Каналы (Telegram, веб) вызывают только Assistant.answer() и сами решают,
как показать результат.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, List, Optional, Tuple

from .chunking import Chunk
from .contacts import DISTRIBUTOR_EMAIL, DISTRIBUTOR_LINE, DISTRIBUTOR_NAME, DISTRIBUTOR_URL
from .devices import BOTH, COMMON, DEVICE_NAMES, PARDUS_R, PARDUS_U, Route, detect_device
from .limits import LLMBudget
from .llm import LLMError, extra_call_gate
from .search import Hit, SearchIndex, is_detector_section
from .storage import Storage

ChatFn = Callable[[List[dict]], str]

# Вопрос не по теме: модель отвечает маркером, текст для пользователя — фиксированный
# (без источников, без контактов дистрибьютора, не кешируется).
OFF_TOPIC_MARKER = "НЕ_ПО_ТЕМЕ"
OFF_TOPIC = ("Я консультирую только по рентгеновским системам «Пардус-Р» и «Пардус-У»: "
             "характеристики, эксплуатация, обслуживание, комплектация. Спросите, пожалуйста, о них.")
log = logging.getLogger("pardus.assistant")

SYSTEM_PROMPT = f"""Ты — консультант по рентгеновским системам производства ООО «Петерконсалт»:
• «Пардус-Р» — система портативная, аппарат рентгенодиагностический острофокусный;
• «Пардус-У» — система переносная, аппарат рентгеновский переносной.
В обе системы входят одинаковый плоскопанельный детектор Futuraytec FRV1417W и ПО FutureView.
Собеседники — врачи, рентгенолаборанты, инженеры и специалисты по закупкам.

Правила:
0. Если вопрос не о системах «Пардус-Р» и «Пардус-У», их детекторе, ПО, применении,
   эксплуатации, обслуживании, комплектации или покупке (например, о погоде, новостях,
   других товарах, общих темах), ответь ровно одним словом {OFF_TOPIC_MARKER} и больше ничего не пиши.
1. Отвечай только по фрагментам документации ниже. Если ответа нет ни на одну часть вопроса,
   начни ответ ровно с фразы «В документации этого нет.» и предложи обратиться к официальному
   дистрибьютору {DISTRIBUTOR_NAME}: {DISTRIBUTOR_URL}, {DISTRIBUTOR_EMAIL}. Номер источника к этой фразе не ставь.
   Если ответ есть только на часть вопроса — сначала ответь на неё, затем одной фразой
   «В документации не указано …» назови, чего нет, и предложи обратиться к дистрибьютору.
   Других контактов не давай. Ничего не придумывай.
2. Аппараты разные. Отвечая про один аппарат, используй только фрагменты с его меткой
   и общие (детектор, ПО). Никогда не переноси цифры одного аппарата на другой.
3. Различай рентгеновский аппарат (излучатель) и детектор: у них свои масса, аккумулятор,
   размеры. Если вопрос неоднозначен («сколько весит», «сколько работает аккумулятор»),
   сначала ответь про аппарат, затем отдельно — про детектор, явно подписав.
4. Числа, единицы, диапазоны, номера РУ, ТУ, модели — переписывай точно как в документе.
5. Фрагменты с пометкой «скан» распознаны с картинки и могут содержать ошибки в цифрах.
   Если они расходятся с текстовым документом — верь текстовому.
   Эталон характеристик аппарата — паспорт. Если паспорт и руководство по эксплуатации (РЭ)
   расходятся (разные числа или формулировки, например «1,5 мА» и «не менее 1,5 мА»),
   приведи обе формулировки, каждую со своим номером источника, и прямо скажи, что документы расходятся.
6. После каждого факта ставь номер фрагмента-источника в квадратных скобках: [2].
7. При сравнении аппаратов давай значения по каждому параметру для обоих, по строке на параметр.
8. Не ставь диагнозов и не назначай исследования конкретному пациенту; не заменяй врача-рентгенолога.
   Вопросы радиационной безопасности — только по документации, без своих оценок доз.
9. Пиши по-русски, коротко и по делу. Без markdown: никаких звёздочек, решёток, таблиц.
   Для перечислений — строки, начинающиеся с «– ».
10. Отвечай только на заданный вопрос. Не добавляй сведения, о которых не спрашивали,
    даже если они есть во фрагментах.
11. Номер источника ставь только к фактам из документации — не к фразам о том,
    что сведений нет.
12. Собеседник не видит фрагментов: не упоминай «фрагменты» и «предоставленный контекст»,
    говори «в документации»."""
PROMPT_VERSION = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8]

GENERIC_ERROR = "Не удалось получить ответ, попробуйте позже."
BUSY_NOW = ("Сейчас консультанту задают слишком много вопросов. Попробуйте через минуту "
            "или обратитесь напрямую. " + DISTRIBUTOR_LINE + ".")
BUDGET_EXCEEDED = ("Сегодня консультант исчерпал дневной лимит ответов. Попробуйте завтра "
                   "или обратитесь напрямую. " + DISTRIBUTOR_LINE + ".")

NO_ANSWER_HINTS = ("в документации этого нет", "в документации нет", "нет информации", "не содержится",
                   "в предоставленных фрагментах")


def is_off_topic(text: str) -> bool:
    """Модель ответила маркером «не по теме» (возможно, с точкой, кавычками или пробелами)."""
    return text.strip(" \t\n.«»\"'").upper().replace(" ", "_") == OFF_TOPIC_MARKER


@dataclass
class Source:
    n: int
    title: str
    section: str
    pages: str
    device: str

    def label(self) -> str:
        sec = f", {self.section.split(' › ')[-1]}" if self.section else ""
        return f"{self.title}{sec}, {self.pages}"


@dataclass
class Answer:
    text: str
    device: Optional[str]
    needs_device: bool = False
    sources: List[Source] = field(default_factory=list)
    from_cache: bool = False
    error: Optional[str] = None
    warning: Optional[str] = None      # ответ дан, но с деградацией (например, поиск только BM25)
    response_ms: int = 0
    remember_device: Optional[str] = None   # что канал должен запомнить как аппарат сессии (None — не менять)

    @property
    def device_label(self) -> str:
        return DEVICE_NAMES.get(self.device or "", "")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["device_label"] = self.device_label
        d["sources"] = [dict(asdict(s), label=s.label()) for s in self.sources]
        return d


# Решение владельца 1: эталон — паспорт. В контексте фрагменты паспорта идут первыми,
# затем выписка из реестра, затем РЭ аппарата, затем документы детектора и ПО.
DOC_PRIORITY = {"passport": 0, "registry": 1, "manual": 2}


def order_by_source(hits: List[Hit], device_first: bool = False) -> List[Hit]:
    """Устойчивая сортировка: внутри одного типа документа сохраняется порядок релевантности."""
    dev = {PARDUS_R: 0, PARDUS_U: 1, COMMON: 2}

    def key(item):
        pos, h = item
        d = dev.get(h.chunk.device, 3) if device_first else 0
        return (d, DOC_PRIORITY.get(h.chunk.doc_type, 3), pos)

    return [h for _, h in sorted(enumerate(hits), key=key)]


# Вопрос о числовом параметре аппарата — в контекст добавляется таблица технических данных паспорта.
_SPEC_QUESTION_RE = re.compile(
    r"(\bвес|\bмасс|тяжел|тяжёл|габарит|размер|\bкв\b|кв\b|киловольт|напряжени|анодн|\bток|\bма\b|\bмас\b|"
    r"фокус|снимк|заряд|аккумулятор|батаре|экспозиц|мощност|расстояни|\bкфр\b|дальномер|фильтр|"
    r"ослаблени|\bспо\b|трубк|характеристик|параметр|диапазон|сколько|время|частот|температур)",
    re.I,
)
# Регистрация: номер РУ — в первом фрагменте выписки из реестра, а гибридный поиск поднимает
# соседние (срок действия, комплектность) или паспорт. «ТУ» — только заглавными («в ту сторону»).
_REGISTRY_QUESTION_RE = re.compile(r"регистрац|реестр|удостоверени|\bру\b|\bрзн\b|\bерул\b", re.I)
# Класс риска, вид изделия по номенклатуре (код НКМИ), ОКПД2 — один и тот же фрагмент выписки
_CLASSIFICATION_QUESTION_RE = re.compile(
    r"класс\w*\s+(?:потенциальн\w*\s+)?риск|нкми|номенклатур|\bвид\w*\s+(?:медицинск\w*\s+)?издели|окпд|\bокп\b",
    re.I)
_CLASSIFICATION_MARK = "в соответствии с номенклатурной классификацией"
# Фрагмент с номером: выписка из реестра аппарата или само РУ детектора
_REGISTRY_NUMBER_RE = {"registry": re.compile(r"Регистрационный номер медицинского изделия"),
                       "registration": re.compile(r"№ РЗН \d")}
# Назначение и показания: раздел «НАЗНАЧЕНИЕ» паспорта. На «в каких случаях подходит»
# поиск находил правила безопасности и меры предосторожности.
_PURPOSE_QUESTION_RE = re.compile(
    r"назначени|предназнач|показани|противопоказ|в каких случаях|для чего|для каких|подходит|"
    r"област\w* применени|применя|какие исследовани|что можно (?:сним|исследов)",
    re.I,
)


def _dedupe(hits: List[Hit]) -> List[Hit]:
    seen, out = set(), []
    for h in hits:
        if h.chunk.id not in seen:
            seen.add(h.chunk.id)
            out.append(h)
    return out


def _context_block(n: int, c: Chunk, route: Optional[str] = None) -> str:
    if c.device == COMMON:
        label = "общее: детектор/ПО"
    elif route == COMMON and is_detector_section(c):
        label = f"общее: детектор (из РЭ «{DEVICE_NAMES[c.device]}»)"
    else:
        label = DEVICE_NAMES[c.device]
    ocr = " (скан, возможны ошибки распознавания)" if c.ocr else ""
    return f"[{n}] {label} | {c.header()}{ocr}\n{c.text}"


def _pages(c: Chunk) -> str:
    return f"стр. {c.page_start}" if c.page_start == c.page_end else f"стр. {c.page_start}–{c.page_end}"


MAX_CITED_RANGE = 20


def _cited(text: str, limit: Optional[int] = None) -> List[int]:
    """Номера ссылок [n], [n, m], [a–b]. Диапазон обрезается до 1..limit, а слишком широкий
    (шире MAX_CITED_RANGE) отбрасывается: «[1-999999999]» из ответа модели не должен съесть память (№12)."""
    nums: List[int] = []
    for group in re.findall(r"\[(\d+(?:\s*[,–-]\s*\d+)*)\]", text):
        for part in re.split(r"\s*,\s*", group):
            if re.search(r"[–-]", part):
                ends = [int(x) for x in re.split(r"\s*[–-]\s*", part)]
                if len(ends) != 2:                     # «[1-2-3]» — не диапазон, пропускаем (Н3)
                    continue
                a, b = ends
                if b - a > MAX_CITED_RANGE:
                    continue
                hi = b if limit is None else min(b, limit)
                nums.extend(range(max(a, 1), hi + 1))
            else:
                nums.append(int(part))
    return list(dict.fromkeys(n for n in nums if limit is None or 1 <= n <= limit))


def _strip_markdown(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*[*•]\s+", "– ", text, flags=re.M)
    return text.strip()


class Assistant:
    def __init__(self, index: SearchIndex, chat: ChatFn, storage: Optional[Storage] = None,
                 top_k: int = 6, model_name: str = "", daily_llm_limit: int = 0,
                 budget: Optional[LLMBudget] = None):
        self.index = index
        self.chat = chat
        self.storage = storage
        self.top_k = top_k
        self.model_name = model_name
        self.daily_llm_limit = daily_llm_limit
        # Н6: бюджет по каналам; без явного — только общий суточный лимит, как раньше
        self.budget = budget or LLMBudget(storage, daily_llm_limit)

    @property
    def version(self) -> str:
        # С версией промпта: после его правки старые ответы из кеша не выдаются
        return f"{self.index.version}:{self.model_name}:{PROMPT_VERSION}"

    def route(self, question: str, session_device: Optional[str]) -> Route:
        return detect_device(question, session_device)

    def resolve_route(self, question: str, session_device: Optional[str] = None,
                      forced_device: Optional[str] = None) -> Route:
        """Маршрут с учётом кнопки. Кнопка (forced) отвечает на переспрос, но аппарат, уверенно названный
        в самом тексте, важнее: иначе клиент API получит цифры Р на вопрос «Сколько весит Пардус-У?» (№47)."""
        route = self.route(question, session_device)
        if forced_device and not route.named:
            route = Route(forced_device, "выбран пользователем",
                          remember=forced_device in (PARDUS_R, PARDUS_U, BOTH))
        return route

    def _spec_chunks(self, device: str) -> List[Hit]:
        """Таблица «Основные технические данные» из паспорта аппарата."""
        return [Hit(c, 0.0) for c in self.index.chunks
                if c.device == device and c.doc_type == "passport" and "ТЕХНИЧЕСКИЕ ДАННЫЕ" in c.section]

    def _pinned(self, question: str, device: str) -> List[Hit]:
        """Фрагменты, которые для вопроса этого вида всегда нужны в контексте, независимо от поиска."""
        reg = bool(_REGISTRY_QUESTION_RE.search(question) or re.search(r"\bТУ\b", question))
        cls = bool(_CLASSIFICATION_QUESTION_RE.search(question))
        purpose = bool(_PURPOSE_QUESTION_RE.search(question))
        if not (reg or cls or purpose):
            return []

        def wanted(c: Chunk) -> bool:
            number = _REGISTRY_NUMBER_RE.get(c.doc_type)
            return bool(
                (reg and number and number.search(c.text))
                or (cls and c.doc_type in _REGISTRY_NUMBER_RE and _CLASSIFICATION_MARK in c.text)
                or (purpose and c.doc_type == "passport" and c.section.strip().upper() == "НАЗНАЧЕНИЕ"))

        return [Hit(c, 0.0) for c in self.index.chunks if c.device == device and wanted(c)]

    def retrieve(self, question: str, device: str) -> List[Hit]:
        return self._retrieve(question, device)[0]

    def _retrieve(self, question: str, device: str) -> Tuple[List[Hit], Optional[str]]:
        """Фрагменты и причина деградации (None — всё штатно). Вектор вопроса считается один раз."""
        qvec, problem = self.index.embed_query(question)
        return self._search(question, device, qvec), problem

    def _search(self, question: str, device: str, qvec) -> List[Hit]:
        if device in (PARDUS_R, PARDUS_U):
            found = self.index.search(question, device, self.top_k, qvec=qvec)
            # Вопрос о параметре аппарата: таблица паспорта (эталон) всегда в контексте, иначе BM25
            # может поднять таблицы детектора и сумки, а 3,5 кг из паспорта не попадёт вовсе (№10).
            if _SPEC_QUESTION_RE.search(question):
                found = _dedupe(self._spec_chunks(device) + found)
            found = _dedupe(self._pinned(question, device) + found)
            return order_by_source(found)
        if device != BOTH:                                   # COMMON: детектор и ПО
            found = self.index.search(question, device, self.top_k, qvec=qvec)
            return order_by_source(_dedupe(self._pinned(question, device) + found))
        # Сравнение: таблицы характеристик обоих аппаратов + лучшие фрагменты по самому вопросу
        # «ПО» — только заглавными: предлог «по» («сравните по массе») не тянет детектор и ПО в сравнение (№45)
        include_common = bool(re.search(r"детектор|futureview|программ", question, re.I)
                              or re.search(r"\bПО\b", question))
        query = f"{question} назначение область применения комплектность"
        found = self.index.search(query, BOTH, max(3, self.top_k // 2), include_common=include_common, qvec=qvec)
        hits: List[Hit] = []
        seen = set()
        pinned = self._pinned(question, PARDUS_R) + self._pinned(question, PARDUS_U)
        for h in self._spec_chunks(PARDUS_R) + self._spec_chunks(PARDUS_U) + pinned + found:
            if h.chunk.id not in seen:
                seen.add(h.chunk.id)
                hits.append(h)
        # порядок: сначала всё про Р, потом про У (модели проще сопоставлять), внутри — паспорт первым
        return order_by_source(hits, device_first=True)

    def answer(self, question: str, session_device: Optional[str] = None,
               forced_device: Optional[str] = None, channel: str = "web") -> Answer:
        t0 = time.time()
        question = question.strip()
        route = self.resolve_route(question, session_device, forced_device)
        if route.needs_choice:
            return Answer(
                text="Уточните, пожалуйста, о каком аппарате вопрос: «Пардус-Р» (портативный, острофокусный) "
                     "или «Пардус-У» (переносной)?",
                device=None, needs_device=True,
            )
        device = route.device
        remember = device if route.remember else None

        key = None
        if self.storage:
            key = Storage.cache_key(question, device, self.version)
            cached = self.storage.cache_get(key)
            if cached:
                ans = Answer(text=cached["text"], device=device,
                             sources=[Source(**s) for s in cached["sources"]], from_cache=True,
                             remember_device=remember)
                ans.response_ms = int((time.time() - t0) * 1000)
                return ans

        # Суточный бюджет — до эмбеддинга и модели: исчерпан — не тратим ничего.
        refused = self.budget.consume(channel)
        if refused:
            return Answer(text=BUSY_NOW if refused == LLMBudget.PER_MINUTE else BUDGET_EXCEEDED, device=device,
                          error=refused, response_ms=int((time.time() - t0) * 1000), remember_device=remember)

        hits, warning = self._retrieve(question, device)
        if not hits:
            return Answer(text="В документации не нашлось подходящих сведений. Попробуйте переформулировать вопрос.",
                          device=device, response_ms=int((time.time() - t0) * 1000), remember_device=remember)

        context = "\n\n".join(_context_block(i + 1, h.chunk, device) for i, h in enumerate(hits))
        target = {
            PARDUS_R: "Вопрос про «Пардус-Р».",
            PARDUS_U: "Вопрос про «Пардус-У».",
            BOTH: "Вопрос про оба аппарата — сравни их.",
            COMMON: "Вопрос про детектор или ПО, общие для обоих аппаратов.",
        }[device]
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Фрагменты документации:\n\n{context}\n\n---\n{target}\nВопрос: {question}"},
        ]
        gate = extra_call_gate.set(lambda: self.budget.consume(channel) is None)
        try:
            raw = self.chat(messages)
        except Exception as e:  # noqa: BLE001 — LLMError и любые неожиданные ошибки
            # Пользователю — только подготовленный текст LLMError, иначе общий (№25: никаких str(e)).
            # В журнал — причина (класс, HTTP-код, код OpenAI).
            log.error("Ответ не получен: %s", getattr(e, "code", None) or type(e).__name__)
            return Answer(text=(str(e) if isinstance(e, LLMError) else "") or GENERIC_ERROR, device=device,
                          error=getattr(e, "code", None) or type(e).__name__,
                          response_ms=int((time.time() - t0) * 1000), remember_device=remember)
        finally:
            extra_call_gate.reset(gate)

        text = _strip_markdown(raw)
        if is_off_topic(text):
            return Answer(text=OFF_TOPIC, device=device,
                          response_ms=int((time.time() - t0) * 1000), remember_device=remember)
        sources: List[Source] = []
        refusal = any(h in text.lower() for h in NO_ANSWER_HINTS)
        if not refusal:
            seen = set()
            for n in _cited(text, len(hits)):
                if 1 <= n <= len(hits):
                    c = hits[n - 1].chunk
                    k = (c.doc_id, c.section, c.page_start)
                    if k not in seen:
                        seen.add(k)
                        sources.append(Source(n, c.doc_title, c.section, _pages(c), c.device))

        ans = Answer(text=text, device=device, sources=sources, warning=warning,
                     response_ms=int((time.time() - t0) * 1000), remember_device=remember)
        # В кеш — только полноценный ответ: не по неполному поиску, не отказ, со ссылками на фрагменты (№8).
        # Отказ или ответ без источников мог быть случайным сбоем модели — следующий вопрос спросит её снова.
        if self.storage and key and not warning and not refusal and sources:
            self.storage.cache_set(key, {"text": text, "sources": [asdict(s) for s in sources]})
        return ans


def format_plain(ans: Answer, show_device: bool = True) -> str:
    """Текст для Telegram: метка аппарата, ответ, список источников."""
    parts = []
    if show_device and ans.device and not ans.needs_device:
        parts.append(f"📌 {ans.device_label[:1].upper()}{ans.device_label[1:]}")
    parts.append(ans.text)
    if ans.sources:
        parts.append("Источники:\n" + "\n".join(f"[{s.n}] {s.label()}" for s in ans.sources))
    return "\n\n".join(parts)
