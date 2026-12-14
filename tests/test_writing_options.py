"""Tests for custom/none tone and "none" scope options in jobpipe.writing."""

from __future__ import annotations

import json

from jobpipe import writing


def test_tones_dict_includes_custom_and_none():
    assert isinstance(writing.TONES, dict)
    assert "custom" in writing.TONES and writing.TONES["custom"]
    assert "none" in writing.TONES and writing.TONES["none"]
    assert "none" in writing.SCOPES
    assert writing.WritingSettings().custom_tone == ""


def test_tone_none_omits_tone_and_default_rules():
    settings = writing.WritingSettings(
        tone="none",
        system_prompt="Keep bullets under 20 words.",
        system_prompt_scope="both",
    )
    block = writing.prompt_block(settings)
    assert "Tone:" not in block
    assert writing.DEFAULT_RULES not in block
    assert "Keep bullets under 20 words." in block
    assert block.startswith("<writing_instructions>\n")
    assert block.endswith("\n</writing_instructions>")


def test_tone_custom_uses_user_text_and_keeps_default_rules():
    settings = writing.WritingSettings(
        tone="custom",
        custom_tone="  Dry, technical, understated.  ",
    )
    block = writing.prompt_block(settings)
    assert "Tone: Dry, technical, understated." in block
    assert writing.DEFAULT_RULES in block


def test_tone_custom_blank_falls_back_to_natural_in_prompt_only(tmp_path):
    path = tmp_path / "writing.json"
    saved = writing.save(path, writing.WritingSettings(tone="custom", custom_tone="   "))
    assert saved.tone == "custom"
    assert saved.custom_tone == ""

    loaded = writing.load(path)
    assert loaded.tone == "custom"
    assert loaded.custom_tone == ""

    block = writing.prompt_block(loaded)
    assert f"Tone: {writing.TONES['natural']}" in block
    assert writing.DEFAULT_RULES in block


def test_scope_none_keeps_text_on_disk_but_omits_from_prompt(tmp_path):
    path = tmp_path / "writing.json"
    settings = writing.WritingSettings(
        tone="natural",
        system_prompt="Saved prompt text.",
        system_prompt_scope="none",
        stories="Saved story about a Friday deploy.",
        stories_scope="none",
    )
    writing.save(path, settings)
    loaded = writing.load(path)
    assert loaded.system_prompt == "Saved prompt text."
    assert loaded.system_prompt_scope == "none"
    assert loaded.stories == "Saved story about a Friday deploy."
    assert loaded.stories_scope == "none"

    for cover_letter in (True, False):
        block = writing.prompt_block(loaded, cover_letter=cover_letter)
        assert "Saved prompt text." not in block
        assert "Saved story about a Friday deploy." not in block
        assert "<stories>" not in block


def test_allowed_context_excludes_scope_none_and_custom_tone():
    both_disabled = writing.WritingSettings(
        tone="custom",
        custom_tone="Write like a Kubernetes maintainer.",
        system_prompt="Based in Munich.",
        system_prompt_scope="none",
        stories="Built a CAN-FD logger.",
        stories_scope="none",
    )
    assert writing.allowed_context(both_disabled) == ""

    only_stories = writing.WritingSettings(
        tone="custom",
        custom_tone="Write like a Kubernetes maintainer.",
        system_prompt="Based in Munich.",
        system_prompt_scope="none",
        stories="Built a CAN-FD logger.",
        stories_scope="cover",
    )
    ctx_stories = writing.allowed_context(only_stories)
    assert "CAN-FD logger" in ctx_stories
    assert "Munich" not in ctx_stories
    assert "Kubernetes" not in ctx_stories

    only_prompt = writing.WritingSettings(
        tone="custom",
        custom_tone="Write like a Kubernetes maintainer.",
        system_prompt="Based in Munich.",
        system_prompt_scope="resume",
        stories="Built a CAN-FD logger.",
        stories_scope="none",
    )
    ctx_prompt = writing.allowed_context(only_prompt)
    assert "Munich" in ctx_prompt
    assert "CAN-FD" not in ctx_prompt
    assert "Kubernetes" not in ctx_prompt


def test_prompt_block_empty_when_nothing_applies():
    assert writing.prompt_block(writing.WritingSettings(tone="none")) == ""

    disabled = writing.WritingSettings(
        tone="none",
        system_prompt="Unused rule.",
        system_prompt_scope="none",
        stories="Unused story.",
        stories_scope="none",
    )
    assert writing.prompt_block(disabled, cover_letter=True) == ""
    assert writing.prompt_block(disabled, cover_letter=False) == ""

    cover_only = writing.WritingSettings(
        tone="none",
        system_prompt="Cover-only rule.",
        system_prompt_scope="cover",
        stories="Cover-only story.",
        stories_scope="cover",
    )
    assert writing.prompt_block(cover_only, cover_letter=False) == ""
    assert "Cover-only rule." in writing.prompt_block(cover_only, cover_letter=True)


def test_old_writing_json_and_unknown_values_fallback(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text(
        json.dumps({
            "tone": "warm",
            "system_prompt": "Short sentences.",
            "system_prompt_scope": "both",
            "stories": "Migrated the database.",
            "stories_scope": "cover",
        }),
        encoding="utf-8",
    )
    loaded = writing.load(legacy)
    assert loaded.tone == "warm"
    assert loaded.custom_tone == ""
    assert loaded.system_prompt == "Short sentences."
    assert loaded.stories == "Migrated the database."

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({
            "tone": "pirate",
            "system_prompt_scope": "everywhere",
            "stories_scope": "nowhere",
        }),
        encoding="utf-8",
    )
    fallback = writing.load(bad)
    assert fallback.tone == "natural"
    assert fallback.system_prompt_scope == "both"
    assert fallback.stories_scope == "cover"


def test_every_preset_tone_gets_style_rules_scoped_to_cover_letter():
    presets = [k for k in writing.TONES if k not in ("custom", "none")]
    assert set(presets) == {"natural", "professional", "warm", "confident", "concise"}

    for tone in presets:
        settings = writing.WritingSettings(tone=tone)

        with_cover = writing.prompt_block(settings, cover_letter=True)
        assert f"Tone: {writing.TONES[tone]}" in with_cover
        assert writing.DEFAULT_RULES in with_cover
        assert writing.COVER_LETTER_RULES in with_cover
        assert "I am writing to apply" in with_cover
        assert "I am excited/passionate" in with_cover
        assert "how the candidate found the posting" in with_cover
        assert "Plain, direct, confident sentences" in with_cover
        assert "no superlatives" in with_cover
        assert "dynamic team" in with_cover
        assert "hit the ground running" in with_cover
        # Merged without repeating the same rules twice.
        assert with_cover.count("dynamic team") == 1
        assert with_cover.count("hit the ground running") == 1
        assert with_cover.count("I am excited/passionate") == 1
        assert with_cover.lower().count("superlatives") == 1

        resume_only = writing.prompt_block(settings, cover_letter=False)
        assert f"Tone: {writing.TONES[tone]}" in resume_only
        assert writing.DEFAULT_RULES in resume_only
        assert writing.COVER_LETTER_RULES not in resume_only
        assert "I am writing to apply" not in resume_only
        assert "I am excited/passionate" not in resume_only
        assert "how the candidate found the posting" not in resume_only
        assert "cover letter" not in resume_only.lower()


def test_custom_tone_goes_first_and_outranks_style_not_facts():
    settings = writing.WritingSettings(
        tone="custom",
        custom_tone="Enthusiastic and energetic.",
    )
    block = writing.prompt_block(settings, cover_letter=True)
    assert block.startswith("<writing_instructions>\nTone: Enthusiastic and energetic.\n")
    assert block.index("Tone: Enthusiastic and energetic.") < block.index(writing.DEFAULT_RULES)
    assert "takes priority" in block
    assert "general style rules" in block
    assert "never over the rules about facts" in block
    assert writing.DEFAULT_RULES in block
    assert writing.COVER_LETTER_RULES in block

    resume_only = writing.prompt_block(settings, cover_letter=False)
    assert resume_only.startswith("<writing_instructions>\nTone: Enthusiastic and energetic.\n")
    assert writing.DEFAULT_RULES in resume_only
    assert writing.COVER_LETTER_RULES not in resume_only

    blank = writing.WritingSettings(tone="custom", custom_tone="   ")
    natural = writing.WritingSettings(tone="natural")
    for cover_letter in (True, False):
        assert writing.prompt_block(blank, cover_letter=cover_letter) == writing.prompt_block(
            natural, cover_letter=cover_letter
        )


def test_tone_none_omits_cover_letter_rules_too():
    settings = writing.WritingSettings(
        tone="none",
        system_prompt="Short bullets.",
        system_prompt_scope="both",
    )
    block = writing.prompt_block(settings, cover_letter=True)
    assert writing.DEFAULT_RULES not in block
    assert writing.COVER_LETTER_RULES not in block
    assert "I am writing to apply" not in block
    assert "Plain, direct, confident sentences" not in block
    assert "dynamic team" not in block
    assert "Short bullets." in block


def test_system_prompt_outranks_style_not_facts():
    settings = writing.WritingSettings(
        tone="natural",
        system_prompt="Be upbeat and warm.",
        system_prompt_scope="cover",
    )
    block = writing.prompt_block(settings, cover_letter=True)
    section = block[block.index("The candidate's own instructions."):]
    assert "take priority over any general style rules" in section
    assert "never over the rules about facts" in section
    assert "Be upbeat and warm." in section
