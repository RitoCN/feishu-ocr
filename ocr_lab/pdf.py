"""读取 PDF 页面；扫描件优先直接取出原始页图。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import fitz


@dataclass(frozen=True)
class PdfPage:
    number: int
    image: bytes
    mime_type: str
    source: str


def read_pages(path: Path) -> list[PdfPage]:
    with fitz.open(path) as document:
        if document.is_encrypted:
            raise ValueError("PDF 已加密，无法读取")
        if not document.page_count:
            raise ValueError("PDF 没有页面")
        return [_read_page(document, index) for index in range(document.page_count)]


def read_page(path: Path, number: int) -> PdfPage:
    with fitz.open(path) as document:
        if document.is_encrypted:
            raise ValueError("PDF 已加密，无法读取")
        if number < 1 or number > document.page_count:
            raise ValueError("PDF 页码超出范围")
        return _read_page(document, number - 1)


def _read_page(document: fitz.Document, index: int) -> PdfPage:
    page = document[index]
    images = page.get_images(full=True)
    if len(images) == 1:
        xref = images[0][0]
        rects = page.get_image_rects(xref)
        if len(rects) == 1 and rects[0].contains(page.rect):
            embedded = document.extract_image(xref)
            ext = embedded["ext"].lower()
            if ext in ("jpeg", "jpg", "png"):
                return PdfPage(index + 1, embedded["image"],
                               "image/png" if ext == "png" else "image/jpeg", "原始扫描图")
    # 非单张扫描图的 PDF 必须渲染页面，始终保留整页且不裁剪。
    pixmap = page.get_pixmap(dpi=200, alpha=False)
    return PdfPage(index + 1, pixmap.tobytes("png"), "image/png", "整页渲染")
