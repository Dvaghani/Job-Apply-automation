"""Editing config.yaml from the settings page.

The file is hand-maintained and every command depends on it, so the tests
that matter here are the ones about not wrecking it: comments survive, a bad
edit is refused before the file is touched, and the previous version is kept.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from jobpipe import autoapply, doctor, settings
from jobpipe.config import DEFAULT_AGY_MODEL, load_config, source_on
from jobpipe.settings import CLEAR, SettingsError
from jobpipe.sources import mcp

CONFIG = """\
# Personal config. Gitignored.
backend: claude-cli
min_score: 60

sources:
  # SmartRecruiters has the best European coverage.
  smartrecruiters:
    - ContinentalAG

  arbeitsagentur:
    where: "Chemnitz"
    umkreis: 100            # km — this is the big one
    exclude_staffing: true  # drops Zeitarbeit
    queries:
      - "Softwareentwickler"
      - "Python"

filters:
  title_exclude:
    - senior
  max_age_days: 45

db_path: jobs.db
profile_path: profile.md
"""


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    (tmp_path / "profile.md").write_text("Background.", encoding="utf-8")
    return path


# -- reading ---------------------------------------------------------------


def test_read_returns_every_editable_value(config):
    values = settings.read(config)
    assert values["min_score"] == 60
    assert values["sources.arbeitsagentur.queries"] == ["Softwareentwickler", "Python"]
    assert values["sources.arbeitsagentur.where"] == "Chemnitz"
    assert values["sources.arbeitsagentur.exclude_staffing"] is True
    assert values["filters.title_exclude"] == ["senior"]


def test_absent_settings_read_as_empty_not_missing(config):
    values = settings.read(config)
    assert values["sources.adzuna.queries"] == []
    assert values["filters.min_salary"] is None
    assert values["filters.remote_only"] is False


def test_credentials_are_not_editable_and_never_read_out():
    """A page that renders an API key has published it."""
    keys = set(settings.BY_KEY)
    assert not any("app_id" in k or "app_key" in k for k in keys)


def test_paths_are_not_editable_from_the_page():
    """Where things live stays a deliberate edit to the file.

    Which model runs the pipeline is editable — it names a CLI that is
    either installed or not, and switching it is a thing you do often.
    Pointing the pipeline at a different database or profile is not.
    """
    keys = set(settings.BY_KEY)
    for locked in ["db_path", "profile_path", "resume_path", "applicant_path",
                   "output_dir"]:
        assert locked not in keys


def test_the_backend_can_be_switched_from_the_page():
    assert "backend" in settings.BY_KEY
    values = {v for v, _ in settings.BY_KEY["backend"].choices}
    assert values == {"claude-cli", "antigravity", "api", "gemini"}


def test_a_backend_outside_the_list_is_refused(config):
    with pytest.raises(settings.SettingsError, match="must be one of"):
        settings.write(config, {"backend": "whatever"})


def test_switching_the_backend_is_written(config):
    assert settings.write(config, {"backend": "antigravity"}) == ["backend"]
    assert settings.read(config)["backend"] == "antigravity"


def test_an_absent_model_reads_as_the_default(config):
    """The page reports what the pipeline would actually use, not a blank."""
    assert "agy_model" not in Path(config).read_text(encoding="utf-8")
    assert settings.read(config)["agy_model"] == DEFAULT_AGY_MODEL


def test_a_hand_written_value_outside_the_list_still_saves(config):
    """The file is hand-editable and may be ahead of this page's options."""
    text = Path(config).read_text(encoding="utf-8")
    Path(config).write_text(text + "\nagy_model: gemini-3.7-flash-high\n",
                            encoding="utf-8")
    assert settings.read(config)["agy_model"] == "gemini-3.7-flash-high"
    # saving something else must not trip over it
    changed = settings.write(config, {
        "min_score": 44, "agy_model": "gemini-3.7-flash-high",
    })
    assert changed == ["min_score"]
    assert settings.read(config)["agy_model"] == "gemini-3.7-flash-high"


# -- writing ---------------------------------------------------------------


def test_a_changed_value_is_written(config):
    changed = settings.write(config, {"min_score": 45})
    assert changed == ["min_score"]
    assert settings.read(config)["min_score"] == 45


def test_comments_survive_an_edit(config):
    settings.write(config, {"sources.arbeitsagentur.queries": ["HiL", "ECU"]})
    text = config.read_text(encoding="utf-8")
    assert "# Personal config. Gitignored." in text
    assert "# km — this is the big one" in text
    assert "# drops Zeitarbeit" in text


def test_the_new_terms_are_in_the_file(config):
    settings.write(config, {"sources.arbeitsagentur.queries": ["HiL", "ECU"]})
    text = config.read_text(encoding="utf-8")
    assert "HiL" in text and "ECU" in text
    assert "Softwareentwickler" not in text


def test_writing_the_same_values_changes_nothing(config):
    before = config.read_text(encoding="utf-8")
    assert settings.write(config, {"min_score": 60}) == []
    assert config.read_text(encoding="utf-8") == before


def test_the_previous_version_is_kept(config):
    settings.write(config, {"min_score": 30})
    backup = config.with_suffix(".yaml.bak")
    assert backup.is_file()
    assert "min_score: 60" in backup.read_text(encoding="utf-8")


def test_untouched_settings_are_left_alone(config):
    settings.write(config, {"min_score": 30})
    assert settings.read(config)["sources.smartrecruiters"] == ["ContinentalAG"]
    assert "backend: claude-cli" in config.read_text(encoding="utf-8")


def test_blank_entries_in_a_list_are_dropped(config):
    settings.write(config, {"filters.title_exclude": ["senior", "  ", "", "lead"]})
    assert settings.read(config)["filters.title_exclude"] == ["senior", "lead"]


def test_clearing_an_optional_number_removes_it(config):
    settings.write(config, {"filters.max_age_days": None})
    assert settings.read(config)["filters.max_age_days"] is None
    assert "max_age_days" not in config.read_text(encoding="utf-8")


# -- refusing a bad edit ---------------------------------------------------


def test_an_unknown_setting_is_refused(config):
    with pytest.raises(SettingsError, match="Not a setting"):
        settings.write(config, {"db_path": "/somewhere/else.db"})


def test_a_non_numeric_number_is_refused(config):
    with pytest.raises(SettingsError, match="whole number"):
        settings.write(config, {"min_score": "sixty"})


def test_a_number_out_of_range_is_refused(config):
    with pytest.raises(SettingsError, match="at most 100"):
        settings.write(config, {"min_score": 900})


def test_a_refused_edit_leaves_the_file_untouched(config):
    before = config.read_text(encoding="utf-8")
    for bad in [{"min_score": "x"}, {"nope": 1}, {"filters.title_exclude": 5}]:
        with pytest.raises(SettingsError):
            settings.write(config, bad)
    assert config.read_text(encoding="utf-8") == before


def test_an_edit_that_would_not_load_is_refused_before_the_swap(config, monkeypatch):
    """The result is loaded before it replaces the file — writing a config
    that cannot be read would break the command that could fix it."""
    from jobpipe.config import ConfigError

    def explode(path):
        raise ConfigError("unknown filter key")

    monkeypatch.setattr(settings, "load_config", explode)
    before = config.read_text(encoding="utf-8")
    with pytest.raises(SettingsError, match="would not load"):
        settings.write(config, {"min_score": 42})
    assert config.read_text(encoding="utf-8") == before
    assert not config.with_suffix(".yaml.new").exists()


def test_the_result_still_loads_as_a_config(config):
    from jobpipe.config import load_config

    settings.write(config, {
        "min_score": 55,
        "sources.arbeitsagentur.queries": ["HiL", "AUTOSAR"],
        "filters.title_exclude": ["senior", "lead"],
    })
    loaded = load_config(config)
    assert loaded.min_score == 55
    assert loaded.arbeitsagentur["queries"] == ["HiL", "AUTOSAR"]
    assert loaded.filters.title_exclude == ["senior", "lead"]


def test_a_setting_can_be_added_to_a_source_that_had_none(config):
    settings.write(config, {"sources.germantechjobs.keywords": ["embedded"]})
    from jobpipe.config import load_config
    assert load_config(config).germantechjobs["keywords"] == ["embedded"]


# -- what the page renders -------------------------------------------------


def test_every_setting_belongs_to_a_rendered_group():
    rendered = {s.key for _, group in settings.grouped() for s in group}
    assert rendered == set(settings.BY_KEY)


def test_groups_come_back_in_display_order():
    assert [name for name, _ in settings.grouped()][0] == "Model"


def test_active_model_follows_the_backend():
    """`model` alone is the API's, and says nothing about a run on a CLI."""
    from jobpipe.config import Config

    c = Config(model="claude-opus-5", cli_model="sonnet",
               agy_model="gemini-3.8-flash-high")
    for backend, expected in [
        ("claude-cli", "sonnet"),
        ("antigravity", "gemini-3.8-flash-high"),
        ("api", "claude-opus-5"),
    ]:
        c.backend = backend
        assert c.active_model == expected


# -- models ----------------------------------------------------------------


def test_every_backend_has_its_own_model_field():
    backends = {v for v, _ in settings.BY_KEY["backend"].choices}
    fields = [s for s in settings.SETTINGS if s.kind == "model"]
    assert {s.backend for s in fields} == backends
    assert len(fields) == len(backends)


@pytest.mark.parametrize("key", ["cli_model", "agy_model", "model", "gemini_model"])
def test_any_plausible_model_id_is_accepted(config, key):
    """The list comes from the provider, so there is no list to check against."""
    assert settings.write(config, {key: "some-new-model-9"}) == [key]
    assert getattr(load_config(config), key) == "some-new-model-9"


@pytest.mark.parametrize("bad", ["", "  ", "two words", "a\tb", "--dangerous", "-m", None,
                                 "x" * 201])
def test_a_model_id_that_could_not_be_one_is_refused(config, bad):
    """It reaches a command line: a leading dash would be read as a flag."""
    before = config.read_text(encoding="utf-8")
    with pytest.raises(SettingsError, match="Claude CLI model"):
        settings.write(config, {"cli_model": bad})
    assert config.read_text(encoding="utf-8") == before


# -- the MCP source, and its token -------------------------------------------

TOKEN = "scp-live-0123456789abcdef"

WITH_MCP = CONFIG.replace("filters:\n", f"""\
  mcp:
    enabled: true
    provider: apify
    token: {TOKEN}          # from the Apify dashboard
    targets:
      - https://example.com/jobs

filters:
""", 1)


@pytest.fixture(autouse=True)
def no_keys_in_the_environment(monkeypatch):
    for name in ("APIFY_TOKEN", "JOBPIPE_MCP_TOKEN",
                 "ADZUNA_APP_ID", "ADZUNA_APP_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def with_mcp(config):
    config.write_text(WITH_MCP, encoding="utf-8")
    return config


def test_the_token_is_only_ever_reported_as_saved(with_mcp):
    values = settings.read(with_mcp)
    assert values["sources.mcp.token"] is True
    assert TOKEN not in repr(values)
    assert TOKEN not in repr(settings.source_status(with_mcp))


def test_no_token_reads_as_not_saved(config):
    assert settings.read(config)["sources.mcp.token"] is False


@pytest.mark.parametrize("blank", ["", "   ", None, True, False])
def test_a_blank_token_leaves_the_saved_one(with_mcp, blank):
    changed = settings.write(with_mcp, {"sources.mcp.token": blank, "min_score": 10})
    assert changed == ["min_score"]
    assert load_config(with_mcp).mcp["token"] == TOKEN


def test_a_new_token_replaces_the_saved_one(with_mcp):
    assert settings.write(with_mcp, {"sources.mcp.token": " new-one "}) == [
        "sources.mcp.token"]
    assert load_config(with_mcp).mcp["token"] == "new-one"
    assert "# from the Apify dashboard" in with_mcp.read_text(encoding="utf-8")


def test_a_token_is_removed_only_when_asked(with_mcp):
    assert settings.write(with_mcp, {"sources.mcp.token": CLEAR}) == [
        "sources.mcp.token"]
    assert "token" not in load_config(with_mcp).mcp
    assert settings.write(with_mcp, {"sources.mcp.token": CLEAR}) == []


@pytest.mark.parametrize("bad", ["sk-secret-1 sk-secret-1", "sk-secret-1\nX-Evil: 1", "sk-secret-1ü"])
def test_a_refused_token_is_not_quoted_back(with_mcp, bad):
    with pytest.raises(SettingsError) as caught:
        settings.write(with_mcp, {"sources.mcp.token": bad})
    assert "sk-secret-1" not in str(caught.value)


def test_a_failed_save_does_not_quote_the_token(with_mcp, monkeypatch):
    """YAML errors quote the line they stopped at."""
    from jobpipe.config import ConfigError

    def explode(path):
        raise ConfigError(f"bad line: token: {TOKEN} and fresh-token")

    monkeypatch.setattr(settings, "load_config", explode)
    with pytest.raises(SettingsError, match="would not load") as caught:
        settings.write(with_mcp, {"sources.mcp.token": "fresh-token"})
    assert TOKEN not in str(caught.value)
    assert "fresh-token" not in str(caught.value)


@pytest.mark.parametrize("move", [
    {"sources.mcp.url": "https://elsewhere.example/mcp"},
    # No address yet is still not the address the token belongs to: allowing
    # it would let a second save finish the move.
    {"sources.mcp.provider": "custom"},
])
def test_a_saved_token_does_not_follow_the_source_to_another_server(with_mcp, move):
    before = with_mcp.read_text(encoding="utf-8")
    with pytest.raises(SettingsError, match="belongs to https://mcp.apify.com"):
        settings.write(with_mcp, move)
    assert with_mcp.read_text(encoding="utf-8") == before
    # With its own token, or none, the move is fine.
    assert settings.write(with_mcp, {**move, "sources.mcp.token": "theirs"})


def test_another_path_on_the_same_server_keeps_the_token(with_mcp):
    settings.write(with_mcp, {"sources.mcp.url": "https://MCP.apify.com:443/v2"})
    assert load_config(with_mcp).mcp["token"] == TOKEN


@pytest.mark.parametrize("bad", [
    "http://example.com/mcp", "ftp://example.com", "example.com/mcp", "https://",
    "https://[bad", "https://example.com:port/", "javascript:alert(1)",
    "https://example.com/mcp?token=hunter2", "https://example.com/?apiKey=hunter2",
    "https://me:hunter2@example.com/mcp",
])
def test_an_address_that_is_unsafe_is_refused_without_quoting_it(config, bad):
    with pytest.raises(SettingsError, match="Server address") as caught:
        settings.write(config, {"sources.mcp.url": bad})
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize("good", [
    "https://example.com/mcp", "https://mcp.apify.com/?tools=actors,docs",
    "http://localhost:8000/mcp", "http://127.0.0.1:8000/mcp", "http://[::1]:8000/mcp",
])
def test_a_usable_address_is_accepted(config, good):
    settings.write(config, {"sources.mcp.url": good})
    assert load_config(config).mcp["url"] == good


def test_a_key_in_a_hand_written_address_is_masked_and_survives(config):
    url = "https://mcp.apify.com/?tools=docs&token=hunter2"
    config.write_text(CONFIG.replace(
        "filters:\n", f'  mcp:\n    provider: apify\n    url: "{url}"\n\nfilters:\n', 1),
        encoding="utf-8")
    values = settings.read(config)
    assert values["sources.mcp.url"] == "https://mcp.apify.com/?tools=docs&token=***"
    values["min_score"] = 12
    assert settings.write(config, values) == ["min_score"]
    assert load_config(config).mcp["url"] == url


def test_tool_arguments_must_be_a_json_object(config):
    for bad in ["{", "[1]", '"text"', "url: x"]:
        with pytest.raises(SettingsError, match="JSON object"):
            settings.write(config, {"sources.mcp.arguments": bad})
    settings.write(config, {"sources.mcp.arguments": '{"url": "{target}"}'})
    assert load_config(config).mcp["arguments"] == '{"url": "{target}"}'


def test_arguments_written_as_a_mapping_are_shown_as_json_and_left_alone(config):
    config.write_text(CONFIG.replace(
        "filters:\n",
        '  mcp:\n    arguments:\n      url: "{target}"   # each page\n\nfilters:\n', 1),
        encoding="utf-8")
    values = settings.read(config)
    assert values["sources.mcp.arguments"] == '{"url": "{target}"}'
    before = config.read_text(encoding="utf-8")
    assert settings.write(config, values) == []
    assert config.read_text(encoding="utf-8") == before


def test_sending_everything_back_adds_no_mcp_block(config):
    """What the page does when MCP was never touched."""
    values = settings.read(config)
    values["min_score"] = 61
    assert settings.write(config, values) == ["min_score"]
    text = config.read_text(encoding="utf-8")
    assert "mcp" not in text
    assert text == CONFIG.replace("min_score: 60", "min_score: 61")


def test_clearing_what_was_never_there_writes_nothing(config):
    assert settings.write(config, {
        "sources.adzuna.distance": None}) == []
    assert config.read_text(encoding="utf-8") == CONFIG


def test_filling_the_card_in_does_not_switch_it_on(config):
    """The pipeline takes a block without `enabled` to be on."""
    settings.write(config, {"sources.mcp.targets": ["https://example.com/jobs"]})
    block = load_config(config).mcp
    assert block["enabled"] is False
    assert block["provider"] == "apify"
    assert settings.read(config)["sources.mcp.enabled"] is False

    settings.write(config, {"sources.mcp.enabled": True})
    assert load_config(config).mcp["enabled"] is True


@pytest.mark.parametrize("word, expected", [
    ("no", False), ("off", False), ("false", False), ("yes", True), ("true", True)])
def test_a_switch_reads_the_way_the_pipeline_reads_it(config, word, expected):
    """ruamel reads YAML 1.2, where `no` is just a word."""
    config.write_text(CONFIG.replace(
        "filters:\n", f"filters:\n  remote_only: {word}\n", 1), encoding="utf-8")
    assert settings.read(config)["filters.remote_only"] is expected
    assert load_config(config).filters.remote_only is expected


def test_list_indentation_is_left_as_it_was_written(config):
    flush = "min_score: 60\nfilters:\n  title_exclude:\n  # none of these\n  - senior\n"
    for text in (CONFIG, flush):
        config.write_text(text, encoding="utf-8")
        settings.write(config, {"min_score": 61})
        assert config.read_text(encoding="utf-8") == text.replace("60", "61", 1)


def test_a_block_that_names_no_provider_is_custom(config):
    """Which is what the pipeline takes it for."""
    config.write_text(CONFIG.replace(
        "filters:\n", "  mcp:\n    token: t0k\n\nfilters:\n", 1), encoding="utf-8")
    assert settings.read(config)["sources.mcp.provider"] == "custom"


def test_a_pasted_bearer_prefix_is_dropped(config):
    settings.write(config, {"sources.mcp.token": "Bearer t0k"})
    assert load_config(config).mcp["token"] == "t0k"


def test_a_block_that_does_not_say_is_shown_as_on(config):
    config.write_text(CONFIG.replace(
        "filters:\n", "  mcp:\n    targets: [https://example.com]\n\nfilters:\n", 1),
        encoding="utf-8")
    assert settings.read(config)["sources.mcp.enabled"] is True


def test_comments_survive_adding_an_mcp_block(config):
    settings.write(config, {"sources.mcp.enabled": True, "sources.mcp.token": "t0k"})
    text = config.read_text(encoding="utf-8")
    for comment in ("# Personal config. Gitignored.", "# km — this is the big one",
                    "# SmartRecruiters has the best European coverage."):
        assert comment in text
    loaded = load_config(config)
    assert loaded.mcp["token"] == "t0k"
    assert loaded.filters.title_exclude == ["senior"]


def test_a_locked_down_config_stays_locked_down(config):
    config.chmod(0o600)
    settings.write(config, {"sources.mcp.token": "t0k"})
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


# -- testing a connection: which token goes where ------------------------------


def test_the_saved_token_is_reused_for_its_own_server(with_mcp):
    for form in ({"provider": "apify"},
                 {"provider": "custom", "url": "https://mcp.apify.com/other"}):
        block, note = settings.mcp_test_block(with_mcp, form)
        assert block["token"] == TOKEN and note == ""


@pytest.mark.parametrize("source", ["saved", "environment", "both"])
def test_a_custom_address_that_was_not_saved_gets_no_known_token(
        config, monkeypatch, source):
    """JOBPIPE_MCP_TOKEN goes wherever a custom block points, so an address
    only just typed has to be saved, or given its own token, first."""
    if source != "environment":
        config.write_text(WITH_MCP, encoding="utf-8")
    if source != "saved":
        monkeypatch.setenv("JOBPIPE_MCP_TOKEN", "env-secret")
    form = {"provider": "custom", "url": "https://new.example/mcp"}
    with pytest.raises(SettingsError, match="not sent") as caught:
        settings.mcp_test_block(config, form)
    assert TOKEN not in str(caught.value) and "env-secret" not in str(caught.value)

    assert settings.mcp_test_block(config, {**form, "token": "typed"})[0]["token"] == "typed"
    # Once saved it is the user's own choice of where that token goes.
    settings.write(config, {"sources.mcp.provider": "custom", "sources.mcp.token": CLEAR,
                            "sources.mcp.url": form["url"]})
    assert settings.mcp_test_block(config, form) == (
        {"provider": "custom", "url": form["url"], "token": ""}, "")


def test_clearing_the_saved_token_does_not_let_the_environment_one_out(
        with_mcp, monkeypatch):
    form = {"provider": "custom", "url": "https://new.example/mcp", "clear_token": True}
    assert settings.mcp_test_block(with_mcp, form)[0]["token"] == ""
    monkeypatch.setenv("JOBPIPE_MCP_TOKEN", "env-secret")
    with pytest.raises(SettingsError, match="JOBPIPE_MCP_TOKEN"):
        settings.mcp_test_block(with_mcp, form)


def test_a_custom_server_without_any_token_can_be_tested(config):
    block, note = settings.mcp_test_block(
        config, {"provider": "custom", "url": "http://localhost:8000/mcp"})
    assert block["token"] == "" and note == ""


def test_the_example_config_loads_with_mcp_switched_off():
    example = Path(__file__).parent.parent / "config.example.yaml"
    values = settings.read(example)
    assert values["sources.mcp.enabled"] is False
    assert settings.source_status(example)["mcp"]["note"] == "Switched off"
    assert load_config(example).active_model == "sonnet"


@pytest.mark.parametrize("url", [
    "https://evil.example/mcp", "https://mcp.apify.com.evil.example/mcp",
    "https://mcp.apify.com:8443/mcp",
])
def test_the_saved_token_goes_nowhere_else(with_mcp, url):
    block, note = settings.mcp_test_block(
        with_mcp, {"provider": "apify", "url": url})
    assert block["token"] == ""
    assert "not sent" in note


def test_a_typed_token_or_a_cleared_one_wins_over_the_saved_one(with_mcp):
    form = {"provider": "apify"}
    assert settings.mcp_test_block(with_mcp, {**form, "token": "typed"})[0]["token"] == "typed"
    assert settings.mcp_test_block(with_mcp, {**form, "clear_token": True})[0]["token"] == ""


# -- whether a source would fetch anything -------------------------------------


def test_status_follows_what_ingest_would_do(config):
    status = settings.source_status(config)
    assert set(status) == {s.slug for s in settings.SOURCES}
    on = {slug for slug, s in status.items() if s["configured"]}
    assert on == {"arbeitsagentur", "smartrecruiters"}
    assert status["arbeitsagentur"]["note"] == "2 search terms"


def test_adzuna_terms_without_keys_are_not_configured(config, monkeypatch):
    settings.write(config, {"sources.adzuna.queries": ["python"]})
    adzuna = settings.source_status(config)["adzuna"]
    assert not adzuna["configured"] and "missing" in adzuna["note"]

    monkeypatch.setenv("ADZUNA_APP_ID", "x")
    monkeypatch.setenv("ADZUNA_APP_KEY", "y")
    assert settings.source_status(config)["adzuna"]["configured"]


def test_mcp_status_says_what_is_missing(with_mcp):
    def status():
        return settings.source_status(with_mcp)["mcp"]

    assert status() == {"configured": True, "note": "1 target", "count": 1}
    settings.write(with_mcp, {"sources.mcp.enabled": False})
    assert status() == {"configured": False, "note": "Switched off", "count": 0}
    settings.write(with_mcp, {"sources.mcp.enabled": True, "sources.mcp.targets": []})
    assert not status()["configured"]
    assert "targets is empty" in status()["note"]


def test_every_source_card_has_settings():
    groups = dict(settings.grouped())
    for source in settings.SOURCES:
        assert groups[source.group]


# -- the page and the pipeline read the file the same way ------------------------


@pytest.mark.parametrize("written", [
    "enabled: true", "enabled: false", "enabled: yes", "enabled: no", "enabled: on",
    "enabled: off", "enabled: n", "enabled: ''", "enabled:", "enabled: null",
    "enabled: 0", "enabled: 1", "provider: apify",
])
def test_the_switch_shows_what_ingest_will_do(config, written):
    config.write_text(CONFIG.replace(
        "filters:\n", f"  mcp:\n    targets: [https://example.com]\n    {written}\n\nfilters:\n", 1),
        encoding="utf-8")
    running = mcp.is_enabled(load_config(config).mcp)
    assert settings.read(config)["sources.mcp.enabled"] is running
    assert (settings.source_status(config)["mcp"]["note"] == "Switched off") is not running


def test_every_absent_setting_shows_what_the_pipeline_uses(config):
    """Spelled out one by one: an addition to SETTINGS has to be looked up in
    the pipeline before it can be added here."""
    config.write_text("sources:\n  arbeitsagentur:\n    queries: [x]\n", encoding="utf-8")
    loaded = load_config(config)
    no_limit, nothing = None, []
    in_force = {
        "backend": loaded.backend, "cli_model": loaded.cli_model,
        "agy_model": loaded.agy_model, "model": loaded.model,
        "gemini_model": loaded.gemini_model, "concurrency": loaded.concurrency,
        "min_score": loaded.min_score, "resume_style": loaded.resume_style,
        # Applying: what autoapply.options() makes of an absent `apply:` block.
        **{f"apply.{k}": v for k, v in vars(autoapply.options(loaded)).items()
           if k != "profile_dir"},
        "sources.arbeitsagentur.queries": ["x"], "sources.arbeitsagentur.where": "",
        "sources.arbeitsagentur.umkreis": no_limit,
        "sources.arbeitsagentur.max_days_old": no_limit,
        "sources.arbeitsagentur.exclude_staffing": True,  # ingest.collect's default
        "sources.adzuna.queries": nothing, "sources.adzuna.where": "",
        "sources.adzuna.distance": no_limit,
        "sources.arbeitnow.keywords": nothing,
        "sources.arbeitnow.location_contains": nothing,
        "sources.germantechjobs.keywords": nothing,
        "sources.greenhouse": loaded.greenhouse_boards, "sources.lever": loaded.lever_sites,
        "sources.ashby": loaded.ashby_orgs,
        "sources.smartrecruiters": loaded.smartrecruiters_companies,
        **{f"sources.enabled.{slug}": source_on(loaded.sources, slug) for slug in LISTED},
        "sources.mcp.name": "",
        "sources.mcp.enabled": mcp.is_enabled(loaded.mcp),
        "sources.mcp.provider": "apify",  # where a new block starts
        "sources.mcp.url": "", "sources.mcp.token": False, "sources.mcp.tool": "",
        "sources.mcp.arguments": "",
        "sources.mcp.targets": nothing,
        "filters.title_exclude": loaded.filters.title_exclude,
        "filters.title_include": loaded.filters.title_include,
        "filters.locations": loaded.filters.locations,
        "filters.max_age_days": loaded.filters.max_age_days,
        "filters.min_salary": loaded.filters.min_salary,
        "filters.remote_only": loaded.filters.remote_only,
    }
    assert settings.read(config) == in_force


def test_staffing_agencies_can_be_let_in_from_the_page(config):
    config.write_text(CONFIG.replace("    exclude_staffing: true  # drops Zeitarbeit\n", ""),
                      encoding="utf-8")
    assert settings.write(config, {"sources.arbeitsagentur.exclude_staffing": False})
    assert load_config(config).arbeitsagentur["exclude_staffing"] is False


def test_a_number_written_as_text_is_shown_as_the_number_it_is_used_as(config):
    config.write_text(CONFIG.replace("min_score: 60", 'min_score: "70"'), encoding="utf-8")
    assert settings.read(config)["min_score"] == load_config(config).min_score == 70


def test_a_list_written_as_lines_of_text_is_read_by_line(config):
    config.write_text(CONFIG.replace(
        "filters:\n",
        "  mcp:\n    targets: |\n      https://a.example/jobs\n      https://b.example/jobs\n"
        "\nfilters:\n", 1), encoding="utf-8")
    both = ["https://a.example/jobs", "https://b.example/jobs"]
    assert settings.read(config)["sources.mcp.targets"] == both
    settings.write(config, {"min_score": 12})
    assert "targets: |" in config.read_text(encoding="utf-8")
    settings.write(config, {"sources.mcp.targets": [*both, "https://c.example/"]})
    assert load_config(config).mcp["targets"] == [*both, "https://c.example/"]


# -- words YAML 1.1 reads as something else -----------------------------------------

AWKWARD = ["no", "NO", "on", "yes", "Off", "true", "null", "~", "010", "1_000", "12:30",
           "2026-12-14", "=", "<<", "1e3", "a: b", "# x", "- y", "*z", "&z", "'", '"', "{t}"]


@pytest.mark.parametrize("word", AWKWARD)
def test_an_awkward_word_stays_the_word_that_was_typed(config, word):
    settings.write(config, {
        "filters.title_exclude": ["senior", word],
        "sources.germantechjobs.keywords": [word],
        "sources.arbeitsagentur.where": word,
    })
    loaded = load_config(config)
    assert loaded.filters.title_exclude == ["senior", word.lower()]
    assert loaded.germantechjobs["keywords"] == [word]
    assert loaded.arbeitsagentur["where"] == word
    assert settings.read(config)["filters.title_exclude"] == ["senior", word]


def test_ordinary_words_are_not_quoted(config):
    settings.write(config, {"filters.title_exclude": ["senior", "team lead"]})
    assert "    - senior\n    - team lead\n" in config.read_text(encoding="utf-8")


@pytest.mark.parametrize("failure", [AttributeError("x"), RuntimeError("x"), MemoryError()])
def test_no_failure_leaves_the_temporary_copy_behind(with_mcp, monkeypatch, failure):
    """It holds the token."""
    def explode(path):
        raise failure

    monkeypatch.setattr(settings, "load_config", explode)
    before = with_mcp.read_text(encoding="utf-8")
    with pytest.raises((SettingsError, MemoryError)):
        settings.write(with_mcp, {"min_score": 1})
    assert [p.name for p in with_mcp.parent.glob("config.yaml*")] == ["config.yaml"]
    assert with_mcp.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_the_temporary_copy_is_never_more_open_than_the_original(config, monkeypatch, mode):
    config.chmod(mode)
    seen = []
    real = settings.load_config

    def look(path):
        seen.append(stat.S_IMODE(Path(path).stat().st_mode))
        return real(path)

    monkeypatch.setattr(settings, "load_config", look)
    settings.write(config, {"min_score": 1})
    assert seen == [mode]


def test_git_ignores_every_copy_of_the_config():
    ignored = (Path(__file__).parent.parent / ".gitignore").read_text().split()
    assert {"config.yaml", "config.yaml.bak", "config.yaml.new"} <= set(ignored)


def test_saves_at_the_same_moment_do_not_lose_each_other(config):
    """The dashboard answers requests in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    edits = [{"min_score": 11}, {"filters.max_age_days": 12}, {"concurrency": 13},
             {"sources.lever": ["acme"]}, {"sources.adzuna.where": "Ulm"}]
    with ThreadPoolExecutor(len(edits)) as pool:
        list(pool.map(lambda edit: settings.write(config, edit), edits))
    values = settings.read(config)
    for edit in edits:
        for key, value in edit.items():
            assert values[key] == value


def test_a_refusal_names_the_setting_it_is_about(config):
    """Its field may be out of sight; the page has to be able to show it."""
    with pytest.raises(SettingsError) as caught:
        settings.write(config, {"min_score": 1, "sources.mcp.url": "nonsense"})
    assert caught.value.key == "sources.mcp.url"


def test_status_carries_a_count_for_the_overview(config):
    status = settings.source_status(config)
    assert status["arbeitsagentur"]["count"] == 2
    assert status["smartrecruiters"]["count"] == 1
    assert status["adzuna"]["count"] == 0


def test_without_secrets_covers_every_config_credential_and_env_key(config, monkeypatch):
    from jobpipe.config import ConfigError

    env_secrets = {
        "ANTHROPIC_API_KEY": "sk-ant-env-111",
        "GEMINI_API_KEY": "gem-env-222",
        "GOOGLE_API_KEY": "goog-env-333",
        "ADZUNA_APP_ID": "az-env-id-444",
        "ADZUNA_APP_KEY": "az-env-key-555",
        "APIFY_TOKEN": "apify-env-777",
        "JOBPIPE_MCP_TOKEN": "mcp-env-888",
    }
    for name, value in env_secrets.items():
        monkeypatch.setenv(name, value)

    config.write_text(
        CONFIG.replace(
            "filters:\n",
            "  adzuna:\n"
            "    app_id: az-cfg-id-999\n"
            "    app_key: az-cfg-key-000\n"
            "  mcp:\n"
            "    provider: custom\n"
            '    url: "https://usr123:pw456@mcp.example/v1?api_key=qkey789"\n'
            f"    token: {TOKEN}\n"
            "\nfilters:\n",
            1,
        ),
        encoding="utf-8",
    )
    leaked = " ".join([
        "az-cfg-id-999", "az-cfg-key-000", TOKEN, "usr123:pw456", "pw456", "qkey789",
        "https://usr123:pw456@mcp.example/v1?api_key=qkey789",
        *env_secrets.values(),
    ])
    monkeypatch.setattr(settings, "load_config", lambda p: (_ for _ in ()).throw(ConfigError(leaked)))
    with pytest.raises(SettingsError) as caught:
        settings.write(config, {"min_score": 41})
    message = str(caught.value)
    for secret in ("az-cfg-id-999", "az-cfg-key-000", TOKEN, "usr123", "pw456", "qkey789",
                   *env_secrets.values()):
        assert secret not in message


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_backup_never_has_wider_permissions_than_config(config, monkeypatch, mode):
    import os

    config.chmod(mode)
    # Even if an old world-readable backup existed, the new one must be atomic
    # and never briefly wider than config.yaml.
    backup = config.with_suffix(".yaml.bak")
    backup.write_text("old", encoding="utf-8")
    backup.chmod(0o644)

    seen_src_modes = []
    real_replace = os.replace

    def checked_replace(src, dst):
        if Path(dst) == backup:
            seen_src_modes.append(stat.S_IMODE(Path(src).stat().st_mode))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", checked_replace)
    settings.write(config, {"min_score": 42})
    assert seen_src_modes == [mode]
    assert stat.S_IMODE(backup.stat().st_mode) == mode
    assert not list(config.parent.glob("*.bak.tmp"))


@pytest.mark.parametrize("bad", [60.5, 60.0, "60.5", "1e", "1e2", True, False, "   "])
def test_fractional_and_non_integer_numbers_are_refused(config, bad):
    before = config.read_text(encoding="utf-8")
    with pytest.raises(SettingsError, match="whole number"):
        settings.write(config, {"min_score": bad})
    assert config.read_text(encoding="utf-8") == before


# -- switching a source off -------------------------------------------------------

LISTED = ("arbeitsagentur", "adzuna", "arbeitnow", "germantechjobs",
          "greenhouse", "lever", "ashby", "smartrecruiters")
PROPERTY = {"greenhouse": "greenhouse_boards", "lever": "lever_sites",
            "ashby": "ashby_orgs", "smartrecruiters": "smartrecruiters_companies"}

ALL_SOURCES = """\
sources:
  greenhouse: [a]
  lever: [a]
  ashby: [a]
  smartrecruiters: [a]
  adzuna: {app_id: i, app_key: k, queries: [x]}
  arbeitsagentur: {queries: [x]}
  arbeitnow: {keywords: [x]}
  germantechjobs: {keywords: [x]}
"""


@pytest.mark.parametrize("slug", LISTED)
def test_a_source_can_be_switched_off_and_on_without_losing_its_setup(tmp_path, slug):
    path = tmp_path / "config.yaml"
    path.write_text(ALL_SOURCES, encoding="utf-8")
    prop = PROPERTY.get(slug, slug)
    before = getattr(load_config(path), prop)
    assert before and settings.read(path)[f"sources.enabled.{slug}"] is True

    settings.write(path, {f"sources.enabled.{slug}": False})
    off = load_config(path)
    assert not getattr(off, prop)  # what ingest, doctor and the dashboard ask
    assert settings.read(path)[f"sources.enabled.{slug}"] is False
    status = settings.source_status(path)
    assert status[slug] == {"configured": False, "note": "Switched off", "count": 0}
    assert sum(s["configured"] for s in status.values()) == len(LISTED) - 1
    assert [d for _, name, d in doctor.check_sources(off) if name == slug] == [doctor.OFF]

    settings.write(path, {f"sources.enabled.{slug}": True})
    assert getattr(load_config(path), prop) == before


@pytest.mark.parametrize("written, on", [
    ("{adzuna: no}", False), ('{adzuna: "off"}', False), ("{adzuna: }", False),
    ("{adzuna: yes}", True), ("{lever: false}", True), ("", True), ("[adzuna]", True),
])
def test_a_switch_written_by_hand_means_the_same_everywhere(tmp_path, written, on):
    path = tmp_path / "config.yaml"
    path.write_text(ALL_SOURCES + f"  enabled: {written}\n", encoding="utf-8")
    assert bool(load_config(path).adzuna) is on
    assert settings.read(path)["sources.enabled.adzuna"] is on
    assert settings.source_status(path)["adzuna"]["configured"] is on


def test_every_card_has_its_switch():
    for source in settings.SOURCES:
        assert settings.BY_KEY[source.switch].group == source.group


# -- more than one scraper setup --------------------------------------------------

OTHER = "scp-live-fedcba9876543210"


def test_a_second_setup_is_saved_beside_the_first(with_mcp):
    changed = settings.write(with_mcp, {
        "sources.mcp.name": "StepStone", "sources.mcp.enabled": True,
        "sources.mcp.token": OTHER, "sources.mcp.targets": ["https://www.stepstone.de/jobs/ai"],
    }, "mcp_2")
    assert "sources.mcp.name" in changed
    loaded = load_config(with_mcp)
    assert [key for key, _ in loaded.mcp_blocks] == ["mcp", "mcp_2"]
    assert loaded.mcp["token"] == TOKEN and loaded.sources["mcp_2"]["token"] == OTHER
    # Spelled out like a first block: on as asked, and a provider.
    assert loaded.sources["mcp_2"]["enabled"] is True and loaded.sources["mcp_2"]["provider"]
    # Each is read on its own, and neither token is ever shown.
    assert settings.read(with_mcp, "mcp_2")["sources.mcp.name"] == "StepStone"
    assert settings.read(with_mcp)["sources.mcp.name"] == ""
    assert OTHER not in repr(settings.read(with_mcp, "mcp_2"))
    assert settings.mcp_setups(with_mcp) == [
        {"slot": "mcp", "name": "Setup 1", "enabled": True},
        {"slot": "mcp_2", "name": "StepStone", "enabled": True}]
    assert settings.next_slot(with_mcp) == "mcp_3"
    assert settings.source_status(with_mcp)["mcp"]["note"] == "2 of 2 setups on"


def test_a_test_connection_sends_only_that_setups_token(with_mcp):
    settings.write(with_mcp, {"sources.mcp.enabled": True, "sources.mcp.token": OTHER}, "mcp_2")
    block, _ = settings.mcp_test_block(with_mcp, {"provider": "apify"}, "mcp_2")
    assert block["token"] == OTHER
    block, _ = settings.mcp_test_block(with_mcp, {"provider": "apify"}, "mcp_3")
    assert block["token"] == ""


def test_a_setup_is_removed_with_its_token(with_mcp):
    settings.write(with_mcp, {"sources.mcp.enabled": True, "sources.mcp.token": OTHER}, "mcp_2")
    settings.remove_mcp(with_mcp, "mcp_2")
    assert OTHER not in with_mcp.read_text(encoding="utf-8")
    assert [key for key, _ in load_config(with_mcp).mcp_blocks] == ["mcp"]
    with pytest.raises(SettingsError):
        settings.remove_mcp(with_mcp, "mcp_2")


@pytest.mark.parametrize("slot", ["adzuna", "mcp_1", "mcp_21", "../mcp", ""])
def test_only_scraper_setups_can_be_named(with_mcp, slot):
    if slot == "":
        assert settings.check_slot(slot) == "mcp"  # none given: the first
        return
    before = with_mcp.read_text(encoding="utf-8")
    with pytest.raises(SettingsError):
        settings.write(with_mcp, {"sources.mcp.name": "x"}, slot)
    with pytest.raises(SettingsError):
        settings.remove_mcp(with_mcp, slot)
    assert with_mcp.read_text(encoding="utf-8") == before


def test_doctor_checks_every_setup(with_mcp):
    settings.write(with_mcp, {"sources.mcp.name": "StepStone", "sources.mcp.enabled": False}, "mcp_2")
    names = [name for _, name, _ in doctor.check_sources(load_config(with_mcp))]
    assert "mcp" in names and "mcp_2 (StepStone)" in names
