"""Binary fixtures shared by knowledge-service tests."""

import io


def make_pdf_bytes(lines: list[str]) -> bytes:
    content = "".join(
        f"BT /F1 12 Tf 10 {200 - index * 20} Td ({line}) Tj ET\n"
        for index, line in enumerate(lines)
    ).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 250] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = io.BytesIO(); output.write(b"%PDF-1.4\n"); offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(output.tell()); output.write(f"{number} 0 obj\n".encode("latin-1") + body + b"\nendobj\n")
    xref_at = output.tell(); output.write(f"xref\n0 {len(objects) + 1}\n".encode("latin-1")); output.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]: output.write(f"{offset:010d} 00000 n \n".encode("latin-1"))
    output.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF".encode("latin-1"))
    return output.getvalue()


def make_xlsx_bytes() -> bytes:
    from openpyxl import Workbook
    workbook = Workbook(); products = workbook.active; products.title = "Products"
    products.append(["Product", "Size", "Price", "Material"]); products.append(["DEW", 21, 4200, "FRP"]); products.append(["DEW", 28, 7300, "FRP"])
    notes = workbook.create_sheet("Notes"); notes.append(["made to order"])
    buffer = io.BytesIO(); workbook.save(buffer)
    return buffer.getvalue()
