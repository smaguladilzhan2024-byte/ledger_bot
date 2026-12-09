"""Подсчёт страниц присланного файла и заказ в один шаг."""
import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfWriter
from sqlalchemy import select

from ledger_bot.bot.handlers import files
from ledger_bot.db.models import Attachment, Order
from ledger_bot.db.session import session_scope
from ledger_bot.services import clients as client_svc, pagecount
from .conftest import svc
from .test_bot_flow import Harness, run


def make_pdf(pages: int) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def make_zip(member: str, xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(member, xml)
    return buf.getvalue()


# ---------- сам подсчёт ----------
def test_pdf_pages_exact():
    assert pagecount.count_pages(make_pdf(13), "lecture.pdf", "document") == 13
    assert pagecount.count_pages(make_pdf(1), "A.PDF", "document") == 1


def test_docx_and_odt_use_page_count_saved_by_the_editor():
    docx = make_zip("docProps/app.xml", "<Properties><Pages>7</Pages><Words>100</Words></Properties>")
    assert pagecount.count_pages_ex(docx, "work.docx", "document") == (7, True)
    no_pages = make_zip("docProps/app.xml", "<Properties><Words>100</Words></Properties>")
    assert pagecount.count_pages(no_pages, "work.docx", "document") is None   # и текста нет — не оценить
    odt = make_zip("meta.xml", '<office:meta><meta:document-statistic meta:page-count="5"/></office:meta>')
    assert pagecount.count_pages(odt, "work.odt", "document") == 5


W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def make_docx(body: str, app: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", f"<w:document {W_NS}><w:body>{body}"
                    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                    '<w:pgMar w:top="1134" w:right="850" w:bottom="1134" w:left="1701"/></w:sectPr>'
                    "</w:body></w:document>")
        if app is not None:
            zf.writestr("docProps/app.xml", app)
    return buf.getvalue()


def para(text: str, size_pt: int = 14, extra: str = "") -> str:
    return (f'<w:p><w:pPr>{extra}<w:spacing w:line="360" w:lineRule="auto"/></w:pPr>'
            f'<w:r><w:rPr><w:sz w:val="{size_pt * 2}"/></w:rPr><w:t>{text}</w:t></w:r></w:p>')


def test_docx_without_saved_pages_is_estimated_from_text():
    # ~30 строк по 14 пт с интервалом 1,5 на странице A4: 90 абзацев по строке ≈ 3 страницы
    docx = make_docx("".join(para("Строка текста") for _ in range(90)))
    n, exact = pagecount.count_pages_ex(docx, "google.docx", "document")
    assert not exact and 3 <= n <= 4
    # явные разрывы страниц; pageBreakBefore w:val="0" — это «без разрыва»
    docx = make_docx(para("Титул") + para("Глава", extra='<w:pageBreakBefore/>')
                     + para("Текст", extra='<w:pageBreakBefore w:val="0"/>')
                     + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>' + para("Конец"))
    assert pagecount.count_pages_ex(docx, "a.docx", "document") == (3, False)


def test_docx_saved_one_page_is_not_trusted_when_text_is_longer():
    long_doc = "".join(para("x" * 300) for _ in range(60))
    one = "<Properties><Pages>1</Pages></Properties>"
    n, exact = pagecount.count_pages_ex(make_docx(long_doc, one), "mac.docx", "document")
    assert n > 1 and not exact
    assert pagecount.count_pages_ex(make_docx(para("Справка"), one), "s.docx", "document") == (1, True)


def test_images_count_as_one_and_unsupported_or_broken_files_are_none():
    assert pagecount.count_pages(None, None, "photo") == 1
    assert pagecount.count_pages(None, "scan.png", "document") == 1
    assert pagecount.count_pages(b"x", "slides.pptx", "document") is None
    assert pagecount.count_pages(b"x", "old.doc", "document") is None
    assert pagecount.count_pages(b"x" * 2000, "old.ppt", "document") is None
    assert pagecount.count_pages(b"{\rtf1 text}", "plain.rtf", "document") is None
    assert pagecount.count_pages(b"x", "slides.key", "document") is None
    assert pagecount.count_pages(b"not a pdf", "bad.pdf", "document") is None
    assert pagecount.count_pages(b"not a zip", "bad.docx", "document") is None
    assert pagecount.count_pages(None, "file.pdf", "document") is None
    assert not pagecount.needs_download("slides.key", "document") and pagecount.needs_download("a.pdf", "document")
    assert all(pagecount.needs_download(n, "document") for n in ("s.pptx", "S.PPT", "old.doc", "a.rtf"))


# ---------- в боте ----------
@pytest.fixture
def pdf_downloads(monkeypatch):
    """Подменяет скачивание из Telegram: файлы по очереди отдают PDF с заданным числом страниц."""
    queue = []

    async def fake(bot, file_id, size):
        return queue.pop(0) if queue else None
    monkeypatch.setattr(files, "fetch_bytes", fake)
    return queue


def test_send_pdf_shows_pages_and_prices_then_one_step_order(db, pdf_downloads):
    pdf_downloads.append(make_pdf(13))
    with session_scope() as s:
        cid = client_svc.create_client(s, "Азамат").id
        single, duplex = svc(s, "Односторонняя печать").id, svc(s, "Двухсторонняя печать").id

    async def scenario():
        h = Harness()
        await h.send_file("lecture.pdf")
        offer, btns = h.last_text(), h.last_buttons()
        await h.tap(f"fl:q:{duplex}")
        ask_client = h.last_text()
        await h.tap(f"oc:{cid}")
        confirm = h.last_text()
        await h.tap("od:ok")
        return offer, btns, ask_client, confirm
    offer, btns, ask_client, confirm = run(scenario())
    assert "«lecture.pdf»: 13 стр." in offer
    assert "Односторонняя печать: 455 ₸ (13 л. × 35 ₸)" in offer
    assert "Двухсторонняя печать: 365 ₸ (6 л. × 55 ₸ + 1 стр. × 35 ₸)" in offer
    assert (f"Двухсторонняя печать — 365 ₸", f"fl:q:{duplex}") in btns and (f"Односторонняя печать — 455 ₸", f"fl:q:{single}") in btns
    assert "Для кого заказ" in ask_client
    assert "(13 стр.)" in confirm and "Итого: 365 ₸" in confirm and "Файлов к заказу: 1" in confirm
    with session_scope() as s:
        order = s.scalar(select(Order))
        att = s.scalar(select(Attachment))
        assert order.total_minor == 36500 and order.client_id == cid
        assert att.order_id == order.id and att.file_name == "lecture.pdf"


def test_two_files_add_up_and_manual_number_overrides(db, pdf_downloads):
    pdf_downloads += [make_pdf(10), make_pdf(5)]

    async def scenario():
        h = Harness()
        await h.send_file("a.pdf")
        first = h.last_text()
        await h.send_file("b.pdf")
        both = h.last_text()
        await h.say("20")                     # ввели число страниц вручную
        manual = h.last_text()
        return first, both, manual
    first, both, manual = run(scenario())
    assert ": 10 стр." in first and "«a.pdf, b.pdf»: 15 стр." in both and ": 20 стр." in manual


def test_several_files_at_once_go_to_one_offer_and_one_order(db, pdf_downloads, monkeypatch):
    """5 файлов разом (альбомом): один ответ с суммой страниц, все файлы — в один заказ одного клиента."""
    pdf_downloads += [make_pdf(3), make_pdf(4), make_pdf(5), make_pdf(6)]
    monkeypatch.setattr(files, "BATCH_WAIT", 0.2)
    with session_scope() as s:
        cid = client_svc.create_client(s, "Азамат").id
        single = svc(s, "Односторонняя печать").id

    async def scenario():
        import asyncio
        h = Harness()
        await asyncio.gather(*(h.send_file(n) for n in ("1.pdf", "2.pdf", "3.pdf", "4.pdf", "slides.key")))
        offers = [c.text for c in h.session.calls if "Не смог посчитать" in (getattr(c, "text", "") or "")]
        await h.say("2")                       # страницы непосчитанного файла
        priced = h.last_text()
        await h.tap(f"fl:q:{single}")
        await h.tap(f"oc:{cid}")
        await h.tap("od:ok")
        return offers, priced
    offers, priced = run(scenario())
    assert len(offers) == 1                    # одно сообщение на всю пачку
    names = [line.split(" — ")[0] for line in offers[0].splitlines() if line.startswith("• ")]
    assert names == ["• 1.pdf", "• 2.pdf", "• 3.pdf", "• 4.pdf", "• slides.key"]   # в порядке отправки
    assert "• slides.key — не посчитал" in offers[0]
    assert "Все файлы (5 шт.) пойдут в один заказ" in offers[0]
    assert ": 20 стр." in priced               # 3+4+5+6 посчитано + 2 вручную
    with session_scope() as s:
        orders_ = s.scalars(select(Order)).all()
        atts = s.scalars(select(Attachment)).all()
        assert len(orders_) == 1 and orders_[0].client_id == cid
        assert len(atts) == 5 and all(a.order_id == orders_[0].id for a in atts)


def test_unknown_format_asks_for_pages_then_prices(db):
    async def scenario():
        h = Harness()
        await h.send_file("slides.key")
        ask = h.last_text()
        await h.say("10")
        return ask, h.last_text()
    ask, priced = run(scenario())
    assert "Не смог посчитать страницы: «slides.key»" in ask
    assert "Односторонняя печать: 350 ₸" in priced and "Двухсторонняя печать: 275 ₸" in priced


def test_photo_counts_as_one_page_without_download(db):
    async def scenario():
        h = Harness()
        await h.send_file(photo=True)
        return h.last_text()
    text = run(scenario())
    assert "«фото»: 1 стр." in text and "Односторонняя печать: 35 ₸" in text and "Двухсторонняя печать: 35 ₸" in text


def test_file_too_big_is_not_downloaded(db, monkeypatch):
    import asyncio

    class Bot:
        async def download(self, *a, **k):
            raise AssertionError("не должен скачивать")
    assert asyncio.run(files.fetch_bytes(Bot(), "id", files.MAX_DOWNLOAD + 1)) is None


# ---------- презентации и старые форматы Word (файлы сделаны в Word и PowerPoint) ----------
DATA = Path(__file__).parent / "data"


@pytest.mark.parametrize("name", ["report.doc", "report.rtf", "slides.ppt", "slides.pptx"])
def test_office_files_made_by_word_and_powerpoint(name):
    # report.* — 3 страницы; slides.* — 4 слайда, один скрытый: печатается 3
    assert pagecount.count_pages_ex((DATA / name).read_bytes(), name, "document") == (3, True)


def test_pptx_without_app_xml_counts_visible_slides():
    src = zipfile.ZipFile(io.BytesIO((DATA / "slides.pptx").read_bytes()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for item in src.infolist():
            if item.filename != "docProps/app.xml":
                zf.writestr(item, src.read(item))
    assert pagecount.count_pages_ex(buf.getvalue(), "slides.pptx", "document") == (3, True)


def test_send_presentation_shows_slides_as_pages(db, pdf_downloads):
    pdf_downloads.append((DATA / "slides.pptx").read_bytes())

    async def scenario():
        h = Harness()
        await h.send_file("slides.pptx")
        return h.last_text()
    text = run(scenario())
    assert "«slides.pptx»: 3 стр." in text and "Односторонняя печать: 105 ₸" in text


# ---------- стили абзацев: «Обычный», наследование и «авто»-интервал ----------
STYLES = (f'<w:styles {W_NS}><w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr></w:rPrDefault>'
          '<w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
          '</w:docDefaults>'
          '<w:style w:type="paragraph" w:default="1" w:styleId="a"><w:pPr><w:spacing w:line="278" w:lineRule="auto"/>'
          '</w:pPr><w:rPr><w:sz w:val="24"/></w:rPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="web"><w:basedOn w:val="a"/><w:pPr><w:spacing w:before="100" '
          'w:beforeAutospacing="1" w:after="100" w:afterAutospacing="1" w:line="240" w:lineRule="auto"/></w:pPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="h1"><w:basedOn w:val="a"/><w:pPr><w:pageBreakBefore/></w:pPr>'
          '<w:rPr><w:sz w:val="32"/></w:rPr></w:style></w:styles>')


def test_paragraph_without_style_gets_normal_style_not_doc_defaults():
    fmt = pagecount._Fmt(STYLES)
    size, line, before, after, brk = fmt.resolve(None)
    assert size == 12 and round(line, 3) == round(278 / 240, 3) and after == 8 and not brk


def test_style_inherits_from_parent_and_auto_spacing_is_14pt_between_paragraphs():
    fmt = pagecount._Fmt(STYLES)
    size, line, before, after, _ = fmt.resolve("web")
    assert size == 12 and line == 1 and before + after == 14        # «авто» 14 пт, а не 5 + 5
    size, _, _, _, brk = fmt.resolve("h1")
    assert size == 16 and brk                                         # свой кегль, новая страница
    assert fmt.resolve("нет такого") == fmt.resolve(None)            # неизвестный стиль → «Обычный»


def test_auto_spacing_on_paragraph_overrides_numbers():
    p = ET.fromstring(f'<w:p {W_NS}><w:pPr><w:spacing w:before="100" w:beforeAutospacing="1" w:after="100" '
                      'w:afterAutospacing="1" w:line="240" w:lineRule="auto"/></w:pPr><w:r><w:t>x</w:t></w:r></w:p>')
    h = pagecount._para_height(p, 467.75, pagecount._Fmt(STYLES))
    assert round(h, 1) == round(12 * 1.17 + 14, 1)                    # одна строка 12 пт + 14 пт отступа
