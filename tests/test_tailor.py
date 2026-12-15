import json
import sqlite3

import pytest

from jobpipe import db, tailor
from jobpipe import resume as resume_mod
from jobpipe.resume import load
from jobpipe.verify import Finding

# Captured before the autouse stub below replaces it, so the one test that
# exercises the real renderer still can.
REAL_WRITE_PDF = tailor.write_pdf
REAL_WRITE_LATEX_PDF = tailor.write_latex_pdf

MASTER = {
    "basics": {"name": "Ada Lovelace", "email": "ada@example.com"},
    "work": [{
        "name": "Acme", "position": "Senior Engineer", "startDate": "2022-03",
        "highlights": ["Built a ledger in Python.", "Mentored 4 engineers."],
    }],
    "skills": [{"name": "Languages", "keywords": ["Python"]}],
}


@pytest.fixture
def master(tmp_path):
    path = tmp_path / "resume.json"
    path.write_text(json.dumps(MASTER))
    return load(path)


def row(**kw):
    base = {
        "fingerprint": "abc123", "company": "Globex Corp.", "title": "Staff Engineer",
        "location": "Remote", "description": "We use Python.", "url": "https://x/1",
    }
    base.update(kw)
    return base


class B:
    def __init__(self, i, text):
        self.source_index, self.text = i, text


class R:
    def __init__(self, i, bullets):
        self.role_index, self.bullets = i, bullets


class T:
    def __init__(self, cover="", keywords=None, gaps=None):
        self.summary = "Backend engineer."
        self.roles = [R(0, [B(0, "Built a Python ledger.")])]
        self.selected_skills = ["Python"]
        self.cover_letter = cover
        self.keywords_matched = keywords or []
        self.gaps = gaps or []

    def model_dump(self):
        """`write_outputs` saves the tailoring so it can be rebuilt later,
        so the stub has to serialise like the real Tailoring does."""
        return {
            "summary": self.summary,
            "roles": [
                {
                    "role_index": role.role_index,
                    "bullets": [
                        {"source_index": b.source_index, "text": b.text}
                        for b in role.bullets
                    ],
                }
                for role in self.roles
            ],
            "selected_skills": self.selected_skills,
            "cover_letter": self.cover_letter,
            "keywords_matched": self.keywords_matched,
            "gaps": self.gaps,
        }


def test_slugify():
    assert tailor.slugify("Globex Corp.") == "globex-corp"
    assert tailor.slugify("Staff Engineer, Platform") == "staff-engineer-platform"
    assert tailor.slugify("!!!") == "untitled"


def test_output_dir_is_readable(tmp_path):
    d = tailor.output_dir(tmp_path, row())
    assert d.name == "globex-corp-staff-engineer"


def test_prompt_exposes_indices_for_citation(master):
    prompt = tailor.build_prompt(master, row(), cover_letter=True)
    assert "[role 0]" in prompt
    assert "[0] Built a ledger in Python." in prompt
    assert "[1] Mentored 4 engineers." in prompt
    assert "Also write the cover letter." in prompt


def test_prompt_can_suppress_cover_letter(master):
    prompt = tailor.build_prompt(master, row(), cover_letter=False)
    assert "Leave cover_letter empty." in prompt


def test_long_description_is_truncated_not_dropped(master):
    prompt = tailor.build_prompt(master, row(description="x" * 20000), cover_letter=False)
    assert "[truncated]" in prompt
    assert len(prompt) < 20000


@pytest.fixture(autouse=True)
def fake_pdf(monkeypatch):
    """Stand in for both PDF renders.

    write_outputs produces the PDF too, so the folder is upload-ready
    without waiting for a form to ask. The LaTeX route needs pdflatex and
    the HTML fallback needs a browser; neither is what this module is
    about, and neither should decide whether these tests pass.
    """
    def render(html_path, pdf_path):
        pdf_path.write_bytes(b"%PDF-1.4 stub")
        return pdf_path, 1

    def compile_tex(tex_path):
        pdf_path = tex_path.with_suffix(".pdf")
        pdf_path.write_bytes(b"%PDF-1.4 stub")
        return pdf_path, 1

    monkeypatch.setattr(tailor, "write_pdf", render)
    monkeypatch.setattr(tailor, "write_latex_pdf", compile_tex)


def test_write_outputs_writes_expected_files(tmp_path, master):
    written = tailor.write_outputs(tmp_path / "app", master, T(cover="Hello."), row(), [])
    names = {p.name for p in written}
    assert names == {
        "resume.md", "resume.html", "resume.tex", "resume.pdf",
        "cover-letter.md", "cover-letter.html", "cover-letter.pdf",
        "notes.md", "tailoring.json", "cover.pdf",
    }
    assert sorted(p.name for p in (tmp_path / "app").iterdir()) == [
        ".work", "cover.pdf", "notes.md", "resume.pdf"]


def test_a_pdf_is_ready_without_waiting_for_a_form(tmp_path, master):
    """Forms want a PDF, and so does anyone uploading by hand."""
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    assert (tmp_path / "app" / "resume.pdf").is_file()


def test_a_failed_pdf_render_does_not_fail_the_tailoring(tmp_path, monkeypatch):
    """No browser installed is a warning, not a lost tailoring run."""
    from jobpipe import autofill

    def explode(html_path, pdf_path):
        raise RuntimeError("no browser here")

    monkeypatch.setattr(autofill, "html_to_pdf", explode)
    assert REAL_WRITE_PDF(tmp_path / "resume.html", tmp_path / "resume.pdf") == (None, 0)


def test_write_outputs_keeps_going_when_there_is_no_pdf(tmp_path, master, monkeypatch):
    monkeypatch.setattr(tailor, "write_pdf", lambda html, pdf: (None, 0))
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda tex: (None, 0))
    written = tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    names = {p.name for p in written}
    assert "resume.md" in names
    assert "resume.pdf" not in names


# --- German output --------------------------------------------------------

def test_german_output_gets_its_own_filenames(tmp_path, master):
    """Both languages coexist; the second run must not overwrite the first."""
    written = tailor.write_outputs(
        tmp_path / "app", master, T(cover="Hallo."), row(), [], language="de"
    )
    names = {p.name for p in written}
    assert names == {
        "resume.de.md", "resume.de.html", "resume.de.tex", "resume.de.pdf",
        "cover-letter.de.md", "cover-letter.de.html", "cover-letter.de.pdf",
        "notes.de.md", "tailoring.de.json",
        "resume.pdf", "cover.pdf", "notes.md",  # on top, under plain names
    }


def test_both_languages_can_live_side_by_side(tmp_path, master):
    tailor.write_outputs(tmp_path / "app", master, T(cover="Hello."), row(), [])
    tailor.write_outputs(
        tmp_path / "app", master, T(cover="Hallo."), row(), [], language="de"
    )
    present = {p.name for p in (tmp_path / "app" / ".work").iterdir()}
    assert {"resume.md", "resume.de.md"} <= present


def test_german_prompt_asks_for_german(master):
    prompt = tailor.build_prompt(master, row(), cover_letter=True, language="de")
    assert "in German" in prompt
    assert "Lebenslauf" in prompt


def test_english_prompt_says_english_explicitly(master):
    """Left unsaid, the model follows the posting and writes German for a
    German job. Naming the language is what stops that."""
    prompt = tailor.build_prompt(master, row(), cover_letter=True, language="en")
    assert "in English" in prompt
    assert "even when the posting" in prompt
    assert "in German" not in prompt


def test_an_unknown_language_falls_back_to_english(master):
    prompt = tailor.build_prompt(master, row(), cover_letter=True, language="xx")
    assert "in English" in prompt


def test_suffix_for_language():
    assert tailor.suffix_for("en") == ""
    assert tailor.suffix_for("") == ""
    assert tailor.suffix_for("de") == ".de"


def test_no_cover_letter_file_when_empty(tmp_path, master):
    written = tailor.write_outputs(tmp_path / "app", master, T(cover=""), row(), [])
    assert "cover-letter.md" not in {p.name for p in written}


def test_notes_records_a_clean_verification(tmp_path, master):
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    notes = (tmp_path / "app" / "notes.md").read_text()
    assert "No fabrication found" in notes


def test_notes_surfaces_findings_prominently(tmp_path, master):
    findings = [Finding("number", "Acme bullet 0", "asserts 20000000")]
    tailor.write_outputs(tmp_path / "app" / "x", master, T(), row(), findings)
    notes = (tmp_path / "app" / "x" / "notes.md").read_text()
    assert "Check each one before sending" in notes
    assert "20000000" in notes


def test_notes_lists_gaps(tmp_path, master):
    tailor.write_outputs(
        tmp_path / "app", master, T(gaps=["5 years Kubernetes"]), row(), []
    )
    assert "5 years Kubernetes" in (tmp_path / "app" / "notes.md").read_text()


# --- schema migration -----------------------------------------------------

def test_migration_adds_columns_to_an_existing_database(tmp_path):
    """A database created before phase 2 must survive the upgrade."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.executescript("""
        CREATE TABLE jobs (
            fingerprint TEXT PRIMARY KEY, source TEXT NOT NULL,
            source_id TEXT NOT NULL, company TEXT NOT NULL, title TEXT NOT NULL,
            url TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
        );
    """)
    old.execute(
        "INSERT INTO jobs VALUES ('fp1','greenhouse','1','Acme','Eng','u','approved','t','t')"
    )
    old.commit()
    old.close()

    conn = db.connect(path)
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"tailored_at", "output_dir"} <= columns
    # The pre-existing row is intact.
    assert db.get(conn, "fp1")["company"] == "Acme"


def test_mark_tailored_records_output_dir(tmp_path):
    from jobpipe.models import Job
    conn = db.connect(tmp_path / "t.db")
    job = Job(source="s", source_id="1", company="Acme", title="Eng", url="u")
    db.upsert_job(conn, job)
    db.mark_tailored(conn, job.fingerprint(), "applications/acme-eng")
    stored = db.get(conn, job.fingerprint())
    assert stored["output_dir"] == "applications/acme-eng"
    assert stored["tailored_at"]


def test_untailored_approved_excludes_already_tailored(tmp_path):
    from jobpipe.models import STATUS_APPROVED, Job
    conn = db.connect(tmp_path / "t.db")
    a = Job(source="s", source_id="1", company="Acme", title="Eng A", url="u")
    b = Job(source="s", source_id="2", company="Acme", title="Eng B", url="u")
    for job in (a, b):
        db.upsert_job(conn, job)
        db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
    db.mark_tailored(conn, a.fingerprint(), "somewhere")
    assert [r["title"] for r in db.untailored_approved(conn)] == ["Eng B"]


def test_the_cover_letter_is_uploadable_not_just_readable(tmp_path, master):
    """An ATS file field rejects .md, so the letter needs a document too."""
    letter = "Dear team,\n\nHello."
    tailor.write_outputs(tmp_path / "app", master, T(cover=letter), row(), [])
    assert (tmp_path / "app" / "cover.pdf").is_file()


def test_the_cover_letter_html_carries_a_letterhead(tmp_path, master):
    letter = "Dear team,\n\nHello."
    tailor.write_outputs(tmp_path / "app", master, T(cover=letter), row(), [])
    html = (tmp_path / "app" / ".work" / "cover-letter.html").read_text(encoding="utf-8")
    assert "Ada Lovelace" in html
    assert "Globex Corp." in html                 # addressed to the employer
    assert "Application for Staff Engineer" in html
    assert "<p>Dear team,</p>" in html            # body kept verbatim


def test_the_prompt_asks_for_a_complete_letter(master):
    prompt = tailor.system_prompt(cover_letter=True)
    assert "salutation" in prompt
    assert "sign-off" in prompt


def test_the_letter_rules_are_sent_only_with_a_letter():
    assert "salutation" not in tailor.system_prompt(cover_letter=False)


# --- the LaTeX resume -----------------------------------------------------

def test_the_tex_source_ships_next_to_the_pdf(tmp_path, master):
    """The .tex is the source of the PDF, and the thing you hand-edit."""
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    tex = (tmp_path / "app" / ".work" / "resume.tex").read_text()
    assert r"\begin{document}" in tex
    assert "Ada Lovelace" in tex


def test_no_photo_goes_into_the_folder(tmp_path, master):
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    assert not list((tmp_path / "app").rglob("photo.*"))


def test_the_photo_travels_with_the_tex(tmp_path):
    """So `pdflatex resume.tex` still works in the folder for a one-off edit."""
    import json as _json

    (tmp_path / "me.jpg").write_bytes(b"jpeg")
    data = {
        "basics": {"name": "Ada", "image": "me.jpg"},
        "work": [{"name": "Acme", "position": "Eng", "highlights": ["Did it."]}],
    }
    path = tmp_path / "r.json"
    path.write_text(_json.dumps(data), encoding="utf-8")
    from jobpipe import resume as resume_mod

    tailor.write_outputs(tmp_path / "app", resume_mod.load(path), T(), row(), [])
    assert (tmp_path / "app" / ".work" / "photo.jpg").read_bytes() == b"jpeg"


def test_the_prompt_names_a_roles_blocks_of_work(tmp_path):
    import json as _json

    data = {
        "basics": {"name": "Ada"},
        "work": [{
            "name": "Acme", "position": "Eng", "highlights": ["A.", "B."],
            "highlightGroups": [{"name": "Block A", "start": 0}, {"name": "Block B", "start": 1}],
        }],
    }
    path = tmp_path / "r.json"
    path.write_text(_json.dumps(data), encoding="utf-8")
    from jobpipe import resume as resume_mod

    text = tailor._resume_for_prompt(resume_mod.load(path))
    assert text.index("Block A:") < text.index("[0] A.") < text.index("Block B:")


def test_the_pdf_comes_from_latex_when_it_compiles(tmp_path, master, monkeypatch):
    """The HTML render is the fallback, not the default."""
    calls = []
    monkeypatch.setattr(
        tailor, "write_pdf",
        lambda html, pdf: calls.append("html") or (pdf, 1),
    )
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    assert calls == []


def test_a_machine_without_tex_falls_back_to_the_html_render(tmp_path, master, monkeypatch):
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda tex: (None, 0))
    written = tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    assert (tmp_path / "app" / "resume.pdf").is_file()
    assert "resume.tex" in {p.name for p in written}


def test_missing_pdflatex_is_a_warning_not_an_exception(tmp_path, monkeypatch, caplog):
    def no_binary(*args, **kw):
        raise FileNotFoundError("pdflatex")

    monkeypatch.setattr(tailor.subprocess, "run", no_binary)
    tex = tmp_path / "resume.tex"
    tex.write_text(r"\documentclass{article}\begin{document}x\end{document}")
    assert REAL_WRITE_LATEX_PDF(tex) == (None, 0)
    assert "pdflatex not found" in caplog.text



def test_cover_brief_goes_into_prompt_when_cover_letter_requested(master):
    prompt = tailor.build_prompt(
        master, row(), cover_letter=True, brief="Available from November 2026."
    )
    assert "<cover_letter_brief>" in prompt
    assert "Available from November 2026." in prompt


def test_cover_brief_left_out_without_cover_letter(master):
    prompt = tailor.build_prompt(
        master, row(), cover_letter=False, brief="Available from November 2026."
    )
    assert "cover_letter_brief" not in prompt


def test_load_cover_brief_prefers_language_file(tmp_path):
    from jobpipe.config import Config
    (tmp_path / "cover_letter_brief.md").write_text("english", encoding="utf-8")
    (tmp_path / "cover_letter_brief.de.md").write_text("deutsch", encoding="utf-8")
    config = Config(cover_brief_path=str(tmp_path / "cover_letter_brief.md"))
    assert config.load_cover_brief("de") == "deutsch"
    assert config.load_cover_brief("en") == "english"
    assert Config(cover_brief_path=str(tmp_path / "missing.md")).load_cover_brief() == ""


# --- the master always ships whole ---------------------------------------

def _tailoring(**kw):
    base = dict(summary="s", roles=[], selected_skills=[], projects=[])
    base.update(kw)
    return tailor.Tailoring(**base)


def _master_with_projects(tmp_path, highlights):
    data = json.loads(json.dumps(MASTER))
    data["projects"] = [{"name": "Stereo Depth", "highlights": highlights}]
    path = tmp_path / "with-projects.json"
    path.write_text(json.dumps(data))
    return load(path)


def test_a_dropped_bullet_is_restored_from_the_master(master):
    """The model kept one of two bullets; the other comes back verbatim."""
    result = tailor.complete_from_master(master, _tailoring(
        roles=[tailor.TailoredRole(role_index=0, bullets=[
            tailor.TailoredBullet(source_index=1, text="Grew a team of 4.")
        ])],
    ))
    texts = [b.text for b in result.roles[0].bullets]
    assert texts == ["Grew a team of 4.", "Built a ledger in Python."]


def test_a_dropped_role_is_restored_whole(tmp_path):
    data = json.loads(json.dumps(MASTER))
    data["work"].append({
        "name": "Northwind", "position": "Engineer", "startDate": "2019-06",
        "endDate": "2022-02", "highlights": ["Shipped an API."],
    })
    path = tmp_path / "two-roles.json"
    path.write_text(json.dumps(data))
    two = load(path)

    result = tailor.complete_from_master(two, _tailoring(
        roles=[tailor.TailoredRole(role_index=0, bullets=[
            tailor.TailoredBullet(source_index=0, text="Built a ledger.")
        ])],
    ))
    assert [r.role_index for r in result.roles] == [0, 1]
    assert [b.text for b in result.roles[1].bullets] == ["Shipped an API."]


def test_every_project_bullet_survives_the_tailoring(tmp_path):
    withp = _master_with_projects(tmp_path, [f"H{i}." for i in range(5)])
    result = tailor.complete_from_master(withp, _tailoring(
        projects=[tailor.TailoredProject(project_index=0, bullets=[
            tailor.TailoredBullet(source_index=2, text="Rewrote H2.")
        ])],
    ))
    texts = [b.text for b in result.projects[0].bullets]
    assert texts[0] == "Rewrote H2."
    assert set(texts[1:]) == {"H0.", "H1.", "H3.", "H4."}


def test_the_models_ordering_is_kept_ahead_of_what_it_left_out(master):
    result = tailor.complete_from_master(master, _tailoring(
        roles=[tailor.TailoredRole(role_index=0, bullets=[
            tailor.TailoredBullet(source_index=1, text="Second, but first here.")
        ])],
    ))
    assert result.roles[0].bullets[0].text == "Second, but first here."


def test_unselected_skills_come_back(master):
    result = tailor.complete_from_master(master, _tailoring(selected_skills=[]))
    assert result.selected_skills == ["Python"]


def test_skills_print_in_the_masters_order_whatever_the_model_said(master):
    result = tailor.complete_from_master(
        master, _tailoring(selected_skills=["python", "Cobol"]))
    assert result.selected_skills == ["Python"]


def test_the_deprecated_project_selection_cannot_narrow_the_master(tmp_path):
    withp = _master_with_projects(tmp_path, ["Only one."])
    result = tailor.complete_from_master(
        withp, _tailoring(selected_projects=[7])
    )
    assert result.selected_projects == []
    assert [b.text for b in result.projects[0].bullets] == ["Only one."]


def test_the_prompt_tells_the_model_not_to_drop_anything():
    assert "Keep EVERY bullet" in tailor.SYSTEM
    assert "drop the rest" not in tailor.SYSTEM


def test_a_miscited_rewrite_does_not_double_print_its_bullet(master):
    """The model rewrote bullet 1 but cited 0, so 1 must not print twice.

    The other half of a mis-cite — bullet 0 going missing because the index
    claimed it was done — is what `verify` reports; it cannot be recovered
    from the text alone.
    """
    result = tailor.complete_from_master(master, _tailoring(
        roles=[tailor.TailoredRole(role_index=0, bullets=[
            tailor.TailoredBullet(
                source_index=0, text="Mentored 4 engineers on the ledger team."
            )
        ])],
    ))
    texts = [b.text for b in result.roles[0].bullets]
    assert texts == ["Mentored 4 engineers on the ledger team."]


def test_a_genuinely_different_bullet_is_still_restored(master):
    result = tailor.complete_from_master(master, _tailoring(
        roles=[tailor.TailoredRole(role_index=0, bullets=[
            tailor.TailoredBullet(source_index=0, text="Built a ledger in Python.")
        ])],
    ))
    assert [b.text for b in result.roles[0].bullets] == [
        "Built a ledger in Python.", "Mentored 4 engineers.",
    ]


def resume_mod_styles():
    from jobpipe.resume import STYLES
    return STYLES


@pytest.mark.parametrize("style", sorted(resume_mod_styles()))
def test_a_resume_past_two_pages_is_rebuilt_tighter(tmp_path, master, monkeypatch, style):
    """Two pages, never three: each overflow rebuilds one density notch tighter."""
    from jobpipe import resume as resume_mod

    seen = []

    def fake_compile(tex):
        body = next(
            level for level, preset in enumerate(resume_mod.densities(style))
            if "{%s}{%s}" % (preset["BODY"], preset["LEADING"]) in tex.read_text()
        )
        seen.append(body)
        pdf = tex.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF")
        return pdf, 3 if body < 2 else 2

    monkeypatch.setattr(tailor, "write_latex_pdf", fake_compile)
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [], style=style)
    assert seen == [0, 1, 2]
    assert tailor.RESUME_PAGE_LIMIT == 2


def test_a_resume_that_fits_keeps_the_reference_spacing(tmp_path, master, monkeypatch):
    calls = []

    def fake_compile(tex):
        calls.append(tex)
        pdf = tex.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF")
        return pdf, 2

    monkeypatch.setattr(tailor, "write_latex_pdf", fake_compile)
    tailor.write_outputs(tmp_path / "app", master, T(), row(), [])
    assert len(calls) == 1


# --- writing tone & prompt separation -------------------------------------

_STYLE_MARKERS = (
    '"I am writing to apply"',
    '"I am excited/passionate',
    "how the candidate found the posting",
    "Plain, direct, confident sentences",
    '"dynamic team"',
    '"hit the ground running"',
    "no superlatives",
)


class RecordingBackend:
    def __init__(self):
        self.calls = []

    def complete(self, system, prompt, schema, max_tokens=None):
        self.calls.append({
            "system": system,
            "prompt": prompt,
            "schema": schema,
            "max_tokens": max_tokens,
        })
        if schema is tailor.CoverLetterOnly:
            return tailor.CoverLetterOnly(cover_letter="Dear Hiring Team,\n\nHello.")
        return tailor.TailoringReply(
            roles=[tailor.TailoredRole(
                role_index=0,
                bullets=[tailor.TailoredBullet(source_index=0, text="Built a ledger in Python.")],
            )],
            cover_letter="Dear Hiring Team,\n\nHello.",
        )


def _assert_fact_and_structure_rules(text: str, letter: bool = True):
    assert "THE ONE RULE:" in text
    assert (
        "you may only select, reorder and rephrase material that is "
        "already in the master resume" in text
    )
    assert "you may drop a number, never change one" in text
    assert "Keep every bullet to one or two lines" in text
    if not letter:
        assert "salutation" not in text
        return
    assert "180-250 words, 3-4 short paragraphs" in text
    assert (
        "Its facts come from two places only: the master resume, and the "
        "<cover_letter_brief> if one is given." in text
    )
    assert "Never invent praise, awards, values or facts about the company." in text
    assert "Do not mention gaps or apologise for them." in text
    assert "salutation" in text
    assert "sign-off" in text


def test_system_contains_only_truth_and_structure_rules():
    _assert_fact_and_structure_rules(tailor.system_prompt(cover_letter=True))
    for marker in _STYLE_MARKERS:
        assert marker not in tailor.SYSTEM


def test_build_prompt_omits_stray_blank_lines_when_prompt_block_empty(master):
    from jobpipe.writing import WritingSettings

    none_settings = WritingSettings(tone="none")
    for cover_letter in (True, False):
        prompt = tailor.build_prompt(
            master, row(), cover_letter=cover_letter, writing=none_settings
        )
        assert "<writing_instructions>" not in prompt
        assert "\n\n\n" not in prompt
        assert "</posting>\n\nTailor the resume to this posting." in prompt

    with_brief = tailor.build_prompt(
        master, row(), cover_letter=True, brief="Available next month.",
        writing=none_settings,
    )
    assert "<writing_instructions>" not in with_brief
    assert "\n\n\n" not in with_brief
    assert "</cover_letter_brief>\n\nTailor the resume to this posting." in with_brief


def test_tailor_one_and_regenerate_cover_letter_for_natural_tone(master):
    from jobpipe import writing

    backend = RecordingBackend()
    settings = writing.WritingSettings(tone="natural")

    tailor.tailor_one(backend, master, row(), cover_letter=True, writing=settings)
    tailor.regenerate_cover_letter(backend, master, row(), writing=settings)
    assert len(backend.calls) == 2

    for call in backend.calls:
        sent = call["system"] + "\n\n" + call["prompt"]
        _assert_fact_and_structure_rules(sent)
        assert f"Tone: {writing.TONES['natural']}" in sent
        assert writing.DEFAULT_RULES in sent
        assert writing.COVER_LETTER_RULES in sent
        for marker in _STYLE_MARKERS:
            assert marker in sent

    tailor.tailor_one(backend, master, row(), cover_letter=False, writing=settings)
    resume_sent = backend.calls[-1]["system"] + "\n\n" + backend.calls[-1]["prompt"]
    _assert_fact_and_structure_rules(resume_sent, letter=False)
    assert writing.DEFAULT_RULES in resume_sent
    assert writing.COVER_LETTER_RULES not in resume_sent
    assert "I am writing to apply" not in resume_sent
    assert "how the candidate found the posting" not in resume_sent


def test_tailor_one_and_regenerate_cover_letter_for_custom_tone(master):
    from jobpipe import writing

    backend = RecordingBackend()
    settings = writing.WritingSettings(
        tone="custom",
        custom_tone="Enthusiastic and energetic.",
    )

    tailor.tailor_one(backend, master, row(), cover_letter=True, writing=settings)
    tailor.regenerate_cover_letter(backend, master, row(), writing=settings)
    assert len(backend.calls) == 2

    for call in backend.calls:
        sent = call["system"] + "\n\n" + call["prompt"]
        _assert_fact_and_structure_rules(sent)
        assert "Tone: Enthusiastic and energetic." in sent
        assert sent.index("Tone: Enthusiastic and energetic.") < sent.index(writing.DEFAULT_RULES)
        assert "takes priority" in sent
        assert "never over the rules about facts" in sent
        assert writing.DEFAULT_RULES in sent
        assert writing.COVER_LETTER_RULES in sent


def test_tailor_one_and_regenerate_cover_letter_for_none_tone(master):
    from jobpipe import writing

    backend = RecordingBackend()
    settings = writing.WritingSettings(tone="none")

    tailor.tailor_one(backend, master, row(), cover_letter=True, writing=settings)
    tailor.tailor_one(backend, master, row(), cover_letter=False, writing=settings)
    tailor.regenerate_cover_letter(backend, master, row(), writing=settings)
    assert len(backend.calls) == 3

    for n, call in enumerate(backend.calls):
        sent = call["system"] + "\n\n" + call["prompt"]
        _assert_fact_and_structure_rules(sent, letter=n != 1)  # the second has none
        assert "<writing_instructions>" not in sent
        assert writing.DEFAULT_RULES not in sent
        assert writing.COVER_LETTER_RULES not in sent
        for marker in _STYLE_MARKERS:
            assert marker not in sent
        assert "\n\n\n" not in call["prompt"]


@pytest.mark.parametrize("company", ["unknown", "unknown (jobs.lever.co/acme)"])
def test_an_unnamed_employer_is_never_printed_or_named(master, company):
    html = resume_mod.render_cover_html(master, "Dear Hiring Team,", company, "Engineer")
    assert "unknown" not in html and '<div class="to">' not in html

    job = {**dict(row()), "company": company}
    prompt = tailor.build_prompt(master, job, cover_letter=True)
    assert "Company: not stated" in prompt and company not in prompt


def test_an_unsolicited_job_tells_the_model_there_is_no_posting(master):
    prompt = tailor.build_prompt(master, row(source="unsolicited"), cover_letter=True)
    assert "<unsolicited_application>" in prompt
    assert "has NOT advertised this role" in prompt
    # Before the closing instruction, like the other blocks.
    assert prompt.index("<unsolicited_application>") < prompt.index("Tailor the resume")


def test_an_advertised_job_gets_no_unsolicited_block(master):
    for source in ("manual", "adzuna", None):
        prompt = tailor.build_prompt(master, row(source=source), cover_letter=True)
        assert "<unsolicited_application>" not in prompt
    assert "<unsolicited_application>" not in tailor.build_prompt(
        master, row(), cover_letter=True)


@pytest.mark.parametrize("language, subject", [
    ("en", "Unsolicited application: Engineer"),
    ("de", "Initiativbewerbung als Engineer"),
])
def test_an_unsolicited_letter_says_so_in_its_subject(master, language, subject):
    html = resume_mod.render_cover_html(
        master, "Hi", "Acme", "Engineer", language, unsolicited=True)
    assert subject in html
    plain = resume_mod.render_cover_html(master, "Hi", "Acme", "Engineer", language)
    assert subject not in plain


def test_a_named_employer_is_still_the_recipient(master):
    html = resume_mod.render_cover_html(master, "Hi", "Unknown Worlds", "Engineer")
    assert '<div class="to">Unknown Worlds</div>' in html


def test_the_prompt_asks_for_a_summary_and_shows_the_masters(tmp_path):
    import json as _json

    from jobpipe import resume as resume_mod

    path = tmp_path / "r.json"
    path.write_text(_json.dumps({
        "basics": {"name": "Ada", "summary": "Builds engines."},
        "work": [{"name": "Acme", "position": "Eng", "highlights": ["A."]}]}), encoding="utf-8")
    assert "Write a `summary`" in tailor.SYSTEM
    assert "Builds engines." in tailor._resume_for_prompt(resume_mod.load(path))


class SuggestingBackend:
    def complete(self, system, prompt, schema, max_tokens=None):
        self.schema = schema
        return tailor.TailoringReply(roles=[], suggested_skills=[
            {"name": "Kubernetes", "importance": "required", "closest": "Docker"},
            {"name": " kubernetes ", "importance": "required"},     # again
            {"name": "Python", "importance": "required"},          # in the resume
            {"name": "Terraform", "importance": "must have"},      # odd importance
        ])


def test_the_model_suggests_skills_the_resume_lacks_and_no_skill_list(master):
    backend = SuggestingBackend()
    result = tailor.tailor_one(backend, master, row(), cover_letter=False)
    assert "selected_skills" not in backend.schema.model_fields
    assert [(s.name, s.importance, s.closest) for s in result.suggested_skills] == [
        ("Kubernetes", "required", "Docker"), ("Terraform", "preferred", "")]
    # Suggested is not printed: the skills are the master's, in its order.
    assert result.selected_skills == ["Python"]
