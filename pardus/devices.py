"""
Аппараты и определение того, о каком аппарате вопрос.

Принцип: в медицинском изделии нельзя подмешивать характеристики одного
аппарата в ответ про другой. Поэтому:
  1. Если аппарат уверенно назван в вопросе — используем его (сессия не важна).
  2. Если вопрос про сравнение — ищем по обоим.
  3. Если вопрос только про общие компоненты (детектор FRV1417W, ПО FutureView,
     DICOM/PACS, роутер) — ищем по общим документам, аппарат не нужен.
  4. Если название похоже на аппарат, но распознано неуверенно («пардус у детей»,
     «Пардус-Т») и не совпадает с аппаратом сессии — переспрашиваем.
  5. Иначе берём аппарат, выбранный ранее в сессии, а если его нет —
     просим пользователя выбрать.

Текст до регулярок нормализуется (normalize_text): NFKC, невидимые символы, ё → е,
все виды дефисов и минусов → «-». Латинские двойники букв в названии
(«Пaрдус», «Pardus-P», «Pardus-Y») учтены классами символов.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import List, Optional, Tuple

PARDUS_R = "pardus-r"
PARDUS_U = "pardus-u"
BOTH = "both"
COMMON = "common"

DEVICE_NAMES = {
    PARDUS_R: "Пардус-Р",
    PARDUS_U: "Пардус-У",
    BOTH: "оба аппарата",
    COMMON: "детектор и ПО (общие для обоих)",
}

DEVICE_SHORT = {
    PARDUS_R: "портативный острофокусный аппарат, 55–65 кВ, 2,5 кг",
    PARDUS_U: "переносной аппарат, 55–70 кВ, 3,5 кг, с педиатрическим фильтром",
}

# Все дефисы, тире и минусы (в том числе U+2011 неразрывный и U+2212 минус) → «-».
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹘﹣－"), "-")


def normalize_text(text: str) -> str:
    """NFKC, без невидимых символов (мягкий перенос, нулевой ширины), ё → е, дефисы → «-». Регистр сохраняется."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Cc") or ch in "\n\t")
    return text.replace("ё", "е").replace("Ё", "Е").translate(_DASHES)


# «Пардус» с латинскими двойниками и опечаткой без «у» («Пардс»), плюс падежные окончания.
_NAME = r"(?<![a-zа-я])[пp][аоao][рpr][дd][уuy]?[сcs]{1,2}(?P<end>ом|ов|ам|ах|ы|а|у|е)?"
_R_LETTERS, _U_LETTERS = "рpr", "уuy"
_NAME_LETTER_RE = re.compile(
    _NAME + r"(?P<sep>[\s\-/.:_(\['’‘`\"«»„“”]*)(?P<letter>[рpruуy])(?![a-zа-я0-9])", re.I)
# После буквы аппарата — вторая буква через «/», «,», «и», «или», «+», «&»: «Пардус-Р/У», «Пардус Р и У».
_PAIR_TAIL_RE = re.compile(r"\s*(?:/|,|\+|&|\bи\b|\bили\b|\band\b)\s*-?\s*(?P<l>[рpruуy])(?![a-zа-я0-9])", re.I)
# Пара букв без слова «пардус»: «между Р и У», «Р/У».
_BARE_PAIR_RE = re.compile(
    r"(?<![a-zа-я0-9-])(?:[рr]\s*(?:/|\bи\b|\bили\b|,)\s*[уu]|[уu]\s*(?:/|\bи\b|\bили\b|,)\s*[рr])(?![a-zа-я0-9])", re.I)
# Название через дефис/косую черту с другой одиночной буквой: «Пардус-Т», «Пардус/М» — неизвестная модель.
_NAME_OTHER_RE = re.compile(_NAME + r"[\s\"«»]*[-/][\s\"«»]*(?P<letter>[a-zа-я])(?![a-zа-я0-9])", re.I)

# Сравнение. Сильные признаки — сами по себе; «отличаются», «разница» — только рядом со словами
# про аппараты (иначе «чем отличаются режимы» стало бы сравнением аппаратов).
_BOTH_STRONG_RE = re.compile(
    r"(\b(оба|обе|обоих|обеих|обоим)\b|\bсравн\w*|\bvs\b|\bversus\b|"
    r"\b(в\s+)?(как\w*|котор\w*)\s+из\s+(аппарат\w*|пардус\w*|них|двух)\b|"
    r"\bкак\w*\s+(аппарат|пардус|систем)\w*\s+(лучше|выбрать|предпочесть|подходит|подойдет)\b|"
    r"\bчто\s+выбрать\b|\bвыбрать\s+между\b|\bмежду\s+(ними|аппаратами|пардусами|двумя)\b)",
    re.I,
)
_BOTH_WEAK_RE = re.compile(r"(\bотлича\w*|\bотличи[яеий]\w*|\bразниц\w*|\bразличи[яей]\w*|\bчем\b.{0,40}\bлучше\b)", re.I)
_BOTH_CONTEXT_RE = re.compile(r"(аппарат\w*|пардус\w*|pardus|\bони\b|\bних\b|\bдвух\b|\bмодел\w*)", re.I)
# «А у второго?», «у другого аппарата» — противоположный аппарат сессии.
_OTHER_RE = re.compile(
    r"(\bу\s+(второго|другого)\b|\b(втор|друг)(ой|ого|ом|ому)\s+(аппарат|пардус)\w*)", re.I)

_COMMON_RE = re.compile(
    r"(детектор|frv1417|futureview|future view|футур|dicom|pacs|пакс|роутер|маршрутизатор|"
    r"wi-?fi|вай-?фай|рабочий список|worklist|лиценз|программ\w* обеспечени)",
    re.I,
)
# Признаки того, что вопрос про сам излучатель, а не только про детектор/ПО.
_EMITTER_RE = re.compile(
    r"(кв\b|киловольт|анодн|\bмас\b|\bма\b|экспозиц|\bдоз|излучател|трубк|фокус|фильтр|"
    r"штатив|аккумулятор аппарат|снимков на заряд)",
    re.I,
)
# Слова, общие для детектора и аппарата (масса, гарантия, РУ, комплект…): говорят об излучателе,
# только если в вопросе есть и сам аппарат («Сколько весит аппарат с детектором?»).
_GENERIC_RE = re.compile(
    r"(\bвес|\bмасс|габарит|гарант|паспорт|регистрацион|\bру\b|комплект|\bцен[аыу]\b|стоимост|аккумулятор)", re.I)
_DEVICE_WORD_RE = re.compile(r"(аппарат|излучател|систем|пардус|pardus)", re.I)


@dataclass
class Route:
    device: Optional[str]          # PARDUS_R / PARDUS_U / BOTH / COMMON / None (нужно спросить)
    reason: str
    named: bool = False            # аппарат(ы) назван(ы) в тексте вопроса уверенно
    remember: bool = False         # канал должен запомнить device как аппарат сессии

    @property
    def needs_choice(self) -> bool:
        return self.device is None


def _letter_device(ch: str) -> str:
    return PARDUS_R if ch.lower() in _R_LETTERS else PARDUS_U


def _confident(m: re.Match, text: str) -> bool:
    """Буква после «Пардус» — название аппарата, а не предлог или окончание."""
    letter, sep = m.group("letter"), m.group("sep")
    punct = {c for c in sep if not c.isspace()}
    if punct:                                          # дефис, «/», «.», «_», кавычка — однозначно, кроме:
        if punct <= {".", ":"} and sep != sep.rstrip():   # конца фразы: «пардус. У меня…», «Пардус: у нас…»
            return False
        if "(" in punct or "[" in punct:               # скобка — только закрытая сразу: «Пардус (У)»
            return re.match(r"\s*[)\]]", text[m.end():]) is not None
        return True
    if not sep:                                        # слитно: «PardusR», «ПардусУ»; «Пардусу» — падеж
        return letter.isascii() or (letter.isupper() and not m.group(0)[:-1].isupper())
    if letter.lower() in _R_LETTERS or letter.isupper():  # «пардус р», «Пардус У»
        return True
    # строчная «у» после пробела: «пардус у?» — название; «пардус у детей» — предлог.
    # После предлога не бывает союза: «пардус у и сколько он стоит», «пардус у или р» — название.
    return re.match(r"\s*([?!.,;:)—–-]|$|(?:и|или|а|но)(?![a-zа-яё0-9]))", text[m.end():], re.I) is not None


_LOOKALIKE = str.maketrans("apocyexkmtbhr", "арссуехкмтвнр")
_FUZZY_WORD_RE = re.compile(
    r"(?<![a-zа-я])(?P<w>[a-zа-я]{4,9})[\s\-/.:_(\['’‘`\"«»„“”]{0,3}(?P<letter>[рpruуy])(?![a-zа-я0-9])", re.I)


def _osa(a: str, b: str) -> int:
    """Расстояние Дамерау–Левенштейна (OSA): вставка, удаление, замена, перестановка соседних."""
    d = [[i + j if i * j == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def _fuzzy_suspects(text: str) -> List[str]:
    """Слово, похожее на «пардус» (одна опечатка: «Падрус», «Парндус»), и за ним буква Р/У.
    Уверенно аппаратом это не считается, но и молча отвечать про аппарат сессии нельзя (Н1)."""
    out = []
    for m in _FUZZY_WORD_RE.finditer(text):
        w = m.group("w").lower().translate(_LOOKALIKE)
        stems = {w} | {w[:-len(e)] for e in ("ом", "ов", "ам", "ах", "ы", "а", "у", "е") if w.endswith(e)}
        if any(_osa(s, "пардус") <= 1 for s in stems):
            out.append(_letter_device(m.group("letter")))
    return out


def _named(text: str) -> Tuple[set, List[str]]:
    """(уверенно названные аппараты, сомнительные кандидаты)."""
    devices, suspects = set(), []
    if not _NAME_LETTER_RE.search(text):
        suspects.extend(_fuzzy_suspects(text))
    for m in _NAME_LETTER_RE.finditer(text):
        dev = _letter_device(m.group("letter"))
        if _confident(m, text):
            devices.add(dev)
            tail = _PAIR_TAIL_RE.match(text, m.end())
            if tail:
                devices.add(_letter_device(tail.group("l")))
        elif m.group("sep"):                           # «пардус у детей»: может быть и «Пардус-У»
            suspects.append(dev)
    for m in _NAME_OTHER_RE.finditer(text):
        if m.group("letter").lower() not in _R_LETTERS + _U_LETTERS:
            suspects.append("unknown")
    if _BARE_PAIR_RE.search(text):
        devices |= {PARDUS_R, PARDUS_U}
    return devices, suspects


def _is_comparison(q: str) -> bool:
    return bool(_BOTH_STRONG_RE.search(q) or (_BOTH_WEAK_RE.search(q) and _BOTH_CONTEXT_RE.search(q)))


def _is_common(q: str) -> bool:
    if not _COMMON_RE.search(q) or _EMITTER_RE.search(q):
        return False
    return not (_GENERIC_RE.search(q) and _DEVICE_WORD_RE.search(q))


def detect_device(question: str, session_device: Optional[str] = None) -> Route:
    text = normalize_text(question)
    q = text.lower()
    devices, suspects = _named(text)

    if devices == {PARDUS_R, PARDUS_U}:
        return Route(BOTH, "названы оба аппарата", named=True, remember=True)
    if devices:
        dev = devices.pop()
        return Route(dev, "аппарат назван в вопросе", named=True, remember=True)
    if _is_comparison(q):
        # Сравнение без названий в сессии не запоминается: следующий вопрос без названия
        # не должен молча превращаться в сравнение.
        return Route(BOTH, "сравнение аппаратов")
    if _is_common(q) and not suspects:
        return Route(COMMON, "вопрос про общие компоненты")
    if _OTHER_RE.search(q):
        if session_device in (PARDUS_R, PARDUS_U):
            other = PARDUS_U if session_device == PARDUS_R else PARDUS_R
            return Route(other, "второй аппарат относительно выбранного", remember=True)
        return Route(None, "непонятно, какой аппарат второй")
    if suspects:
        if session_device in (PARDUS_R, PARDUS_U) and set(suspects) == {session_device}:
            return Route(session_device, "аппарат выбран ранее")
        return Route(None, "название аппарата распознано неуверенно")
    if session_device in (PARDUS_R, PARDUS_U, BOTH):
        return Route(session_device, "аппарат выбран ранее")
    return Route(None, "аппарат не указан")


def allowed_devices(device: str) -> set:
    """Какие метки device у фрагментов подходят для выбранного режима."""
    if device == COMMON:
        return {COMMON}
    if device == BOTH:
        return {PARDUS_R, PARDUS_U, COMMON}
    if device in (PARDUS_R, PARDUS_U):
        return {device, COMMON}
    raise ValueError(f"неизвестный аппарат: {device!r}")
