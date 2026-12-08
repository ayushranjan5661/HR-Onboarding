"""Document Collection PDF: a broken upload must not fail the whole PDF."""
from types import SimpleNamespace

import pymupdf

from app.models import CandidateType, FormType
from app.services import doc_pdf

# Valid PNG signature and header, truncated body: MuPDF opens it but cannot
# decode the page.
_CORRUPT_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d"
    "4944415478da63f8ffff3f0005fe02fea7d6a4a10000000049454e44ae426082")
_EMPTY_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _pdf_bytes() -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "PAN")
    return doc.tobytes()


def test_corrupt_and_empty_uploads_still_build(tmp_path, monkeypatch):
    files = {"pan.dat": _pdf_bytes(), "photo.dat": _CORRUPT_PNG, "id.dat": _EMPTY_PDF}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    monkeypatch.setattr(doc_pdf, "upload_path", lambda stored: str(tmp_path / stored))

    def doc(key, stored, filename, ctype):
        return SimpleNamespace(id=None, form_type=FormType.DOCUMENT_COLLECTION, field_key=key,
                               stored_filename=stored, original_filename=filename,
                               content_type=ctype)

    candidate = SimpleNamespace(
        candidate_type=CandidateType.EXPERIENCED, name="Test", profile=None,
        documents=[doc("pan_card", "pan.dat", "pan.pdf", "application/pdf"),
                   doc("passport_size_photo", "photo.dat", "photo.png", "image/png"),
                   doc("id_proof", "id.dat", "id.pdf", "application/pdf")])

    pdf = doc_pdf.build(candidate)
    assert pdf[:4] == b"%PDF"
    text = "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
    assert "Preview unavailable" in text          # corrupt image, noted in its row
    assert "id.pdf" in text                       # empty PDF still named
