"""Unit tests for QR generator."""

import pytest

from grill_live import qr


def test_qr_matrix_and_svg():
    rows = qr.make("http://192.168.1.7:8880")
    assert len(rows) > 0
    assert len(rows) == len(rows[0])
    svg = qr.to_svg("http://192.168.1.7:8880")
    assert svg.startswith("<svg ") and svg.endswith("</svg>")


def test_qr_rejects_oversized_input():
    with pytest.raises(ValueError):
        qr.make("x" * 200)


def test_qr_opencv_decode():
    cv2 = pytest.importorskip("cv2")
    numpy = pytest.importorskip("numpy")
    det = cv2.QRCodeDetector()
    for text in ("http://192.168.1.7:8880", "http://10.0.0.123:65535/", "x" * 106):
        m = numpy.array([[0 if d else 255 for d in row] for row in qr.make(text)], dtype=numpy.uint8)
        m = numpy.pad(m, 4, constant_values=255)
        img = cv2.resize(m, (m.shape[1] * 8, m.shape[0] * 8), interpolation=cv2.INTER_NEAREST)
        assert det.detectAndDecode(img)[0] == text
