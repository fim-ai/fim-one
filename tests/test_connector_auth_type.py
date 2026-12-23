"""A connector's auth type cannot be blanked by a save."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fim_one.web.schemas.connector import ConnectorCreate, ConnectorUpdate


class TestBlankAuthType:
    def test_refused_on_create_and_update(self) -> None:
        with pytest.raises(ValidationError):
            ConnectorCreate(name="c", auth_type="")
        with pytest.raises(ValidationError):
            ConnectorUpdate(auth_type="")

    def test_left_out_is_unchanged_and_none_is_a_choice(self) -> None:
        assert "auth_type" not in ConnectorUpdate(name="c").model_dump(exclude_unset=True)
        assert ConnectorUpdate(auth_type="none").auth_type == "none"
