"""
Аппараты и определение того, о каком аппарате вопрос.

Принцип: в медицинском изделии нельзя подмешивать характеристики одного
аппарата в ответ про другой. Поэтому:
  1. Если аппарат назван в вопросе — используем его.
  2. Если вопрос про сравнение — ищем по обоим.
  3. Если вопрос только про общие компоненты (детектор FRV1417W, ПО FutureView,
     DICOM/PACS, роутер) — ищем по общим документам, аппарат не нужен.
  4. Иначе берём аппарат, выбранный ранее в сессии, а если его нет —
     просим пользователя выбрать.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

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

# «пардус-р», «пардус р», «пардусе-р», «pardus-r», «пардус-p» (латинская p)
_R_RE = re.compile(r"(пардус\w*|pardus)[\s\-–—«»\"]*[рpr]\b", re.I)
_U_RE = re.compile(r"(пардус\w*|pardus)[\s\-–—«»\"]*[уuy]\b", re.I)
_BOTH_RE = re.compile(
    r"(сравни|сравнен|отлича|отличи|разниц|различ|\bvs\b|versus|оба\b|обоих|обе\b|"
    r"как(ой|ую) (\w+ )?(из|выбрать|лучше|предпочесть)|что выбрать|выбрать между|чем .* лучше)",
    re.I,
)
_COMMON_RE = re.compile(
    r"(детектор|frv1417|futureview|future view|футур|dicom|pacs|пакс|роутер|маршрутизатор|"
    r"wi-?fi|вай-?фай|рабочий список|worklist|лиценз|программ\w* обеспечени)",
    re.I,
)
# признаки того, что вопрос всё-таки про сам излучатель, а не только про детектор/ПО
_EMITTER_RE = re.compile(
    r"(кв\b|киловольт|анодн|\bмас\b|\bма\b|экспозиц|\bдоз|излучател|трубк|фокус|фильтр|"
    r"\bвес|\bмасс|габарит|штатив|аккумулятор аппарат|снимков на заряд|гарант|паспорт|"
    r"регистрацион|\bру\b|комплект|\bцен[аыу]|стоимост)",
    re.I,
)


@dataclass
class Route:
    device: Optional[str]          # PARDUS_R / PARDUS_U / BOTH / COMMON / None (нужно спросить)
    reason: str

    @property
    def needs_choice(self) -> bool:
        return self.device is None


def detect_device(question: str, session_device: Optional[str] = None) -> Route:
    q = question.lower().replace("ё", "е")
    has_r, has_u = bool(_R_RE.search(q)), bool(_U_RE.search(q))

    if has_r and has_u:
        return Route(BOTH, "названы оба аппарата")
    if _BOTH_RE.search(q) and not (has_r or has_u) and re.search(r"пардус|аппарат|pardus", q):
        return Route(BOTH, "сравнение аппаратов")
    if has_r:
        return Route(PARDUS_R, "аппарат назван в вопросе")
    if has_u:
        return Route(PARDUS_U, "аппарат назван в вопросе")
    if _COMMON_RE.search(q) and not _EMITTER_RE.search(q):
        return Route(COMMON, "вопрос про общие компоненты")
    if session_device in (PARDUS_R, PARDUS_U, BOTH):
        return Route(session_device, "аппарат выбран ранее")
    return Route(None, "аппарат не указан")


def allowed_devices(device: str) -> set:
    """Какие метки device у фрагментов подходят для выбранного режима."""
    if device == COMMON:
        return {COMMON}
    if device == BOTH:
        return {PARDUS_R, PARDUS_U, COMMON}
    return {device, COMMON}
