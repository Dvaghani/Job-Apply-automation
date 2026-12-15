"""The settings page in a real browser.

What these cover lives in the page's own script, where a request-level test
cannot see it: answers that arrive late, fields that are out of sight, and
what the one save bar claims has happened.
"""

from __future__ import annotations

import threading

import pytest

import jobpipe
from jobpipe import web, writing
from jobpipe.config import load_config
from jobpipe.sources import mcp

pytest.importorskip("playwright.sync_api")

CONFIG = """\
backend: claude-cli
sources:
  greenhouse: [stripe, figma]
  arbeitsagentur:
    queries: [python]
"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    from jobpipe.autofill import launch_chromium

    with sync_playwright() as p:
        try:
            browser = launch_chromium(p, headless=True)
        except Exception as exc:  # no usable browser in this environment
            pytest.skip(f"chromium unavailable: {str(exc)[:80]}")
        yield browser
        browser.close()


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG + f"db_path: {tmp_path / 'jobs.db'}\n"
                    f"writing_path: {tmp_path / 'writing.json'}\n", encoding="utf-8")
    return path


@pytest.fixture
def open_page(config, browser, monkeypatch):
    """Serve `config` and open its settings page, as often as a test needs."""
    from types import SimpleNamespace

    from werkzeug.serving import make_server

    for name in ("APIFY_TOKEN", "JOBPIPE_MCP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(jobpipe, "model_catalog", SimpleNamespace(
        list_models=lambda backend, *, refresh=False: {
            "backend": backend, "models": [{"id": "m-1", "label": "M 1"}],
            "source": "live", "error": ""}), raising=False)
    app = web.create_app(load_config(config), runner=SimpleNamespace(), token="t")
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    contexts, errors = [], []

    def go(fragment="", **options):
        context = browser.new_context(**options)
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"http://127.0.0.1:{server.server_port}/settings{fragment}")
        return page

    yield go
    for context in contexts:
        context.close()
    server.shutdown()
    thread.join(5)
    server.server_close()
    assert errors == []


def control(page, key):
    return page.locator(f'[id="f-{key}"]')


def bar(page):
    return page.locator("#bar-text")


def save(page):
    page.click("#save")
    page.wait_for_function("!document.getElementById('save').disabled")
    return bar(page).inner_text()


# -- saving ------------------------------------------------------------------


def test_the_bar_appears_with_an_edit_and_names_where_it_is(open_page):
    page = open_page()
    assert page.locator("#savebar").is_hidden()
    control(page, "min_score").fill("50")
    page.fill("#w-prompt", "Short sentences.")
    control(page, "sources.greenhouse").locator("input").first.fill("acme")
    assert bar(page).inner_text() == "Unsaved: Writing style, AI model, Greenhouse"
    assert page.locator("#saved").inner_text() == bar(page).inner_text()
    # Putting it all back by hand leaves nothing to save.
    control(page, "min_score").fill("60")
    page.fill("#w-prompt", "")
    control(page, "sources.greenhouse").locator("input").first.fill("stripe")
    assert page.locator("#savebar").is_hidden()


def test_one_save_covers_both_files(open_page, config):
    page = open_page()
    control(page, "min_score").fill("50")
    page.fill("#w-stories", "The Friday bug.")
    said = save(page)
    assert "Writing style saved" in said and "restart the dashboard" in said
    assert load_config(config).min_score == 50
    assert writing.load(config.parent / "writing.json").stories == "The Friday bug."


def test_a_half_failed_save_says_which_half(open_page, config):
    page = open_page()
    page.fill("#w-stories", "The Friday bug.")
    control(page, "min_score").fill("500")
    said = save(page)
    assert "Settings not saved: Minimum score must be at most 100." in said
    assert "Writing style saved." in said
    assert writing.load(config.parent / "writing.json").stories == "The Friday bug."
    assert load_config(config).min_score == 60
    # Reading the message is not an edit; making one is.
    page.click("h1")
    page.locator("#model h2").click()
    assert bar(page).inner_text() == said
    control(page, "min_score").fill("55")
    assert bar(page).inner_text() == "Unsaved: AI model"


def test_writing_that_fails_to_save_stays_unsaved(open_page, config):
    page = open_page()
    page.route("**/api/writing", lambda route: route.abort())
    page.fill("#w-stories", "The Friday bug.")
    control(page, "min_score").fill("50")
    said = save(page)
    assert "Writing style not saved" in said and "Settings saved" in said
    assert load_config(config).min_score == 50
    control(page, "min_score").fill("51")
    assert "Writing style" in bar(page).inner_text()


def test_a_refused_field_in_a_closed_card_is_brought_into_view(open_page):
    page = open_page("#source-mcp")
    url = control(page, "sources.mcp.url")
    url.fill("http://example.com")
    page.click("#source-mcp-name")
    assert url.is_hidden()
    save(page)
    assert url.is_visible()
    assert page.evaluate("document.activeElement.id") == "f-sources.mcp.url"


def test_undo_takes_back_everything_the_bar_named(open_page):
    page = open_page()
    page.check('input[name="w-tone"][value="custom"]', force=True)
    page.fill("#w-custom", "Dry.")
    page.check('input[name="w-prompt-use"][value="no"]', force=True)
    control(page, "min_score").fill("50")
    page.click("#revert")
    assert page.locator('input[name="w-tone"]:checked').get_attribute("value") == "natural"
    assert page.input_value("#w-custom") == "" and page.locator("#w-custom").is_hidden()
    assert page.is_checked('input[name="w-prompt-use"][value="yes"]')
    assert control(page, "min_score").input_value() == "60"
    assert bar(page).inner_text() == "Changes undone."


def test_only_what_was_edited_is_sent(open_page, config):
    """A value the browser normalizes is not an edit."""
    config.write_text(config.read_text(encoding="utf-8").replace(
        "    queries: [python]\n",
        '    queries: [python]\n    where: "Frankfurt\\nMain"\n'
        "  mcp:\n    enabled: false\n    targets: |\n      https://a.example/\n"
        "      https://b.example/\n"), encoding="utf-8")
    before = config.read_text(encoding="utf-8")
    page = open_page()
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json) if r.method == "POST" else None)
    control(page, "min_score").fill("50")
    save(page)
    assert sent == [{"values": {"min_score": 50}, "mcp_slot": "mcp"}]
    assert config.read_text(encoding="utf-8") == before + "min_score: 50\n"


def test_an_unfinished_custom_model_does_not_block_another_backend(open_page, config):
    page = open_page()
    control(page, "backend").select_option("api")
    control(page, "model").select_option(label="Custom id…")
    control(page, "backend").select_option("gemini")
    assert "Saved" in save(page)
    assert load_config(config).backend == "gemini"
    # In the field you can see, it is still an error worth reporting.
    control(page, "gemini_model").select_option(label="Custom id…")
    assert "needs a model id" in save(page)
    assert page.evaluate("document.activeElement.id") == "c-gemini_model"


# -- writing style --------------------------------------------------------------


def test_switching_a_text_off_and_on_keeps_where_it_applied(open_page, config):
    writing.save(config.parent / "writing.json", writing.WritingSettings(
        system_prompt="Short.", system_prompt_scope="resume"))
    page = open_page()
    page.check('input[name="w-prompt-use"][value="no"]', force=True)
    assert page.locator("#w-prompt-scope").is_hidden()
    assert page.input_value("#w-prompt") == "Short."
    assert "not sent" in page.inner_text("#w-prompt-note")
    page.check('input[name="w-prompt-use"][value="yes"]', force=True)
    assert page.input_value("#w-prompt-scope") == "resume"
    assert page.locator("#savebar").is_hidden()


def test_the_scope_is_remembered_across_a_save_and_a_reload(open_page, config):
    page = open_page()
    page.fill("#w-prompt", "Short.")
    page.select_option("#w-prompt-scope", "resume")
    save(page)
    page.check('input[name="w-prompt-use"][value="no"]', force=True)
    save(page)
    assert writing.load(config.parent / "writing.json").system_prompt_scope == "none"
    page.reload()
    page.check('input[name="w-prompt-use"][value="yes"]', force=True)
    assert page.input_value("#w-prompt-scope") == "resume"


def test_the_chosen_tone_is_explained(open_page):
    page = open_page()
    page.focus('input[name="w-tone"][value="natural"]')
    page.keyboard.press("ArrowRight")
    assert page.locator('input[name="w-tone"]:checked').get_attribute("value") == "professional"
    assert page.inner_text("#w-tone-about") == writing.TONES["professional"]


# -- the overview ------------------------------------------------------------------


def chip(page, slug):
    return page.locator(f'.jump a[data-source="{slug}"]')


def test_the_overview_shows_each_source_and_follows_a_save(open_page):
    page = open_page()
    assert chip(page, "greenhouse").inner_text() == "Greenhouse ✓ 2"
    assert chip(page, "lever").inner_text() == "Lever · not set up"
    assert chip(page, "greenhouse").get_attribute("aria-label") == (
        "Greenhouse: Configured, 2 companies")
    chip(page, "lever").click()
    page.get_by_label("Add to Lever: Company slugs").click()
    page.keyboard.type("acme")
    save(page)
    assert chip(page, "lever").inner_text() == "Lever ✓ 1"


def test_sources_not_set_up_start_closed_and_open_from_the_keyboard(open_page):
    page = open_page()
    assert page.locator("#source-greenhouse-fields").is_visible()
    assert page.locator("#source-adzuna-fields").is_hidden()
    toggle = page.locator("#source-adzuna-name")
    assert toggle.get_attribute("aria-expanded") == "false"
    toggle.focus()
    page.keyboard.press("Enter")
    assert page.locator("#source-adzuna-fields").is_visible()
    assert toggle.get_attribute("aria-expanded") == "true"
    page.keyboard.press("Space")
    assert page.locator("#source-adzuna-fields").is_hidden()


def test_a_link_to_a_closed_card_opens_it(open_page):
    page = open_page()
    for _ in range(2):  # the second time, the address does not change
        chip(page, "adzuna").click()
        assert page.locator("#source-adzuna-fields").is_visible()
        page.click("#source-adzuna-name")
    assert open_page("#source-adzuna").locator("#source-adzuna-fields").is_visible()


def test_suggestions_are_not_saved_terms(open_page, monkeypatch):
    from jobpipe.sources import arbeitsagentur

    monkeypatch.setattr(arbeitsagentur, "search", lambda *a, **k: ([], 3))
    page = open_page()
    assert "Suggestions, click to add" in page.inner_text("#source-arbeitsagentur")
    hil = page.get_by_role("button", name="Add HiL")
    assert hil.inner_text() == "+ HiL"
    hil.click()
    hil.click()
    terms = control(page, "sources.arbeitsagentur.queries").locator("input")
    assert [t.input_value() for t in terms.all()] == ["python", "HiL"]


# -- the MCP card ---------------------------------------------------------------------


@pytest.fixture
def with_mcp(config):
    config.write_text(config.read_text(encoding="utf-8").replace(
        "  greenhouse:", "  mcp:\n    provider: custom\n    url: http://localhost:9/mcp\n"
        "    tool: scrape\n    targets: [https://example.com/jobs]\n"
        "    arguments: '{\"u\": \"{target}\"}'\n  greenhouse:"), encoding="utf-8")
    return config


def test_missing_arguments_are_named_after_a_test(open_page, with_mcp, monkeypatch):
    monkeypatch.setattr(mcp, "test_connection", lambda block: {"tools": [
        {"name": "scrape", "description": "", "required": ["url", "country"]}]})
    page = open_page()
    pill = page.locator("#source-mcp .pill")
    missing = page.locator('[id="n-sources.mcp.arguments"]')
    # Before a test nothing is known about the tool.
    assert pill.inner_text() == "✓ Configured" and missing.inner_text() == ""

    page.click("#mcp-test-go")
    page.wait_for_selector("#mcp-tools button")
    assert missing.inner_text() == "Missing: url, country"
    assert pill.inner_text() == "! Check arguments"
    assert chip(page, "mcp").inner_text() == "MCP scraper ! check"

    control(page, "sources.mcp.arguments").fill('{"url": "{target}", "country": "de"}')
    assert missing.inner_text() == ""
    assert pill.inner_text() == "✓ Configured"
    control(page, "sources.mcp.tool").fill("gone")
    assert "no tool called gone" in missing.inner_text()


@pytest.mark.parametrize("change", ["provider", "url"])
def test_a_late_answer_is_not_shown_for_another_server(open_page, with_mcp, monkeypatch, change):
    asked, release = threading.Event(), threading.Event()

    def slow(block):
        asked.set()
        release.wait(10)
        return {"tools": [{"name": "old-tool", "description": "", "required": []}]}

    monkeypatch.setattr(mcp, "test_connection", slow)
    page = open_page()
    page.click("#mcp-test-go")
    assert asked.wait(5)
    if change == "provider":
        control(page, "sources.mcp.provider").select_option("custom")
    else:
        control(page, "sources.mcp.url").fill("http://localhost:8/mcp")
    with page.expect_response("**/api/mcp/test"):
        release.set()
    page.wait_for_timeout(100)
    assert page.locator("#mcp-tools button").count() == 0
    assert page.inner_text("#mcp-test-out") == ""
    assert page.is_enabled("#mcp-test-go")


# -- small screens ------------------------------------------------------------------------


def test_little_of_a_phone_screen_is_covered(open_page):
    page = open_page(viewport={"width": 375, "height": 667})
    control(page, "min_score").fill("50")
    page.fill("#w-prompt", "Short.")
    control(page, "sources.greenhouse").locator("input").first.fill("a")
    covered = page.evaluate("""() => {
      let total = 0;
      for (const el of document.querySelectorAll('header.topbar, #savebar')) {
        if (['sticky', 'fixed'].includes(getComputedStyle(el).position)) total += el.offsetHeight;
      }
      return total;
    }""")
    assert 0 < covered <= 60
    assert page.evaluate("document.documentElement.scrollWidth") <= 375


def test_fractional_and_incomplete_numbers_error_instead_of_truncating_or_clearing(
    open_page, config
):
    page = open_page()
    score = control(page, "min_score")
    score.fill("60.5")
    assert "whole number" in save(page)
    assert load_config(config).min_score == 60

    score.click()
    page.keyboard.press("Control+A")
    page.keyboard.type("1e")
    assert "Unsaved: AI model" == bar(page).inner_text()
    assert "whole number" in save(page)
    assert load_config(config).min_score == 60

    # An empty optional field with "1e" also errors, and Undo clears the bad input.
    age = control(page, "filters.max_age_days")
    page.click("#revert")
    age.click()
    page.keyboard.type("1e")
    assert "Unsaved: Filters" == bar(page).inner_text()
    assert "whole number" in save(page)
    page.click("#revert")
    assert not age.evaluate("el => el.validity.badInput")


def _contrast(fg_rgb, bg_rgb):
    def lum(rgb):
        out = []
        for c in rgb:
            s = c / 255.0
            out.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]

    a, b = sorted((lum(fg_rgb), lum(bg_rgb)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_dark_mode_contrast_reaches_aa_for_error_wide_count_and_primary_button(
    open_page, monkeypatch
):
    from jobpipe.sources import arbeitsagentur

    monkeypatch.setattr(arbeitsagentur, "search", lambda *a, **k: ([], 1200))
    page = open_page(color_scheme="dark")
    control(page, "min_score").fill("500")
    save(page)
    page.locator("#source-arbeitsagentur .term button", has_text="Probe").first.click()
    page.locator("#source-arbeitsagentur .term .count.wide").wait_for()

    colors = page.evaluate("""() => {
      const parse = c => c.match(/\\d+/g).slice(0, 3).map(Number);
      const err = document.getElementById('bar-text');
      const bar = document.getElementById('savebar');
      const btn = document.getElementById('save');
      const wide = document.querySelector('#source-arbeitsagentur .term .count.wide');
      const card = document.getElementById('source-arbeitsagentur');
      return {
        errFg: parse(getComputedStyle(err).color),
        errBg: parse(getComputedStyle(bar).backgroundColor),
        btnFg: parse(getComputedStyle(btn).color),
        btnBg: parse(getComputedStyle(btn).backgroundColor),
        wideFg: parse(getComputedStyle(wide).color),
        wideBg: parse(getComputedStyle(card).backgroundColor),
      };
    }""")
    assert _contrast(colors["errFg"], colors["errBg"]) >= 4.5
    assert _contrast(colors["btnFg"], colors["btnBg"]) >= 4.5
    assert _contrast(colors["wideFg"], colors["wideBg"]) >= 4.5


def test_search_term_input_keeps_usable_width_at_375px(open_page, monkeypatch):
    from jobpipe.sources import arbeitsagentur

    monkeypatch.setattr(arbeitsagentur, "search", lambda *a, **k: ([], 1200))
    page = open_page(viewport={"width": 375, "height": 667})
    term_input = page.locator("#source-arbeitsagentur .term input").first
    width_before = term_input.bounding_box()["width"]
    assert width_before >= 150

    page.locator("#source-arbeitsagentur .term button", has_text="Probe").first.click()
    page.locator("#source-arbeitsagentur .term .count.wide").wait_for()
    width_after = term_input.bounding_box()["width"]
    assert width_after >= 150
    assert page.evaluate("document.documentElement.scrollWidth") <= 375


# -- switching a source off ------------------------------------------------------------


def test_a_source_is_switched_off_from_its_card_header(open_page, config):
    page = open_page()
    card = page.locator("#source-arbeitsagentur")
    switch = control(page, "sources.enabled.arbeitsagentur")
    toggle = card.locator(".toggle")
    assert switch.is_checked() and card.locator(".pill").inner_text() == "✓ Configured"
    opened = toggle.get_attribute("aria-expanded")

    switch.click()
    assert toggle.get_attribute("aria-expanded") == opened  # the header did not take the click
    said = save(page)
    assert "next Ingest" in said and "estart" not in said
    assert card.locator(".pill").inner_text() == "Off"
    assert load_config(config).arbeitsagentur == {}

    page = open_page()
    switch = control(page, "sources.enabled.arbeitsagentur")
    assert not switch.is_checked()
    switch.click()
    save(page)
    assert load_config(config).arbeitsagentur["queries"] == ["python"]


def test_every_source_shows_exactly_one_switch(open_page):
    page = open_page()
    assert page.locator(".source").count() == page.locator(".source > header .switch").count() == 9


def test_a_second_scraper_setup_is_added_and_removed(open_page, with_mcp):
    page = open_page("#source-mcp")
    assert page.locator("#mcp-slot option").all_inner_texts() == [
        "Setup 1", "Add another setup…"]
    page.select_option("#mcp-slot", "new")
    page.wait_for_url("**/settings?mcp=mcp_2#source-mcp")
    assert control(page, "sources.mcp.url").input_value() == ""  # a blank setup
    control(page, "sources.mcp.name").fill("StepStone")
    assert "Saved" in save(page)
    loaded = load_config(with_mcp)
    assert [key for key, _ in loaded.mcp_blocks] == ["mcp", "mcp_2"]
    assert loaded.sources["mcp_2"]["name"] == "StepStone"
    assert loaded.mcp["url"] == "http://localhost:9/mcp"  # the first is untouched
    assert "StepStone (off)" in page.locator("#mcp-slot").inner_text()

    page.on("dialog", lambda d: d.accept())
    page.click("#mcp-remove")
    page.wait_for_url("**/settings?mcp=mcp#source-mcp")
    assert [key for key, _ in load_config(with_mcp).mcp_blocks] == ["mcp"]
