"""Builds small, real PDFs for the statement-parser tests.

The PDF parsers had no tests at all, because no fixture PDF could be committed without
adding a PDF-writing dependency (and a real statement is personal data). This writes the
handful of bytes pdfplumber needs: one page, Helvetica, text positioned at fixed
coordinates, which is exactly what it reads back out of a bank's own PDF.

Every column is given a value on every row ('0.00' rather than blank, as Equity's own
statements do): pdfplumber's text strategy infers columns from alignment, so a column
that is empty on most rows is not a column at all and the whole row collapses into one
cell. That is a property of the fixture, not of the parsers.
"""

from __future__ import annotations

HEADER_LINES = (
    "Equity Bank Kenya Limited",
    "STATEMENT OF ACCOUNT",
)


def write_pdf(rows: list[tuple[float, list[tuple[float, str]]]], path) -> bytes:
    """rows: [(y, [(x, text), ...]), ...] in PDF points, origin bottom-left."""
    ops = ["BT /F1 9 Tf"]
    for y, cells in rows:
        for x, txt in cells:
            escaped = txt.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            ops.append(f"1 0 0 1 {x} {y} Tm ({escaped}) Tj")
    ops.append("ET")
    content = "\n".join(ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 842 595] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n"
        + str(xref_at).encode() + b"\n%%EOF\n"
    )
    data = bytes(out)
    if path is not None:
        path.write_bytes(data)
    return data


def equity_statement(
    columns: list[str],
    data_rows: list[list[str]],
    *,
    x_positions: list[float] | None = None,
    account_no: str = "0170123456789",
    phone: str | None = "0712345678",
    path=None,
) -> bytes:
    """An Equity 'Statement of Account' page with the given header and rows."""
    xs = x_positions or [60 + i * 110 for i in range(len(columns))]
    meta = f"A/C No.: {account_no}" + (f"   Mobile: {phone}" if phone else "")
    rows: list[tuple[float, list[tuple[float, str]]]] = [
        (560, [(60, HEADER_LINES[0])]),
        (545, [(60, HEADER_LINES[1])]),
        (530, [(60, meta)]),
        (500, [(xs[i], columns[i]) for i in range(len(columns))]),
    ]
    y = 480.0
    for row in data_rows:
        rows.append((y, [(xs[i], row[i]) for i in range(len(row)) if row[i] != ""]))
        y -= 18
    return write_pdf(rows, path)
