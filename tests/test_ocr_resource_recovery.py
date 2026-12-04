import datetime as dt
import io
import pytest
import pymupdf
from PIL import Image
from scanner import service, extract, vision, llm


@pytest.mark.skipif(service.OCR is None, reason='Tesseract is unavailable in this local environment')
def test_actual_clear_photo_reads_printed_deposits_without_ai(monkeypatch):
    monkeypatch.setattr(vision, 'enabled', lambda: False)
    monkeypatch.setattr(llm, 'enabled', lambda: False)
    with pymupdf.open() as doc:
        page = doc.new_page()
        lines = ['EXAMPLE BANK', 'Business Checking', 'BTC TEST LLC',
                 'July 1, 2026 through July 31, 2026', 'Beginning Balance $11,000.00',
                 'Deposits and Credits $8,000.00', 'Withdrawals and Debits $7,000.00',
                 'Ending Balance $12,000.00', 'DAILY ENDING BALANCE']
        lines += [f'07/{i:02d} 12,000.00' for i in range(1, 32)]
        page.insert_text((40, 40), '\n'.join(lines), fontsize=12)
        pix = page.get_pixmap(dpi=160)
        photo = pix.tobytes('jpeg')
        del pix
    r = service.run_scan([('BTC-Test-photo.jpg', photo)], 'BTC-Test-scanner-repair', business_name='BTC Test LLC',
                         today=dt.date(2026, 12, 4), test=True)
    assert r['months'] and r['months'][0]['gross_deposits'] == 8000
    assert r['months'][0]['account_type'] == 'business'
    assert r['ocr_available'] and r['ai_usage'] is None
    assert r['peak_rss_mb'] < 350
    # One month is incomplete, not an automatic approval.
    assert r['status'] != 'PASS'


def test_oversized_pdf_page_render_is_dimension_bounded():
    with pymupdf.open() as doc:
        doc.new_page(width=10000, height=10000)
        data = doc.tobytes()
    dimensions = []
    def ocr(png):
        with Image.open(io.BytesIO(png)) as image:
            dimensions.append(image.size)
        return ''
    extract.read_pdf_pages('BTC-Test-large-page.pdf', data, [1], ocr)
    assert dimensions and max(dimensions[0]) <= 2200


def test_oversized_photo_rejected_before_conversion(monkeypatch):
    class Oversized:
        width, height = 5000, 4000
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def convert(self, *args): raise AssertionError('must reject before allocating RGB pixels')
    monkeypatch.setattr(Image, 'open', lambda *args: Oversized())
    with pytest.raises(ValueError):
        vision._pages_for_image('BTC-Test-photo.jpg', b'test')
