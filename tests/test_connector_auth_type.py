"""A connector's auth type cannot be blanked by a save."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fim_one.web.schemas.connector import (
    ActionUpdate,
    ConnectorCreate,
    ConnectorImportRequest,
    ConnectorUpdate,
)


class TestBlankAuthType:
    def test_refused_on_create_and_update(self) -> None:
        with pytest.raises(ValidationError):
            ConnectorCreate(name="c", auth_type="")
        with pytest.raises(ValidationError):
            ConnectorUpdate(auth_type="")

    def test_left_out_is_unchanged_and_none_is_a_choice(self) -> None:
        assert "auth_type" not in ConnectorUpdate(name="c").model_dump(exclude_unset=True)
        assert ConnectorUpdate(auth_type="none").auth_type == "none"


class TestNullAndImportedTypes:
    @pytest.mark.parametrize("field", ["name", "type", "auth_type", "is_active"])
    def test_null_is_refused_for_what_always_has_a_value(self, field: str) -> None:
        """A stored null made every list with the connector in it fail."""
        with pytest.raises(ValidationError):
            ConnectorUpdate.model_validate({field: None})

    @pytest.mark.parametrize("field", ["name", "method", "path", "requires_confirmation"])
    def test_likewise_for_an_action(self, field: str) -> None:
        with pytest.raises(ValidationError):
            ActionUpdate.model_validate({field: None})

    def test_an_unknown_type_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            ConnectorUpdate(type="ftp")

    def test_an_exported_blank_type_is_imported_as_none(self) -> None:
        body = ConnectorImportRequest(name="c", connector_type="api", auth_type="")
        assert body.auth_type == "none"
