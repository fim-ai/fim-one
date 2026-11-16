"""Writing the values a request was filled in with as ``***``."""

from __future__ import annotations

import base64

from fim_one.core.workflow.masking import basic_credentials, masked


class TestMasked:
    def test_each_form_of_a_value_is_masked(self) -> None:
        value = 'p@ss w/rd"&<1>é'
        for form in (
            value,
            'p@ss w/rd\\"&<1>é',  # JSON, non-ASCII kept
            'p@ss w/rd\\"&<1>\\u00e9',  # JSON, ASCII only
            "p%40ss%20w%2Frd%22%26%3C1%3E%C3%A9",  # percent-encoded
            "p%40ss%20w%2frd%22%26%3c1%3e%c3%a9",  # percent-encoded, lower case
            "p%40ss+w%2Frd%22%26%3C1%3E%C3%A9",  # form body
            "p@ss w/rd&quot;&amp;&lt;1&gt;é",  # HTML
        ):
            assert masked(f"[{form}]", {value}) == "[***]", form

    def test_a_short_value_is_left_alone(self) -> None:
        assert masked("n=7 and abc", {"7", "abc"}) == "n=7 and abc"

    def test_a_value_that_contains_another_is_masked_whole(self) -> None:
        assert masked("token-long-1", {"token", "token-long-1"}) == "***"

    def test_basic_credentials_are_what_the_client_sends(self) -> None:
        encoded = basic_credentials("u", "SECRET1234")
        assert base64.b64decode(encoded) == b"u:SECRET1234"
        assert masked(f"Authorization: Basic {encoded}", {encoded}) == "Authorization: Basic ***"
