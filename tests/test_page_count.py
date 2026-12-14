import zlib

from jobpipe.autofill import pdf_page_count


def test_page_count_reads_a_compressed_page_tree(tmp_path):
    """pdflatex hides the page tree in a compressed object stream, and an
    outline's own /Count 1 sits in plain sight. The tree wins."""
    tree = zlib.compress(b"<< /Type /Pages /Kids [4 0 R 5 0 R 6 0 R] /Count 3 >>")
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(
        b"%PDF-1.5\n1 0 obj << /Type /Outlines /Count 1 >> endobj\n"
        b"2 0 obj << /Type /ObjStm /Filter /FlateDecode >>\nstream\n"
        + tree + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert pdf_page_count(pdf) == 3


def test_page_count_reads_a_plain_page_tree(tmp_path):
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Pages /Count 2 >> endobj\n%%EOF\n")
    assert pdf_page_count(pdf) == 2
