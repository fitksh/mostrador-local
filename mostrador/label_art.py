"""Plantilla monocromática para vista previa y archivos de prueba."""

import csv
import io
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw, ImageFont

from mostrador.catalog import SALE_UNITS, CatalogError, format_price


DPI = 203
DEFAULT_WIDTH_MM, DEFAULT_HEIGHT_MM = 70, 40


def validate_roll(width: int, height: int) -> None:
    if not (20 <= width <= 72 and 10 <= height <= 170):
        raise CatalogError("Ingresá un ancho de 20 a 72 mm y un alto de 10 a 170 mm.")


def _font(size, bold=False):
    path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / ("arialbd.ttf" if bold else "arial.ttf")
    try:
        return ImageFont.truetype(str(path), size)
    except OSError:
        return ImageFont.load_default(size=size)


def _wrap(draw, value, font, max_width):
    lines = []
    line = ""
    for word in value.split():
        combined = f"{line} {word}" if line else word
        left, _, right, _ = draw.textbbox((0, 0), combined, font=font, anchor="lt")
        if line and right - left > max_width:
            lines.append(line)
            line = word
        else:
            line = combined
    if line:
        lines.append(line)
    return lines


def _text_size(draw, text, font):
    left, _, right, bottom = draw.textbbox((0, 0), text, font=font, anchor="lt")
    return right - left, bottom


def _draw_at(draw, text, font, x, y):
    left, _, _, _ = draw.textbbox((0, 0), text, font=font, anchor="lt")
    draw.text((x - left, y), text, font=font, fill=0, anchor="lt")


def _ellipsize(draw, text, font, max_width):
    while _text_size(draw, text + "…", font)[0] > max_width:
        text = text[:-1].rstrip()
    return text + "…"


def _draw_shelf_label(draw, row, width, height, margin):
    usable = width - 2 * margin
    unit = f"por {SALE_UNITS[row['sale_unit']]}"
    unit_font = _font(27)
    unit_top = height - margin - _text_size(draw, unit, unit_font)[1]

    plu = "" if row["plu"] is None else str(row["plu"])
    plu_font = _font(32, True)
    plu_width, plu_height = _text_size(draw, plu, plu_font)
    price_width = usable - (plu_width + 18 if plu else 0)
    price = format_price(row["price_ars"])
    for size in range(78, 23, -2):
        price_font = _font(size, True)
        price_span, price_height = _text_size(draw, price, price_font)
        if price_span <= price_width:
            break
    else:
        return True

    price_bottom = unit_top - 8
    price_top = price_bottom - price_height
    name_height = price_top - margin - 16
    for size in range(48, 31, -1):
        name_font = _font(size, True)
        line_height = sum(name_font.getmetrics())
        lines = _wrap(draw, row["name"], name_font, usable)
        if (len(lines) <= 2 and len(lines) * line_height <= name_height
                and all(_text_size(draw, line, name_font)[0] <= usable for line in lines)):
            break
    else:
        max_lines = min(3, name_height // line_height)
        if not max_lines:
            return True
        visible = lines[:max_lines]
        lines = [
            _ellipsize(draw, line, name_font, usable)
            if _text_size(draw, line, name_font)[0] > usable
            or (index == max_lines - 1 and len(lines) > max_lines)
            else line
            for index, line in enumerate(visible)
        ]

    for index, line in enumerate(lines):
        _draw_at(draw, line, name_font, margin, margin + index * line_height)
    _draw_at(draw, price, price_font, margin, price_top)
    _draw_at(draw, unit, unit_font, margin, unit_top)
    if plu:
        _draw_at(draw, plu, plu_font, width - margin - plu_width, price_bottom - plu_height)
    return False


def render_label(row, width_mm, height_mm):
    validate_roll(width_mm, height_mm)
    width, height = (round(mm * DPI / 25.4) for mm in (width_mm, height_mm))
    margin = round(2 * DPI / 25.4)
    usable = width - 2 * margin
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    if (width_mm, height_mm) == (70, 40):
        overflow = _draw_shelf_label(draw, row, width, height, margin)
    else:
        overflow = _draw_compact_label(draw, row, height, margin, usable)
    return image.point(lambda value: 0 if value < 170 else 255, mode="1"), overflow


def _draw_compact_label(draw, row, height, margin, usable):
    name_font, body_font, price_font = _font(26, True), _font(19), _font(42, True)
    name = _wrap(draw, row["name"], name_font, usable)
    footer = f"por {SALE_UNITS[row['sale_unit']]}"
    if row["plu"] is not None:
        footer += f"  ·  PLU {row['plu']}"
    blocks = [(name, name_font), ([format_price(row["price_ars"])], price_font), ([footer], body_font)]
    y = margin
    overflow = False
    for lines, font in blocks:
        line_height = sum(font.getmetrics()) + 2
        for line in lines:
            left, _, right, bottom = draw.textbbox((0, y), line, font=font, anchor="lt")
            if right - left > usable or bottom > height - margin:
                overflow = True
            draw.text((margin - left, y), line, font=font, fill=0, anchor="lt")
            y += line_height
        y += 4
    return overflow


def iter_label_images(rows, width_mm, height_mm):
    rows = [row for row in rows if row["copies"] > 0]
    if not rows:
        raise CatalogError("Asigná al menos una copia antes de generar el lote.")
    return ((row, _label_image(row, width_mm, height_mm)) for row in rows)


def _label_image(row, width_mm, height_mm):
    if row["price_ars"] is None:
        raise CatalogError(f"{row['name']} tiene el precio pendiente. Dejá sus copias en 0 para excluirlo del lote.")
    image, overflow = render_label(row, width_mm, height_mm)
    if overflow:
        raise CatalogError(f"El texto de {row['name']} excede el tamaño de la etiqueta.")
    return image


def export_label_bundle(path: Path, rows, width_mm, height_mm):
    images = iter_label_images(rows, width_mm, height_mm)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".etiquetas-", delete=False) as file:
            temporary = Path(file.name)
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as bundle:
            manifest = io.StringIO(newline="")
            writer = csv.writer(manifest)
            writer.writerow(["archivo", "id_producto", "plu", "copias", "precio_ars", "unidad", "ancho_mm", "alto_mm", "dpi", "perfil", "revision"])
            for row, image in images:
                filename = f"etiqueta-{row['id']}.png"
                with io.BytesIO() as output:
                    image.save(output, format="PNG", dpi=(DPI, DPI))
                    bundle.writestr(filename, output.getvalue())
                writer.writerow([filename, row["id"], row["plu"], row["copies"], row["price_ars"], row["sale_unit"],
                                 width_mm, height_mm, DPI, row["profile"], row["revision"]])
            bundle.writestr("lote.csv", manifest.getvalue().encode("utf-8-sig"))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
