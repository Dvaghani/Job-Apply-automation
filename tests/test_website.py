"""The personal website field on the Profile page."""

import json

import pytest

from jobpipe import onboarding, web
from jobpipe.config import Config

EN = {"basics": {"name": "Ada"}, "work": [{"name": "A"}], "interests": [{"name": "Maß"}]}
DE = {"basics": {"name": "Ada", "image": "photo.jpg"}, "work": [{"name": "B"}]}


@pytest.fixture
def site(tmp_path):
    (tmp_path / "resume.json").write_text(json.dumps(EN), encoding="utf-8")
    (tmp_path / "resume.de.json").write_text(json.dumps(DE), encoding="utf-8")
    config = Config(db_path=str(tmp_path / "jobs.db"), resume_path=str(tmp_path / "resume.json"),
                    path=str(tmp_path / "config.yaml"))
    return web.create_app(config, runner=object(), token="t").test_client(), tmp_path


def read(folder, name="resume.json"):
    return json.loads((folder / name).read_text(encoding="utf-8"))


def test_it_is_saved_in_both_masters_and_nothing_else_changes(site):
    client, folder = site
    reply = client.post("/api/profile/website", json={"website": " ada.github.io "})
    assert reply.get_json() == {
        "website": "https://ada.github.io", "written": ["resume.json", "resume.de.json"]}
    for name, before in (("resume.json", EN), ("resume.de.json", DE)):
        after = read(folder, name)
        assert after["basics"].pop("url") == "https://ada.github.io"
        assert after == before
    assert 'value="https://ada.github.io"' in client.get("/profile").get_data(as_text=True)


def test_it_can_be_removed_and_works_without_a_german_master(site):
    client, folder = site
    (folder / "resume.de.json").unlink()
    client.post("/api/profile/website", json={"website": "https://ada.dev"})
    assert client.post("/api/profile/website", json={"website": ""}).status_code == 200
    assert read(folder)["basics"]["url"] == ""
    assert not (folder / "resume.de.json").exists()


@pytest.mark.parametrize("bad", [
    "my site", "javascript://x.y/alert", "https://", "website", "http://[bad", "a.b/" + "x" * 300])
def test_something_that_is_no_address_changes_nothing(site, bad):
    client, folder = site
    assert client.post("/api/profile/website", json={"website": bad}).status_code == 400
    assert read(folder) == EN


def test_one_unreadable_master_changes_neither(site):
    client, folder = site
    (folder / "resume.de.json").write_text("{oops", encoding="utf-8")
    reply = client.post("/api/profile/website", json={"website": "ada.dev"})
    assert reply.status_code == 400 and "resume.de.json" in reply.get_json()["error"]
    assert read(folder) == EN


# -- from the upload to the printed resume ---------------------------------


def pdf_with_link(text, uri):
    """A PDF that prints `text` and hides `uri` behind it."""
    import io

    from pypdf import PdfWriter
    from pypdf.annotations import Link
    from pypdf.generic import (
        DecodedStreamObject, DictionaryObject, NameObject,
    )

    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 9 Tf 20 700 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_annotation(0, Link(rect=(20, 690, 200, 710), url=uri))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


LINE = "Ada Lovelace, Portfolio, engineer at Acme since 2020, building engines in Python and C."


def test_a_website_hidden_behind_a_word_is_read_from_a_pdf():
    text = onboarding.extract_text("cv.pdf", pdf_with_link(LINE, "https://ada.dev/"))
    assert "Portfolio" in text and text.endswith("\nhttps://ada.dev/")


def test_a_website_hidden_behind_a_word_is_read_from_a_docx():
    import io

    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph(LINE)
    document.part.relate_to(
        "https://ada.dev", docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    out = io.BytesIO()
    document.save(out)
    assert onboarding.extract_text("cv.docx", out.getvalue()).endswith("\nhttps://ada.dev")


def test_links_already_written_out_and_mail_links_are_not_repeated():
    assert onboarding._with_links("see ada.dev", [
        "https://www.ada.dev/", "mailto:a@b.c", "javascript:x"]) == "see ada.dev"


@pytest.mark.parametrize("read, saved", [
    ("ada.dev", "https://ada.dev"), ("", ""), ("N/A", ""), ("none", "")])
def test_what_the_ai_read_is_printed_on_the_next_resume_or_nothing_is(tmp_path, read, saved):
    from jobpipe import resume
    from jobpipe.tailor import Tailoring

    class Backend:
        def complete(self, system, prompt, model_cls, max_tokens=0):
            return model_cls.model_validate({
                "basics": {"name": "Ada", "url": read},
                "work": [{"name": "Acme", "position": "Eng", "highlights": ["Built it."]}]})

    config = Config(resume_path=str(tmp_path / "resume.json"),
                    profile_path=str(tmp_path / "profile.md"),
                    applicant_path=str(tmp_path / "applicant.yaml"))
    parsed = onboarding.parse_resume_text(Backend(), LINE)
    assert parsed["basics"]["url"] == saved
    onboarding.save_resume(config, parsed)
    tex = resume.render_latex(
        resume.load(config.resume_path), Tailoring(roles=[], selected_skills=[]), "Eng", "en", 0)
    assert ("\\href{https://ada.dev}{ada.dev}" in tex) == bool(saved)
    assert ("\\contactItem{\\faGlobe}" in tex) == bool(saved)
