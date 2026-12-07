"""Строчная «у» после «пардус» перед союзом — название аппарата, а не предлог."""

import pytest

from pardus.devices import BOTH, PARDUS_R, PARDUS_U, detect_device


@pytest.mark.parametrize("q,device", [
    ("сколько весит пардус у и сколько он стоит", PARDUS_U),
    ("вес пардус у и цена", PARDUS_U),
    ("пардус у или пардус р — что легче?", BOTH),
    ("пардус у и пардус р", BOTH),
    ("пардус у а пардус р легче?", BOTH),
    ("пардус у — вес", PARDUS_U),
    ("сколько весит пардус у", PARDUS_U),
])
def test_u_before_conjunction_is_name(q, device):
    assert detect_device(q).device == device


@pytest.mark.parametrize("q", ["можно ли снимать пардус у детей", "пардус у пациента без сознания"])
def test_u_preposition_still_uncertain(q):
    assert detect_device(q).device is None
