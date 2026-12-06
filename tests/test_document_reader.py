
import hashlib
from collections import Counter

import pymupdf
import pytest

from core.config import INVOICE_DIR, SUPPORTED_FORMATS
from tools.document_reader import (
    DocumentReadError,
    read_document,
)


@pytest.mark.parametrize(
    "extension, content",
    [
        (
            "txt",
            "Invoice: INV-1001\nAmount: $5000",
        ),
        (
            "json",
            '{"amount": -250, "vendor": null}',
        ),
        (
            "csv",
            "field,value\nitem,WidgetA\namount,5000",
        ),
        (
            "xml",
            "<invoice><amount>5000</amount></invoice>",
        ),
    ],
)
def test_text_formats(tmp_path, extension, content):
    path = tmp_path / f"invoice.{extension}"
    path.write_bytes(content.encode("utf-8"))

    result = read_document(path)

    assert result.format == extension
    assert result.text == content
    assert result.page_count is None
    assert result.sha256 == hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def test_pdf(tmp_path):
    path = tmp_path / "invoice.pdf"

    with pymupdf.open() as document:
        page = document.new_page()

        page.insert_text(
            (72, 72),
            "Invoice INV-1001",
        )

        page.insert_text(
            (72, 100),
            "Amount: $5000",
        )

        document.save(path)

    result = read_document(path)

    assert result.format == "pdf"
    assert result.page_count == 1
    assert "INV-1001" in result.text
    assert "$5000" in result.text


@pytest.mark.parametrize(
    "extension, content",
    [
        ("txt", b""),
        ("txt", b"  \n  "),
        ("json", b'{"amount": }'),
        ("json", b'{"amount": NaN}'),
        ("csv", b'field,value\nitem,"unclosed'),
        ("xml", b"<invoice><amount></invoice>"),
        (
            "xml",
            b'<!DOCTYPE x [<!ENTITY y "value">]><x>&y;</x>',
        ),
        ("pdf", b"not a PDF"),
        ("exe", b"unsupported"),
    ],
)
def test_invalid_documents(
    tmp_path,
    extension,
    content,
):
    path = tmp_path / f"invoice.{extension}"
    path.write_bytes(content)

    with pytest.raises(DocumentReadError):
        read_document(path)


def test_missing_file(tmp_path):
    with pytest.raises(DocumentReadError):
        read_document(
            tmp_path / "missing.txt"
        )


def test_blank_pdf(tmp_path):
    path = tmp_path / "blank.pdf"

    with pymupdf.open() as document:
        document.new_page()
        document.save(path)

    with pytest.raises(
        DocumentReadError,
        match="no extractable text",
    ):
        read_document(path)


def test_document_size_limit(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        "tools.document_reader.MAX_FILE_BYTES",
        8,
    )

    path = tmp_path / "invoice.txt"
    path.write_bytes(b"123456789")

    with pytest.raises(
        DocumentReadError,
        match="size limit",
    ):
        read_document(path)


INVOICE_FILES = sorted(
    path for path in INVOICE_DIR.iterdir()
    if path.is_file()
    and path.suffix.lower() in SUPPORTED_FORMATS
)


def test_original_dataset_inventory():
    counts = Counter(
        path.suffix.lower()
        for path in INVOICE_FILES
    )

    assert counts == {
        ".txt": 7,
        ".json": 6,
        ".pdf": 3,
        ".csv": 3,
        ".xml": 1,
    }


@pytest.mark.parametrize(
    "path",
    INVOICE_FILES,
    ids=lambda path: path.name,
)
def test_original_invoice_documents(path):
    result = read_document(path)

    assert result.text.strip()
    assert result.source_path == path
    assert result.format == (
        path.suffix.lower().removeprefix(".")
    )
    assert result.sha256 == hashlib.sha256(
        path.read_bytes()
    ).hexdigest()