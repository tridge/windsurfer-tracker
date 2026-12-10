"""A printable sign-on poster: an A4 PDF with the event's sign-on QR code, link and
code, for the clubhouse wall. Written directly (vector QR modules, built-in Helvetica
fonts), so it needs nothing beyond qrcodegen (vendored, MIT)."""

import unicodedata

from qrcodegen import QrCode

PAGE_W, PAGE_H = 595.28, 841.89      # A4 in points
MARGIN = 40

# Helvetica and Helvetica-Bold widths (1/1000 em) for ASCII 32..126, for centring text
_W = {
    'Helvetica': [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
                  556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
                  1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
                  667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
                  333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
                  556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584],
    'Helvetica-Bold': [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
                       556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
                       975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
                       667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
                       333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
                       611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584],
}
_FONT_KEY = {'Helvetica': 'F1', 'Helvetica-Bold': 'F2'}


def _latin1(text: str) -> str:
    """Text the built-in fonts can show (WinAnsi matches Latin-1 for these):
    accents kept where Latin-1 has them, else dropped; anything else becomes '?'."""
    out = []
    for ch in str(text):
        if ord(ch) < 32:
            continue
        if ord(ch) < 256:
            out.append(ch)
            continue
        base = ''.join(c for c in unicodedata.normalize('NFKD', ch) if not unicodedata.combining(c))
        out.append(base if base and all(ord(c) < 256 for c in base) else '?')
    return ''.join(out)


def _width(text: str, font: str, size: float) -> float:
    w = _W[font]
    return sum(w[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in text) * size / 1000


def _pdf_string(text: str) -> str:
    """A PDF literal string: ( ) \\ escaped, bytes over 126 as octal (the file stays ASCII)."""
    out = []
    for c in text:
        o = ord(c)
        if c in '()\\':
            out.append('\\' + c)
        elif 32 <= o <= 126:
            out.append(c)
        else:
            out.append(f'\\{o:03o}')
    return '(' + ''.join(out) + ')'


def _text(ops: list, text: str, font: str, size: float, y: float, grey: float = 0.0, max_w: float | None = None):
    """Centred text at baseline y, shrunk to fit max_w (and cut if it still can't)."""
    text = _latin1(text)
    max_w = max_w or PAGE_W - 2 * MARGIN
    w = _width(text, font, size)
    if w > max_w:
        size = max(size * max_w / w, 9)
        if _width(text, font, size) > max_w:
            while len(text) > 1 and _width(text + '...', font, size) > max_w:
                text = text[:-1]
            text += '...'
        w = _width(text, font, size)
    ops.append(f"{grey:.2f} g BT /{_FONT_KEY[font]} {size:.2f} Tf {(PAGE_W - w) / 2:.2f} {y:.2f} Td "
               f"{_pdf_string(text)} Tj ET")


def _qr(ops: list, url: str, size: float, top: float):
    """The QR code (error correction Q, 4-module quiet zone) centred, top edge at top."""
    qr = QrCode.encode_text(url, QrCode.Ecc.QUARTILE)
    n = qr.get_size()
    m = size / (n + 8)
    x0 = (PAGE_W - size) / 2 + 4 * m
    y0 = top - 4 * m
    ops.append("0 g")
    for y in range(n):
        x = 0
        while x < n:
            if qr.get_module(x, y):
                run = x
                while run < n and qr.get_module(run, y):
                    run += 1
                ops.append(f"{x0 + x * m:.3f} {y0 - (y + 1) * m:.3f} {(run - x) * m:.3f} {m:.3f} re")
                x = run
            else:
                x += 1
    ops.append("f")


def poster_pdf(event_name: str, url: str, code: str) -> bytes:
    ops = []
    _text(ops, 'SIGN ON  /  SIGN OFF', 'Helvetica-Bold', 40, 760)
    _text(ops, event_name, 'Helvetica-Bold', 26, 715)
    qr_size = 380
    _qr(ops, url, qr_size, 690)
    y = 690 - qr_size - 34
    _text(ops, 'Scan with your phone camera', 'Helvetica', 20, y)
    _text(ops, f'Code  {code}', 'Helvetica-Bold', 34, y - 46)
    _text(ops, url, 'Helvetica', 13, y - 78, grey=0.25)
    _text(ops, 'Sign ON before you go on the water.', 'Helvetica', 17, y - 122)
    _text(ops, 'Sign OFF as soon as you are back on shore.', 'Helvetica', 17, y - 146)
    _text(ops, 'wstracker.org', 'Helvetica', 10, 30, grey=0.45)
    content = '\n'.join(ops).encode('ascii')

    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] /Contents 4 0 R "
         f"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>").encode('ascii'),
        b"<< /Length " + str(len(content)).encode('ascii') + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode('ascii') + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode('ascii')
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode('ascii')
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode('ascii')
    return bytes(out)
