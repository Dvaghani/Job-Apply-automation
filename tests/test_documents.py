"""Your own documents: kept privately, refused when they shouldn't be kept."""

import pytest

from jobpipe import documents
from jobpipe.applicant import load


def test_saved_listed_removed(tmp_path):
    me = tmp_path / "applicant.yaml"
    me.write_text("fields: {}\n", encoding="utf-8")
    path = documents.save(me, "../../Arbeitszeugnis Müller.pdf", b"%PDF")
    assert path.parent == tmp_path / "documents"
    assert path.name == "Arbeitszeugnis Müller.pdf"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert load(me).documents == [path]
    assert documents.remove(me, "Arbeitszeugnis Müller.pdf")
    assert not documents.remove(me, "../applicant.yaml")
    assert me.exists()


@pytest.mark.parametrize("name,data", [("script.sh", b"x"), ("empty.pdf", b""),
                                       ("big.pdf", b"x" * (documents.MAX_BYTES + 1))])
def test_refused(tmp_path, name, data):
    with pytest.raises(documents.DocumentError):
        documents.save(tmp_path / "applicant.yaml", name, data)
    assert documents.listed(tmp_path / "applicant.yaml") == []
