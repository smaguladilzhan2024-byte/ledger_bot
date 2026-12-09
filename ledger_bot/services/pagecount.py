"""Подсчёт страниц присланного файла (файл читается в памяти и нигде не сохраняется).

Точно: PDF, картинки и презентации (PPTX, PPT: страниц столько, сколько слайдов, скрытые слайды не печатаются).
Для DOCX, ODT, DOC и RTF берётся число страниц, которое записала программа при сохранении
(Word и LibreOffice это делают). Если его нет в DOCX (Google Docs, WPS, онлайн-конвертеры, сгенерированные файлы),
страницы оцениваются по тексту, шрифту, полям, таблицам и картинкам — это приблизительно
(count_pages_ex вернёт exact=False).
Остальные форматы не считаются: тогда число страниц вводят вручную.
"""
import io
import math
import re
import zipfile
import xml.etree.ElementTree as ET

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic")
DOWNLOAD_EXT = (".pdf", ".docx", ".odt", ".pptx", ".doc", ".ppt", ".rtf")  # их нужно скачать и разобрать
COUNTABLE_EXT = DOWNLOAD_EXT + IMAGE_EXT
MAX_META = 1_000_000    # метаданные в архиве не больше ~1 МБ
MAX_BODY = 40_000_000   # текст документа (document.xml) не больше ~40 МБ


def needs_download(file_name: str | None, media: str) -> bool:
    """Нужно ли скачивать файл, чтобы посчитать страницы (картинки считаются без скачивания)."""
    name = (file_name or "").lower()
    return media == "document" and name.endswith(DOWNLOAD_EXT)


def is_image(file_name: str | None, media: str) -> bool:
    return media == "photo" or (file_name or "").lower().endswith(IMAGE_EXT)


def _pdf(data: bytes) -> int | None:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        if not reader.decrypt(""):
            return None
    n = len(reader.pages)
    return n or None


def _zip_member(data: bytes, member: str, limit: int = MAX_META) -> str | None:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        try:
            info = zf.getinfo(member)
        except KeyError:  # такого файла в архиве нет
            return None
        if info.file_size > limit:
            return None
        return zf.read(member).decode("utf-8", "ignore")


def _docx_saved(data: bytes) -> int | None:
    xml = _zip_member(data, "docProps/app.xml")
    m = re.search(r"<Pages>\s*(\d+)\s*</Pages>", xml or "")
    return int(m.group(1)) or None if m else None


def _odt(data: bytes) -> int | None:
    xml = _zip_member(data, "meta.xml")
    m = re.search(r'page-count="(\d+)"', xml or "")
    return int(m.group(1)) or None if m else None


def _pptx(data: bytes) -> int | None:
    """Слайдов для печати: всего минус скрытые. Сначала из docProps/app.xml, иначе по самим слайдам."""
    xml = _zip_member(data, "docProps/app.xml") or ""
    m = re.search(r"<Slides>\s*(\d+)\s*</Slides>", xml)
    if m:
        h = re.search(r"<HiddenSlides>\s*(\d+)\s*</HiddenSlides>", xml)
        return (int(m.group(1)) - (int(h.group(1)) if h else 0)) or None
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        n = 0
        for info in zf.infolist():
            if not re.fullmatch(r"ppt/slides/slide\d+\.xml", info.filename) or info.file_size > MAX_BODY:
                continue
            with zf.open(info) as f:
                head = f.read(4096).decode("utf-8", "ignore")
            if not re.search(r'<p:sld\b[^>]*\bshow="(0|false)"', head):  # show="0" — скрытый слайд
                n += 1
    return n or None


def _ole(data: bytes, slides: bool) -> int | None:
    """Старые форматы Office (DOC, PPT): число страниц или слайдов из свойств документа."""
    import olefile
    if not olefile.isOleFile(data):
        return None
    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        meta = ole.get_metadata()
    if slides:
        return ((meta.slides or 0) - (meta.hidden_slides or 0)) or None
    return meta.num_pages or None


def _rtf(data: bytes) -> int | None:
    r"""RTF: Word записывает число страниц в заголовок: {\info ... {\nofpages N}}."""
    m = re.search(rb"\\nofpages\s*(\d+)", data[:MAX_META])
    return int(m.group(1)) or None if m else None


# ---------- оценка страниц DOCX по содержимому ----------
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
EMU_PT = 12700  # единиц EMU в одном пункте


def _num(el, attr: str, default):
    if el is None or el.get(W + attr) is None:
        return default
    try:
        return int(float(el.get(W + attr)))
    except ValueError:
        return default


def _on(el) -> bool:
    """Включён ли флаг вида <w:pageBreakBefore/> (val="0"/"false"/"off" — выключен)."""
    return el is not None and (el.get(W + "val") or "1").lower() not in ("0", "false", "off")


AUTO_SPACING = 14.0  # «Авто» интервал до/после абзаца в Word — 14 пт, между двумя такими абзацами не удваивается


def _spacing(sp, line, before, after):
    """Межстрочный интервал (множитель) и отступы до/после абзаца (пт).

    beforeAutospacing/afterAutospacing («Авто» в Word) важнее числа в before/after. Соседние «авто»-отступы
    Word не складывает, поэтому каждому абзацу засчитывается половина сверху и половина снизу: между двумя
    такими абзацами получается ровно 14 пт.
    """
    if sp is None:
        return line, before, after
    if sp.get(W + "line") is not None:
        if sp.get(W + "lineRule") in (None, "auto"):
            line = _num(sp, "line", 240) / 240
    if sp.get(W + "beforeAutospacing") is not None and _flag(sp, "beforeAutospacing"):
        before = AUTO_SPACING / 2
    elif sp.get(W + "before") is not None:
        before = _num(sp, "before", 0) / 20
    if sp.get(W + "afterAutospacing") is not None and _flag(sp, "afterAutospacing"):
        after = AUTO_SPACING / 2
    elif sp.get(W + "after") is not None:
        after = _num(sp, "after", 0) / 20
    return line, before, after


def _flag(el, attr: str) -> bool:
    return (el.get(W + attr) or "1").lower() not in ("0", "false", "off")


class _Fmt:
    """Шрифт и интервалы абзацев: значения по умолчанию (docDefaults) и стили из styles.xml.

    Стиль наследует свойства родителя (basedOn). Абзац без явного стиля получает стиль по умолчанию
    («Обычный», w:default="1"): в нём часто свой кегль и интервал, отличные от docDefaults.
    """

    def __init__(self, styles_xml: str | None):
        self.size, self.line, self.before, self.after = 11.0, 1.0, 0.0, 0.0
        self.default_style: str | None = None
        self._raw: dict[str, ET.Element] = {}
        self._cache: dict[str | None, tuple] = {}
        if not styles_xml:
            return
        root = ET.fromstring(styles_xml)
        dd = root.find(f"{W}docDefaults")
        if dd is not None:
            self.size = _num(dd.find(f"{W}rPrDefault/{W}rPr/{W}sz"), "val", 22) / 2
            self.line, self.before, self.after = _spacing(
                dd.find(f"{W}pPrDefault/{W}pPr/{W}spacing"), self.line, self.before, self.after)
        for st in root.findall(f"{W}style"):
            if st.get(W + "type") != "paragraph" or not st.get(W + "styleId"):
                continue
            self._raw[st.get(W + "styleId")] = st
            if _flag(st, "default") and st.get(W + "default") is not None:
                self.default_style = st.get(W + "styleId")

    def resolve(self, style_id: str | None) -> tuple[float, float, float, float, bool]:
        """(кегль, межстрочный множитель, отступ до, отступ после, с новой страницы) для стиля абзаца."""
        sid = style_id if style_id in self._raw else self.default_style
        if sid in self._cache:
            return self._cache[sid]
        chain, cur = [], sid
        while cur in self._raw and cur not in chain and len(chain) < 20:  # от стиля к самому дальнему родителю
            chain.append(cur)
            based = self._raw[cur].find(f"{W}basedOn")
            cur = based.get(W + "val") if based is not None else None
        size, line, before, after, brk = self.size, self.line, self.before, self.after, False
        for s in reversed(chain):  # от родителя к стилю: потомок переопределяет
            st = self._raw[s]
            size = _num(st.find(f"{W}rPr/{W}sz"), "val", 0) / 2 or size
            line, before, after = _spacing(st.find(f"{W}pPr/{W}spacing"), line, before, after)
            b = st.find(f"{W}pPr/{W}pageBreakBefore")
            if b is not None:
                brk = _on(b)
        self._cache[sid] = (size, line, before, after, brk)
        return self._cache[sid]


def _style_id(p) -> str | None:
    ps = p.find(f"{W}pPr/{W}pStyle")
    return ps.get(W + "val") if ps is not None else None


def _para_height(p, width: float, fmt: _Fmt) -> float:
    """Высота абзаца в пунктах."""
    ppr = p.find(f"{W}pPr")
    s_size, line, before, after, _ = fmt.resolve(_style_id(p))
    line, before, after = _spacing(ppr.find(f"{W}spacing") if ppr is not None else None, line, before, after)
    sizes = [_num(sz, "val", 0) / 2 for sz in p.iter(f"{W}sz")]
    size = max([x for x in sizes if x] or [s_size])
    text_len = sum(len(t.text or "") for t in p.iter(f"{W}t"))
    cpl = max(10.0, width / (size * 0.5))  # символов в строке: средняя ширина буквы ≈ половина кегля
    lines = max(1, math.ceil(text_len / cpl))
    lines += sum(1 for b in p.iter(f"{W}br") if b.get(W + "type") in (None, "textWrapping"))
    h = lines * size * 1.17 * line + before + after
    for ext in p.iter(f"{WP}extent"):  # картинки и фигуры
        try:
            h += int(ext.get("cy", 0)) / EMU_PT
        except ValueError:
            pass
    return h


class _Pager:
    """Раскладывает блоки по страницам заданной высоты."""

    def __init__(self, height: float):
        self.height, self.used, self.pages = height, 0.0, 1

    def add(self, h: float):
        if self.used + h <= self.height:
            self.used += h
            return
        # строки переносятся на следующие страницы
        rest = self.used + h - self.height
        self.pages += math.ceil(rest / self.height)
        self.used = rest - (math.ceil(rest / self.height) - 1) * self.height

    def page_break(self):
        if self.used > 0:
            self.pages += 1
            self.used = 0.0


def _docx_estimate(data: bytes) -> int | None:
    body_xml = _zip_member(data, "word/document.xml", MAX_BODY)
    if not body_xml:
        return None
    fmt = _Fmt(_zip_member(data, "word/styles.xml", MAX_BODY))
    body = ET.fromstring(body_xml).find(f"{W}body")
    if body is None:
        return None
    sect = body.find(f"{W}sectPr")
    pg = sect.find(f"{W}pgSz") if sect is not None else None
    mar = sect.find(f"{W}pgMar") if sect is not None else None
    # по умолчанию A4 и поля 3 / 1,5 / 2 / 2 см (размеры в twips: 1/20 пункта)
    width = max(100.0, (_num(pg, "w", 11906) - _num(mar, "left", 1701) - _num(mar, "right", 850)) / 20)
    height = max(100.0, (_num(pg, "h", 16838) - _num(mar, "top", 1134) - _num(mar, "bottom", 1134)) / 20)
    pager = _Pager(height)
    has_content = False

    def paragraph(p):
        ppr = p.find(f"{W}pPr")
        own = ppr.find(f"{W}pageBreakBefore") if ppr is not None else None
        style_brk = fmt.resolve(_style_id(p))[4]
        if _on(own) if own is not None else style_brk:
            pager.page_break()
        h = _para_height(p, width, fmt)
        breaks = sum(1 for b in p.iter(f"{W}br") if b.get(W + "type") == "page")
        for i in range(breaks + 1):  # явные разрывы страницы внутри абзаца
            if i:
                pager.page_break()
            pager.add(h / (breaks + 1))
        sp = ppr.find(f"{W}sectPr") if ppr is not None else None
        if sp is not None:  # конец раздела: обычно следующий раздел начинается с новой страницы
            t = sp.find(f"{W}type")
            if t is None or t.get(W + "val") in (None, "nextPage", "oddPage", "evenPage"):
                pager.page_break()

    for el in body:
        if el.tag == f"{W}p":
            has_content = True
            paragraph(el)
        elif el.tag == f"{W}sdt":
            for p in el.iter(f"{W}p"):
                has_content = True
                paragraph(p)
        elif el.tag == f"{W}tbl":
            for tr in el.iter(f"{W}tr"):
                cells = tr.findall(f"{W}tc")
                if not cells:
                    continue
                has_content = True
                cw = width / len(cells)
                pager.add(4 + max(sum(_para_height(p, cw, fmt) for p in tc.iter(f"{W}p")) for tc in cells))
    if not has_content:
        return None
    # лист, на котором после последнего разрыва ничего нет, не печатается
    return pager.pages - 1 if pager.used == 0 and pager.pages > 1 else pager.pages


def _docx(data: bytes) -> tuple[int | None, bool]:
    n = _docx_saved(data)
    if n and n > 1:
        return n, True
    # «1 страница» Word часто пишет, не пересчитав (шаблоны, Word для Mac) — сверяемся с оценкой
    est = _docx_estimate(data)
    if n and (not est or est <= 1):
        return n, True
    return est, False


def count_pages_ex(data: bytes | None, file_name: str | None, media: str) -> tuple[int | None, bool]:
    """(число страниц или None, точно ли). Неточно — когда страницы DOCX оценены по содержимому."""
    if is_image(file_name, media):
        return 1, True
    if not data:
        return None, True
    name = (file_name or "").lower()
    try:
        if name.endswith(".pdf"):
            return _pdf(data), True
        if name.endswith(".docx"):
            return _docx(data)
        if name.endswith(".odt"):
            return _odt(data), True
        if name.endswith(".pptx"):
            return _pptx(data), True
        if name.endswith(".doc"):
            return _ole(data, slides=False), True
        if name.endswith(".ppt"):
            return _ole(data, slides=True), True
        if name.endswith(".rtf"):
            return _rtf(data), True
    except Exception:  # битый или защищённый файл
        return None, True
    return None, True


def count_pages(data: bytes | None, file_name: str | None, media: str) -> int | None:
    """Число страниц или None, если посчитать нельзя."""
    return count_pages_ex(data, file_name, media)[0]
