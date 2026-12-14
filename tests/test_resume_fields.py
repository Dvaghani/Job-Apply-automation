"""Every field of a resume reaches the page, and without dashes."""

import json
import re
import shutil
from types import SimpleNamespace as NS

import pytest

from jobpipe import onboarding, resume, tailor

EMPTY = NS(summary="", selected_skills=["C++"], roles=[], projects=[], selected_projects=[])

FULL = {
    "basics": {
        "name": "Ada Lovelace", "label": "Software Engineer", "email": "ada@some-host.dev",
        "location": {"city": "Chemnitz", "countryCode": "DE"}, "image": "me.jpg",
        "profiles": [{"network": "GitHub", "url": "github.com/ada"}],
    },
    "work": [
        {"name": "Globex-Werke", "position": "Full-Stack Engineer", "startDate": "2021-02",
         "endDate": "2023-04", "summary": "Led a team of 5.", "location": "Berlin",
         "highlights": ["Measured 2.3–4.9 mm — end-to-end."],
         "highlightGroups": [{"name": "Core", "start": 0}]},
        {"name": "Initech", "position": "Intern", "startDate": "2020-01", "endDate": "2020-03"},
    ],
    "education": [{
        "institution": "TU Chemnitz", "studyType": "M.Sc.", "area": "Computing",
        "startDate": "2018-10", "endDate": "2020-12", "location": "Saxony",
        "score": "1.3", "courses": ["Robotics"], "summary": "Thesis: Depth maps",
    }],
    "skills": [{"name": "Languages", "keywords": ["C++"]}],
    "projects": [
        {"name": "Tutor — Voice App", "description": "Speech trainer", "startDate": "2025-01",
         "endDate": "2026-02", "url": "https://tutor.example.app",
         "links": ["https://github.com/ada/tutor-app"], "highlights": ["One.", "Two."]},
        {"name": "Only described", "description": "No bullets here"},
    ],
    "certificates": [{"name": "CKA", "issuer": "CNCF", "date": "2025-05", "url": "https://cncf.io/x"}],
    "awards": [{"title": "Best Thesis", "awarder": "VDI", "date": "2021"}],
    "publications": [{"name": "On Engines", "publisher": "IEEE", "releaseDate": "2022"}],
    "volunteer": [{"position": "Tutor", "organization": "Code Club", "startDate": "2019"}],
    "languages": [{"language": "English", "fluency": "C1"}, {"language": "German", "fluency": "B1"}],
    "interests": [{"name": "Chess"}],
}
PRINTED = [
    "Software Engineer", "ada@some-host.dev", "Chemnitz, Germany", "Globex-Werke",
    "Full Stack Engineer", "02/2021 to 04/2023", "Led a team of 5.", "Berlin",
    "Measured 2.3 to 4.9 mm, end to end.", "Initech", "TU Chemnitz", "10/2018 to 12/2020",
    "Saxony", "1.3", "Robotics", "Depth maps", "Tutor: Voice App", "Speech trainer",
    "01/2025 to 02/2026", "tutor.example.app", "github.com/ada/tutor-app", "Only described",
    "No bullets here", "CKA, CNCF, 05/2025", "cncf.io/x", "Best Thesis, VDI, 2021",
    "On Engines, IEEE, 2022", "Tutor, Code Club, 2019", "English", "C1", "German", "Chess",
]


@pytest.fixture
def saved(tmp_path):
    """FULL as an upload leaves it on disk."""
    path = tmp_path / "resume.json"
    path.write_text(json.dumps(onboarding.parse_resume_text(None, json.dumps(FULL))))
    return resume.load(path)


def complete(master):
    return tailor.complete_from_master(
        master, tailor.Tailoring(summary="", roles=[], selected_skills=[], cover_letter=""))


def test_an_upload_keeps_every_field(saved):
    def missing(given, kept, at=""):
        if isinstance(given, dict):
            return [m for k, v in given.items() for m in missing(v, kept.get(k), f"{at}.{k}")]
        if isinstance(given, list):
            return [m for i, v in enumerate(given) for m in missing(v, kept[i], f"{at}[{i}]")]
        return [] if given == kept else [at]

    assert missing(FULL, saved.raw) == []


@pytest.mark.parametrize("render", [
    resume.render_markdown,
    lambda *a: re.sub(r"<[^>]+>", "", resume.render_html(*a)),
    lambda *a: re.sub(r"\\textbf\{([^}]*)\}", r"\1", resume.render_latex(*a)),
])
def test_every_field_is_printed_in_every_format(saved, render):
    out = render(saved, complete(saved))
    assert [text for text in PRINTED if text not in out] == []


@pytest.mark.skipif(not shutil.which("pdflatex"), reason="needs pdflatex")
@pytest.mark.parametrize("language, to", [("en", "to"), ("de", "bis")])
def test_the_pdf_has_the_dates_and_links_and_no_dashes(saved, tmp_path, language, to):
    from pypdf import PdfReader

    tex = tmp_path / "out.tex"
    tex.write_text(resume.render_latex(saved, complete(saved), language=language), encoding="utf-8")
    pdf, _ = tailor.write_latex_pdf(tex)
    reader = PdfReader(pdf)
    text = "\n".join(page.extract_text() for page in reader.pages)
    links = {
        note.get_object()["/A"]["/URI"] for page in reader.pages
        for note in page.get("/Annots") or [] if "/URI" in note.get_object().get("/A", {})
    }
    assert {"https://tutor.example.app", "https://github.com/ada/tutor-app",
            "https://cncf.io/x", "https://github.com/ada"} <= links
    assert re.search(rf"Voice App\s*01/2025 {to} 02/2026", text)
    assert not re.search("[–—]| - ", text)
    assert reader.metadata.author == "Ada Lovelace"
    assert reader.trailer["/Root"]["/Lang"] == language


@pytest.mark.parametrize("project, expected", [
    ({"description": "2026 | demo.vercel.app", "url": "https://github.com/a/b"},
     ("2026", ["https://github.com/a/b", "https://demo.vercel.app"], "")),
    ({"description": "2026 | github.com/a/polars-can", "url": "https://pypi.org/project/polars-can"},
     ("2026", ["https://pypi.org/project/polars-can", "https://github.com/a/polars-can"], "")),
    ({"description": "TU Chemnitz (2026)"}, ("2026", [], "TU Chemnitz")),
    ({"description": "2024–2025 · Team project"}, ("2024 to 2025", [], "Team project")),
    ({"description": "A Node.js service"}, ("", [], "A Node.js service")),
    ({"description": "Node.js"}, ("", [], "Node.js")),
    ({"description": "Won in 2024", "endDate": "2025-03"}, ("03/2025", [], "Won in 2024")),
    ({"url": "https://a.dev", "links": ["a.dev/", {"url": "b.dev"}]},
     ("", ["https://a.dev/", "https://b.dev"], "")),
    ({"links": "a.dev"}, ("", ["https://a.dev"], "")),
    ({"url": "javascript:alert(1)"}, ("", [], "")),
    ({"description": "Thesis, 2019 - 2020"}, ("2019 to 2020", [], "Thesis")),
    ({}, ("", [], "")),
])
def test_dates_and_links_are_taken_out_of_a_description(project, expected):
    assert resume.project_facts(project) == expected


def test_a_resume_with_empty_lists_still_compiles_to_no_empty_list(saved):
    assert "\\begin{itemize}\n\\end{itemize}" not in resume.render_latex(saved, complete(saved))


def test_self_employed_is_translated_but_an_employer_is_not():
    from jobpipe.translate import collect

    found = [t for _, t in collect({"work": [{"name": "Self-Employed"}, {"name": "Globex"}]})]
    assert found == ["Self-Employed"]


def test_the_tailoring_prompt_shows_projects_without_their_links(saved):
    prompt = tailor._resume_for_prompt(saved)
    assert "[project 0] Tutor — Voice App (Speech trainer, 01/2025 to 02/2026)" in prompt
    assert "[project 1] Only described (No bullets here)" in prompt


def test_places_and_links_written_as_objects_are_read():
    data = onboarding.checked({
        "work": [{"name": "X", "location": {"city": "Bonn", "countryCode": "DE"}}],
        "education": [{"location": {"city": "Ulm"}}],
        "projects": [{"links": [{"url": "https://a.dev"}, "b.dev"]}, {"links": "c.dev"}],
    })
    assert data["work"][0]["location"] == "Bonn, Germany"
    assert data["education"][0]["location"] == "Ulm"
    assert [p["links"] for p in data["projects"]] == [["https://a.dev", "b.dev"], ["c.dev"]]


def test_a_german_decimal_is_the_same_number():
    from jobpipe.verify import numbers_in

    assert numbers_in("2,3 bis 4,9 mm") == numbers_in("2.3–4.9 mm") == {2.3, 4.9}
    assert numbers_in("2,000") == {2000.0} and numbers_in("in 2024, 3 people") == {2024.0, 3.0}
