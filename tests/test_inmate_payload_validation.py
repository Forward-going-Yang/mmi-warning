from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.portal.api.inmates import InmatePayload


def test_rejects_ascii_garbage_name() -> None:
    with pytest.raises(ValidationError):
        InmatePayload(inmate_no="2323", name="gf")


def test_rejects_short_inmate_no() -> None:
    with pytest.raises(ValidationError):
        InmatePayload(inmate_no="2323", name="张某某")


def test_rejects_non_numeric_inmate_no() -> None:
    with pytest.raises(ValidationError):
        InmatePayload(inmate_no="T2024001", name="张某某")


def test_accepts_realistic_inmate() -> None:
    payload = InmatePayload(inmate_no="2024001", name="张某某", area_id="A-01")
    assert payload.inmate_no == "2024001"
    assert payload.name == "张某某"
