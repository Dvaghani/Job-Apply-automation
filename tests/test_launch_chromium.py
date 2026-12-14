"""Which browser is started when the bundled one may be missing."""

from types import SimpleNamespace

import pytest

from jobpipe.autofill import launch_chromium


def playwright(outcomes, asked):
    def launch(**options):
        asked.append(options)
        result = outcomes[len(asked) - 1]
        if isinstance(result, Exception):
            raise result
        return result
    return SimpleNamespace(chromium=SimpleNamespace(launch=launch))


MISSING = RuntimeError("Executable doesn't exist at /x. Run playwright install")


@pytest.fixture(autouse=True)
def no_override(monkeypatch):
    monkeypatch.delenv("JOBPIPE_CHROMIUM", raising=False)


def test_the_bundled_browser_is_preferred():
    asked = []
    assert launch_chromium(playwright(["bundled"], asked), True) == "bundled"
    assert asked == [{"headless": True}]


def test_an_installed_chrome_stands_in_for_a_missing_one():
    asked = []
    assert launch_chromium(playwright([MISSING, "chrome"], asked), False) == "chrome"
    assert asked[1] == {"headless": False, "channel": "chrome"}


def test_with_neither_the_error_says_how_to_install_it():
    with pytest.raises(RuntimeError, match="playwright install"):
        launch_chromium(playwright([MISSING, RuntimeError("no chrome")], []), True)


def test_any_other_failure_is_not_retried():
    asked = []
    with pytest.raises(RuntimeError, match="no display"):
        launch_chromium(playwright([RuntimeError("no display")], asked), False)
    assert len(asked) == 1
