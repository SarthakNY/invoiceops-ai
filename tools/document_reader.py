
import csv
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import ParseError

import pymupdf
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from core.config import SUPPORTED_FORMATS


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 50
MAX_TEXT_CHARS = 40000


class DocumentReadError(RuntimeError):
    pass


@dataclass(frozen=True)
class DocumentContent:
    source_path: Path
    format: str
    text: str
    sha256: str
    page_count: int | None = None


def _decode_text(
    data: bytes,
    allow_legacy: bool = False,
) -> str:
    try:
        return data.decode("utf-8-sig")

    except UnicodeDecodeError:
        if not allow_legacy:
            raise

        return data.decode("cp1252")


def _read_pdf(data: bytes) -> tuple[str, int]:
    with pymupdf.open(
        stream=data,
        filetype="pdf",
    ) as document:
        if document.needs_pass:
            raise DocumentReadError(
                "Password-protected PDF."
            )

        page_count = len(document)

        if not 1 <= page_count <= MAX_PDF_PAGES:
            raise DocumentReadError(
                "Unsupported PDF page count."
            )

        pages = []

        for index, page in enumerate(
            document,
            start=1,
        ):
            text = page.get_text("text", sort=True)

            if not text.strip():
                raise DocumentReadError(
                    f"PDF page {index} has no extractable text."
                )

            pages.append(text)

        return "\n\n".join(pages), page_count


def _reject_json_constant(value: str):
    raise ValueError(
        f"Invalid JSON constant: {value}"
    )


def _read_text_document(
    data: bytes,
    suffix: str,
) -> str:
    text = _decode_text(
        data,
        allow_legacy=suffix in {".txt", ".csv"},
    )

    if suffix == ".json":
        json.loads(
            text,
            parse_constant=_reject_json_constant,
        )

    elif suffix == ".csv":
        rows = csv.reader(
            io.StringIO(text),
            strict=True,
        )

        has_values = False

        for row in rows:
            if any(cell.strip() for cell in row):
                has_values = True

        if not has_values:
            raise DocumentReadError(
                "CSV contains no data."
            )

    elif suffix == ".xml":
        ElementTree.fromstring(
            text,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )

    return text


def read_document(
    path: str | Path,
) -> DocumentContent:
    path = Path(path)
    suffix = path.suffix.lower()

    if suffix not in SUPPORTED_FORMATS:
        raise DocumentReadError(
            f"Unsupported document format: {suffix or '(none)'}"
        )

    try:
        with path.open("rb") as file:
            data = file.read(MAX_FILE_BYTES + 1)

        if not data:
            raise DocumentReadError(
                "Document is empty."
            )

        if len(data) > MAX_FILE_BYTES:
            raise DocumentReadError(
                "Document exceeds size limit."
            )

        page_count = None

        if suffix == ".pdf":
            text, page_count = _read_pdf(data)

        else:
            text = _read_text_document(
                data,
                suffix,
            )

        if not text.strip():
            raise DocumentReadError(
                "Document contains no readable text."
            )

        if len(text) > MAX_TEXT_CHARS:
            raise DocumentReadError(
                "Document exceeds text limit."
            )

        return DocumentContent(
            source_path=path,
            format=suffix.removeprefix("."),
            text=text,
            sha256=hashlib.sha256(data).hexdigest(),
            page_count=page_count,
        )

    except DocumentReadError:
        raise

    except (
        OSError,
        ValueError,
        csv.Error,
        ParseError,
        DefusedXmlException,
        RuntimeError,
    ) as exc:
        raise DocumentReadError(
            f"Unable to read {path.name}: {exc}"
        ) from exc