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
DEFAULT_WIDTH_MM = 50
DEFAULT_HEIGHT_MM = 30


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
        if line and draw.textlength(combined, font=font) > max_width:
            lines.append(line)
            line = word
        else:
            line = combined
    if line:
        lines.append(line)
    return lines


def render_label(row, width_mm, height_mm, include_presentation=True):
    validate_roll(width_mm, height_mm)
    width, height = (round(mm * DPI / 25.4) for mm in (width_mm, height_mm))
    margin = round(2 * DPI / 25.4)
    usable = width - 2 * margin
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    name_font, body_font, price_font = _font(26, True), _font(19), _font(42, True)
    name = _wrap(draw, row["name"], name_font, usable)
    description = _wrap(draw, row["presentation"], body_font, usable) if include_presentation else []
    footer = f"por {SALE_UNITS[row['sale_unit']]}"
    if row["plu"] is not None:
        footer += f"  ·  PLU {row['plu']}"
    blocks = [(name, name_font), (description, body_font), ([format_price(row["price_ars"])], price_font), ([footer], body_font)]
    y = margin
    overflow = False
    for lines, font in blocks:
        if not lines:
            continue
        line_height = sum(font.getmetrics()) + 2
        for line in lines:
            bounds = draw.textbbox((margin, y), line, font=font, anchor="lt")
            if bounds[0] < margin or bounds[2] > width - margin or bounds[3] > height - margin:
                overflow = True
            draw.text((margin, y), line, font=font, fill=0, anchor="lt")
            y += line_height
        y += 4
    return image.point(lambda value: 0 if value < 170 else 255, mode="1"), overflow


def export_label_bundle(path: Path, rows, width_mm, height_mm, include_presentation=True):
    rows = [row for row in rows if row["copies"] > 0]
    if not rows:
        raise CatalogError("Asigná al menos una copia antes de generar el lote.")

    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".etiquetas-", delete=False) as file:
            temporary = Path(file.name)
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as bundle:
            manifest = io.StringIO(newline="")
            writer = csv.writer(manifest)
            writer.writerow(["archivo", "id_producto", "plu", "copias", "precio_ars", "unidad", "ancho_mm", "alto_mm", "dpi", "perfil", "revision"])
            for row in rows:
                if row["price_ars"] is None:
                    raise CatalogError(f"{row['name']} tiene el precio pendiente. Dejá sus copias en 0 para excluirlo del lote.")
                image, overflow = render_label(row, width_mm, height_mm, include_presentation)
                if overflow:
                    raise CatalogError(f"El texto de {row['name']} excede el tamaño de la etiqueta.")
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
